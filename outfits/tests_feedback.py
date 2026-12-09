"""Адаптивне ранжування за оцінками користувача (зворотний зв'язок).

Перевіряється: області дії чотирьох шкал (погодний стан за class_cuts і опадами, подія й формальність, повний
контекст, поєднання без контексту), об'єднання сигналів (негатив, змішаний, позитив), повторні оцінки (очищення
поля, порожнє поле нового запису, новіше заповнене значення, видалення, обмеження кількох окремих записів), підпис
без аксесуарів із ролями, вплив на стратегії C і P при незмінних логітах, погодні пріоритети вище за відгук, ідентичний
результат без оцінок і з вимкненим перемикачем, лише власні оцінки, кількість запитів до БД, незмінність календаря,
капсул і контекстних правил.
"""
import io
import shutil
import tempfile
import unittest
from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from outfits import feedback as fb
from outfits import ratings
from outfits.models import OutfitRating, OutfitRatingItem
from outfits.tests import MODEL_READY, make_export

CUTS = {"H": 25, "W": 18, "M": 10, "C": 0}          # як class_cuts у context_rules.json


def ctx(event="walk", formality=1, venue="outdoor", t_min=-8, t_max=-3, rain=None, snow=None):
    """Умови рекомендації в поданні збереженої оцінки (за замовчуванням - мороз надворі)."""
    return fb.context_of(event=event, formality=formality, venue_key=venue, t_min=t_min, t_max=t_max, rain=rain,
                         snow=snow)


FROST = ctx()
FROST_OTHER_DAY = ctx(t_min=-10, t_max=-4)            # ті самі класи F/F
WARMER = ctx(t_min=12, t_max=16)                       # класи M/M
SIG = fb.signature([(1, "top"), (2, "mid"), (3, "bottom"), (4, "shoes"), (5, "outer")])
T0 = datetime(2026, 11, 1, 12, 0, tzinfo=dt_timezone.utc)


def row(scores, rated=FROST, minutes=0, pk=1, sig=SIG):
    """Рядок оцінки для resolve(); minutes - зсув часу оновлення."""
    full = {"overall": None, "weather_fit": None, "occasion_fit": None, "look": None}
    full.update(scores)
    return (sig, rated, T0 + timedelta(minutes=minutes), pk, full)


def cat(rows, current=FROST, sig=SIG):
    """Категорія підпису sig за рядками оцінок у поточних умовах."""
    return fb.resolve(rows, current, CUTS).get(sig, fb.NEUTRAL)


class WeatherStateTests(SimpleTestCase):
    """Погодний стан оцінки: місце, класи температур і опади."""

    def test_classes_venue_and_precipitation(self):
        state = lambda c: fb.weather_state(c, CUTS)                     # noqa: E731
        self.assertEqual(state(FROST), ("outdoor", "F", "F", None, None))
        self.assertEqual(state(FROST), state(FROST_OTHER_DAY))
        self.assertNotEqual(state(FROST), state(WARMER))
        self.assertNotEqual(state(FROST), state(ctx(t_min=-2, t_max=3)))           # F/C - інший стан
        self.assertNotEqual(state(FROST), state(ctx(venue="indoor_commute")))      # дорога - не «надворі»
        self.assertNotEqual(state(FROST), state(ctx(rain=False)))                  # опади оцінювались - інше
        self.assertNotEqual(state(ctx(rain=True)), state(ctx(rain=False)))
        self.assertEqual(state(ctx(t_min=None, t_max=None)), ("unknown", "outdoor"))
        # у приміщенні без дороги й за невідомого місця погода неактивна: температури не порівнюються
        self.assertEqual(state(ctx(venue="indoor")), state(ctx(venue="indoor", t_min=20, t_max=24)))
        self.assertEqual(state(ctx(venue="unknown")), ("inactive", "unknown"))

    def test_same_normalisation_as_saved_rating(self):
        saved = ratings.normalize({"day": "2026-11-20", "event": " walk ", "venue_key": "outdoor", "formality": "1",
                                   "t_min": "9.96", "t_max": 14, "rain": "", "snow": None, "items": [[1, "top"]]})
        current = ctx(t_min=9.96, t_max="14.0", formality="1", rain="")
        self.assertEqual((current.t_min, current.t_max, current.formality, current.rain),
                         (saved["t_min"], saved["t_max"], saved["formality"], saved["rain"]))
        self.assertEqual(fb.weather_state(current, CUTS)[1], "M")                  # 9.96 -> 10.0 -> клас M


