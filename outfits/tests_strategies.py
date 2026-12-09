"""Подання двох стратегій ранжування на сторінці «Образи»: лише групування вже відібраних образів.

Перевіряється, що відбір (почергове чергування, усунення дублікатів, спільні обмеження повторів, порядок усередині
стратегій) не змінюється, а сторінка показує блоки «За сумісністю» і «Для вас» та пояснення за відсутності
персональних даних.
"""
import io
import shutil
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from outfits.services.recommendation import (NO_PERSONAL_NOTE, OutfitView, RecommendationResult, strategy_columns)
from outfits.tests import MODEL_READY, make_export


def fake_result(tags, signals=None):
    """Умовний результат з образами, позначеними мітками стратегій tags."""
    res = RecommendationResult(personal_signals=signals or {})
    for rank, tag in enumerate(tags, start=1):
        keys = {"logit": 0.0} if tag is None else {"logit": 0.0, "stream": tag}
        res.outfits.append(OutfitView(rank, 0.0, [], [], keys))
    return res


class StrategyColumnsTests(SimpleTestCase):
    """Групування образів за мітками стратегій без зміни відбору."""

    def test_grouping_keeps_order_and_selection(self):
        res = fake_result(["C", "P", "C", "P", "C", "P", "P"])
        before = [o.rank for o in res.outfits]
        cols = strategy_columns(res)
        self.assertEqual([c["code"] for c in cols], ["C", "P"])
        self.assertEqual([c["title"] for c in cols], ["За сумісністю", "Для вас"])
        self.assertEqual([o.rank for o in cols[0]["outfits"]], [1, 3, 5])
        self.assertEqual([o.rank for o in cols[1]["outfits"]], [2, 4, 6, 7])
        self.assertEqual([o.position for o in cols[1]["outfits"]], [1, 2, 3, 4])
        self.assertEqual([o.rank for o in res.outfits], before)                 # сам результат не переставлено
        self.assertEqual(sorted(o.rank for c in cols for o in c["outfits"]), before)

    def test_single_list_without_strategy_tags(self):
        self.assertIsNone(strategy_columns(fake_result([None, None, None])))
        self.assertIsNone(strategy_columns(fake_result([])))

    def test_note_only_without_personal_signals(self):
        cols = strategy_columns(fake_result(["C", "P"], {"preferences": False, "wear_history": False}))
        self.assertEqual((cols[0]["note"], cols[1]["note"]), ("", NO_PERSONAL_NOTE))
        for signals in ({"preferences": True, "wear_history": False}, {"preferences": False, "wear_history": True}):
            self.assertEqual(strategy_columns(fake_result(["C", "P"], signals))[1]["note"], "")
        

    def test_ratings_only_signal_hides_note(self):
        """Оцінки образів - єдине джерело персональних даних: пояснення не показується; без жодного джерела -
        показується і згадує оцінки."""
        only_ratings = {"preferences": False, "wear_history": False, "ratings": True}
        self.assertEqual(strategy_columns(fake_result(["C", "P"], only_ratings))[1]["note"], "")
        nothing = {"preferences": False, "wear_history": False, "ratings": False}
        self.assertEqual(strategy_columns(fake_result(["C", "P"], nothing))[1]["note"], NO_PERSONAL_NOTE)
        self.assertEqual(strategy_columns(fake_result(["C", "P"], {}))[1]["note"], NO_PERSONAL_NOTE)
        self.assertIn("оцінювати образи", NO_PERSONAL_NOTE)


TMP_MEDIA = tempfile.mkdtemp(prefix="strategies-test-media-")


