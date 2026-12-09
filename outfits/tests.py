"""Інтеграційні тести підбору образів: імпорт імітаційного гардероба, модель C, сторінка «Образи», доступ.

Вектори тут - випадкові нормовані числа з фіксованим seed: вони перевіряють механіку (імпорт, ізоляцію, порядок,
пріоритет характеристик), а не якість рекомендацій. Тести з моделлю C використовують справжній затверджений
checkpoint і пропускаються, якщо немає torch або файлу моделі.
"""
import csv
import io
import shutil
import tempfile
import unittest
from datetime import date
from pathlib import Path

import numpy as np
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from outfits.models import ExternalItemRef, ItemEmbedding
from outfits.services.engine import checkpoint_path
from wardrobe.models import Item

try:
    import torch  # noqa: F401
    HAS_TORCH = True
except ImportError:
    HAS_TORCH = False
MODEL_READY = HAS_TORCH and checkpoint_path().is_file()          # чи можна запускати тести з моделлю C
User = get_user_model()
TMP_MEDIA = tempfile.mkdtemp(prefix="outfits-test-media-")
# Склад тестового експорту Polyvore: коди підкатегорій і типи предметів.
CODES = ["tshirt", "tshirt", "blouse", "sweater", "jeans", "trousers", "skirt", "dress", "coat", "jacket",
         "sneakers", "ankle_boots", "shoes", "sandals", "bag", "scarf"]
TYPES = {"tshirt": "tops", "blouse": "tops", "sweater": "tops", "jeans": "bottoms", "trousers": "bottoms",
         "skirt": "bottoms", "dress": "all-body", "coat": "outerwear", "jacket": "outerwear", "sneakers": "shoes",
         "ankle_boots": "shoes", "shoes": "shoes", "sandals": "shoes", "bag": "bags", "scarf": "scarves"}