class SignatureTests(SimpleTestCase):
    """Підпис образу: аксесуари не входять, ролі решти речей зберігаються."""

    def test_accessories_excluded_roles_kept(self):
        base = [(1, "top"), (2, "mid"), (3, "bottom"), (4, "shoes")]
        self.assertEqual(fb.signature(base + [(9, "accessory")]), fb.signature(base + [(8, "accessory")]))
        self.assertEqual(fb.signature(base + [(9, "accessory")]), fb.signature(base))
        self.assertNotEqual(fb.signature(base), fb.signature([(1, "top"), (2, "outer"), (3, "bottom"), (4, "shoes")]))
        self.assertNotEqual(fb.signature(base), fb.signature([(1, "top"), (2, "mid"), (7, "bottom"), (4, "shoes")]))
        self.assertNotEqual(fb.signature(base), fb.signature(base[:3]))          # частковий збіг - інший підпис


class SignalRuleTests(SimpleTestCase):
    """Категорії відгуку, області дії шкал і повторні оцінки."""

    def test_categories(self):
        self.assertEqual(fb.category({"overall": 5, "look": 1}), fb.MIXED)
        self.assertEqual(fb.category({"overall": 3, "look": 1}), fb.NEGATIVE)
        self.assertEqual(fb.category({"overall": 2, "look": 5}), fb.NEGATIVE)
        self.assertEqual(fb.category({"overall": 5, "weather_fit": 2}), fb.MIXED)
        self.assertEqual(fb.category({"overall": 4}), fb.POSITIVE)
        self.assertEqual(fb.category({"overall": 3}), fb.NEUTRAL)
        self.assertEqual(fb.category({"overall": 3, "look": 3, "weather_fit": 5}), fb.NEUTRAL)
        self.assertEqual(fb.category({"look": 1}), fb.NEGATIVE)
        self.assertEqual(fb.category({"look": 4}), fb.NEUTRAL)                     # 3-5 додаткових - без сигналу
        self.assertEqual(fb.category({}), fb.NEUTRAL)

    def test_overall_only_in_full_context(self):
        rows = [row({"overall": 2})]
        self.assertEqual(cat(rows), fb.NEGATIVE)
        self.assertEqual(cat(rows, FROST_OTHER_DAY), fb.NEGATIVE)                 # той самий стан
        self.assertEqual(cat(rows, WARMER), fb.NEUTRAL)                           # мороз -> тепліше: ні
        self.assertEqual(cat(rows, ctx(event="study", venue="outdoor")), fb.NEUTRAL)
        self.assertEqual(cat(rows, ctx(formality=2)), fb.NEUTRAL)

    def test_weather_scale_not_transferred_to_warmer_weather(self):
        rows = [row({"overall": 3, "weather_fit": 2})]
        self.assertEqual(cat(rows), fb.NEGATIVE)
        self.assertEqual(cat(rows, ctx(event="meeting", formality=2)), fb.NEGATIVE)   # подія не важлива
        for other in (WARMER, ctx(t_min=-2, t_max=3), ctx(venue="indoor_commute"), ctx(snow=True)):
            self.assertEqual(cat(rows, other), fb.NEUTRAL, other)

    def test_weather_scale_ignored_when_weather_context_inactive(self):
        """Дім (приміщення без дороги) і невідоме місце: погодні правила неактивні, тож «Погода 1-2» не діє ні
        за тієї самої, ні за іншої температури; загальна оцінка, подія й поєднання - як звичайно."""
        for venue, event in (("indoor", "home"), ("unknown", "meeting")):
            rated = ctx(event=event, venue=venue, t_min=20, t_max=24)
            same, other_t = ctx(event=event, venue=venue, t_min=20, t_max=24), ctx(event=event, venue=venue,
                                                                                   t_min=-5, t_max=0)
            self.assertFalse(fb.weather_active(rated))
            weather_only = [row({"overall": 3, "weather_fit": 1}, rated=rated)]
            self.assertEqual(cat(weather_only, same), fb.NEUTRAL, venue)
            self.assertEqual(cat(weather_only, other_t), fb.NEUTRAL, venue)
            self.assertEqual(cat([row({"overall": 5, "weather_fit": 1}, rated=rated)], same), fb.POSITIVE, venue)
            self.assertEqual(cat([row({"overall": 2}, rated=rated)], other_t), fb.NEGATIVE, venue)   # як раніше
            self.assertEqual(cat([row({"overall": 3, "occasion_fit": 1}, rated=rated)], other_t), fb.NEGATIVE)
            self.assertEqual(cat([row({"overall": 3, "look": 1}, rated=rated)], WARMER), fb.NEGATIVE)
        # без температури погодний контекст теж неактивний
        self.assertFalse(fb.weather_active(ctx(t_min=None, t_max=None)))
        # приміщення з дорогою: погода активна, діє в межах того самого стану й не переноситься на інший
        commute = ctx(event="work", formality=2, venue="indoor_commute", t_min=-8, t_max=-3)
        rows = [row({"overall": 3, "weather_fit": 2}, rated=commute)]
        self.assertTrue(fb.weather_active(commute))
        self.assertEqual(cat(rows, ctx(event="study", venue="indoor_commute", t_min=-10, t_max=-4)), fb.NEGATIVE)
        self.assertEqual(cat(rows, ctx(event="study", venue="indoor_commute", t_min=12, t_max=16)), fb.NEUTRAL)
        self.assertEqual(cat(rows, ctx(event="work", formality=2, venue="outdoor", t_min=-8, t_max=-3)), fb.NEUTRAL)

    def test_weather_active_matches_context_input(self):
        """weather_active збігається з ContextInput.weather_active або travel_active для всіх місць і температур."""
        from outfits.engine.context_rules import ContextInput
        from outfits.services.recommendation import venue_key_of
        for venue, commute in (("outdoor", False), ("indoor", True), ("indoor", False), (None, False)):
            for t_low, t_high in ((-8, -3), (None, None)):
                c = ContextInput(venue=venue, commute=commute, t_low=t_low, t_high=t_high)
                mine = fb.weather_active(ctx(venue=venue_key_of(c), t_min=t_low, t_max=t_high))
                self.assertEqual(mine, c.weather_active or c.travel_active, (venue, commute, t_low))

    def test_occasion_scale_not_transferred_to_other_event(self):
        dining = ctx(event="dining", formality=2, venue="indoor_commute", t_min=5, t_max=9)
        rows = [row({"overall": 3, "occasion_fit": 2}, rated=dining)]
        self.assertEqual(cat(rows, dining), fb.NEGATIVE)
        self.assertEqual(cat(rows, ctx(event="dining", formality=2, venue="indoor_commute", t_min=20, t_max=25)),
                         fb.NEGATIVE)                                              # погода не важлива
        self.assertEqual(cat(rows, ctx(event="interview", formality=3, venue="indoor_commute", t_min=5, t_max=9)),
                         fb.NEUTRAL)
        self.assertEqual(cat(rows, ctx(event="work", formality=2, venue="indoor_commute", t_min=5, t_max=9)),
                         fb.NEUTRAL)                                               # той самий профіль правил
        self.assertEqual(cat(rows, ctx(event="dining", formality=3, venue="indoor_commute", t_min=5, t_max=9)),
                         fb.NEUTRAL)

    def test_conflict_cases_by_context(self):
        work = ctx(event="work", formality=2, venue="indoor_commute", t_min=5, t_max=9)
        self.assertEqual(cat([row({"overall": 5, "look": 1})]), fb.MIXED)                 # той самий контекст
        self.assertEqual(cat([row({"overall": 5, "look": 1})], work), fb.NEGATIVE)        # діє лише поєднання
        self.assertEqual(cat([row({"overall": 3, "look": 1})]), fb.NEGATIVE)
        self.assertEqual(cat([row({"overall": 3, "look": 1})], work), fb.NEGATIVE)
        self.assertEqual(cat([row({"overall": 2, "look": 5})]), fb.NEGATIVE)
        self.assertEqual(cat([row({"overall": 2, "look": 5})], work), fb.NEUTRAL)
        self.assertEqual(cat([row({"overall": 5, "weather_fit": 2})]), fb.MIXED)
        self.assertEqual(cat([row({"overall": 5, "weather_fit": 2})], ctx(event="meeting", formality=2)),
                         fb.NEGATIVE)
        self.assertEqual(cat([row({"overall": 5, "weather_fit": 2})], WARMER), fb.NEUTRAL)

    def test_repeated_ratings(self):
        # новіше заповнене значення (навіть 4) заміщує старіше
        self.assertEqual(cat([row({"overall": 3, "look": 1}, minutes=0, pk=1),
                              row({"overall": 3, "look": 4}, minutes=5, pk=2)]), fb.NEUTRAL)
        # новий запис без поля не скасовує заповнене значення іншого запису
        self.assertEqual(cat([row({"overall": 3, "look": 1}, minutes=0, pk=1),
                              row({"overall": 3}, minutes=5, pk=2)]), fb.NEGATIVE)
        # однаковий час - вирішує більший id
        self.assertEqual(cat([row({"overall": 3, "look": 4}, pk=2), row({"overall": 3, "look": 1}, pk=1)]),
                         fb.NEUTRAL)
        # загальна: діє найновіша в повному контексті; старіша в іншому контексті не заважає
        self.assertEqual(cat([row({"overall": 2}, minutes=0, pk=1), row({"overall": 5}, minutes=5, pk=2)]),
                         fb.POSITIVE)
        self.assertEqual(cat([row({"overall": 5}, minutes=9, pk=3, rated=WARMER),
                              row({"overall": 2}, minutes=0, pk=1)]), fb.NEGATIVE)


