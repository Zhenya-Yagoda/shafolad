"""Тестування структури сторінки «Статистика»: порядок блоків, згортання подробиць,
смуги розподілу, підписи показників та відображення невизначених значень."""
import re
from datetime import date

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounts.models import ROLE_ADMIN
from capsules.models import CapsuleRating
from outfits.models import OutfitRating

User = get_user_model()


class StatisticsLayoutTests(TestCase):
    def setUp(self):
        admin = User.objects.create_user(email="boss@example.net", password="S3cure-pass-123", role=ROLE_ADMIN)
        self.p = User.objects.create_user(email="u@example.net", password="S3cure-pass-123").profile
        for n, overall in enumerate((5, 4, 4, 2), start=1):
            OutfitRating.objects.create(profile=self.p, identity_key=f"k{n}", day=date(2026, 11, n), event="walk",
                                        rank=n, model_logit=0.0, overall=overall)
        CapsuleRating.objects.create(profile=self.p, result_key="r", kind="travel", weather_mode="season",
                                     outfits_requested=2, items_count=4, accessories_count=0, outfits_count=2,
                                     kits_count=2, coverage=3, total_needs=3, overall=4)
        self.client.force_login(admin)

    def page(self, period="30"):
        return self.client.get(reverse("administration:statistics"), {"period": period}).content.decode()

    def test_block_order(self):
        html = self.page()
        order = [html.index(f'data-adm-section="{k}"') for k in
                 ("outfit-ratings", "capsule-ratings", "ai-agreement", "genai")]
        self.assertEqual(order, sorted(order))                        # оцінки поруч, далі порівняння, ШІ-візуалізація нижче
        self.assertIn('class="sl-card sl-adm-card sl-adm-wide"', html)

    def test_rating_block_main_part_and_details(self):
        html = self.page()
        block = html[html.index('data-adm-section="outfit-ratings"'):html.index('data-adm-section="capsule-ratings"')]
        main, details = block.split("<details", 1)
        self.assertIn('data-adm="outfit-ratings-avg">3,75</span><span class="sl-adm-label">середня з 5</span>', main)
        self.assertIn("Нові оцінки за 30 днів", main)
        self.assertIn("Раніше збережені й змінені за 30 днів", main)
        widths = re.findall(r'style="width: (\d+)%"', main)
        counts = re.findall(r'data-score="\d">(\d+) <small>\((\d+)%\)', main)
        self.assertEqual([w for w in widths], [p for _, p in counts])  # ширина = показаний відсоток
        self.assertEqual(widths, ["0", "25", "0", "50", "25"])
        caps = html[html.index('data-adm-section="capsule-ratings"'):html.index('data-adm-section="ai-agreement"')]
        cap_main, cap_details = caps.split("<details", 1)
        self.assertNotIn("пов'язані зі збереженою капсулою", cap_main.lower())
        self.assertIn("Оцінки, пов&#x27;язані зі збереженою капсулою: <strong>0</strong>", cap_details.replace("'", "&#x27;"))

    def test_genai_main_part_and_period_all(self):
        html = self.page("all")
        self.assertIn("Запитів на ШІ-візуалізацію ще не було.", html)
        self.assertNotIn("None", html)
        self.assertNotIn('data-adm="outfit-ratings-period"', html)    # «увесь час» - рядків за період немає