def make_export(folder: Path, revision="7e3ba62ce16b379a1ab479346b66f192e76f51b7"):
    """Тестовий експорт гардероба Polyvore: зображення, manifest.csv, вектори й ревізія моделі векторів."""
    (folder / "images").mkdir(parents=True)
    rng = np.random.default_rng(3)
    ids, vecs = [], []
    with open(folder / "manifest.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["item_id", "code", "polyvore_type", "image_file", "has_vector"])
        for k, code in enumerate(CODES):
            item_id = str(900000 + k)
            buf = io.BytesIO()
            Image.new("RGB", (64, 64), (10 * k, 80, 120)).save(buf, "JPEG")
            (folder / "images" / f"{item_id}.jpg").write_bytes(buf.getvalue())
            w.writerow([item_id, code, TYPES[code], f"{item_id}.jpg", 1])
            v = rng.normal(size=512)
            ids.append(item_id)
            vecs.append(v / np.linalg.norm(v))
    np.savez(folder / "vectors.npz", ids=np.array(ids, dtype=str), vec=np.array(vecs).astype(np.float16))
    (folder / "model_state.json").write_text(
        '{"repo_id": "patrickjohncyh/fashion-clip", "revision": "%s"}' % revision, encoding="utf-8")


@override_settings(MEDIA_ROOT=TMP_MEDIA)
class OutfitsIntegrationTests(TestCase):
    """Імпорт демонстраційного гардероба, пріоритет підтверджених характеристик, модель C і сторінка «Образи»."""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA, ignore_errors=True)

    def setUp(self):
        call_command("load_reference_data", stdout=io.StringIO())
        call_command("ensure_jewellery_subcategories", stdout=io.StringIO())
        self.tmp = Path(tempfile.mkdtemp())
        make_export(self.tmp / "export")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.other = User.objects.create_user(email="other@example.com", password="S3cure-pass-123")

    def do_import(self, **kwargs):
        """Імпортує тестовий експорт у демонстраційний обліковий запис і повертає його."""
        user, _ = User.objects.get_or_create(email="polyvore@shafolad.local")
        call_command("import_polyvore_wardrobe", source=str(self.tmp / "export"), stdout=io.StringIO(), **kwargs)
        return User.objects.get(email="polyvore@shafolad.local")

    def test_dry_run_then_import_is_idempotent_and_isolated(self):
        User.objects.create_user(email="polyvore@shafolad.local", password="S3cure-pass-123")
        call_command("import_polyvore_wardrobe", source=str(self.tmp / "export"), dry_run=True, stdout=io.StringIO())
        self.assertEqual(Item.objects.count(), 0)
        user = self.do_import()
        self.assertEqual(Item.objects.filter(profile=user.profile).count(), len(CODES))
        self.do_import()
        self.assertEqual(Item.objects.filter(profile=user.profile).count(), len(CODES))
        self.assertEqual(ItemEmbedding.objects.count(), len(CODES))
        item = Item.objects.filter(profile=user.profile).first()
        self.assertTrue(item.is_imported)
        self.assertIsNone(item.color)
        self.assertIsNone(item.warmth)
        self.assertFalse(Item.objects.filter(profile=self.other.profile).exists())

    def test_wrong_vector_revision_is_rejected(self):
        # Вектори іншої ревізії FashionCLIP несумісні з моделлю C: імпорт відмовляє й нічого не створює.
        shutil.rmtree(self.tmp / "export")
        make_export(self.tmp / "export", revision="0" * 40)
        User.objects.create_user(email="polyvore@shafolad.local", password="S3cure-pass-123")
        with self.assertRaises(Exception):
            self.do_import()
        self.assertEqual(Item.objects.count(), 0)

    def test_confirmed_seasons_have_priority_over_subcategory(self):
        from outfits.engine import context_rules as cr
        from outfits.services.engine import get_rules
        from outfits.services.items import build_wardrobe
        User.objects.create_user(email="polyvore@shafolad.local", password="S3cure-pass-123")
        user = self.do_import()
        coat = Item.objects.get(profile=user.profile, subcategory__name="Пальто")
        coat.season_summer = True          # користувач підтвердив: лише літо
        coat.save()
        # Зимова прогулянка 2-6 °C: без підтвердженого сезону пальто допустиме як зовнішній шар, з підтвердженим
        # «лише літо» - ні, бо підтверджені характеристики мають пріоритет над типовими.
        rules = get_rules()
        w = build_wardrobe(user.profile, "7e3ba62ce16b379a1ab479346b66f192e76f51b7")
        key = coat.external_ref.external_id
        self.assertEqual(w.overrides[key]["seasons"], ["summer"])
        ctx = cr.resolve_event_context(rules.cfg, date(2026, 1, 15), "walk", t_low=2, t_high=6)
        with_override = cr.build_constraints(w.items, ctx, rules.reference, rules.cfg, {}, w.overrides)
        without = cr.build_constraints(w.items, ctx, rules.reference, rules.cfg, {}, {})
        engine_coat = next(i for i in w.items if i.id == key)
        self.assertTrue(without.role_filter(engine_coat, "outer"))
        self.assertFalse(with_override.role_filter(engine_coat, "outer"))

    @unittest.skipUnless(MODEL_READY, "потрібні torch і outfits\\engine\\model\\model_seed42.pt")
    def test_model_c_matches_reference_logits(self):
        from outfits.services.engine import get_engine
        from outfits.verification import compare_with_reference
        diff, ok = compare_with_reference(get_engine().scorer)       # різниця логітів не більша за 1e-4
        self.assertTrue(ok, f"різниця {diff}")

    @unittest.skipUnless(MODEL_READY, "потрібні torch і outfits\\engine\\model\\model_seed42.pt")
    def test_recommendations_page_uses_only_own_items_sorted_by_q_vis(self):
        from outfits.services.recommendation import RecommendationRequest, run
        User.objects.create_user(email="polyvore@shafolad.local", password="S3cure-pass-123")
        user = self.do_import()
        result = run(user.profile, RecommendationRequest(event="walk", day=date(2026, 10, 20), t_min=8, t_max=14))
        self.assertFalse(result.error)
        self.assertTrue(result.outfits)
        # Порядок за спаданням q_vis, лише власні предмети; технічна назва q_vis на сторінці не показується.
        q = [o.q_vis for o in result.outfits]
        self.assertEqual(q, sorted(q, reverse=True))
        own = set(Item.objects.filter(profile=user.profile).values_list("pk", flat=True))
        self.assertTrue(all(p.item.pk in own for o in result.outfits for p in o.items))
        self.client.force_login(user)
        response = self.client.get(reverse("outfits:recommendations"),
                                   {"event": "walk", "day": "2026-10-20", "t_min": "8", "t_max": "14"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Образ 1")
        self.assertNotContains(response, "q_vis")
        self.client.force_login(self.other)
        response = self.client.get(reverse("outfits:recommendations"), {"event": "walk", "day": "2026-10-20"})
        self.assertContains(response, "Образів для цих умов немає")

    def test_form_validation(self):
        self.client.force_login(self.other)
        response = self.client.get(reverse("outfits:recommendations"),
                                   {"event": "walk", "day": "2026-10-20", "t_min": "15", "t_max": "5"})
        self.assertContains(response, "Мінімальна температура не може перевищувати максимальну")
        response = self.client.get(reverse("outfits:recommendations"),
                                   {"event": "interview", "day": "2026-10-20", "formality": "1"})
        self.assertContains(response, "допустимо")

    def test_page_requires_login_and_user_role(self):
        self.assertEqual(self.client.get(reverse("outfits:recommendations")).status_code, 302)
        admin = User.objects.create_user(email="adm@example.com", password="S3cure-pass-123", role="admin")
        self.client.force_login(admin)
        self.assertEqual(self.client.get(reverse("outfits:recommendations")).status_code, 403)

    def test_no_password_reset_mail_for_local_demo_account(self):
        # Демонстраційні адреси домену shafolad.local не є справжніми поштовими адресами.
        User.objects.create_user(email="polyvore@shafolad.local", password="S3cure-pass-123")
        self.client.post(reverse("accounts:password_reset"), {"email": "polyvore@shafolad.local"})
        self.assertEqual(len(mail.outbox), 0)
