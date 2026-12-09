"""Адміністративна статистика: порівняння оцінок користувачів та ШІ (administration.stats.ai_agreement).

Кілька користувачів, середні за парами (не середнє середніх), середня абсолютна різниця як середнє модулів різниць,
частка й кількість пар із розбіжністю до 1 бала, пропущені критерії, повторні оцінювання ШІ, зміна й видалення
оцінки після запиту, порожній стан, період, доступ, незмінність статистики на сторінках користувачів."""
from datetime import date, datetime, time, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import ROLE_ADMIN
from administration import stats
from capsules.models import CapsuleRating
from outfit_genai import capsule_eval, conf, evaluation
from outfit_genai.models import (STATUS_DONE, STATUS_FAILED, CapsuleAIEvaluation, GeneratedOutfitEvaluation,
                                 OutfitEvaluationComparison)
from outfits.models import OutfitRating

User = get_user_model()
TODAY = date(2026, 11, 27)
PASSWORD = "S3cure-pass-123"


def at(day):
    return timezone.make_aware(datetime.combine(day, time(12)))


class AIAgreementTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email="boss@example.net", password=PASSWORD, role=ROLE_ADMIN)
        self.a = User.objects.create_user(email="a@example.net", password=PASSWORD).profile
        self.b = User.objects.create_user(email="b@example.net", password=PASSWORD).profile
        self.n = 0

    # ---------------------------------------------------------------- дані
    def outfit_pair(self, profile, user, ai, *, when=TODAY, current=None, version=None):
        self.n += 1
        rating = OutfitRating.objects.create(
            profile=profile, identity_key=f"o{self.n}", day=date(2026, 11, 1), event="walk", rank=1,
            model_logit=0.0, t_min=5.0, t_max=12.0, **(current or user))
        ev = GeneratedOutfitEvaluation.objects.create(
            profile=profile, eval_key=f"e{self.n}", model=conf.eval_model(),
            prompt_version=version or conf.EVAL_COMPATIBLE_VERSIONS[0], status=STATUS_DONE, requested_at=at(when),
            **ai)
        cmp = OutfitEvaluationComparison.objects.create(rating=rating, evaluation=ev,
                                                        **{f"user_{k}": v for k, v in user.items()})
        OutfitEvaluationComparison.objects.filter(pk=cmp.pk).update(created_at=at(when))
        return rating

    def capsule_pair(self, profile, key, user, ai, *, when=TODAY, status=STATUS_DONE, current=None, rated=True):
        if rated and not CapsuleRating.objects.filter(profile=profile, result_key=key).exists():
            CapsuleRating.objects.create(profile=profile, result_key=key, kind="travel", weather_mode="season",
                                         outfits_requested=2, items_count=4, accessories_count=0, outfits_count=2,
                                         kits_count=2, coverage=3, total_needs=3, **(current or user))
        self.n += 1
        return CapsuleAIEvaluation.objects.create(
            profile=profile, result_key=key, eval_key=f"c{self.n}", model=conf.eval_model(),
            prompt_version=conf.CAPSULE_EVAL_COMPATIBLE_VERSIONS[0], status=status, requested_at=at(when),
            attempts=1, **(ai if status == STATUS_DONE else {}), **{f"user_{k}": v for k, v in user.items()})

    def groups(self, period="all"):
        return {g["key"]: g for g in stats.build(period, today=TODAY).ai_agreement}

    def row(self, group, label):
        return next(r for r in group["rows"] if r["label"] == label)

    # ---------------------------------------------------------------- образи
    def test_outfits_pairs_across_users(self):
        self.outfit_pair(self.a, {"overall": 5, "weather_fit": 4}, {"overall": 3, "weather_fit": 4})
        self.outfit_pair(self.a, {"overall": 5}, {"overall": 3, "look": 4})
        self.outfit_pair(self.b, {"overall": 1, "look": 2}, {"overall": 2, "look": 2})
        g = self.groups()["outfits"]
        self.assertEqual((g["users"], g["pairs"]), (2, 3))
        overall = self.row(g, "Загальна оцінка")
        # середні за парами: (5+5+1)/3 = 3,67 (середнє середніх користувачів дало б 3,00); ШІ (3+3+2)/3 = 2,67
        # середня абсолютна різниця = (2+2+1)/3 = 1,67 (а не |3,67 - 2,67| = 1,00); до 1 бала - лише 1 пара з 3
        self.assertEqual((overall["n"], overall["user_avg"], overall["ai_avg"], overall["mae"]),
                         (3, "3,67", "2,67", "1,67"))
        self.assertEqual((overall["within1_pct"], overall["within1_n"]), (33, 1))
        weather, occasion, look = (self.row(g, n) for n in ("Відповідність погоді", "Відповідність події",
                                                              "Поєднання речей"))
        self.assertEqual((weather["n"], weather["mae"], weather["within1_pct"]), (1, "0,00", 100))
        self.assertEqual((occasion["n"], occasion["user_avg"], occasion["within1_pct"]), (0, None, None))  # не 0
        self.assertEqual((look["n"], look["user_avg"]), (1, "2,00"))       # у пари A бракує балу користувача

    def test_outfits_snapshot_deletion_and_incompatible_versions(self):
        changed = self.outfit_pair(self.a, {"overall": 2}, {"overall": 4}, current={"overall": 5})
        self.outfit_pair(self.b, {"overall": 3}, {"overall": 3}, version="e-old")       # непорівнянна версія
        gone = self.outfit_pair(self.b, {"overall": 1}, {"overall": 5})
        gone.delete()                                                       # видалена оцінка - пари немає
        g = self.groups()["outfits"]
        overall = self.row(g, "Загальна оцінка")
        self.assertEqual((g["users"], overall["n"], overall["user_avg"]), (1, 1, "2,00"))   # знімок, а не 5
        changed.refresh_from_db()
        self.assertEqual(changed.overall, 5)

    # ---------------------------------------------------------------- капсули
    @override_settings(GEMINI_API_KEY="test-key-not-real")
    def test_capsules_latest_evaluation_per_result_and_rated_only(self):
        self.capsule_pair(self.a, "r1", {"overall": 4}, {"overall": 1}, when=TODAY - timedelta(days=3))
        self.capsule_pair(self.a, "r1", {"overall": 4, "weather_fit": 5}, {"overall": 4, "weather_fit": 3})  # новіша
        self.capsule_pair(self.a, "r2", {"overall": 3}, {"overall": 3}, when=TODAY - timedelta(days=2))
        self.capsule_pair(self.a, "r2", {"overall": 3}, {}, status=STATUS_FAILED)     # остання - невдала: як на сторінці
        self.capsule_pair(self.b, "r3", {"overall": 2}, {"overall": 5}, current={"overall": 4})   # змінено після
        self.capsule_pair(self.b, "r4", {"overall": 5}, {"overall": 5}, rated=False)  # оцінку видалено
        g = self.groups()["capsules"]
        overall = self.row(g, "Загальна оцінка")
        self.assertEqual((g["users"], g["pairs"]), (2, 2))                  # r1 (лише новіша) і r3
        self.assertEqual((overall["user_avg"], overall["ai_avg"], overall["mae"]), ("3,00", "4,50", "1,50"))
        self.assertEqual((overall["within1_pct"], overall["within1_n"]), (50, 1))
        weather = self.row(g, "Погода / сезон")
        self.assertEqual((weather["n"], weather["mae"], weather["within1_pct"]), (1, "2,00", 0))
        self.assertEqual(self.row(g, "Достатність")["n"], 0)
        # та сама вибірка, що й на сторінці користувача «Оцінені капсули»
        own = capsule_eval.done_for_results(self.a, ["r1", "r2"])
        self.assertEqual(set(own), {"r1"})
        self.assertIn(own["r1"].pk, {r.pk for r in capsule_eval.done_for_rated_results()})

    # ---------------------------------------------------------------- період, порожній стан, сторінка
    def test_period_counts_new_pairs_by_request_date(self):
        self.outfit_pair(self.a, {"overall": 4}, {"overall": 4}, when=TODAY - timedelta(days=20))
        self.outfit_pair(self.b, {"overall": 3}, {"overall": 4}, when=TODAY - timedelta(days=2))
        week, month, all_time = self.groups("7")["outfits"], self.groups("30")["outfits"], self.groups("all")["outfits"]
        self.assertEqual((week["new_pairs"], month["new_pairs"], all_time["new_pairs"]), (1, 2, None))
        self.assertEqual(week["rows"], all_time["rows"])                     # таблиця - поточний стан

    def test_reused_answer_counts_from_pair_creation(self):
        """Повторне використання готової відповіді: момент пари - створення пари, а не давній запит до ШІ."""
        rating = self.outfit_pair(self.a, {"overall": 4}, {"overall": 4}, when=TODAY - timedelta(days=40))
        OutfitEvaluationComparison.objects.filter(rating=rating).update(created_at=at(TODAY - timedelta(days=1)))
        self.assertEqual(self.groups("7")["outfits"]["new_pairs"], 1)

    def test_empty_and_page(self):
        g = self.groups()
        self.assertEqual((g["outfits"]["pairs"], g["capsules"]["pairs"]), (0, 0))
        self.client.force_login(self.admin)
        html = self.client.get(reverse("administration:statistics") + "?period=all").content.decode()
        self.assertIn("Порівняння оцінок користувачів та ШІ", html)
        self.assertEqual(html.count("Пар оцінок ще немає."), 2)
        self.assertNotIn("data-adm=\"ai-outfits-table\"", html)
        self.outfit_pair(self.a, {"overall": 4}, {"overall": 5}, when=timezone.localdate())
        html = self.client.get(reverse("administration:statistics") + "?period=7").content.decode()
        self.assertIn("Показники характеризують узгодженість оцінок користувачів та ШІ. Оцінка ШІ є допоміжною "
                      "і не є еталоном якості рекомендацій.", html)
        table = html[html.index('data-adm="ai-outfits-table"'):html.index("</table>", html.index("ai-outfits-table"))]
        self.assertIn("100% <small>(1 з 1)</small>", table)                 # одна пара
        self.assertIn("немає пар", table)
        for header in ("Середня користувачів", "Середня ШІ", "Середня різниця, балів", "Близькі оцінки"):
            self.assertIn(header, table)
        self.assertNotIn("Збіг", html[html.index("adm-s-ai-agreement"):])
        self.assertIn("Нові пари загальних оцінок за 7 днів: <strong>1</strong>", html)
        self.assertIn("Середня різниця – середня абсолютна різниця між балами в парах. Близькі оцінки – оцінки, що "
                      "відрізняються не більше ніж на один бал.", html)
        self.assertNotIn("a@example.net", html[html.index("adm-s-ai-agreement"):])   # лише агрегати

    def test_access(self):
        url = reverse("administration:statistics")
        self.assertEqual(self.client.get(url).status_code, 302)              # гість - на вхід
        self.client.force_login(self.a.user)
        self.assertEqual(self.client.get(url).status_code, 403)              # звичайний користувач

    def test_user_statistics_unchanged(self):
        self.outfit_pair(self.a, {"overall": 5, "weather_fit": 4}, {"overall": 3, "weather_fit": 4})
        self.outfit_pair(self.b, {"overall": 1}, {"overall": 2})
        own = evaluation.statistics(self.a)
        overall = own["criteria"][0]
        self.assertEqual((own["total"], overall["n"], overall["user_avg"], overall["ai_avg"], overall["mae"],
                          overall["exact"], overall["within1"]), (1, 1, 5, 3, 2, 0, 0))   # лише власні пари
        self.assertEqual([c["name"] for c in own["criteria"]], ["overall", "weather_fit", "occasion_fit", "look"])
        self.assertEqual(evaluation.statistics()["total"], 2)              # усі користувачі - лише для адміністратора