class Candidates:
    """Штучні кандидати: id речі ядра «k<pk>», логіти й частота носіння задаються явно (без моделі C)."""

    @staticmethod
    def outfit(logit, *pairs):
        items = [SimpleNamespace(id=f"k{pk}", code=code) for pk, code, _ in pairs]
        return SimpleNamespace(candidate=SimpleNamespace(items=items, roles=[r for _, _, r in pairs]), logit=logit)

    @staticmethod
    def sig(outfit):
        return fb.signature((int(i.id[1:]), r) for i, r in zip(outfit.candidate.items, outfit.candidate.roles))

    def setUp(self):
        o = self.outfit
        self.A = o(2.4, (1, "vest", "top"), (2, "cardigan", "mid"), (3, "jeans", "bottom"), (4, "boots", "shoes"))
        self.B = o(2.1, (11, "sweater", "top"), (12, "jeans", "bottom"), (13, "boots", "shoes"))
        self.C = o(1.9, (21, "turtleneck", "top"), (22, "trousers", "bottom"), (23, "boots", "shoes"))
        self.D = o(1.7, (31, "sweater", "top"), (32, "trousers", "bottom"), (33, "boots", "shoes"))
        self.all = [self.A, self.B, self.C, self.D]
        # P за носінням: C (0), D (1), B (2), A (3)
        wear = {f"k{pk}": n for n, ids in ((3, (1, 2, 3, 4)), (2, (11, 12, 13)), (0, (21, 22, 23)), (1, (31, 32, 33)))
                for pk in ids}
        self.pk_of = {f"k{pk}": pk for pk in (1, 2, 3, 4, 11, 12, 13, 21, 22, 23, 31, 32, 33, 5, 6)}
        self.wear = wear

    def inputs(self, cats=None, t_low=None, t_high=None, reference=None):
        from outfits.services.ranking import RankingInputs
        inp = RankingInputs(ctx=SimpleNamespace(t_low=t_low, t_high=t_high, event="walk", rain=False, snow=False),
                            venue_key="outdoor", reference=reference or {},
                            rank_cfg={"heat_heavy_layer_codes": ["sweater", "sweatshirt", "hoodie"]},
                            class_cuts=CUTS, wear_count=self.wear)
        if cats is not None:                                   # cats - [(образ, категорія)]
            inp.feedback = fb.Feedback({self.sig(o): c for o, c in cats}, self.pk_of, ratings=len(cats))
        return inp

    def pick(self, inp, scored=None):
        from outfits.services.ranking import select_recommendations
        chosen, tags, _ = select_recommendations(scored or self.all, inp, 8, None)
        names = {id(o): n for n, o in zip("ABCD", self.all)}
        names.update({id(o): n for n, o in getattr(self, "extra", {}).items()})
        return [(names[id(o)], t) for o, t in zip(chosen, tags)], chosen


