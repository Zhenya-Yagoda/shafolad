"""Лексикографічне ранжування й історія використання одягу.

Вектори синтетичні: перевіряється механіка відбору, а не якість образів.
"""
import io
import shutil
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from outfits.models import WearRecord, WearRecordItem
from outfits.services.recommendation import MODE_LEGACY, MODE_LEXICOGRAPHIC, RecommendationRequest, run
from outfits.tests import MODEL_READY, make_export
from wardrobe.models import Color, Item, ProfileColor, ProfileSubcategory, Subcategory

User = get_user_model()
TMP_MEDIA = tempfile.mkdtemp(prefix="ranking-test-media-")
HEAT = RecommendationRequest(event="walk", day=date(2026, 7, 15), t_min=26, t_max=33)


def ids(result):
    return [sorted(p.item.pk for p in o.items) for o in result.outfits]


@unittest.skipUnless(MODEL_READY, "потрібні torch і model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA)
class RankingBase(TestCase):
    """Спільна підготовка: довідники й синтетичний експорт Polyvore. Тестових методів не містить."""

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
        self.demo = User.objects.create_user(email="polyvore@shafolad.local", password="S3cure-pass-123")
        self.me = User.objects.create_user(email="me@example.com", password="S3cure-pass-123")
        call_command("import_polyvore_wardrobe", source=str(tmp / "export"), stdout=io.StringIO())
        self.profile = self.demo.profile

    def keys(self, result):
        return [(o.keys["weather"], o.keys["preferences"], o.keys["event"], o.keys["wear_mean"]) for o in result.outfits]


@unittest.skipUnless(MODEL_READY, "потрібні torch і model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA)
class RankingTests(RankingBase):
    """Конвеєр із моделлю C: недоступні й виключені речі, перший образ, повтори, частота використання, сторінка."""

    def test_unavailable_item_never_recommended_in_both_modes(self):
        base = run(self.profile, HEAT, mode=MODE_LEXICOGRAPHIC)
        used = base.outfits[0].items[0].item
        used.status = "temporarily_unavailable"
        used.save()
        for mode in (MODE_LEGACY, MODE_LEXICOGRAPHIC):
            res = run(self.profile, HEAT, mode=mode)
            self.assertNotIn(used.pk, {p.item.pk for o in res.outfits for p in o.items})

    def test_legacy_mode_not_affected_by_wear_history_or_preferences(self):
        before = ids(run(self.profile, HEAT, mode=MODE_LEGACY))
        item = Item.objects.filter(profile=self.profile).first()
        record = WearRecord.objects.create(profile=self.profile, worn_on=date(2026, 7, 1))
        WearRecordItem.objects.create(record=record, item=item, profile=self.profile)
        ProfileSubcategory.objects.create(profile=self.profile, subcategory=item.subcategory, preference="excluded")
        self.assertEqual(ids(run(self.profile, HEAT, mode=MODE_LEGACY)), before)

    def test_first_outfit_is_best_by_weather_and_model_c(self):
        from outfits.services.ranking import STREAM_MODEL
        res = run(self.profile, HEAT, mode=MODE_LEXICOGRAPHIC)
        self.assertTrue(res.outfits)
        first = res.outfits[0]
        self.assertEqual(first.keys["stream"], STREAM_MODEL)
        best_weather = min(o.keys["weather"] for o in res.outfits)
        self.assertEqual(first.keys["weather"], best_weather)
        same = [o for o in res.outfits if o.keys["weather"] == best_weather and o.keys["stream"] == STREAM_MODEL]
        self.assertEqual(first.logit, max(o.logit for o in same))

    def test_no_duplicates_and_repeat_limit(self):
        res = run(self.profile, HEAT, mode=MODE_LEXICOGRAPHIC)
        sets = [frozenset(p.item.pk for p in o.items) for o in res.outfits]
        self.assertEqual(len(sets), len(set(sets)))
        counts, shoes = {}, set()
        for o in res.outfits:
            for p in o.items:
                counts[p.item.pk] = counts.get(p.item.pk, 0) + 1
                if p.role == "shoes":
                    shoes.add(p.item.pk)
        # взуття може повторюватися в 3 образах (shoes_max_repeats), решта речей - у 2
        self.assertLessEqual(max([counts[k] for k in counts if k not in shoes] or [0]), 2)
        self.assertLessEqual(max([counts[k] for k in shoes] or [0]), 3)

    def test_excluded_subcategory_is_hard_filter_in_new_mode(self):
        shoes = Subcategory.objects.get(name="Кросівки")
        ProfileSubcategory.objects.create(profile=self.profile, subcategory=shoes, preference="excluded")
        res = run(self.profile, HEAT, mode=MODE_LEXICOGRAPHIC)
        self.assertNotIn("Кросівки", {p.item.subcategory.name for o in res.outfits for p in o.items})

    def test_wear_frequency_is_neutral_without_history_and_counts_main_items_only(self):
        res = run(self.profile, HEAT, mode=MODE_LEXICOGRAPHIC)
        self.assertTrue(all(o.keys["wear_mean"] == 0 for o in res.outfits))
        first = res.outfits[0]
        record = WearRecord.objects.create(profile=self.profile, worn_on=date(2026, 7, 1))
        for p in first.items:
            WearRecordItem.objects.create(record=record, item=p.item, profile=self.profile)
        res2 = run(self.profile, HEAT, mode=MODE_LEXICOGRAPHIC)
        # Перший образ - з потоку моделі C (історію не враховує). Історія діє в персональному потоці:
        # його перший образ не гірший за частотою носіння, ніж щойно заношений образ.
        self.assertEqual(res2.outfits[0].keys["stream"], "C")
        personal = [o for o in res2.outfits if o.keys["stream"] == "P"]
        worn = sorted(p.item.pk for p in first.items)
        self.assertTrue(personal)
        self.assertNotEqual(sorted(p.item.pk for p in personal[0].items), worn)
        self.assertLess(personal[0].keys["wear_mean"], 1.0)

    def test_empty_profile_gives_clear_message(self):
        res = run(self.me.profile, HEAT, mode=MODE_LEXICOGRAPHIC)
        self.assertFalse(res.outfits)
        self.assertTrue(res.empty_reasons)

    def test_page_shows_three_and_more(self):
        self.client.force_login(self.demo)
        r = self.client.get(reverse("outfits:recommendations"),
                            {"event": "walk", "day": "2026-07-15", "t_min": "26", "t_max": "33"})
        self.assertContains(r, "Показати ще")
        self.assertContains(r, "Позначити як ношений")


@override_settings(MEDIA_ROOT=TMP_MEDIA)
class WearHistoryTests(TestCase):
    """Записи історії використання одягу: зміни, перевірки власника й дати, заборона видалення речі, сортування."""

    def setUp(self):
        call_command("load_reference_data", stdout=io.StringIO())
        self.a = User.objects.create_user(email="a@example.com", password="S3cure-pass-123")
        self.b = User.objects.create_user(email="b@example.com", password="S3cure-pass-123")
        self.item_a = self.make_item(self.a)
        self.item_b = self.make_item(self.b)

    def make_item(self, user):
        buf = io.BytesIO()
        Image.new("RGB", (40, 40), (9, 9, 9)).save(buf, "JPEG")
        item = Item(profile=user.profile, subcategory=Subcategory.objects.get(name="Футболка"),
                    color=Color.objects.get(name="Білий"), season_summer=True, formality_min=1, formality_max=1)
        item.original_image.save("x.jpg", ContentFile(buf.getvalue()), save=False)
        item.save()
        return item

    def test_create_edit_delete_and_no_automatic_records(self):
        self.client.force_login(self.a)
        page = self.client.get(reverse("outfits:wear_create"), {"item": [self.item_a.pk, self.item_b.pk]})
        self.assertEqual(page.context["proposed"], {self.item_a.pk})      # чужу річ не підставлено
        self.assertEqual(WearRecord.objects.count(), 0)                    # перегляд не створює записів
        self.client.post(reverse("outfits:wear_create"), {"worn_on": "2026-07-01", "items": [self.item_a.pk]})
        record = WearRecord.objects.get()
        self.assertEqual(list(record.lines.values_list("item_id", flat=True)), [self.item_a.pk])
        self.client.post(reverse("outfits:wear_edit", args=[record.pk]), {"worn_on": "2026-07-02", "items": [self.item_a.pk]})
        record.refresh_from_db()
        self.assertEqual(record.worn_on, date(2026, 7, 2))
        detail = self.client.get(reverse("wardrobe:item_detail", args=[self.item_a.pk]))
        self.assertEqual(detail.context["usage"]["count"], 1)
        self.client.post(reverse("outfits:wear_delete", args=[record.pk]))
        self.assertFalse(WearRecord.objects.exists())

    def test_foreign_item_and_future_date_rejected(self):
        self.client.force_login(self.a)
        self.client.post(reverse("outfits:wear_create"), {"worn_on": "2026-07-01", "items": [self.item_b.pk]})
        future = (timezone.localdate() + timedelta(days=1)).isoformat()
        self.client.post(reverse("outfits:wear_create"), {"worn_on": future, "items": [self.item_a.pk]})
        self.assertFalse(WearRecord.objects.exists())
        self.client.force_login(self.b)
        record = WearRecord.objects.create(profile=self.a.profile, worn_on=date(2026, 7, 1))
        self.assertEqual(self.client.post(reverse("outfits:wear_delete", args=[record.pk])).status_code, 404)

    def test_database_rejects_item_of_another_owner(self):
        record = WearRecord.objects.create(profile=self.a.profile, worn_on=date(2026, 7, 1))
        with self.assertRaises(IntegrityError), transaction.atomic():
            WearRecordItem.objects.create(record=record, item=self.item_b, profile=self.a.profile)

    def test_item_with_history_cannot_be_deleted(self):
        record = WearRecord.objects.create(profile=self.a.profile, worn_on=date(2026, 7, 1))
        WearRecordItem.objects.create(record=record, item=self.item_a, profile=self.a.profile)
        self.client.force_login(self.a)
        self.client.post(reverse("wardrobe:item_delete", args=[self.item_a.pk]))
        self.assertTrue(Item.objects.filter(pk=self.item_a.pk).exists())

    def test_wear_sorting(self):
        record = WearRecord.objects.create(profile=self.a.profile, worn_on=date(2026, 7, 1))
        WearRecordItem.objects.create(record=record, item=self.item_a, profile=self.a.profile)
        other = self.make_item(self.a)
        self.client.force_login(self.a)
        items = list(self.client.get(reverse("wardrobe:item_list"), {"sort": "wear_desc"}).context["items"])
        self.assertEqual(items[0].pk, self.item_a.pk)
        items = list(self.client.get(reverse("wardrobe:item_list"), {"sort": "wear_asc"}).context["items"])
        self.assertEqual(items[0].pk, other.pk)


@unittest.skipUnless(MODEL_READY, "потрібні torch і model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA)
class SameCandidatesTests(RankingBase):
    """Лексикографічний режим і legacy працюють з тим самим набором кандидатів."""

    def test_ranking_only_uses_same_candidates_as_legacy(self):
        shoes = Subcategory.objects.get(name="Кросівки")
        ProfileSubcategory.objects.create(profile=self.profile, subcategory=shoes, preference="excluded")
        legacy = run(self.profile, HEAT, mode=MODE_LEGACY)
        ranking_only = run(self.profile, HEAT, mode=MODE_LEXICOGRAPHIC, apply_exclusions=False)
        full = run(self.profile, HEAT, mode=MODE_LEXICOGRAPHIC)
        self.assertEqual(ranking_only.candidates, legacy.candidates)
        self.assertEqual(max(o.logit for o in ranking_only.outfits + legacy.outfits),
                         max(o.logit for o in legacy.outfits))          # найкращий логіт той самий
        self.assertIn("виключена підкатегорія в персональних параметрах", full.excluded)


class WeatherModeTests(unittest.TestCase):
    """Погодний пріоритет (без моделі C): спека лише при T_min >= 18 і T_max >= 25; тепло - при T_max >= 18."""

    CUTS = {"H": 25, "W": 18, "M": 6, "C": 0}

    def inputs(self, t_low, t_high, venue="outdoor"):
        from types import SimpleNamespace
        from outfits.services.ranking import RankingInputs
        reference = {"blazer": SimpleNamespace(w_typ=1), "jacket": SimpleNamespace(w_typ=2),
                     "tshirt": SimpleNamespace(w_typ=1), "shorts": SimpleNamespace(w_typ=1),
                     "sweatshirt": SimpleNamespace(w_typ=3)}
        ctx = SimpleNamespace(t_low=t_low, t_high=t_high, event="walk")
        return RankingInputs(ctx=ctx, venue_key=venue, reference=reference,
                             rank_cfg={"heat_heavy_layer_codes": ["sweater", "sweatshirt", "hoodie"]},
                             class_cuts=self.CUTS)

    @staticmethod
    def outfit(*pairs):
        from types import SimpleNamespace
        items = [SimpleNamespace(id=f"i{k}", code=code) for k, (code, _) in enumerate(pairs)]
        return SimpleNamespace(items=items, roles=[role for _, role in pairs])

    def setUp(self):
        self.base = self.outfit(("tshirt", "top"), ("shorts", "bottom"), ("sandals", "shoes"))
        self.light = self.outfit(("tshirt", "top"), ("shorts", "bottom"), ("sandals", "shoes"), ("blazer", "outer"))
        self.warm = self.outfit(("tshirt", "top"), ("shorts", "bottom"), ("sandals", "shoes"), ("jacket", "outer"))
        self.knit = self.outfit(("tshirt", "top"), ("shorts", "bottom"), ("sandals", "shoes"), ("sweatshirt", "mid"))

    def key(self, outfit, *args, **kwargs):
        from outfits.services.ranking import weather_key
        return weather_key(outfit, self.inputs(*args, **kwargs))

    def test_15_27_is_warm_mode_light_layer_not_worse(self):
        self.assertEqual(self.key(self.light, 15, 27), self.key(self.base, 15, 27))
        self.assertGreater(self.key(self.warm, 15, 27), self.key(self.light, 15, 27))
        self.assertGreater(self.key(self.knit, 15, 27), self.key(self.base, 15, 27))   # світшот не «легкий»

    def test_20_27_is_heat_mode_every_layer_worse(self):
        self.assertGreater(self.key(self.light, 20, 27), self.key(self.base, 20, 27))
        self.assertGreater(self.key(self.warm, 20, 27), self.key(self.light, 20, 27))

    def test_26_35_is_heat_mode(self):
        self.assertEqual(self.key(self.base, 26, 35), (0, 0))
        self.assertEqual(self.key(self.light, 26, 35), (0, 1))
        self.assertEqual(self.key(self.warm, 26, 35), (1, 0))

    def test_cold_and_moderate_are_neutral(self):
        for t in ((-15, -8), (0, 5), (10, 16)):
            self.assertEqual(self.key(self.warm, *t), (0, 0))
            self.assertEqual(self.key(self.knit, *t), (0, 0))

    def test_indoor_neutral_and_commute_counts_only_outer(self):
        self.assertEqual(self.key(self.warm, 26, 35, venue="indoor"), (0, 0))
        self.assertEqual(self.key(self.knit, 26, 35, venue="indoor_commute"), (0, 0))   # середній шар у приміщенні
        self.assertEqual(self.key(self.warm, 26, 35, venue="indoor_commute"), (1, 0))


@unittest.skipUnless(MODEL_READY, "потрібні torch і model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA)
class CandidateIdentityTests(RankingBase):
    """Модель C оцінює однакові кандидати в обох режимах."""

    def test_legacy_and_ranking_only_score_identical_candidates(self):
        shoes = Subcategory.objects.get(name="Кросівки")
        ProfileSubcategory.objects.create(profile=self.profile, subcategory=shoes, preference="excluded")
        a, b, c = [], [], []
        run(self.profile, HEAT, mode=MODE_LEGACY, capture=a)
        run(self.profile, HEAT, mode=MODE_LEXICOGRAPHIC, apply_exclusions=False, capture=b)
        run(self.profile, HEAT, mode=MODE_LEXICOGRAPHIC, capture=c)
        self.assertTrue(a)
        self.assertEqual(sorted(a), sorted(b))           # той самий склад кандидатів і ті самі логіти
        self.assertNotEqual(sorted(a), sorted(c))        # повний режим вилучив виключену підкатегорію


class InterleavingTests(unittest.TestCase):
    """Почерговий відбір базової й персоналізованої стратегій на штучних кандидатах (без моделі C)."""

    def inputs(self, preferred=()):
        from types import SimpleNamespace
        from outfits.services.ranking import RankingInputs
        ctx = SimpleNamespace(t_low=10, t_high=16, event="walk")       # погода нейтральна
        return RankingInputs(ctx=ctx, venue_key="outdoor", reference={}, rank_cfg={}, class_cuts=WeatherModeTests.CUTS,
                             subcategory_of={}, color_of={i: ("blue" if i in preferred else None) for i in self.ids},
                             preferred_colors={"blue"})

    def make(self, groups):
        """groups: список (логіт, [id речей])."""
        from types import SimpleNamespace
        self.ids = {i for _, items in groups for i in items}
        out = []
        for logit, items in groups:
            cand = SimpleNamespace(items=[SimpleNamespace(id=i, code="x") for i in items], roles=["top", "bottom", "shoes"][:len(items)])
            out.append(SimpleNamespace(candidate=cand, logit=logit))
        return out

    def test_first_from_model_then_alternation(self):
        from outfits.services.ranking import select_recommendations
        scored = self.make([(10 - k, [f"t{k}", f"b{k}", f"s{k}"]) for k in range(20)])
        inp = self.inputs(preferred={"t15", "b15", "s15"})               # найсумісніший і найбажаніший - різні
        chosen, tags, k = select_recommendations(scored, inp, 8, 2)
        self.assertEqual(tags[:4], ["C", "P", "C", "P"])
        self.assertEqual(chosen[0].logit, 10)                            # перший - найкращий за моделлю C
        self.assertEqual(chosen[1].logit, 10 - 15)                       # другий - персональний
        self.assertEqual(len({frozenset(i.id for i in c.candidate.items) for c in chosen}), len(chosen))

    def test_shortlist_grows_until_eight_diverse(self):
        from outfits.services.ranking import select_recommendations
        # 60 найкращих образів ділять ті самі дві речі: з перших 50 різноманітних лише 2.
        groups = [(100 - k, ["shared1", "shared2", f"s{k}"]) for k in range(60)]
        groups += [(10 - k, [f"t{k}", f"b{k}", f"x{k}"]) for k in range(20)]
        chosen, tags, k = select_recommendations(self.make(groups), self.inputs(), 8, 2, start=50)
        self.assertEqual(len(chosen), 8)
        self.assertGreater(k, 50)
        counts = {}
        for c in chosen:
            for i in c.candidate.items:
                counts[i.id] = counts.get(i.id, 0) + 1
        self.assertLessEqual(max(counts.values()), 2)

    def test_stops_when_candidates_exhausted(self):
        from outfits.services.ranking import select_recommendations
        groups = [(5 - k, ["same_top", "same_bottom", f"s{k}"]) for k in range(5)]
        chosen, tags, k = select_recommendations(self.make(groups), self.inputs(), 8, 2)
        self.assertEqual(len(chosen), 2)                                 # більше дозволяє лише обмеження повторів
        self.assertEqual(k, 5)


class CoolWeatherPriorityTests(unittest.TestCase):
    """М'який пріоритет верхнього шару в прохолодну погоду (cool_outer_priority). Жорсткі правила не змінюються.

    Окремий клас (без успадкування тестів WeatherModeTests): ті самі допоміжні речі, але з новим налаштуванням."""

    COOL = {"t_max_below": 18, "fresh_t_min_below": 12}
    CUTS = WeatherModeTests.CUTS
    outfit = staticmethod(WeatherModeTests.outfit)

    def inputs(self, t_low, t_high, venue="outdoor"):
        inp = WeatherModeTests.inputs(self, t_low, t_high, venue)
        inp.rank_cfg = dict(inp.rank_cfg, cool_outer_priority=self.COOL)
        return inp

    def key(self, outfit, *args, **kwargs):
        from outfits.services.ranking import weather_key
        return weather_key(outfit, self.inputs(*args, **kwargs))

    def setUp(self):
        WeatherModeTests.setUp(self)
        self.light_outer = self.light          # піджак (утеплення 1) у ролі outer
        self.warm_outer = self.warm            # куртка (утеплення 2) у ролі outer

    def test_15_17_cool_prefers_any_outer(self):
        self.assertEqual(self.key(self.base, 15, 17), (1, 0))
        self.assertEqual(self.key(self.light_outer, 15, 17), (0, 0))
        self.assertEqual(self.key(self.warm_outer, 15, 17), (0, 0))

    def test_11_fresh_prefers_warm_outer(self):
        self.assertEqual(self.key(self.base, 11, 12), (1, 0))
        self.assertEqual(self.key(self.light_outer, 11, 12), (0, 1))
        self.assertEqual(self.key(self.warm_outer, 11, 12), (0, 0))
        self.assertLess(self.key(self.warm_outer, 11, 12), self.key(self.light_outer, 11, 12))
        self.assertLess(self.key(self.light_outer, 11, 12), self.key(self.base, 11, 12))

    def test_commute_counts_outer_and_indoor_is_neutral(self):
        self.assertEqual(self.key(self.base, 11, 12, venue="indoor_commute"), (1, 0))
        self.assertEqual(self.key(self.warm_outer, 11, 12, venue="indoor_commute"), (0, 0))
        self.assertEqual(self.key(self.base, 11, 12, venue="indoor"), (0, 0))

    def test_warm_and_hot_days_unchanged(self):
        self.assertEqual(self.key(self.light_outer, 15, 27), (0, 0))      # перехідний день: як раніше
        self.assertEqual(self.key(self.light_outer, 20, 27), (0, 1))      # спека: як раніше
        self.assertEqual(self.key(self.base, 20, 27), (0, 0))

    def test_without_temperature_neutral(self):
        self.assertEqual(self.key(self.base, None, None), (0, 0))


class OpenShoesPriorityTests(unittest.TestCase):
    """М'який пріоритет закритого взуття при T_min < 18 °C (open_shoes_priority). Жорсткі правила не змінюються."""

    CFG = {"codes": ["sandals", "flat_sandals"], "t_min_below": 18}
    CUTS = WeatherModeTests.CUTS

    def inputs(self, t_low, t_high, venue="outdoor", cfg=True):
        inp = WeatherModeTests.inputs(self, t_low, t_high, venue)
        if cfg:
            inp.rank_cfg = dict(inp.rank_cfg, open_shoes_priority=self.CFG)
        return inp

    def key(self, outfit, *args, **kwargs):
        from outfits.services.ranking import open_shoes_key
        return open_shoes_key(outfit, self.inputs(*args, **kwargs))

    def setUp(self):
        self.sandals = WeatherModeTests.outfit(("tshirt", "top"), ("trousers", "bottom"), ("sandals", "shoes"))
        self.flat = WeatherModeTests.outfit(("tshirt", "top"), ("trousers", "bottom"), ("flat_sandals", "shoes"))
        self.closed = WeatherModeTests.outfit(("tshirt", "top"), ("trousers", "bottom"), ("shoes", "shoes"))

    def test_15_16_open_shoes_lower(self):
        self.assertEqual(self.key(self.sandals, 15, 16), 1)
        self.assertEqual(self.key(self.flat, 15, 16, venue="indoor_commute"), 1)
        self.assertEqual(self.key(self.closed, 15, 16), 0)

    def test_from_18_and_indoor_neutral(self):
        self.assertEqual(self.key(self.sandals, 18, 24), 0)
        self.assertEqual(self.key(self.sandals, 20, 28), 0)
        self.assertEqual(self.key(self.sandals, 12, 15, venue="indoor"), 0)
        self.assertEqual(self.key(self.sandals, None, None), 0)

    def test_without_setting_neutral(self):
        self.assertEqual(self.key(self.sandals, 15, 16, cfg=False), 0)

    def test_order_in_both_streams(self):
        from types import SimpleNamespace
        from outfits.services.ranking import model_key, sort_key
        inp = self.inputs(15, 16)
        inp.color_of, inp.subcategory_of, inp.wear_count = {}, {}, {}
        better_logit_sandals = SimpleNamespace(candidate=self.sandals, logit=9.0)
        closed = SimpleNamespace(candidate=self.closed, logit=5.0)
        self.assertLess(model_key(closed, inp), model_key(better_logit_sandals, inp))
        self.assertLess(sort_key(closed, inp), sort_key(better_logit_sandals, inp))


class SummerItemsAndWarmOnWarmTests(unittest.TestCase):
    """Літні речі з винятком для спекотного дня, «тепле на тепле» за підкатегоріями, повтори взуття."""

    CUTS = WeatherModeTests.CUTS
    SUMMER = {"codes": ["sandals", "flat_sandals", "shorts"], "t_min_below": 18, "t_max_below": 25}
    WARM = {"base_codes": ["turtleneck", "sweater", "sweatshirt", "hoodie", "cardigan"],
            "mid_codes": ["sweater", "sweatshirt", "hoodie", "cardigan"], "t_min_from": 12, "t_min_below": 18}

    def inputs(self, t_low, t_high, venue="outdoor"):
        inp = WeatherModeTests.inputs(self, t_low, t_high, venue)
        inp.rank_cfg = dict(inp.rank_cfg, open_shoes_priority=self.SUMMER, warm_on_warm_priority=self.WARM)
        return inp

    def summer(self, outfit, *a, **kw):
        from outfits.services.ranking import open_shoes_key
        return open_shoes_key(outfit, self.inputs(*a, **kw))

    def warm(self, outfit, *a, **kw):
        from outfits.services.ranking import warm_on_warm_key
        return warm_on_warm_key(outfit, self.inputs(*a, **kw))

    o = staticmethod(WeatherModeTests.outfit)

    def test_shorts_lower_on_cool_day_but_not_on_hot_day(self):
        shorts = self.o(("tshirt", "top"), ("shorts", "bottom"), ("sneakers", "shoes"))
        self.assertEqual(self.summer(shorts, 15, 16), 1)
        self.assertEqual(self.summer(shorts, 16, 22), 1)
        self.assertEqual(self.summer(shorts, 15, 28), 0)      # прохолодний ранок, спекотний день
        self.assertEqual(self.summer(shorts, 20, 26), 0)
        sandals = self.o(("tshirt", "top"), ("trousers", "bottom"), ("sandals", "shoes"))
        self.assertEqual(self.summer(sandals, 15, 28), 0)
        self.assertEqual(self.summer(sandals, 15, 16), 1)

    def test_warm_on_warm_by_subcategory_not_warmth(self):
        tn_sw = self.o(("turtleneck", "top"), ("sweatshirt", "mid"), ("jeans", "bottom"), ("sneakers", "shoes"))
        shirt_sw = self.o(("shirt", "top"), ("sweater", "mid"), ("jeans", "bottom"), ("sneakers", "shoes"))
        long_sw = self.o(("longsleeve", "top"), ("sweatshirt", "mid"), ("jeans", "bottom"), ("sneakers", "shoes"))
        tee_hoodie = self.o(("tshirt", "top"), ("hoodie", "mid"), ("jeans", "bottom"), ("sneakers", "shoes"))
        sw_card = self.o(("sweater", "top"), ("cardigan", "mid"), ("jeans", "bottom"), ("sneakers", "shoes"))
        self.assertEqual(self.warm(tn_sw, 15, 16), 1)
        self.assertEqual(self.warm(sw_card, 13, 17), 1)
        self.assertEqual(self.warm(shirt_sw, 15, 16), 0)
        self.assertEqual(self.warm(long_sw, 15, 16), 0)
        self.assertEqual(self.warm(tee_hoodie, 15, 16), 0)
        self.assertEqual(self.warm(tn_sw, 8, 11), 0)          # холодно: доречно
        self.assertEqual(self.warm(tn_sw, 18, 22), 0)
        self.assertEqual(self.warm(tn_sw, 15, 16, venue="indoor"), 1)

    def test_shoes_may_repeat_three_times_others_two(self):
        from types import SimpleNamespace
        from outfits.services.ranking import select_recommendations
        inp = self.inputs(10, 16)
        inp.rank_cfg = dict(inp.rank_cfg, shoes_max_repeats=3)
        inp.color_of, inp.subcategory_of, inp.wear_count = {}, {}, {}
        scored = []
        for k in range(12):          # одна пара взуття на всі образи, верх і низ різні
            items = [SimpleNamespace(id=f"t{k}", code="x"), SimpleNamespace(id=f"b{k}", code="x"), SimpleNamespace(id="shoe", code="x")]
            scored.append(SimpleNamespace(candidate=SimpleNamespace(items=items, roles=["top", "bottom", "shoes"]), logit=20 - k))
        chosen, tags, k = select_recommendations(scored, inp, 8, 2)
        self.assertEqual(len(chosen), 3)                       # взуття - не більше ніж у 3 образах
        inp.rank_cfg = dict(inp.rank_cfg, shoes_max_repeats=2)
        self.assertEqual(len(select_recommendations(scored, inp, 8, 2)[0]), 2)
