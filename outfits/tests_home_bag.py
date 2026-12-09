"""Сумка для ситуації «Дім» і обов'язкове місце для «Зустріч, побачення» / «Інша подія» у звичайних «Образах».

Перевіряється:
- для «Дім» сумка не входить до образу незалежно від вибраного місця; для інших ситуацій (робота, вечірка,
  зустріч у приміщенні без дороги) сумку правила не забороняють;
- це не знімний шар: is_removable для сумки не змінюється, перелік знімних груп той самий;
- кілька подій дня: «Дім» + «Робота» - сумка допустима (для роботи), кожен показаний образ проходить правила
  кожної події в її вигляді образу; група лише з «Дім» - без сумки; групи без «Дім» не змінюються;
- форма «Образів» на сервері вимагає одне з трьох місць для meeting / other; «місце невідоме» не приймається.
"""
import io
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from outfits.engine import context_rules as cr
from outfits.engine import multi_context as mc
from outfits.engine import outfit_generator as og
from outfits.forms import RecommendationForm
from outfits.services.recommendation import RecommendationRequest as R
from outfits.tests import MODEL_READY, make_export
from outfits.tests_day_outfits import DAY, Base

TMP_MEDIA = tempfile.mkdtemp(prefix="home-bag-test-media-")

HOME = R("home", DAY, 1, 5)
HOME_COMMUTE = R("home", DAY, 1, 5, venue="indoor_commute")
WORK = R("work", DAY, 1, 5, venue="indoor_commute")
PARTY_INDOOR = R("party", DAY, 1, 5, venue="indoor")
MEETING_INDOOR = R("meeting", DAY, None, None, venue="indoor")


@override_settings(MEDIA_ROOT=TMP_MEDIA)
class HomeBagRulesTests(Base, TestCase):
    """Без моделі C: правила, поєднання подій і генератор."""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA, ignore_errors=True)

    def setUp(self):
        self.init_wardrobe()
        self.bag = next(i for i in self.items if i.accessory_group == "bag")

    def test_config_and_not_removable(self):
        self.assertEqual(cr.event_excluded_groups(self.part(HOME).ctx, self.cfg), frozenset({"bag"}))
        self.assertFalse(cr.is_removable(self.bag, "accessory", self.cfg))
        self.assertNotIn("bag", self.cfg["removable_accessory_groups"])

    def test_home_rejects_bag_for_any_venue(self):
        for req in (HOME, HOME_COMMUTE, R("home", DAY, 1, 5, venue="outdoor")):
            p = self.part(req)
            self.assertFalse(p.constraints.role_filter(self.bag, "accessory"), req.venue)
            self.assertTrue(any("ситуація" in a for a in p.constraints.active))

    def test_other_situations_allow_bag(self):
        for req in (WORK, PARTY_INDOOR, MEETING_INDOOR, R("dining", DAY, 14, 20), R("walk", DAY, 10, 15)):
            p = self.part(req)
            rf = p.constraints.role_filter or (lambda i, r: True)
            self.assertTrue(rf(self.bag, "accessory"), req.event)
            self.assertEqual(cr.event_excluded_groups(p.ctx, self.cfg), frozenset())

    def test_violations_name_bag_for_home(self):
        top = next(i for i in self.items if i.code == "tshirt")
        bottom = next(i for i in self.items if i.code == "jeans")
        shoes = next(i for i in self.items if i.code == "sneakers")
        c = og.Candidate("A", (top, bottom, shoes, self.bag), ("top", "bottom", "shoes", "accessory"))
        self.assertTrue(any("не входить до образу для цієї ситуації" in v for v in self.part(HOME).constraints.violations(c)))
        self.assertFalse(any("ситуації" in v for v in self.part(WORK).constraints.violations(c)))
        # вигляд образу: для «Дім» сумки немає, для роботи образ не змінюється
        self.assertNotIn("accessory", mc.event_view(c, self.part(HOME).ctx, self.cfg).roles)
        self.assertIs(mc.event_view(c, self.part(WORK).ctx, self.cfg), c)

    def test_group_home_plus_work_allows_bag(self):
        parts = [self.part(HOME, "Дім"), self.part(WORK, "Робота")]
        combined = mc.combine(parts, self.cfg)
        self.assertTrue(combined.role_filter(self.bag, "accessory"))
        self.assertIsNone(mc.accepted_by(parts[0], self.bag, "accessory", self.cfg))
        self.assertEqual(mc.rejecting_events(parts, self.bag, self.bag.roles, self.cfg), [])
        r = og.generate(self.items, self.rules.structure, lambda cs: [0.0] * len(cs), top_n=None,
                        max_candidates=3000, seed=42, **combined.generator_kwargs())
        self.assertTrue(r.outfits)
        with_bag = [o for o in r.outfits if self.bag.id in o.candidate.ids]
        self.assertTrue(with_bag)                                   # сумка справді може бути в денному образі
        for o in r.outfits:
            self.check_each_event(o.candidate, parts)

    def test_group_only_home_has_no_bag(self):
        combined = mc.combine([self.part(HOME, "Дім")], self.cfg)
        self.assertFalse(combined.role_filter(self.bag, "accessory"))
        r = og.generate(self.items, self.rules.structure, lambda cs: [0.0] * len(cs), top_n=None,
                        max_candidates=2000, seed=7, **combined.generator_kwargs())
        self.assertTrue(r.outfits)
        self.assertFalse(any(self.bag.id in o.candidate.ids for o in r.outfits))

    def test_groups_without_home_unchanged(self):
        sample, _ = og.sample_candidates(self.items, self.rules.structure, 300, 5)
        parts = [self.part(WORK, "Робота"), self.part(MEETING_INDOOR, "Онлайн")]
        strip = mc.group_strips(parts, self.cfg)
        for c in sample:
            # для роботи вигляд образу - той самий об'єкт; для події без дороги - лише без знімних речей
            self.assertIs(mc.event_view(c, parts[0].ctx, self.cfg, strip), c)
            v = mc.event_view(c, parts[1].ctx, self.cfg, strip)
            self.assertEqual([i for i, r in zip(c.items, c.roles) if not cr.is_removable(i, r, self.cfg)], list(v.items))


