"""Особиста статистика оцінок на сторінках «Оцінки образів» і «Оцінені капсули»: три основні показники, розподіл,
середні за критеріями без загальної, групи без порожніх рядків, парне порівняння з ШІ без різниць і збігів,
пропущені критерії, відсутність оцінок ШІ, одна оцінка, ізоляція даних користувачів, українські числа.
"""
import io
import re
from datetime import date
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from outfits import rating_display
from outfits.models import OutfitRating

User = get_user_model()
TILE = re.compile(r"<dt>([^<]+)</dt><dd><strong>([^<]+)</strong>(?: <span>([^<]+)</span>)?</dd>")


def tiles(html):
    return {m.group(1): (m.group(2), m.group(3)) for m in TILE.finditer(html)}


def block(html, marker):
    start = html.index(marker)
    return html[start:html.index("</ul>", start)]


class DisplayTests(SimpleTestCase):
    """Підготовка даних блоку статистики: ширина смуг, відсутні середні, блок порівняння з ШІ."""

    def test_bars_and_missing_values(self):
        rs = rating_display.stats_block(
            total=4, overall_avg=3.25, high=2, distribution=[(5, 1), (4, 1), (3, 1), (2, 0), (1, 1)],
            criteria=[("Погода", 4.5, 2), ("Подія", None, 0)], groups=[("За сумісністю", 4.0, 2), ("Порожня", None, 0)],
            total_label="Оцінено образів", groups_title="За добірками", count_forms="оцінка,оцінки,оцінок")
        self.assertEqual([d["pct"] for d in rs["distribution"]], [25, 25, 25, 0, 25])     # частка відповідей
        self.assertEqual((rs["criteria"][0]["pct"], rs["criteria"][1]["avg"]), (90, None))  # шкала до 5; без 0
        self.assertEqual([g["label"] for g in rs["groups"]], ["За сумісністю"])           # порожні групи - ні
        empty = rating_display.stats_block(total=0, overall_avg=None, high=0, distribution=[(5, 0)], criteria=[],
                                           groups=[], total_label="", groups_title="", count_forms="a,b,c")
        self.assertEqual((empty["overall_avg"], empty["distribution"][0]["pct"]), (None, 0))

    def test_ai_block(self):
        self.assertIsNone(rating_display.ai_block([("Загальна", 0, None, None)], subject="образу"))
        ai = rating_display.ai_block([("Загальна", 2, 3.5, 4.0), ("Погода", 0, None, None)], subject="образу")
        self.assertEqual((ai["rows"][0]["user"]["pct"], ai["rows"][0]["ai"]["pct"]), (70, 80))
        self.assertIsNone(ai["rows"][1]["user"]["avg"])
        stats = {"total": 1, "not_assessable": 1, "criteria": [
            {"label": "Загальна оцінка", "n": 1, "user_avg": 3, "ai_avg": 4, "mae": 1, "exact": 0, "within1": 1}]}
        out = rating_display.outfit_ai_block(stats)
        self.assertEqual(out["not_assessable"], 1)
        self.assertNotIn("mae", str(out))                                    # різниці й збіги не передаються

    def test_capsule_pairs_use_snapshot_and_both_scores(self):
        from capsules.ratings import ai_pairs
        rows = [SimpleNamespace(user_overall=3, overall=4, user_weather_fit=5, weather_fit=None, user_purpose_fit=None,
                                purpose_fit=4, user_combinability=4, combinability=2, user_compactness=None,
                                compactness=None, user_sufficiency=2, sufficiency=3),
                SimpleNamespace(user_overall=5, overall=None, user_weather_fit=4, weather_fit=3, user_purpose_fit=None,
                                purpose_fit=None, user_combinability=None, combinability=None, user_compactness=None,
                                compactness=None, user_sufficiency=None, sufficiency=None),
                SimpleNamespace(user_overall=None, overall=1, **{f"{p}{n}": 1 for n in ("weather_fit", "purpose_fit",
                                "combinability", "compactness", "sufficiency") for p in ("", "user_")})]
        p = ai_pairs(rows)
        by = {c["name"]: c for c in p["criteria"]}
        self.assertEqual((p["total"], p["not_assessable"]), (2, 1))         # без знімка користувача - не пара
        self.assertEqual((by["overall"]["n"], by["overall"]["user_avg"], by["overall"]["ai_avg"]), (1, 3, 4))
        self.assertEqual((by["weather_fit"]["n"], by["weather_fit"]["user_avg"]), (1, 4))   # лише пари з обома
        self.assertEqual((by["purpose_fit"]["n"], by["purpose_fit"]["ai_avg"]), (0, None))