class FeedbackRankingTests(Candidates, unittest.TestCase):
    """Вплив відгуку на ключі обох стратегій і на чергування за незмінних логітів."""

    def test_baseline_identical_without_feedback_and_with_empty_feedback(self):
        from outfits.services.ranking import describe_keys, model_key, sort_key
        base, _ = self.pick(self.inputs())
        self.assertEqual(base, [("A", "C"), ("C", "P"), ("B", "C"), ("D", "P")])
        self.assertEqual(self.pick(self.inputs(cats=[]))[0], base)
        for o in self.all:
            self.assertNotIn("feedback", describe_keys(o, self.inputs()))       # ключі без зворотного зв'язку
        # без відгуку елемента в ключах немає; з порожнім відгуком він сталий
        self.assertEqual(len(model_key(self.A, self.inputs())) + 1, len(model_key(self.A, self.inputs(cats=[]))))
        self.assertEqual(len(sort_key(self.A, self.inputs())) + 1, len(sort_key(self.A, self.inputs(cats=[]))))
        order_c = sorted(self.all, key=lambda o: model_key(o, self.inputs()))
        order_p = sorted(self.all, key=lambda o: sort_key(o, self.inputs()))
        self.assertEqual([o.logit for o in order_c], [2.4, 2.1, 1.9, 1.7])
        self.assertEqual([o.logit for o in order_p], [1.9, 1.7, 2.1, 2.4])

    def test_negative_lowers_in_both_streams_logits_unchanged(self):
        picked, chosen = self.pick(self.inputs([(self.A, fb.NEGATIVE)]))
        self.assertEqual(picked, [("B", "C"), ("C", "P"), ("D", "C"), ("A", "P")])
        self.assertEqual(sorted(o.logit for o in chosen), [1.7, 1.9, 2.1, 2.4])  # ті самі логіти
        self.assertEqual(self.A.logit, 2.4)

    def test_positive_raises_only_in_p(self):
        from outfits.services.ranking import model_key, sort_key
        inp = self.inputs([(self.D, fb.POSITIVE)])
        self.assertEqual(sorted(self.all, key=lambda o: model_key(o, inp)), [self.A, self.B, self.C, self.D])
        self.assertEqual(sorted(self.all, key=lambda o: sort_key(o, inp))[0], self.D)
        self.assertEqual(self.pick(inp)[0], [("A", "C"), ("D", "P"), ("B", "C"), ("C", "P")])

    def test_mixed_is_neutral_in_c_and_lower_in_p(self):
        from outfits.services.ranking import model_key, sort_key
        inp = self.inputs([(self.C, fb.MIXED)])
        self.assertEqual(sorted(self.all, key=lambda o: model_key(o, inp)), [self.A, self.B, self.C, self.D])
        self.assertEqual(sorted(self.all, key=lambda o: sort_key(o, inp)), [self.D, self.B, self.A, self.C])
        # C лишається третім у потоці C, але P забирає його останнім (усі інші вже вибрані)
        self.assertEqual(self.pick(inp)[0], [("A", "C"), ("D", "P"), ("B", "C"), ("C", "P")])

    def test_accessory_variant_gets_same_feedback_but_other_base_does_not(self):
        o = self.outfit
        a_bag = o(2.5, (1, "vest", "top"), (2, "cardigan", "mid"), (3, "jeans", "bottom"), (4, "boots", "shoes"),
                  (5, "bag", "accessory"))
        a_other_role = o(2.45, (1, "vest", "top"), (2, "cardigan", "outer"), (3, "jeans", "bottom"),
                         (4, "boots", "shoes"))
        a_other_bottom = o(2.42, (1, "vest", "top"), (2, "cardigan", "mid"), (6, "skirt", "bottom"),
                           (4, "boots", "shoes"))
        inp = self.inputs([(self.A, fb.NEGATIVE)])
        self.assertEqual(inp.feedback.category_of(a_bag.candidate), fb.NEGATIVE)
        self.assertEqual(inp.feedback.category_of(a_other_role.candidate), fb.NEUTRAL)
        self.assertEqual(inp.feedback.category_of(a_other_bottom.candidate), fb.NEUTRAL)

    def test_weather_priority_stays_above_feedback(self):
        # спека: шари гірші за погодним ключем; негатив на єдиному образі без шару не опускає його під образи з шаром
        o = self.outfit
        light = o(2.4, (41, "tshirt", "top"), (42, "shorts", "bottom"), (43, "sandals", "shoes"))
        layered = [o(2.3 - k / 10, (51 + 3 * k, "tshirt", "top"), (52 + 3 * k, "shorts", "bottom"),
                     (53 + 3 * k, "sandals", "shoes"), (90 + k, "blazer", "outer")) for k in range(3)]
        self.extra = {"L": light, "X": layered[0], "Y": layered[1], "Z": layered[2]}
        self.pk_of.update({f"k{pk}": pk for pk in range(41, 100)})
        ref = {"blazer": SimpleNamespace(w_typ=1)}
        inp = self.inputs([(light, fb.NEGATIVE)], t_low=26, t_high=33, reference=ref)
        picked, _ = self.pick(inp, [light] + layered)
        self.assertEqual(picked[0], ("L", "C"))
        self.assertEqual(self.inputs(t_low=26, t_high=33, reference=ref).feedback, None)


