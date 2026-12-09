"""Побажання «конкретна річ» для аксесуара (календар, run_group з Preference(item_pk=...)).

Механізм побажання працює через ролі речі, тож аксесуар закріплюється в ролі accessory. Перевіряється, що допустимий
аксесуар є в кожному образі, а недопустимий (сумка для ситуації «Дім» без дороги) відхиляється з поясненням.
"""
import shutil
import tempfile
import unittest

from django.test import TestCase, override_settings

from outfits.services.recommendation import RecommendationRequest as R
from outfits.tests import MODEL_READY
from outfits.tests_day_outfits import DAY, WORK, Base

TMP_MEDIA = tempfile.mkdtemp(prefix="accessory-pref-test-media-")
HOME = R("home", DAY, 1, 5)


class PreferenceListTests(TestCase):
    """Перелік речей для «Побажання до образу» в календарі бере категорії з ознакою used_in_outfits."""

    def test_accessories_listed_after_reference_load(self):
        import io

        from django.core.management import call_command

        from capsules.tests_ratings import make_items
        from planner.views import _preference_items
        from wardrobe.models import Category, Item, Subcategory
        from django.contrib.auth import get_user_model
        call_command("load_reference_data", stdout=io.StringIO())
        self.assertTrue(Category.objects.get(name="Аксесуари").used_in_outfits)
        user = get_user_model().objects.create_user(email="acc@example.net", password="S3cure-pass-123")
        item = make_items(user.profile, 1)[0]
        Item.objects.filter(pk=item.pk).update(subcategory=Subcategory.objects.get(name="Сумка"))
        self.assertIn(item.pk, [i.pk for i in _preference_items(user.profile)])


@unittest.skipUnless(MODEL_READY, r"потрібні torch і outfits\engine\model\model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA)
class AccessoryPreferenceTests(Base, TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA, ignore_errors=True)

    def setUp(self):
        self.init_wardrobe()
        from wardrobe.models import Item
        self.bag = Item.objects.get(profile=self.user.profile, subcategory__name="Сумка")

    def group(self, *pairs, **kw):
        from outfits.services.day_outfits import GroupEvent, run_group
        return run_group(self.user.profile, [GroupEvent(req, label) for req, label in pairs], **kw)

    def test_allowed_accessory_is_in_every_outfit(self):
        from outfits.services.day_outfits import Preference
        r = self.group((WORK, "Робота"), preference=Preference(item_pk=self.bag.pk))
        self.assertEqual(r.status, "ok", r.reasons)
        self.assertTrue(r.outfits)
        for o in r.outfits:
            mine = [p.role for p in o.items if p.item.pk == self.bag.pk]
            self.assertEqual(mine, ["accessory"])

    def test_disallowed_accessory_is_rejected_with_reason(self):
        from outfits.services.day_outfits import Preference
        r = self.group((HOME, "Дім"), preference=Preference(item_pk=self.bag.pk))
        self.assertEqual(r.status, "impossible")
        self.assertFalse(r.outfits)
        self.assertIn("Сумка", r.reasons[0])
        # без побажання образи для «Дому» є, тобто відмова стосується саме аксесуара
        self.assertEqual(self.group((HOME, "Дім")).status, "ok")
