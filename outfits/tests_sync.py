"""Узгодження типу Polyvore після зміни підкатегорії та діагностика гардероба."""
import io
import shutil
import tempfile
from pathlib import Path
from unittest import mock

import numpy as np
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from outfits.models import SOURCE_DJANGO, ExternalItemRef, ItemEmbedding
from outfits.services.engine import get_rules
from outfits.services.items import build_wardrobe
from outfits.tests import make_export
from wardrobe.models import Color, Item, Subcategory

User = get_user_model()
TMP_MEDIA = tempfile.mkdtemp(prefix="sync-test-media-")
REV = "7e3ba62ce16b379a1ab479346b66f192e76f51b7"


@override_settings(MEDIA_ROOT=TMP_MEDIA)
class TypeSyncTests(TestCase):
    """Тип Polyvore після редагування речі: оновлення для власних речей, незмінність для імпортованих."""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA, ignore_errors=True)

    def setUp(self):
        call_command("load_reference_data", stdout=io.StringIO())
        call_command("ensure_jewellery_subcategories", stdout=io.StringIO())
        self.user = User.objects.create_user(email="me@example.com", password="S3cure-pass-123")
        buf = io.BytesIO()
        Image.new("RGB", (40, 40), (9, 9, 9)).save(buf, "JPEG")
        self.item = Item(profile=self.user.profile, subcategory=Subcategory.objects.get(name="Футболка"),
                         color=Color.objects.get(name="Білий"), season_summer=True, formality_min=1, formality_max=1)
        self.item.original_image.save("x.jpg", ContentFile(buf.getvalue()), save=False)
        self.item.save()
        vec = np.random.default_rng(1).normal(size=512)
        self.emb = ItemEmbedding.objects.create(item=self.item, repo_id="patrickjohncyh/fashion-clip", revision=REV,
                                                vector=ItemEmbedding.pack(vec / np.linalg.norm(vec)),
                                                polyvore_type="tops", source=SOURCE_DJANGO, image_variant="original_square")
        self.client.force_login(self.user)

    def edit(self, item, **changes):
        data = {"subcategory": item.subcategory_id, "color": item.color_id or "", "season_summer": "on",
                "formality_min": item.formality_min or "", "formality_max": item.formality_max or "",
                "warmth": item.warmth or "", "cost": "", "status": item.status}
        data.update(changes)
        return self.client.post(reverse("wardrobe:item_edit", args=[item.pk]), data, follow=True)

    def test_subcategory_change_updates_type_without_recomputing_vector(self):
        vector = bytes(self.emb.vector)
        with mock.patch("outfits.embeddings.compute_for_item") as compute:
            self.edit(self.item, subcategory=Subcategory.objects.get(name="Джинси").pk)
            compute.assert_not_called()
        self.emb.refresh_from_db()
        self.assertEqual(self.emb.polyvore_type, "bottoms")
        self.assertEqual(bytes(self.emb.vector), vector)

    def test_unrelated_edit_does_not_touch_embedding(self):
        with mock.patch("outfits.services.sync.sync_embedding_type") as sync:
            self.edit(self.item, cost="300")
            sync.assert_not_called()
        self.emb.refresh_from_db()
        self.assertEqual(self.emb.polyvore_type, "tops")

    def test_unsupported_subcategory_clears_type_and_excludes_item(self):
        rules = get_rules()
        names = {spec.name for spec in rules.roles.values() if not spec.in_generation}
        unsupported = Subcategory.objects.filter(name__in=names).first()
        self.assertIsNotNone(unsupported)
        response = self.edit(self.item, subcategory=unsupported.pk)
        self.emb.refresh_from_db()
        self.assertEqual(self.emb.polyvore_type, "")
        self.assertContains(response, "не бере участі в підборі")
        wardrobe = build_wardrobe(self.user.profile, REV)
        self.assertNotIn(self.item.pk, [i.pk for i in wardrobe.by_id.values()])
        self.edit(Item.objects.get(pk=self.item.pk), subcategory=Subcategory.objects.get(name="Футболка").pk)
        self.emb.refresh_from_db()
        self.assertEqual(self.emb.polyvore_type, "tops")                  # повернення до підтримуваної

    def test_imported_type_is_never_overwritten(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        make_export(tmp / "export")
        demo = User.objects.create_user(email="polyvore@shafolad.local", password="S3cure-pass-123")
        call_command("import_polyvore_wardrobe", source=str(tmp / "export"), stdout=io.StringIO())
        item = Item.objects.filter(profile=demo.profile, subcategory__name="Футболка").first()
        vector, original_type = bytes(item.embedding.vector), item.embedding.polyvore_type
        self.client.force_login(demo)
        response = self.edit(item, subcategory=Subcategory.objects.get(name="Джинси").pk)
        item.embedding.refresh_from_db()
        self.assertEqual(item.embedding.polyvore_type, original_type)
        self.assertEqual(bytes(item.embedding.vector), vector)
        self.assertTrue(ExternalItemRef.objects.filter(item=item).exists())
        self.assertContains(response, "цей тип не змінився, тому може їй не відповідати")

    def test_diagnostics_is_read_only_and_writes_report(self):
        before = list(ItemEmbedding.objects.values_list("item_id", "polyvore_type", "vector"))
        out = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, out, True)
        with override_settings(BASE_DIR=out):
            call_command("diagnose_wardrobe", email=self.user.email, stdout=io.StringIO())
        reports = list(out.glob("results/wardrobe_diagnostics/*/summary.json"))
        self.assertEqual(len(reports), 1)
        self.assertTrue((reports[0].parent / "items.csv").exists())
        self.assertEqual(list(ItemEmbedding.objects.values_list("item_id", "polyvore_type", "vector")), before)