class FeedbackStoreTests(TestCase):
    """Оцінки з БД: лише власні, два запити на побудову, без запитів під час ранжування, повторні записи."""

    def setUp(self):
        from wardrobe.models import Color, Item, Subcategory
        call_command("load_reference_data", stdout=io.StringIO())
        User = get_user_model()
        self.user = User.objects.create_user(email="fb@example.net", password="S3cure-pass-123")
        self.other = User.objects.create_user(email="fb-other@example.net", password="S3cure-pass-123")
        self.profile = self.user.profile
        sub, color = Subcategory.objects.order_by("pk"), Color.objects.order_by("pk").first()
        self.items = [Item.objects.create(profile=self.profile, original_image=f"f{k}.jpg", subcategory=sub[k],
                                          season_autumn=True, color=color, formality_min=1, formality_max=2)
                      for k in range(4)]
        self.pairs = [[self.items[0].pk, "top"], [self.items[1].pk, "bottom"], [self.items[2].pk, "shoes"]]
        self.pk_of = {f"k{i.pk}": i.pk for i in self.items}
        self.current = ctx(t_min=4, t_max=9, rain=True)

    def payload(self, day="2026-11-20", items=None, **kw):
        base = {"u": self.profile.pk, "day": day, "event": "walk", "venue_key": "outdoor", "formality": 1,
                "t_min": 4, "t_max": 9, "rain": True, "snow": None, "strategy": "C", "position": 1, "rank": 1,
                "logit": 1.0, "items": items or self.pairs}
        base.update(kw)
        return base

    def save(self, payload, **scores):
        return ratings.save_from_card(self.profile, payload, {k: str(v) for k, v in scores.items()})[0]

    def category(self, current=None, profile=None):
        candidate = SimpleNamespace(items=[SimpleNamespace(id=f"k{pk}") for pk, _ in self.pairs],
                                    roles=[r for _, r in self.pairs])
        built = fb.build(profile or self.profile, current or self.current, CUTS, self.pk_of)
        return built.category_of(candidate)

    def test_queries_and_own_ratings_only(self):
        self.save(self.payload(), overall=2)
        with self.assertNumQueries(2):
            built = fb.build(self.profile, self.current, CUTS, self.pk_of)
        self.assertEqual(built.ratings, 1)
        from outfits.services.ranking import RankingInputs, select_recommendations
        scored = [SimpleNamespace(candidate=SimpleNamespace(items=[SimpleNamespace(id=f"k{pk}", code="x")
                                                                   for pk, _ in self.pairs],
                                                            roles=[r for _, r in self.pairs]), logit=1.0)]
        inp = RankingInputs(ctx=SimpleNamespace(t_low=4, t_high=9, event="walk", rain=True, snow=False),
                            venue_key="outdoor", reference={}, rank_cfg={}, class_cuts=CUTS, feedback=built)
        with self.assertNumQueries(0):
            select_recommendations(scored, inp, 8, 2)
        # оцінка іншого користувача з тими самими id речей і контекстом не читається
        foreign = OutfitRating.objects.create(profile=self.other.profile, identity_key="x" * 64, day=date(2026, 11, 20),
                                              event="walk", venue_key="outdoor", formality=1, t_min=4, t_max=9,
                                              rain=True, rank=1, model_logit=0.0, overall=1, look=1)
        OutfitRatingItem.objects.bulk_create([OutfitRatingItem(rating=foreign, ordinal=k, item=None, item_ref=pk,
                                                               role=role, subcategory_name="x")
                                              for k, (pk, role) in enumerate(self.pairs)])
        OutfitRating.objects.filter(profile=self.profile).delete()
        self.assertEqual(fb.build(self.profile, self.current, CUTS, self.pk_of).ratings, 0)
        self.assertEqual(self.category(), fb.NEUTRAL)
        self.assertEqual(self.category(profile=self.other.profile), fb.NEGATIVE)   # для власника - діє

    def test_edit_clear_new_record_and_delete(self):
        elsewhere = ctx(event="study", venue="indoor_commute", t_min=4, t_max=9)    # діє лише «поєднання»
        first = self.save(self.payload(), overall=3, look=1)
        self.assertEqual(self.category(), fb.NEGATIVE)
        self.assertEqual(self.category(elsewhere), fb.NEGATIVE)
        # редагування з очищенням поля прибирає сигнал цього запису
        ratings.update_scores(first, {"overall": "4", "look": ""})
        self.assertEqual(self.category(elsewhere), fb.NEUTRAL)
        self.assertEqual(self.category(), fb.POSITIVE)
        # повторне збереження тієї самої картки - це те саме поле того самого запису
        self.save(self.payload(), overall=3, look=1)
        self.assertEqual(OutfitRating.objects.count(), 1)
        self.assertEqual(self.category(elsewhere), fb.NEGATIVE)
        # новий запис того самого складу (інший день) без «поєднання» не скасовує старе значення
        second = self.save(self.payload(day="2026-11-21", t_min=5, t_max=8), overall=4)
        self.assertEqual(OutfitRating.objects.count(), 2)
        self.assertEqual(self.category(elsewhere), fb.NEGATIVE)
        # новіше заповнене значення (4) заміщує старе 1
        ratings.update_scores(second, {"overall": "4", "look": "4"})
        self.assertEqual(self.category(elsewhere), fb.NEUTRAL)
        # видалений запис не використовується: знову діє старіший окремий запис
        second.delete()
        self.assertEqual(self.category(elsewhere), fb.NEGATIVE)

    def test_limitation_clearing_one_record_keeps_other_separate_record(self):
        """Свідоме обмеження: очищення поля в одному записі не скасовує те саме поле іншого окремого запису."""
        elsewhere = ctx(event="study", venue="indoor_commute", t_min=4, t_max=9)
        self.save(self.payload(), overall=3, look=1)
        newer = self.save(self.payload(day="2026-11-21"), overall=3, look=1)
        ratings.update_scores(newer, {"overall": "3", "look": ""})
        self.assertEqual(self.category(elsewhere), fb.NEGATIVE)

    def test_deleted_item_keeps_record_but_cannot_match_new_candidates(self):
        self.save(self.payload(), overall=2)
        self.items[0].delete()
        self.assertEqual(OutfitRatingItem.objects.filter(item__isnull=True).count(), 1)
        self.assertEqual(fb.build(self.profile, self.current, CUTS, self.pk_of).ratings, 1)


