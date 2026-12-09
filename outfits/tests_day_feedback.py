"""Календарний підбір і збережені оцінки «Образів» (feedback.py без змін; day_outfits.group_rankers і
run_group): одна подія - рівно чинний механізм «Образів»; кілька подій - прапорець відповідного негативу для вигляду
образу на кожній події, без лічильника й без позитиву. Без оцінок і з вимкненою адаптацією елемента зворотного зв'язку немає.

Синтетичний гардероб Polyvore (make_export) лише для перевірки правильності; модель C - справжня (MODEL_READY) там,
де запускається run_group. Записи користувача підбір не змінює (перевіряється кількістю записів).
"""
import dataclasses
import io
import shutil
import tempfile
import unittest
from datetime import date, time, timedelta
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings

from outfits import feedback as fb
from outfits.engine import multi_context as mc
from outfits.engine import outfit_generator as og
from outfits.services.recommendation import RecommendationRequest as R
from outfits.tests import MODEL_READY
from outfits.tests_day_outfits import Base

TMP_MEDIA = tempfile.mkdtemp(prefix="shafolad-day-feedback-media-")
DAY = date(2026, 11, 24)
ONLINE = R("meeting", DAY, None, None, venue="indoor")              # приміщення без дороги
COLD_WALK = R("walk", DAY, -1, 3, venue="outdoor")
WORK = R("work", DAY, 1, 5, venue="indoor_commute")


def _cleanup_media():
    shutil.rmtree(TMP_MEDIA, ignore_errors=True)