class OutfitRatingsPageTests(TestCase):
    """Сторінка «Оцінки образів»: показники, середні за критеріями, групи стратегій і порівняння з ШІ."""

    def setUp(self):
        call_command("load_reference_data", stdout=io.StringIO())
        self.user = User.objects.create_user(email="stats@example.net", password="S3cure-pass-123")
        self.other = User.objects.create_user(email="stats-other@example.net", password="S3cure-pass-123")
        self.client.force_login(self.user)

    def rate(self, profile, n, overall, strategy="C", **scores):
        return OutfitRating.objects.create(profile=profile, identity_key=f"k{profile.pk}-{n}", day=date(2026, 11, n),
                                           event="walk", strategy=strategy, rank=n, model_logit=0.0, overall=overall,
                                           t_min=5.0, t_max=12.0, **scores)

    def page(self):
        return self.client.get(reverse("outfits:rating_list")).content.decode()

    def test_empty_and_single(self):
        self.assertIn("Оцінок ще немає", self.page())
        self.assertNotIn("data-rstats-tiles", self.page())
        self.rate(self.user.profile, 1, 4)
        html = self.page()
        self.assertEqual(tiles(html), {"Середня оцінка": ("4,00", "з 5"), "Оцінено образів": ("1", None),
                                       "Оцінки 4–5": ("1", "із 1")})
        self.assertEqual(block(html, "data-rstats-criteria").count("немає відповідей"), 3)
        self.assertNotIn("Порівняння з оцінками ШІ", html)                   # оцінок ШІ немає - блоку немає

    def test_statistics_values_missing_criteria_groups_and_isolation(self):
        p = self.user.profile
        self.rate(p, 1, 5, "C", weather_fit=4, look=5)
        self.rate(p, 2, 3, "C", look=2)
        self.rate(p, 3, 4, "P")
        self.rate(p, 4, 1, "P", weather_fit=2)
        for n in range(1, 6):
            self.rate(self.other.profile, n, 5, "P", weather_fit=5, occasion_fit=5, look=5)    # інший користувач
        html = self.page()
        self.assertEqual(tiles(html), {"Середня оцінка": ("3,25", "з 5"), "Оцінено образів": ("4", None),
                                       "Оцінки 4–5": ("2", "із 4")})
        dist = block(html, "data-rstats-distribution")
        self.assertEqual(re.findall(r'width: (\d+)%', dist), ["25", "25", "25", "0", "25"])
        self.assertEqual(re.findall(r'sl-rstats-value">(\d+)<', dist), ["1", "1", "1", "0", "1"])
        crit = block(html, "data-rstats-criteria")
        self.assertNotIn("Загальна", crit)                                   # загальна - лише вгорі
        self.assertIn("Відповідність погоді", crit)
        self.assertIn("<strong>3,00</strong> <span class=\"sl-rstats-n\">· 2 відповіді</span>", crit)   # (4+2)/2
        self.assertIn("<strong>3,50</strong> <span class=\"sl-rstats-n\">· 2 відповіді</span>", crit)   # (5+2)/2
        self.assertIn("немає відповідей", crit)                              # подія: пропуски не нулі
        groups = block(html, "data-rstats-groups")
        self.assertEqual(re.findall(r'sl-rstats-label">([^<]+)<', groups), ["За сумісністю", "Для вас"])
        self.assertIn("<strong>4,00</strong> <span class=\"sl-rstats-n\">· 2 оцінки</span>", groups)
        self.assertIn("<strong>2,50</strong> <span class=\"sl-rstats-n\">· 2 оцінки</span>", groups)
        for gone in ("Середня різниця", "Різниця до 1", ">Збіг<"):
            self.assertNotIn(gone, html)

    def test_ai_comparison_pairs(self):
        from outfit_genai import conf
        from outfit_genai.models import STATUS_DONE, GeneratedOutfitEvaluation, OutfitEvaluationComparison
        p = self.user.profile
        now = timezone.now()

        def pair(n, user, ai, profile=p):
            r = self.rate(profile, n, user["overall"] + 1 if user["overall"] < 5 else 1, weather_fit=1)  # змінено
            ev = GeneratedOutfitEvaluation.objects.create(
                profile=profile, eval_key=f"e{profile.pk}-{n}", model=conf.eval_model(),
                prompt_version=conf.EVAL_COMPATIBLE_VERSIONS[0], status=STATUS_DONE, requested_at=now, **ai)
            OutfitEvaluationComparison.objects.create(rating=r, evaluation=ev, **{f"user_{k}": v for k, v in user.items()})
        pair(1, {"overall": 3, "weather_fit": 4}, {"overall": 4, "weather_fit": 5, "look": 3})
        pair(2, {"overall": 5, "look": 2}, {"overall": 4, "look": 4})
        pair(3, {"overall": 2}, {"overall": None})                          # ШІ: брак даних
        pair(1, {"overall": 1, "weather_fit": 1}, {"overall": 5, "weather_fit": 5}, profile=self.other.profile)
        html = self.page()
        ai = html[html.index("data-rstats-ai"):html.index("Збережені оцінки")]
        self.assertIn("Порівняння з оцінками ШІ", ai)
        self.assertIn("є додатковою думкою щодо образу", ai)
        self.assertIn("Ваші бали взято на момент запиту до ШІ", ai)
        self.assertIn("ШІ не зміг оцінити через брак даних: 1.", ai)
        heads = re.findall(r'<h3 class="sl-rstats-ai-head"><span>([^<]+)</span><span class="sl-rstats-n">([^<]+)</span>', ai)
        self.assertEqual(heads, [("Загальна оцінка", "2 пари"), ("Відповідність погоді", "1 пара"),
                                 ("Відповідність події", "немає пар"), ("Поєднання речей", "1 пара")])
        values = re.findall(r"<strong>([\d,]+)</strong>", ai)
        # загальна: користувач (3+5)/2 = 4 на момент запиту (поточні бали інші), ШІ (4+4)/2; погода 4/5; поєднання 2/4
        self.assertEqual(values, ["4,00", "4,00", "4,00", "5,00", "2,00", "4,00"])
        for gone in ("Середня різниця", "Різниця до 1", ">Збіг<"):
            self.assertNotIn(gone, ai)


