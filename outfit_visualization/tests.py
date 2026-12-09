"""Модуль «Дошка образу»: дані для картки, кнопка, вимкнення й вилучення без впливу на підбір."""
import io
import json
import re
import shutil
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.template import Context, Template
from django.test import TestCase, modify_settings, override_settings
from django.urls import reverse

from wardrobe.models import Item

User = get_user_model()
TMP_MEDIA = tempfile.mkdtemp(prefix="board-test-media-")

try:
    from outfits.tests import MODEL_READY, make_export
except ImportError:  # pragma: no cover
    MODEL_READY = False


def payload(html, rank):
    m = re.search(r'<script id="sl-board-data-%s" type="application/json">(.*?)</script>' % rank, html, re.S)
    return json.loads(m.group(1)) if m else None


@override_settings(MEDIA_ROOT=TMP_MEDIA)
class BoardDataTagTests(TestCase):
    """Тег даних дошки: ролі, знімні шари, група аксесуара, обробка фото й адреса фото."""

    def setUp(self):
        call_command("load_reference_data", stdout=io.StringIO())
        call_command("ensure_jewellery_subcategories", stdout=io.StringIO())

    def test_tag_passes_roles_removable_group_and_venue_only(self):
        from wardrobe.models import Subcategory
        hat = SimpleNamespace(pk=7, subcategory=Subcategory.objects.get(name="Шапка"), processed_image="")
        coat = SimpleNamespace(pk=8, subcategory=Subcategory.objects.get(name="Пальто"), processed_image="x.png")
        outfit = SimpleNamespace(rank=2, items=[
            SimpleNamespace(item=coat, role="outer", role_label="Верхній шар", removable=True),
            SimpleNamespace(item=hat, role="accessory", role_label="Аксесуар", removable=True)])
        html = Template("{% load visualization_tags %}{% outfit_board_data outfit 'indoor_commute' 2 %}").render(
            Context({"outfit": outfit}))
        data = payload(html, 2)
        self.assertEqual(data["venue"], "indoor_commute")
        self.assertEqual([(i["id"], i["role"], i["removable"]) for i in data["items"]], [(8, "outer", True), (7, "accessory", True)])
        self.assertEqual(data["items"][1]["group"], "headwear")
        self.assertTrue(data["items"][0]["processed"])
        self.assertFalse(data["items"][1]["processed"])
        self.assertEqual(data["items"][0]["photo"], reverse("wardrobe:item_photo", args=[8]))


@unittest.skipUnless(MODEL_READY, "потрібні torch і model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA)
class BoardOnRecommendationsPageTests(TestCase):
    """З моделлю C на сторінці «Образи на день»: дані дошки, вимкнення й вилучення модуля без впливу на підбір."""

    PARAMS = {"event": "work", "day": "2026-10-20", "t_min": "6", "t_max": "10", "venue": "indoor_commute"}

    def setUp(self):
        call_command("load_reference_data", stdout=io.StringIO())
        call_command("ensure_jewellery_subcategories", stdout=io.StringIO())
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        make_export(tmp / "export")
        self.demo = User.objects.create_user(email="polyvore@shafolad.local", password="S3cure-pass-123")
        call_command("import_polyvore_wardrobe", source=str(tmp / "export"), stdout=io.StringIO())
        self.client.force_login(self.demo)

    def page(self):
        return self.client.get(reverse("outfits:recommendations"), self.PARAMS)

    def test_button_and_data_match_recommendation(self):
        from outfits.services.recommendation import RecommendationRequest, run
        response = self.page()
        html = response.content.decode()
        result = response.context["result"]
        self.assertTrue(result.outfits)
        self.assertEqual(html.count("data-board-open="), len(result.outfits))
        first = payload(html, 1)
        self.assertEqual(first["venue"], result.venue_key)
        self.assertEqual([(i["id"], i["role"], i["removable"]) for i in first["items"]],
                         [(p.item.pk, p.role, p.removable) for p in result.outfits[0].items])
        own = set(Item.objects.filter(profile=self.demo.profile).values_list("pk", flat=True))
        self.assertTrue(all(i["id"] in own for i in first["items"]))

    @override_settings(OUTFIT_VISUALIZATION_ENABLED=False)
    def test_disabled_module_hides_button_and_keeps_recommendations(self):
        with_button = self.client.get(reverse("outfits:recommendations"), self.PARAMS)
        self.assertNotIn("data-board-open", with_button.content.decode())
        self.assertTrue(with_button.context["result"].outfits)

    @modify_settings(INSTALLED_APPS={"remove": "outfit_visualization"})
    def test_removed_module_does_not_break_recommendations(self):
        from django.conf import settings
        templates = settings.TEMPLATES[0]
        procs = [p for p in templates["OPTIONS"]["context_processors"] if "outfit_visualization" not in p]
        with self.settings(TEMPLATES=[{**templates, "OPTIONS": {**templates["OPTIONS"], "context_processors": procs}}]):
            response = self.page()
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("data-board-open", response.content.decode())
        self.assertTrue(response.context["result"].outfits)

    def test_recommendations_identical_with_and_without_module(self):
        on = [[p.item.pk for p in o.items] for o in self.page().context["result"].outfits]
        with self.settings(OUTFIT_VISUALIZATION_ENABLED=False):
            off = [[p.item.pk for p in o.items] for o in self.page().context["result"].outfits]
        self.assertEqual(on, off)