# ---------------------------------------------------------------- ключі групи (без моделі C)
@override_settings(MEDIA_ROOT=TMP_MEDIA)
class GroupFeedbackKeyTests(Base, TestCase):
    """group_rankers з готовими Feedback (у пам'яті): правила одної й кількох подій, знімні шари, погода."""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        _cleanup_media()

    def setUp(self):
        self.init_wardrobe()
        self.pk_of = {k: i.pk for k, i in self.w.by_id.items()}

    def inputs(self, req):
        from outfits.services.recommendation import _ranking_inputs, context_for, venue_key_of
        ctx = context_for(req, self.rules)
        inp, _ = _ranking_inputs(self.user.profile, self.w, ctx, venue_key_of(ctx), self.rules)
        return inp, ctx

    def views(self, *reqs):
        parts = [self.part(r) for r in reqs]
        strip = mc.group_strips(parts, self.cfg)
        out = []
        for req, p in zip(reqs, parts):
            inp, _ = self.inputs(req)
            out.append((inp, (lambda c, ctx=p.ctx: mc.event_view(c, ctx, self.cfg, strip))))
        return out

    def outfits(self, n=150, seed=11):
        sample, _ = og.sample_candidates(self.items, self.rules.structure, n, seed)
        return [og.ScoredOutfit(c, float(k % 7) - 3.0) for k, c in enumerate(sample)]

    def sig(self, candidate):
        return fb.signature((self.pk_of[i.id], r) for i, r in zip(candidate.items, candidate.roles))

    def feedback(self, cats):
        return fb.Feedback(dict(cats), self.pk_of, ratings=max(1, len(cats)))

    def test_without_feedback_keys_unchanged(self):
        from outfits.services.day_outfits import group_rankers
        views = self.views(ONLINE, COLD_WALK)
        inp = views[0][0]
        a = group_rankers(views, inp)
        b = group_rankers(views, inp, None)
        for o in self.outfits():
            self.assertEqual(a[0](o), b[0](o))
            self.assertEqual(a[1](o), b[1](o))
            self.assertNotIn("feedback", a[2](o))

    def test_single_event_equals_outfits_page_keys(self):
        """Одна подія: ключі й опис - рівно ranking.model_key / sort_key / describe_keys з тим самим відгуком."""
        from outfits.services import ranking as rk
        from outfits.services.day_outfits import group_rankers
        cats = [fb.NEGATIVE, fb.POSITIVE, fb.MIXED]
        for req in (WORK, ONLINE, COLD_WALK):
            inp, ctx = self.inputs(req)
            outs = self.outfits()
            f = self.feedback({self.sig(o.candidate): cats[k % 3] for k, o in enumerate(outs[:30])})
            model_fn, sort_fn, describe = group_rankers([(inp, lambda c, ctx=ctx: mc.event_view(c, ctx, self.cfg))],
                                                        inp, [f])
            with_fb = dataclasses.replace(inp, feedback=f)
            for o in outs:
                self.assertEqual(model_fn(o), rk.model_key(o, with_fb), req.event)
                self.assertEqual(sort_fn(o), rk.sort_key(o, with_fb), req.event)
                self.assertEqual(describe(o), rk.describe_keys(o, with_fb), req.event)

    def fb_elements(self, views, feedbacks, outfit):
        from outfits.services.day_outfits import group_rankers
        model_fn, sort_fn, describe = group_rankers(views, views[0][0], feedbacks)
        return model_fn(outfit)[4], sort_fn(outfit)[4], describe(outfit)["feedback"]

    def test_multi_event_flag_rules(self):
        views = self.views(ONLINE, COLD_WALK)
        o = self.outfits()[0]
        sig_on = [self.sig(view(o.candidate)) for _, view in views]
        empty = self.feedback({})
        cases = [
            ((empty, empty), (0, 1, fb.NEUTRAL)),
            ((self.feedback({sig_on[0]: fb.NEGATIVE}), empty), (1, 2, fb.NEGATIVE)),
            ((empty, self.feedback({sig_on[1]: fb.NEGATIVE})), (1, 2, fb.NEGATIVE)),
            ((self.feedback({sig_on[0]: fb.MIXED}), empty), (0, 2, fb.MIXED)),          # C нейтрально, P нижче
            ((self.feedback({sig_on[0]: fb.POSITIVE}), empty), (0, 1, fb.NEUTRAL)),     # позитив не піднімає
            ((self.feedback({sig_on[0]: fb.POSITIVE}), self.feedback({sig_on[1]: fb.POSITIVE})), (0, 1, fb.NEUTRAL)),
            ((self.feedback({sig_on[0]: fb.POSITIVE}), self.feedback({sig_on[1]: fb.NEGATIVE})), (1, 2, fb.NEGATIVE)),
            ((self.feedback({sig_on[0]: fb.MIXED}), self.feedback({sig_on[1]: fb.NEGATIVE})), (1, 2, fb.NEGATIVE)),
        ]
        for feedbacks, expected in cases:
            self.assertEqual(self.fb_elements(views, list(feedbacks), o), expected)

    def test_one_rating_not_amplified_by_number_of_events(self):
        """Дві події з однаковим контекстом: одна оцінка збігається для обох - ключ той самий, що й для однієї."""
        other = R("meeting", DAY, None, None, venue="indoor")
        views = self.views(ONLINE, other)
        o = self.outfits()[0]
        s = self.sig(views[0][1](o.candidate))
        neg = self.feedback({s: fb.NEGATIVE})
        both = self.fb_elements(views, [neg, neg], o)
        one = self.fb_elements(views, [neg, self.feedback({})], o)
        self.assertEqual(both, one)
        self.assertEqual(both, (1, 2, fb.NEGATIVE))
        three = self.views(ONLINE, other, R("meeting", DAY, None, None, venue="indoor"))
        self.assertEqual(self.fb_elements(three, [neg, neg, neg], o), one)

    def test_removable_layers_follow_event_view(self):
        """Група «онлайн у приміщенні + прогулянка»: оцінка образу без пальта відповідає вигляду на онлайн-події;
        підпис із пальтом - лише прогулянці."""
        views = self.views(ONLINE, COLD_WALK)
        with_outer = next(o for o in self.outfits(400) if "outer" in o.candidate.roles)
        online_view = views[0][1](with_outer.candidate)
        walk_view = views[1][1](with_outer.candidate)
        self.assertNotIn("outer", online_view.roles)
        self.assertIn("outer", walk_view.roles)
        without_coat, with_coat = self.sig(online_view), self.sig(walk_view)
        self.assertNotEqual(without_coat, with_coat)
        # оцінка без пальта для онлайн-події - збіг; та сама оцінка для прогулянки - ні 
        self.assertEqual(self.fb_elements(views, [self.feedback({without_coat: fb.NEGATIVE}), self.feedback({})],
                                          with_outer)[0], 1)
        self.assertEqual(self.fb_elements(views, [self.feedback({}), self.feedback({without_coat: fb.NEGATIVE})],
                                          with_outer)[0], 0)
        self.assertEqual(self.fb_elements(views, [self.feedback({}), self.feedback({with_coat: fb.NEGATIVE})],
                                          with_outer)[0], 1)

    def test_weather_priority_above_feedback(self):
        from outfits.services.day_outfits import group_rankers
        views = self.views(ONLINE, COLD_WALK)
        outs = self.outfits(400)
        model0, _, _ = group_rankers(views, views[0][0])
        best = min(outs, key=model0)
        worse = next(o for o in outs if model0(o)[:4] > model0(best)[:4])
        neg = self.feedback({self.sig(view(best.candidate)): fb.NEGATIVE for _, view in views})
        model_fn, sort_fn, _ = group_rankers(views, views[0][0], [neg, neg])
        self.assertLess(model_fn(best), model_fn(worse))      # погода сильніша за негатив
        self.assertLess(sort_fn(best), sort_fn(worse))

    def test_shared_item_without_full_match_no_effect(self):
        views = self.views(ONLINE, COLD_WALK)
        o = self.outfits()[0]
        s = set(self.sig(views[0][1](o.candidate)))
        partial = frozenset(list(s)[:-1])                     # без однієї речі - інший образ
        self.assertEqual(self.fb_elements(views, [self.feedback({partial: fb.NEGATIVE}), self.feedback({})], o)[:2],
                         (0, 1))

    def test_rated_context_same_as_outfits_page(self):
        """Перевірка однакової нормалізації умов події для оцінювання образів.

        Опади враховуються лише за наявності відповідних даних прогнозу.
        """
        from outfits.services.day_outfits import rated_context
        from outfits.services.precipitation import PrecipitationInfo, assess
        from outfits.services.recommendation import context_for, venue_key_of
        for req, rain, snow in ((R("walk", DAY, 4, 9, venue="outdoor"), None, None),
                                (R("walk", DAY, 4, 9, venue="outdoor", precipitation=PrecipitationInfo(3.0, 0.0, 90)), True, False),
                                (R("walk", DAY, 4, 9, venue="outdoor", precipitation=PrecipitationInfo(None, None, None)), None, None),
                                (R("walk", DAY, 4, 9, venue="outdoor", precipitation=PrecipitationInfo(0.0, None, 10)), False, None)):
            ctx = context_for(req, self.rules)
            if req.precipitation is not None:
                pa = assess(req.precipitation, self.cfg, venue_key_of(ctx))
                ctx = dataclasses.replace(ctx, rain=pa.rain, snow=pa.snow)
            got = rated_context(req, ctx)
            self.assertEqual((got.rain, got.snow), (rain, snow), req.precipitation)
            self.assertEqual((got.event, got.venue_key, got.formality, got.t_min, got.t_max),
                             ("walk", "outdoor", ctx.formality, 4.0, 9.0))
        indoor = rated_context(ONLINE, context_for(ONLINE, self.rules))
        self.assertEqual((indoor.venue_key, indoor.t_min, indoor.t_max), ("indoor", None, None))
        one = rated_context(R("walk", DAY, 5, None, venue="outdoor"), context_for(R("walk", DAY, 5, None, venue="outdoor"), self.rules))
        self.assertEqual((one.t_min, one.t_max), (5.0, 5.0))