@override_settings(GEMINI_API_KEY="test-key-not-real")
class CapsuleRatingsPageTests(TestCase):
    """Сторінка «Оцінені капсули»: ті самі спільні блоки статистики для оцінок капсул."""

    def setUp(self):
        call_command("load_reference_data", stdout=io.StringIO())
        self.user = User.objects.create_user(email="cstats@example.net", password="S3cure-pass-123")
        self.other = User.objects.create_user(email="cstats-other@example.net", password="S3cure-pass-123")
        self.client.force_login(self.user)

    def rate(self, profile, key, overall, kind="travel", **scores):
        from capsules.models import CapsuleRating
        return CapsuleRating.objects.create(profile=profile, result_key=key, kind=kind, weather_mode="season",
                                            outfits_requested=2, items_count=4, accessories_count=0, outfits_count=2,
                                            kits_count=2, coverage=3, total_needs=3, overall=overall, **scores)

    def ai(self, profile, key, user, ai, rating=None):
        from outfit_genai import conf
        from outfit_genai.models import STATUS_DONE, CapsuleAIEvaluation
        return CapsuleAIEvaluation.objects.create(
            profile=profile, result_key=key, eval_key=f"ce-{profile.pk}-{key}", model=conf.eval_model(),
            prompt_version=conf.CAPSULE_EVAL_COMPATIBLE_VERSIONS[0], status=STATUS_DONE, requested_at=timezone.now(),
            finished_at=timezone.now(), attempts=1, user_rating=rating, **ai,
            **{f"user_{k}": v for k, v in user.items()})

    def page(self):
        return self.client.get(reverse("capsules:rating_list")).content.decode()

    def test_statistics_kinds_and_ai_pairs(self):
        p = self.user.profile
        r1 = self.rate(p, "a", 5, weather_fit=4, compactness=3)
        r2 = self.rate(p, "b", 3, weather_fit=2)
        self.rate(p, "c", 4)                                                 # без оцінки ШІ
        self.rate(self.other.profile, "a", 1, kind="seasonal", weather_fit=1)
        self.ai(p, "a", {"overall": 4, "weather_fit": 4}, {"overall": 5, "weather_fit": 3, "purpose_fit": 4}, r1)
        self.ai(p, "b", {"overall": 3, "weather_fit": 2}, {"overall": 2, "weather_fit": None}, r2)
        self.ai(self.other.profile, "a", {"overall": 1}, {"overall": 5})     # чужа - не враховується
        html = self.page()
        self.assertEqual(tiles(html), {"Середня оцінка": ("4,00", "з 5"), "Оцінено результатів": ("3", None),
                                       "Оцінки 4–5": ("2", "із 3")})
        crit = block(html, "data-rstats-criteria")
        self.assertNotIn("Загальна оцінка", crit)
        self.assertEqual(re.findall(r'sl-rstats-label">([^<]+)<', crit),
                         ["Погода / сезон", "Призначення", "Поєднуваність", "Компактність", "Достатність"])
        self.assertIn("<strong>3,00</strong> <span class=\"sl-rstats-n\">· 2 відповіді</span>", crit)
        self.assertEqual(crit.count("немає відповідей"), 3)
        groups = block(html, "data-rstats-groups")
        self.assertEqual(re.findall(r'sl-rstats-label">([^<]+)<', groups), ["Подорож"])        # без порожніх видів
        self.assertIn("Пропущені необов&#x27;язкові шкали не враховуються в середньому", html.replace("'", "&#x27;"))
        ai = html[html.index("data-rstats-ai"):html.index('<h2 class="h5 mb-2">Оцінки</h2>')]
        self.assertIn("є додатковою думкою щодо капсули", ai)
        heads = re.findall(r'<h3 class="sl-rstats-ai-head"><span>([^<]+)</span><span class="sl-rstats-n">([^<]+)</span>', ai)
        self.assertEqual(heads[:3], [("Загальна оцінка", "2 пари"), ("Погода / сезон", "1 пара"),
                                     ("Призначення", "немає пар")])
        # загальна: користувач на момент запиту (4+3)/2 = 3,5, ШІ (5+2)/2 = 3,5; погода: лише пара «a» 4/3
        self.assertEqual(re.findall(r"<strong>([\d,]+)</strong>", ai), ["3,50", "3,50", "4,00", "3,00"])
        self.assertNotIn("Середня різниця", html)

    @override_settings(GEMINI_API_KEY="")
    def test_without_genai_no_ai_block(self):
        r = self.rate(self.user.profile, "a", 4)
        self.ai(self.user.profile, "a", {"overall": 4}, {"overall": 5}, r)
        html = self.page()
        self.assertIn("data-rstats-tiles", html)
        self.assertNotIn("Порівняння з оцінками ШІ", html)
