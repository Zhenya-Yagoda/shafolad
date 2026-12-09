"""Капсули: тексти інтерфейсу, підсумок результату й мініатюри «Мої капсули».

Перевіряється лише подання результату, без алгоритму й бази даних.
"""
import re
import unittest
from pathlib import Path
from types import SimpleNamespace

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from .tests_v3 import MODEL_READY, TMP_MEDIA_V3, CapsuleV3RealTests

class PluralFilterTests(SimpleTestCase):
    """Фільтри capsule_text: форми множини, місцевий відмінок і кількість комплектів."""

    def test_uk_plural_and_locative(self):
        from .templatetags.capsule_text import uk_in, uk_plural
        forms = "комплект,комплекти,комплектів"
        self.assertEqual([uk_plural(n, forms) for n in (1, 2, 5, 11, 21, 22, 25)],
                         ["1 комплект", "2 комплекти", "5 комплектів", "11 комплектів", "21 комплект",
                          "22 комплекти", "25 комплектів"])
        self.assertEqual([uk_in(n, "образі,образах") for n in (1, 3, 11, 21)],
                         ["у 1 образі", "у 3 образах", "у 11 образах", "у 21 образі"])

    def test_kits_count(self):
        from .templatetags.capsule_text import kits_count
        outfits = [SimpleNamespace(variants=[1, 2]), SimpleNamespace(variants=[1]), SimpleNamespace(variants=[])]
        self.assertEqual(kits_count(outfits), 3)
        self.assertEqual(kits_count([]), 0)


class SummaryTextTests(SimpleTestCase):
    """Підпис умов образу: конкретні діапазони, якщо їх небагато, і стислий підсумок для довгого переліку."""

    def problem(self, n_conditions):
        from .engine.requirements import manual_condition
        conds = tuple(manual_condition(t, t + 6, "autumn") for t in range(0, 6 * n_conditions, 6))
        occasions = (SimpleNamespace(event="walk"),)
        ctx_index = {(0, wi): wi for wi in range(n_conditions)}
        return SimpleNamespace(ctx_index=ctx_index, spec=SimpleNamespace(conditions=conds, occasions=occasions,
                                                                         dressy=None))

    def summary(self, n_conditions, contexts):
        from .services_v3 import _summary
        return _summary(self.problem(n_conditions), contexts, {"walk": "Прогулянка"})

    def test_few_conditions_listed_as_ranges(self):
        self.assertEqual(self.summary(2, {0, 1}), ["Прогулянка – 0…6 °C, 6…12 °C"])
        self.assertEqual(self.summary(3, {1}), ["Прогулянка – 6…12 °C"])

    def test_long_list_is_shortened(self):
        self.assertEqual(self.summary(5, set(range(5))), ["Прогулянка – усі 5 погодних умов"])
        self.assertEqual(self.summary(6, {0, 1, 2, 3}), ["Прогулянка – 4 погодні умови з 6"])

    def test_no_counter_in_brackets(self):
        for n in range(1, 7):
            for line in self.summary(n, set(range(n))):
                self.assertNotRegex(line, r"\(\d+\)")


class StaticTextTests(SimpleTestCase):
    """Текст попередження у вихідному коді скрипту."""

    def test_js_days_warning(self):
        js = (Path(settings.BASE_DIR) / "capsules/static/capsules/capsules_v3.js").read_text(encoding="utf-8")
        self.assertIn("Ви вибрали більше образів, ніж днів. За потреби зменште кількість образів.", js)
        self.assertNotIn("днів поїздки", js)