# ---------------------------------------------------------------- run_group зі справжніми оцінками й моделлю C
@unittest.skipUnless(MODEL_READY, r"потрібні torch і outfits\engine\model\model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA)
class RunGroupFeedbackTests(Base, TestCase):
    """З моделлю C: вплив оцінок на денний підбір для однієї й кількох подій; записи не змінюються."""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        _cleanup_media()

    def setUp(self):
        self.init_wardrobe()
        self.profile = self.user.profile

    def group(self, *reqs, **kw):
        from outfits.services.day_outfits import GroupEvent, run_group
        return run_group(self.profile, [GroupEvent(r, f"Подія {k}") for k, r in enumerate(reqs, 1)], **kw)

    @staticmethod
    def sig(result):
        return [(tuple(sorted((p.item.pk, p.role) for p in o.items)), o.keys.get("stream")) for o in result.outfits]

    @staticmethod
    def main(outfit, drop_removable=False):
        return tuple(sorted((p.item.pk, p.role) for p in outfit.items
                            if p.role != "accessory" and not (drop_removable and p.removable)))

    def rate(self, req, pairs, profile=None, rain=None, snow=None, **scores):
        from outfits import ratings
        from outfits.services.recommendation import context_for, venue_key_of
        ctx = context_for(req, self.rules)
        lo, hi = req.t_min, req.t_max
        payload = {"u": self.profile.pk, "day": req.day.isoformat(), "event": req.event,
                   "venue_key": venue_key_of(ctx), "formality": ctx.formality, "t_min": lo, "t_max": hi,
                   "rain": rain, "snow": snow, "strategy": "C", "position": 1, "rank": 1, "logit": 0.0,
                   "items": [list(p) for p in pairs]}
        return ratings.save_from_card(profile or self.profile, payload, {k: str(v) for k, v in scores.items()})[0]

    def counts(self):
        from outfits.models import OutfitRating, OutfitRatingItem, WearRecord
        from planner.models import PlannedOutfit, PlannedOutfitItem, PlannerEvent
        from wardrobe.models import Item
        return [m.objects.count() for m in (OutfitRating, OutfitRatingItem, WearRecord, PlannedOutfit,
                                            PlannedOutfitItem, PlannerEvent, Item)]

    def test_identical_without_ratings_and_when_disabled(self):
        from outfits.services import ranking
        cfg = ranking.load_ranking_config()
        # сценарій «перемикач calendar вимкнено» задається явно, незалежно від робочого ranking.json
        disabled = dict(cfg, rating_feedback=dict(cfg["rating_feedback"], calendar=False))
        with mock.patch.object(ranking, "load_ranking_config", return_value=disabled):
            for reqs in ((WORK,), (ONLINE, COLD_WALK)):
                base = self.group(*reqs)                                   # перемикач вимкнено
                forced_off = self.group(*reqs, use_feedback=False)
                forced_on = self.group(*reqs, use_feedback=True)          # оцінок немає - елемента в ключах немає
                self.assertEqual(self.sig(base), self.sig(forced_off))
                self.assertEqual(self.sig(base), self.sig(forced_on))
                self.assertEqual([o.keys for o in base.outfits], [o.keys for o in forced_on.outfits])
                self.assertEqual(forced_on.feedback, "")
            before = self.group(WORK)
            self.rate(WORK, self.main(before.outfits[0]), overall=1)
            self.assertEqual(self.sig(self.group(WORK)), self.sig(before))                    # перемикач вимкнено
            self.assertEqual(self.sig(self.group(WORK, use_feedback=False)), self.sig(before))
            self.assertEqual([o.keys for o in self.group(WORK, use_feedback=False).outfits], [o.keys for o in before.outfits])
        on =dict(cfg, rating_feedback=dict(cfg["rating_feedback"], calendar=True))
        with mock.patch.object(ranking, "load_ranking_config", return_value=on):
            self.assertNotEqual(self.sig(self.group(WORK)), self.sig(before))             # увімкнено перемикачем
        off = dict(cfg, rating_feedback=dict(cfg["rating_feedback"], enabled=True, calendar=False))
        with mock.patch.object(ranking, "load_ranking_config", return_value=off):
            self.assertEqual(self.sig(self.group(WORK)), self.sig(before))                # «Образи» не вмикають календар

    def test_single_event_negative_moves_first_and_matches_outfits_page(self):
        from outfits.services.recommendation import MODE_LEXICOGRAPHIC, run
        cap_off, cap_on = [], []
        before = self.group(WORK, use_feedback=False, capture=cap_off)
        first = before.outfits[0]
        self.rate(WORK, self.main(first), overall=1)
        self.rate(WORK, self.main(before.outfits[3]), overall=5)       # позитив - як на «Образах» (потік P)
        after = self.group(WORK, use_feedback=True, capture=cap_on)
        self.assertEqual(sorted(map(sorted, cap_off)), sorted(map(sorted, cap_on)))   # ті самі кандидати
        self.assertEqual(after.feedback, "single")
        self.assertNotEqual(self.main(after.outfits[0]), self.main(first))
        for o in after.outfits:
            if self.main(o) == self.main(first):
                self.assertEqual(o.keys["feedback"], fb.NEGATIVE)
        page = run(self.profile, WORK, mode=MODE_LEXICOGRAPHIC, use_feedback=True)   # повна сумісність
        self.assertEqual(self.sig(page), self.sig(after))
        self.assertEqual([{k: v for k, v in o.keys.items() if k != "stream"} for o in page.outfits],
                         [{k: v for k, v in o.keys.items() if k != "stream"} for o in after.outfits])

    def test_context_mismatch_has_no_effect(self):
        before = self.group(WORK, use_feedback=False)
        pairs = self.main(before.outfits[0])
        for req in (R("dining", DAY, 1, 5, venue="indoor_commute"),             # інша ситуація
                    R("work", DAY, 1, 5, formality=3, venue="indoor_commute"),  # інша формальність
                    R("work", DAY, 20, 26, venue="indoor_commute"),             # інший клас температури
                    R("work", DAY, 1, 5, venue="outdoor")):                     # інше місце
            self.rate(req, pairs, overall=1)
        self.rate(WORK, pairs, rain=True, overall=1)                            # інші опади (дощ)
        self.rate(R("dining", DAY, 1, 5, venue="indoor_commute"), pairs, weather_fit=1, overall=4)  # погода, але інша ситуація: діє лише як погода
        after = self.group(WORK, use_feedback=True)
        self.assertEqual(after.feedback, "single")
        # жодна загальна оцінка не відповідає контексту; погодна (1) - відповідає: той самий погодний стан, а
        # ситуація для цієї шкали не важить - тому лише негатив від погоди
        from outfits.services.day_outfits import rated_context
        from outfits.services.recommendation import context_for
        from outfits.services.engine import get_rules
        current = rated_context(WORK, context_for(WORK, get_rules()))
        built = fb.build(self.profile, current, self.cfg["class_cuts"], {k: i.pk for k, i in self.w.by_id.items()})
        self.assertEqual(set(built.by_signature.values()), {fb.NEGATIVE})       # лише погодна шкала (1) - негатив
        self.assertEqual(len(built.by_signature), 1)
        # без погодної оцінки - жодного сигналу
        from outfits.models import OutfitRating
        OutfitRating.objects.filter(weather_fit=1).delete()
        built = fb.build(self.profile, current, self.cfg["class_cuts"], {k: i.pk for k, i in self.w.by_id.items()})
        self.assertEqual(built.by_signature, {})
        self.assertEqual(self.sig(self.group(WORK, use_feedback=True)), self.sig(before))

    def test_weather_rating_ignored_indoors_without_commute(self):
        before = self.group(ONLINE, use_feedback=False)
        pairs = self.main(before.outfits[0])
        self.rate(R("meeting", DAY, 1, 5, venue="indoor"), pairs, overall=4, weather_fit=1)
        after = self.group(ONLINE, use_feedback=True)
        hit = next(o for o in after.outfits if self.main(o) == pairs)
        self.assertEqual(hit.keys["feedback"], fb.POSITIVE)          # погода неактивна - лише загальна 4

    def test_multi_event_negative_for_one_event_view(self):
        reqs = (ONLINE, COLD_WALK)
        cap_off, cap_on = [], []
        before = self.group(*reqs, use_feedback=False, capture=cap_off)
        first = before.outfits[0]
        self.assertTrue(any(p.removable for p in first.items))       # пальто для прогулянки, знімне
        online_pairs = self.main(first, drop_removable=True)          # вигляд на онлайн-події - без пальта
        self.rate(ONLINE, online_pairs, overall=1)
        after = self.group(*reqs, use_feedback=True, capture=cap_on)
        self.assertEqual(sorted(map(sorted, cap_off)), sorted(map(sorted, cap_on)))
        self.assertEqual(after.feedback, "multi")
        self.assertNotEqual(self.main(after.outfits[0]), self.main(first))
        for o in after.outfits:
            if self.main(o, drop_removable=True) == online_pairs:
                self.assertEqual(o.keys["feedback"], fb.NEGATIVE)
        # з пальтом (як на прогулянці) для онлайн-події - не той вигляд, сигналу немає
        from outfits.models import OutfitRating
        OutfitRating.objects.all().delete()
        self.rate(ONLINE, self.main(first), overall=1)
        self.assertEqual(self.sig(self.group(*reqs, use_feedback=True)), self.sig(before))

    def test_multi_event_positive_does_not_raise(self):
        reqs = (ONLINE, COLD_WALK)
        before = self.group(*reqs, use_feedback=False)
        for o in before.outfits[2:]:
            self.rate(ONLINE, self.main(o, drop_removable=True), overall=5)
            self.rate(COLD_WALK, self.main(o), overall=5)
        after = self.group(*reqs, use_feedback=True)
        self.assertEqual(after.feedback, "multi")
        self.assertEqual(self.sig(after), self.sig(before))
        self.assertTrue(all(o.keys["feedback"] == fb.NEUTRAL for o in after.outfits))

    def test_other_profiles_and_partial_matches_ignored(self):
        from outfits.models import OutfitRating, OutfitRatingItem
        before = self.group(WORK, use_feedback=False)
        pairs = self.main(before.outfits[0])
        other = get_user_model().objects.create_user(email="other-fb@example.net", password="S3cure-pass-123").profile
        from outfits.services.recommendation import context_for
        r = OutfitRating.objects.create(profile=other, identity_key="x" * 64, day=DAY, event="work",
                                        venue_key="indoor_commute", formality=context_for(WORK, self.rules).formality,
                                        t_min=1, t_max=5, rank=1, model_logit=0.0, overall=1)
        OutfitRatingItem.objects.bulk_create([OutfitRatingItem(rating=r, ordinal=n, item_ref=pk, role=role,
                                                               subcategory_name="x")
                                              for n, (pk, role) in enumerate(pairs, 1)])
        self.rate(WORK, pairs[:-1], overall=1)                     # спільні речі, але не той самий образ
        after = self.group(WORK, use_feedback=True)
        self.assertEqual(after.feedback, "single")                 # оцінки профілю є
        self.assertEqual(self.sig(after), self.sig(before))

    def test_preference_kept_and_nothing_written(self):
        from outfits.services.day_outfits import Preference
        reqs = (ONLINE, COLD_WALK)
        before = self.group(*reqs, use_feedback=False)
        target = next(p for p in before.outfits[0].items if p.role in ("top", "full_body"))
        pref = Preference(item_pk=target.item.pk)
        pref_before = self.group(*reqs, use_feedback=False, preference=pref)
        self.rate(ONLINE, self.main(pref_before.outfits[0], drop_removable=True), overall=1)
        counts = self.counts()
        after = self.group(*reqs, use_feedback=True, preference=pref)
        self.assertEqual(self.counts(), counts)                    # підбір нічого не записує
        self.assertTrue(after.outfits)
        self.assertTrue(all(any(p.item.pk == target.item.pk for p in o.items) for o in after.outfits))
        self.assertNotEqual(self.main(after.outfits[0]), self.main(pref_before.outfits[0]))


# ---------------------------------------------------------------- планувальник і команда порівняння
@unittest.skipUnless(MODEL_READY, r"потрібні torch і outfits\engine\model\model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA)
class CalendarFeedbackPlannerTests(Base, TestCase):
    """Календар: перемикач rating_feedback.calendar, незмінність підтвердженого плану й команда порівняння."""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        _cleanup_media()

    def setUp(self):
        from planner.models import PlannerEvent
        self.init_wardrobe()
        self.profile = self.user.profile
        self.day = date.today() + timedelta(days=365)          # через рік; replace(year=...) не існує для 29.02
        for title, kind, venue, start, sep in (("Робота", "work", "indoor_commute", 9, False),
                                               ("Вечірка", "party", "indoor", 20, True)):
            PlannerEvent.objects.create(profile=self.profile, title=title, day=self.day, event_type=kind,
                                        start_time=time(start), end_time=time(start + 2), venue=venue,
                                        t_min=2, t_max=6, separate_outfit=sep)

    def plan(self):
        from planner.models import PlannerEvent
        from planner.services.planning import plan_day
        return plan_day(self.profile, self.day, list(PlannerEvent.objects.filter(profile=self.profile, day=self.day)))

    def rate_first_main(self, plan):
        from outfits import ratings
        g = next(g for g in plan.groups if not g.separate)
        o = g.result.outfits[0]
        c = g.events[0].group_event.request
        from outfits.services.recommendation import context_for, venue_key_of
        ctx = context_for(c, self.rules)
        payload = {"u": self.profile.pk, "day": self.day.isoformat(), "event": c.event, "venue_key": venue_key_of(ctx),
                   "formality": ctx.formality, "t_min": c.t_min, "t_max": c.t_max, "rain": None, "snow": None,
                   "strategy": "C", "position": 1, "rank": 1, "logit": 0.0,
                   "items": [[p.item.pk, p.role] for p in o.items]}
        ratings.save_from_card(self.profile, payload, {"overall": "1"})
        return o

    def test_plan_day_uses_switch_and_confirmed_plan_untouched(self):
        from outfits.services import ranking
        from planner.models import PlannedOutfit
        from planner.services import plans
        plan = self.plan()
        main = next(g for g in plan.groups if not g.separate)
        token = plans.make_token(self.profile, self.day, main, main.result.outfits[0], 1)
        confirmed = plans.confirm(self.profile, plans.read_token(token, self.profile))
        snapshot = list(PlannedOutfit.objects.filter(pk=confirmed.pk).values())
        lines = list(confirmed.lines.values_list("item_id", "role"))
        first = self.rate_first_main(plan)
        self.assertEqual(main.result.feedback, "")                                  # типово вимкнено
        cfg = ranking.load_ranking_config()
        on = dict(cfg, rating_feedback=dict(cfg["rating_feedback"], calendar=True))
        with mock.patch.object(ranking, "load_ranking_config", return_value=on):
            again = self.plan()
        g = next(g for g in again.groups if not g.separate)
        self.assertEqual(g.result.feedback, "single")
        self.assertNotEqual({(p.item.pk, p.role) for p in g.result.outfits[0].items if p.role != "accessory"},
                            {(p.item.pk, p.role) for p in first.items if p.role != "accessory"})
        self.assertEqual(list(PlannedOutfit.objects.filter(pk=confirmed.pk).values()), snapshot)   # план той самий
        self.assertEqual(list(confirmed.lines.values_list("item_id", "role")), lines)

    def test_compare_command_read_only(self):
        from outfits.models import OutfitRating
        from planner.models import PlannedOutfit, PlannerEvent
        self.rate_first_main(self.plan())
        counts = (OutfitRating.objects.count(), PlannerEvent.objects.count(), PlannedOutfit.objects.count())
        tmp = Path(tempfile.mkdtemp()); self.addCleanup(shutil.rmtree, tmp, True)
        out = io.StringIO()
        call_command("compare_calendar_feedback", email=self.user.email, day=[self.day.isoformat()],
                     csv_path=str(tmp / "r.csv"), stdout=out)
        text = out.getvalue()
        self.assertIn("однакові кандидати: так", text)
        self.assertNotIn("однакові кандидати: НІ", text)
        self.assertIn("відгук: single", text)
        self.assertIn("перший образ змінився: так", text)
        self.assertEqual((OutfitRating.objects.count(), PlannerEvent.objects.count(), PlannedOutfit.objects.count()),
                         counts)
        rows = (tmp / "r.csv").read_text(encoding="utf-8-sig").splitlines()
        self.assertTrue(rows[0].startswith("day,slot,events,feedback,same_candidates"))
        self.assertGreater(len(rows), 1)