TMP_MEDIA = tempfile.mkdtemp(prefix="feedback-test-media-")


@unittest.skipUnless(MODEL_READY, "потрібні torch і model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA)
class FeedbackPipelineTests(TestCase):
    """Справжній конвеєр сторінки «Образи»: генератор, правила й модель C ті самі, змінюється лише порядок."""
    PARAMS = {"event": "walk", "day": "2026-10-20", "t_min": "8", "t_max": "14"}

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA, ignore_errors=True)

    def setUp(self):
        call_command("load_reference_data", stdout=io.StringIO())
        call_command("ensure_jewellery_subcategories", stdout=io.StringIO())
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        make_export(tmp / "export")
        self.user = get_user_model().objects.create_user(email="polyvore@shafolad.local", password="S3cure-pass-123")
        call_command("import_polyvore_wardrobe", source=str(tmp / "export"), stdout=io.StringIO())
        self.profile = self.user.profile
        self.client.force_login(self.user)
        from outfits.services.recommendation import RecommendationRequest
        self.request = RecommendationRequest(event="walk", day=date(2026, 10, 20), t_min=8, t_max=14)

    def run_rec(self, use_feedback=None, capture=None):
        from outfits.services.recommendation import MODE_LEXICOGRAPHIC, run
        return run(self.profile, self.request, mode=MODE_LEXICOGRAPHIC, use_feedback=use_feedback, capture=capture)

    @staticmethod
    def sig(result):
        return [(tuple(sorted((p.item.pk, p.role) for p in o.items)), o.keys["stream"]) for o in result.outfits]

    @staticmethod
    def main(outfit):
        """Основний склад (без аксесуарів) - так само, як підпис зворотного зв'язку."""
        return tuple(sorted((p.item.pk, p.role) for p in outfit.items if p.role != "accessory"))

    @staticmethod
    def stream(result, code):
        return [tuple(sorted((p.item.pk, p.role) for p in o.items)) for o in result.outfits if o.keys["stream"] == code]

    def rate_card(self, index, **scores):
        page = self.client.get(reverse("outfits:recommendations"), self.PARAMS)
        outfit = page.context["result"].outfits[index]
        data = {"token": outfit.rating_token, **{k: str(v) for k, v in scores.items()}}
        r = self.client.post(reverse("outfits:rating_save"), data, HTTP_X_REQUESTED_WITH="fetch")
        self.assertTrue(r.json()["ok"])
        return outfit

    def test_without_ratings_and_disabled_identical(self):
        a, b, c = self.run_rec(), self.run_rec(use_feedback=True), self.run_rec(use_feedback=False)
        self.assertTrue(a.outfits)
        self.assertEqual(self.sig(a), self.sig(b))
        self.assertEqual(self.sig(a), self.sig(c))
        self.assertEqual([o.keys for o in a.outfits], [o.keys for o in c.outfits])
        self.assertFalse(a.personal_signals["ratings"])
        self.rate_card(0, overall=1)
        self.assertEqual(self.sig(self.run_rec(use_feedback=False)), self.sig(c))     # вимкнено - як раніше
        from outfits.services import ranking
        cfg = dict(ranking.load_ranking_config(), rating_feedback={"enabled": False})
        with mock.patch.object(ranking, "load_ranking_config", return_value=cfg):
            self.assertEqual(self.sig(self.run_rec()), self.sig(c))                   # перемикач у конфігурації
        self.assertNotEqual(self.sig(self.run_rec()), self.sig(c))                    # увімкнено - порядок інший

    def test_negative_moves_first_outfit_down_logits_and_candidates_unchanged(self):
        before_capture, after_capture = [], []
        self.run_rec(capture=before_capture)
        first = self.rate_card(0, overall=3, look=1)
        self.assertEqual(first.keys["stream"], "C")
        after = self.run_rec(capture=after_capture)
        self.assertEqual(sorted(before_capture), sorted(after_capture))               # ті самі кандидати й логіти
        self.assertTrue(after.personal_signals["ratings"])
        self.assertNotEqual(self.main(after.outfits[0]), self.main(first))
        for o in after.outfits:                                                       # і жоден варіант з аксесуаром
            if self.main(o) == self.main(first):
                self.assertEqual(o.keys["feedback"], fb.NEGATIVE)
                self.assertGreater(after.outfits.index(o), 0)
        # сторінка: перша картка вже з іншим основним складом
        page = self.client.get(reverse("outfits:recommendations"), self.PARAMS)
        self.assertNotEqual(self.main(page.context["result"].outfits[0]), self.main(first))

    def test_positive_changes_only_p(self):
        weather = lambda o: (o.keys["weather"], o.keys["precipitation"], o.keys["open_shoes"],   # noqa: E731
                             o.keys["warm_on_warm"])
        before = self.run_rec()
        p_outfits = [(k, o) for k, o in enumerate(before.outfits) if o.keys["stream"] == "P"]
        index, target = p_outfits[-1]
        self.rate_card(index, overall=5)
        after = self.run_rec()
        self.assertEqual(self.sig(after)[0], self.sig(before)[0])                     # перший образ C - той самий
        first_p = next(o for o in after.outfits if o.keys["stream"] == "P")
        if self.main(first_p) != self.main(target):
            self.assertLess(weather(first_p), weather(target))                        # вище лише за погодою
        else:
            self.assertEqual(first_p.keys["feedback"], fb.POSITIVE)
        for o in after.outfits:
            if o.keys["stream"] == "C":
                self.assertNotEqual(o.keys["feedback"], fb.NEGATIVE)
        self.assertTrue(any(o.keys["feedback"] == fb.POSITIVE for o in after.outfits))

    def test_calendar_and_rules_not_affected(self):
        from outfits.services import day_outfits, ranking
        from outfits.services.day_outfits import GroupEvent
        group = lambda: day_outfits.run_group(self.profile, [GroupEvent(self.request, "x")])   # noqa: E731
        # календар без персоналізації: перемикач calendar вимикається явно, незалежно від робочого ranking.json
        cfg = ranking.load_ranking_config()
        disabled = dict(cfg, rating_feedback=dict(cfg["rating_feedback"], calendar=False))
        with mock.patch.object(ranking, "load_ranking_config", return_value=disabled):
            before = group()
            self.rate_card(0, overall=1, look=1)
            after = group()
        sig = lambda r: [(tuple(sorted(p.item.pk for p in o.items)), o.keys.get("stream")) for o in r.outfits]  # noqa
        self.assertEqual(sig(before), sig(after))
        self.assertTrue(all("feedback" not in o.keys for o in after.outfits))
        # контекстні правила й генератор: той самий набір кандидатів і логітів з увімкненим і вимкненим відгуком
        on, off = [], []
        self.run_rec(use_feedback=True, capture=on)
        self.run_rec(use_feedback=False, capture=off)
        self.assertEqual(sorted(on), sorted(off))