@unittest.skipUnless(MODEL_READY, r"потрібні torch і outfits\engine\model\model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA)
class HomeBagRecommendationTests(Base, TestCase):
    """З моделлю C: сумка в рекомендаціях для «Дім» і для групи подій «Дім» + «Робота»."""

    def setUp(self):
        self.init_wardrobe()
        self.profile = self.user.profile

    @staticmethod
    def has_bag(o):
        return any(p.role == "accessory" and p.item.subcategory.name == "Сумка" for p in o.items)

    def test_regular_home_without_bag(self):
        from outfits.services.recommendation import run
        for req in (HOME, HOME_COMMUTE):
            res = run(self.profile, req)
            self.assertTrue(res.outfits, res.error)
            self.assertFalse(any(self.has_bag(o) for o in res.outfits), req.venue)

    def test_group_home_and_work(self):
        from outfits.services.day_outfits import GroupEvent, run_group
        res = run_group(self.profile, [GroupEvent(HOME, "Дім"), GroupEvent(WORK, "Робота")])
        self.assertEqual(res.status, "ok", res.reasons)
        parts = [self.part(HOME, "Дім"), self.part(WORK, "Робота")]
        by_pk = {i.pk: k for k, i in self.w.by_id.items()}
        engine_items = {i.id: i for i in self.items}
        for o in res.outfits:
            c = og.Candidate("?", tuple(engine_items[by_pk[p.item.pk]] for p in o.items), tuple(p.role for p in o.items))
            self.check_each_event(c, parts)
        only_home = run_group(self.profile, [GroupEvent(HOME, "Дім")])
        self.assertFalse(any(self.has_bag(o) for o in only_home.outfits))


class VenueRequiredFormTests(SimpleTestCase):
    """Форма «Образів»: для meeting і other потрібне відоме місце, для подій із типовим місцем - ні."""

    BASE = {"day": "2026-11-24", "t_min": "1", "t_max": "5"}

    def form(self, **kw):
        return RecommendationForm({**self.BASE, **kw})

    def test_meeting_and_other_need_known_venue(self):
        for code in ("meeting", "other"):
            for venue in ("", "unknown"):
                f = self.form(event=code, venue=venue)
                self.assertFalse(f.is_valid(), (code, venue))
                self.assertIn("venue", f.errors)
            for venue in ("indoor", "indoor_commute", "outdoor"):
                self.assertTrue(self.form(event=code, venue=venue).is_valid(), (code, venue))

    def test_events_with_default_venue_unchanged(self):
        for code in ("home", "work", "walk", "party", "study"):
            self.assertTrue(self.form(event=code, venue="").is_valid(), code)


@override_settings(MEDIA_ROOT=TMP_MEDIA)
class VenueRequiredViewTests(TestCase):
    """Сервер не запускає підбір для meeting без місця й показує повідомлення."""

    def setUp(self):
        call_command("load_reference_data", stdout=io.StringIO())
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        make_export(tmp / "export")
        self.user = get_user_model().objects.create_user(email="polyvore@shafolad.local", password="S3cure-pass-123")
        call_command("import_polyvore_wardrobe", source=str(tmp / "export"), stdout=io.StringIO())
        self.client.force_login(self.user)

    def test_server_rejects_meeting_without_venue(self):
        with mock.patch("outfits.views.run") as run:
            r = self.client.get(reverse("outfits:recommendations"),
                                {"event": "meeting", "day": "2026-11-24", "t_min": "1", "t_max": "5"})
        run.assert_not_called()
        self.assertContains(r, "типового місця немає")
        self.assertContains(r, 'data-venue-code="unknown"')