class BuilderTextTests(TestCase):
    """Тексти сторінки конструктора й порожнього списку капсул."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="capsule-ui@example.net", password="test-password-123")
        self.client.force_login(self.user)

    def test_builder_displays_main_sections(self):
        page = self.client.get(reverse("capsules:builder"))
        self.assertEqual(page.status_code, 200)

        for text in (
            "Як працюють капсули",
            "Лише робочі образи",
            "Скільки різних образів потрібно",
            "Для якої події потрібні образи",
            "Скільки образів потрібно для цієї події",
        ):
            self.assertContains(page, text)

    def test_empty_list_page(self):
        page = self.client.get(reverse("capsules:list"))
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, "sl-capsule-thumbs")


@unittest.skipUnless(MODEL_READY, r"потрібні torch і outfits\engine\model\model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA_V3, OUTFIT_VISUALIZATION_ENABLED=True)
class ResultAndListUiTests(TestCase):
    """Справжній конвеєр (як у CapsuleV3RealTests): підсумок, підписи образів і речей, мініатюри."""
    setUp = CapsuleV3RealTests.setUp
    post = CapsuleV3RealTests.post

    def test_result_summary_headers_and_item_notes(self):
        resp = self.post()
        result = resp.context["result"]
        html = resp.content.decode()
        kits = sum(len(o.variants) for o in result.outfits)
        metrics = re.search(r"data-capsule-metrics>(.*?)</ul>", html, re.S).group(1)
        self.assertIn(f"Речей:</span> <strong>{result.total_items}</strong>", metrics)
        self.assertIn(f"Різних образів:</span> <strong>{result.selected}</strong>", metrics)
        self.assertIn(f"Комплектів:</span> <strong>{kits}</strong>", metrics)
        self.assertNotIn("поєднань", metrics)                          # можливі поєднання - лише в подробицях
        if result.universality.get("bases"):
            self.assertIn("data-capsule-combinations", html)
        self.assertContains(resp, "Для кожного образу можуть бути різні комплекти залежно від погоди та події.")
        self.assertContains(resp, "Хочете інший варіант? Вилучіть одну або кілька речей і сформуйте капсулу знову.")
        from .templatetags.capsule_text import uk_plural
        for o in result.outfits:
            header = re.search(rf'id="capsule-base-{o.number}">(.*?)</h3>', html, re.S).group(1)
            self.assertTrue(header.startswith(f"Образ {o.number}. "), header)
            self.assertIn("· " + uk_plural(len(o.variants), "комплект,комплекти,комплектів"), header)
        notes = re.findall(r'<span class="sl-outfit-note">(у \d+ [^<]*)</span>', html)
        self.assertTrue(notes)
        for note in notes:
            self.assertRegex(note, r"^(у \d+ образ(і|ах) · )?у \d+ комплект(і|ах)$")
        for old in ("образів: ", "комплектів: ", "усі погодні умови ("):
            self.assertNotIn(old, " ".join(line for o in result.outfits for line in o.summary))
        self.assertNotIn("Образів (", html)

    def test_saved_view_has_no_exclude_hint(self):
        from .models import Capsule
        resp = self.post()
        token = resp.context["draft_token"]
        self.client.post(reverse("capsules:save"), {"token": token, "title": "UI", "mode": "new"})
        cap = Capsule.objects.get(profile=self.profile, title="UI")
        page = self.client.get(cap.get_absolute_url())
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, "data-exclude-hint")
        self.assertContains(page, "Різних образів:")

    def test_list_thumbnails_bounded_queries_and_more_badge(self):
        from .models import Capsule, CapsuleItem
        from .views import THUMBS
        items = list(self.profile.items.order_by("pk")[:THUMBS + 2])
        self.assertEqual(len(items), THUMBS + 2)

        def make(title, n):
            cap = Capsule.objects.create(profile=self.profile, title=title, scenario="city", purpose="travel",
                                         weather_mode="season", params={"version": 3, "result": {}})
            for pos, it in enumerate(items[:n]):
                CapsuleItem.objects.create(capsule=cap, item=it, profile=self.profile, is_accessory=pos == 0,
                                           position=pos)
            return cap
        make("A", THUMBS + 2)
        url = reverse("capsules:list")
        self.client.get(url)                                           # прогрів сесії й кешів
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as one:
            page = self.client.get(url)
        html = page.content.decode()
        thumbs = re.findall(r'class="sl-capsule-thumb" src="([^"]+)"', html)
        self.assertEqual(len(thumbs), THUMBS)
        self.assertContains(page, "+2")
        self.assertTrue(all(src.startswith("/") and "/media/" not in src for src in thumbs))   # лише захищені адреси
        # спершу основні речі, аксесуар (items[0]) - наприкінці й за межею показаних
        self.assertNotIn(reverse("wardrobe:item_photo", args=[items[0].pk]), thumbs)
        self.assertEqual(thumbs[0], reverse("wardrobe:item_photo", args=[items[1].pk]))
        make("B", 3)
        make("C", 5)
        with CaptureQueriesContext(connection) as three:
            page = self.client.get(url)
        self.assertEqual(len(three), len(one))                         # кількість запитів не залежить від капсул
        self.assertEqual(len(re.findall(r'class="sl-capsule-thumb" src=', page.content.decode())), THUMBS + 3 + 5)