class IsolationTests(SimpleTestCase):
    """Капсули не отримують зворотного зв'язку. Календар (day_outfits) - лише через власний перемикач
    rating_feedback.calendar або use_feedback (outfits/tests_day_feedback.py) і не використовує ключі потоків сторінки
    «Образи» напряму."""

    def test_sources(self):
        import inspect
        from capsules.engine import problem
        from outfits.services import day_outfits, ranking, recommendation
        source = inspect.getsource(problem)
        self.assertNotIn("feedback", source)
        self.assertNotIn("sort_key(", source.replace("sort_key_fn", ""))
        source = inspect.getsource(day_outfits)
        self.assertNotIn("sort_key(", source.replace("sort_key_fn", ""))
        self.assertNotIn("OutfitRating", source)
        self.assertIn('.get("calendar", False)', inspect.getsource(day_outfits.feedback_enabled))
        self.assertIn("if use_feedback if use_feedback is not None else feedback_enabled(", inspect.getsource(day_outfits.run_group))
        self.assertNotIn("OutfitRating", inspect.getsource(ranking))
        self.assertNotIn("OutfitRating", inspect.getsource(recommendation))
        self.assertIn("fb.build(", inspect.getsource(recommendation._rating_feedback))
        from outfits.services.ranking import RankingInputs
        self.assertIsNone(RankingInputs(ctx=None, venue_key="", reference={}, rank_cfg={}, class_cuts={}).feedback)