@unittest.skipUnless(MODEL_READY, "потрібні torch і model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA)
class StrategyPageTests(TestCase):
    """Сторінка рекомендацій: два блоки стратегій і пояснення за відсутності персональних даних."""

    PARAMS = {"event": "walk", "day": "2026-10-20", "t_min": "8", "t_max": "14"}

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA, ignore_errors=True)

    def setUp(self):
        call_command("load_reference_data", stdout=io.StringIO())
        call_command("ensure_jewellery_subcategories", stdout=io.StringIO())
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        make_export(tmp / "export")
        self.user = get_user_model().objects.create_user(email="polyvore@shafolad.local", password="S3cure-pass-123")
        call_command("import_polyvore_wardrobe", source=str(tmp / "export"), stdout=io.StringIO())
        self.client.force_login(self.user)

    def page(self):
        r = self.client.get(reverse("outfits:recommendations"), self.PARAMS)
        self.assertEqual(r.status_code, 200)
        return r

    def test_two_blocks_show_exactly_the_selected_outfits(self):
        r = self.page()
        result, cols = r.context["result"], r.context["columns"]
        tags = [o.keys["stream"] for o in result.outfits]
        self.assertEqual(tags[0], "C")
        self.assertEqual([o.rank for o in result.outfits], list(range(1, len(result.outfits) + 1)))
        self.assertEqual([o.rank for o in cols[0]["outfits"]], [o.rank for o in result.outfits if o.keys["stream"] == "C"])
        self.assertEqual([o.rank for o in cols[1]["outfits"]], [o.rank for o in result.outfits if o.keys["stream"] == "P"])
        shown = [frozenset(p.item.pk for p in o.items) for c in cols for o in c["outfits"]]
        self.assertEqual(len(shown), len(set(shown)))                         # блоки не повторюють образів
        self.assertContains(r, "За сумісністю")
        self.assertContains(r, "Для вас")
        self.assertContains(r, "найкраще поєднуються між собою")
        self.assertContains(r, "ваших улюблених кольорів")
        self.assertContains(r, NO_PERSONAL_NOTE)

    def test_shared_grid_rows_and_show_more_buttons(self):
        """Спільна сітка: картка з номером k у кожному блоці стоїть у рядку k + 1; рядки 3+ приховані до натискання;
        кнопка для обох блоків (широкий екран) і окрема для кожного блоку (телефон)."""
        import re
        r = self.page()
        html = r.content.decode()
        cols = r.context["columns"]
        self.assertIn("data-strategy-grid", html)
        for col in cols:
            code = col["code"].lower()
            rows = re.findall(r'class="sl-strategy-cell sl-strategy-%s( sl-strategy-extra)?"\s+style="--sl-row: (\d+)"' % code, html)
            self.assertEqual([int(n) for _, n in rows], list(range(2, len(col["outfits"]) + 2)))
            self.assertEqual([bool(x) for x, _ in rows], [k >= 2 for k in range(len(col["outfits"]))])
            if len(col["outfits"]) > 2:
                self.assertIn(f'data-show-more="{code}"', html)
        if any(len(c["outfits"]) > 2 for c in cols):
            self.assertIn('data-show-more="all"', html)
        self.assertIn("strategies.js", html)

    def test_note_disappears_with_preferences_or_wear_history(self):
        from outfits.models import WearRecord, WearRecordItem
        from wardrobe.models import Item, PREF_PREFERRED, ProfileSubcategory
        profile = self.user.profile
        item = Item.objects.filter(profile=profile).first()
        record = WearRecord.objects.create(profile=profile, worn_on=date(2026, 10, 1))
        WearRecordItem.objects.create(record=record, item=item, profile=profile)
        r = self.page()
        self.assertTrue(r.context["result"].personal_signals["wear_history"])
        self.assertNotContains(r, NO_PERSONAL_NOTE)
        self.assertContains(r, "Для вас")                                     # блоки лишаються постійними
        WearRecord.objects.all().delete()
        self.assertContains(self.page(), NO_PERSONAL_NOTE)                   # без історії й вподобань - пояснення
        ProfileSubcategory.objects.create(profile=profile, subcategory=item.subcategory, preference=PREF_PREFERRED)
        r = self.page()
        self.assertTrue(r.context["result"].personal_signals["preferences"])
        self.assertNotContains(r, NO_PERSONAL_NOTE)

    def test_legacy_mode_keeps_single_list(self):
        from outfits.services.recommendation import MODE_LEGACY
        with mock.patch("outfits.services.recommendation.default_mode", return_value=MODE_LEGACY):
            r = self.page()
        self.assertIsNone(r.context["columns"])
        self.assertNotContains(r, "Для вас")
