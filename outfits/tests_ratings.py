"""Оцінювання образів: стабільний ключ ідентичності, підписані дані картки, збереження й оновлення, історичний склад,
одночасне збереження, права доступу, статистика; вплив оцінок на порядок - лише через feedback.py
(докладно - tests_feedback.py).
"""
import io
import shutil
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from outfits import ratings
from outfits.models import OutfitRating, OutfitRatingItem
from outfits.ratings import RatingError, identity_key, normalize
from outfits.tests import MODEL_READY, make_export

BASE = {"day": "2026-11-20", "event": "walk", "venue_key": "outdoor", "formality": 1, "t_min": 4, "t_max": 9,
        "rain": True, "snow": None, "strategy": "C", "items": [[10, "top"], [11, "bottom"], [12, "shoes"]]}


class IdentityKeyTests(SimpleTestCase):
    """Ключ ідентичності: нормалізація даних і відмінність для інших умов, стратегії чи складу."""

    def test_same_data_in_different_text_gives_same_key(self):
        key = identity_key(BASE)
        variants = [
            dict(BASE, day=date(2026, 11, 20)),
            dict(BASE, t_min="4.0", t_max=" 9 "),
            dict(BASE, t_min=4.04, t_max=8.96),                         # округлення до 0,1 °C
            dict(BASE, formality="1"),
            dict(BASE, rain="true", snow=""),
            dict(BASE, strategy=" c "),
            dict(BASE, items=[["12", "shoes"], [10, "top "], [11, "bottom"], [10, "top"]]),
            dict(BASE, position=3, rank=5, logit=1.23, u=99),           # не входять до ключа
            dict(BASE, venue_key=" outdoor "),
        ]
        for v in variants:
            self.assertEqual(identity_key(v), key, v)
        zero = dict(BASE, t_min=-0.0, t_max=0)
        self.assertEqual(identity_key(zero), identity_key(dict(BASE, t_min=0, t_max="0.0")))
        none = dict(BASE, t_min=None, t_max=None, formality=None, rain=None)
        self.assertEqual(identity_key(none), identity_key(dict(BASE, t_min="", t_max="", formality="", rain="")))

    def test_different_context_strategy_or_composition_gives_new_key(self):
        key = identity_key(BASE)
        for change in ({"strategy": "P"}, {"strategy": ""}, {"t_min": 5}, {"day": "2026-11-21"}, {"rain": False},
                       {"event": "work"}, {"items": [[10, "top"], [11, "bottom"], [13, "shoes"]]},
                       {"items": [[10, "mid"], [11, "bottom"], [12, "shoes"]]}):
            self.assertNotEqual(identity_key(dict(BASE, **change)), key, change)

    def test_invalid_payload(self):
        with self.assertRaises(RatingError):
            normalize(dict(BASE, strategy="X"))
        with self.assertRaises(RatingError):
            normalize(dict(BASE, t_min="nan"))
        with self.assertRaises(RatingError):
            normalize({"event": "walk"})


class RatingStoreTests(TestCase):
    """Збереження, оновлення, перевірка підпису й власника, історичний склад і статистика."""

    def setUp(self):
        from wardrobe.models import Color, Subcategory, Item
        call_command("load_reference_data", stdout=io.StringIO())
        User = get_user_model()
        self.user = User.objects.create_user(email="rate@example.net", password="S3cure-pass-123")
        self.other = User.objects.create_user(email="rate-other@example.net", password="S3cure-pass-123")
        self.profile = self.user.profile
        sub = Subcategory.objects.order_by("pk")
        color = Color.objects.order_by("pk").first()
        from wardrobe.models import ORIGIN_POLYVORE

        def make(profile, k, **kw):
            return Item.objects.create(profile=profile, original_image=f"x{k}.jpg", subcategory=sub[k],
                                       season_autumn=True, **kw)
        self.items = [make(self.profile, 0, color=color, formality_min=1, formality_max=2),
                      make(self.profile, 1, origin=ORIGIN_POLYVORE),          # без кольору: копія кольору порожня
                      make(self.profile, 2, color=color, formality_min=1, formality_max=2)]
        self.foreign = make(self.other.profile, 0, color=color, formality_min=1, formality_max=2)
        self.payload = dict(BASE, u=self.profile.pk, position=1, rank=1, logit=2.5,
                            items=[[self.items[0].pk, "top"], [self.items[1].pk, "bottom"], [self.items[2].pk, "shoes"]])
        self.client.force_login(self.user)

    def save(self, payload=None, **scores):
        data = {"overall": "4"}
        data.update(scores)
        return ratings.save_from_card(self.profile, payload or self.payload, data)

    def post(self, payload=None, **scores):
        data = {"token": ratings.sign(payload or self.payload), "overall": "4"}
        data.update(scores)
        return self.client.post(reverse("outfits:rating_save"), data, HTTP_X_REQUESTED_WITH="fetch")

    def test_create_stores_context_and_historical_composition(self):
        rating, created = self.save(occasion_fit="5")
        self.assertTrue(created)
        self.assertEqual((rating.strategy, rating.position, rating.rank, rating.model_logit), ("C", 1, 1, 2.5))
        self.assertEqual((rating.t_min, rating.t_max, rating.rain, rating.snow), (4.0, 9.0, True, None))
        self.assertEqual((rating.overall, rating.occasion_fit, rating.weather_fit, rating.look), (4, 5, None, None))
        lines = list(rating.lines.all())
        self.assertEqual([(l.item_ref, l.role) for l in lines],
                         [(self.items[0].pk, "top"), (self.items[1].pk, "bottom"), (self.items[2].pk, "shoes")])
        self.assertEqual(lines[0].subcategory_name, self.items[0].subcategory.name)
        self.assertEqual(lines[0].color_name, self.items[0].color.name)
        self.assertEqual(lines[1].color_name, "")

    def test_repeat_and_reload_update_same_record_without_changing_history(self):
        first, _ = self.save()
        again = dict(self.payload, position=4, rank=7, logit=-1.0, t_min="4.0",
                     items=list(reversed(self.payload["items"])))                  # нова сторінка, той самий образ
        second, created = self.save(again, overall="2", look="3")
        self.assertFalse(created)
        self.assertEqual(second.pk, first.pk)
        self.assertEqual(OutfitRating.objects.count(), 1)
        self.assertEqual(OutfitRatingItem.objects.count(), 3)
        second.refresh_from_db()
        self.assertEqual((second.overall, second.look), (2, 3))
        self.assertEqual((second.position, second.rank, second.model_logit), (1, 1, 2.5))
        other_strategy, created = self.save(dict(self.payload, strategy="P"))
        self.assertTrue(created)
        self.assertEqual(OutfitRating.objects.count(), 2)

    def test_scores_validation(self):
        with self.assertRaises(RatingError):
            ratings.save_from_card(self.profile, self.payload, {})
        for bad in ("0", "6", "x"):
            with self.assertRaises(RatingError):
                self.save(overall=bad)
        no_temp = dict(self.payload, t_min=None, t_max=None)
        with self.assertRaises(RatingError):
            self.save(no_temp, weather_fit="4")
        rating, _ = self.save(no_temp, occasion_fit="3")
        self.assertIsNone(rating.weather_fit)
        with self.assertRaises(IntegrityError), transaction.atomic():               # перевірка й у базі даних
            OutfitRating.objects.filter(pk=rating.pk).update(weather_fit=3)

    def test_creation_requires_existing_own_items(self):
        foreign = dict(self.payload, items=self.payload["items"][:2] + [[self.foreign.pk, "shoes"]])
        with self.assertRaises(RatingError):
            self.save(foreign)
        gone = self.items[2]
        gone.delete()
        with self.assertRaises(RatingError):
            self.save()
        self.assertEqual(OutfitRating.objects.count(), 0)

    def test_item_deletion_keeps_history_and_editing_still_works(self):
        rating, _ = self.save()
        victim = self.items[1]
        ref, name = victim.pk, victim.subcategory.name
        victim.delete()                                                             # оцінка не блокує видалення
        line = rating.lines.get(ordinal=1)
        self.assertIsNone(line.item)
        self.assertEqual((line.item_ref, line.subcategory_name, line.role), (ref, name, "bottom"))
        r = self.client.post(reverse("outfits:rating_edit", args=[rating.pk]), {"overall": "2", "weather_fit": "5"})
        self.assertRedirects(r, reverse("outfits:rating_list"))
        rating.refresh_from_db()
        self.assertEqual((rating.overall, rating.weather_fit), (2, 5))
        self.assertEqual(rating.lines.count(), 3)
        page = self.client.get(reverse("outfits:rating_list"))
        self.assertContains(page, "річ видалено з гардероба")
        # Оновлення з картки (той самий ключ) теж працює, хоча речі вже немає: склад не перевіряється повторно.
        updated, created = self.save(overall="5")
        self.assertFalse(created)
        self.assertEqual(updated.pk, rating.pk)

    def test_concurrent_insert_is_turned_into_update(self):
        """Інший запит устиг створити запис між перевіркою й вставкою: вставка порушує унікальність, і збереження
        повторюється як оновлення - без дубліката й без помилки сервера."""
        existing, _ = self.save(overall="3")
        real_find = ratings._find
        calls = []

        def racing(profile, key):
            calls.append(key)
            return None if len(calls) == 1 else real_find(profile, key)
        with mock.patch.object(ratings, "_find", side_effect=racing):
            rating, created = self.save(overall="5")
        self.assertFalse(created)
        self.assertEqual(rating.pk, existing.pk)
        self.assertEqual(OutfitRating.objects.count(), 1)
        rating.refresh_from_db()
        self.assertEqual(rating.overall, 5)
        self.assertEqual(len(calls), 2)

    def test_signed_token_checks(self):
        r = self.post()
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["created"])
        r = self.post()
        self.assertFalse(r.json()["created"])
        token = ratings.sign(self.payload)
        bad = self.client.post(reverse("outfits:rating_save"), {"token": token[:-2] + "xx", "overall": "4"})
        self.assertEqual(bad.status_code, 400)
        forged = self.client.post(reverse("outfits:rating_save"),
                                  {"token": ratings.sign(dict(self.payload, u=self.other.profile.pk)), "overall": "4"})
        self.assertEqual(forged.status_code, 400)
        with mock.patch.object(ratings, "MAX_AGE", -1):
            self.assertEqual(self.post().status_code, 400)
        self.assertEqual(OutfitRating.objects.count(), 1)
        self.client.logout()
        self.assertNotEqual(self.post().status_code, 200)

    def test_owner_only_edit_and_delete(self):
        rating, _ = self.save()
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(reverse("outfits:rating_edit", args=[rating.pk]), {"overall": "1"}).status_code, 404)
        self.assertEqual(self.client.post(reverse("outfits:rating_delete", args=[rating.pk])).status_code, 404)
        self.client.force_login(self.user)
        r = self.client.post(reverse("outfits:rating_delete", args=[rating.pk]), HTTP_X_REQUESTED_WITH="fetch")
        self.assertEqual(r.json(), {"ok": True})
        self.assertEqual((OutfitRating.objects.count(), OutfitRatingItem.objects.count()), (0, 0))
        self.assertEqual(self.client.get(reverse("outfits:rating_delete", args=[1])).status_code, 405)

    def test_statistics_count_saved_ratings_only(self):
        for k, (strategy, overall) in enumerate((("C", 5), ("C", 3), ("P", 4), ("", 1))):
            payload = dict(self.payload, strategy=strategy, day=f"2026-11-{10 + k}")
            self.save(payload, overall=str(overall), look="4" if k == 0 else "")
        self.save(dict(self.payload, strategy="C", day="2026-11-10"), overall="5", look="4")   # повтор - не новий запис
        s = ratings.statistics(self.profile)
        self.assertEqual(s["total"], 4)
        self.assertAlmostEqual(s["overall_avg"], 13 / 4)
        self.assertEqual((s["high"], s["high_share"]), (2, 0.5))
        self.assertEqual({k: n for k, n, _ in s["distribution"]}, {5: 1, 4: 1, 3: 1, 2: 0, 1: 1})
        self.assertEqual([(x["code"], x["n"], x["avg"]) for x in s["strategies"]], [("C", 2, 4.0), ("P", 1, 4.0), ("", 1, 1.0)])
        look = [c for c in s["criteria"] if c["name"] == "look"][0]
        self.assertEqual((look["n"], look["avg"]), (1, 4.0))
        page = self.client.get(reverse("outfits:rating_list"))
        self.assertContains(page, "Оцінено рекомендацій: 4")
        self.assertContains(page, "За добірками")

    def test_profile_deletion_removes_ratings(self):
        self.save()
        self.user.delete()
        self.assertEqual((OutfitRating.objects.count(), OutfitRatingItem.objects.count()), (0, 0))


TMP_MEDIA = tempfile.mkdtemp(prefix="ratings-test-media-")


@unittest.skipUnless(MODEL_READY, "потрібні torch і model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA)
class RatingPageTests(TestCase):
    """З моделлю C: оцінювання з картки на сторінці «Образи» і вплив оцінки лише через зворотний зв'язок."""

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
        self.client.force_login(self.user)

    def page(self):
        return self.client.get(reverse("outfits:recommendations"), self.PARAMS)

    def test_card_rating_roundtrip_and_feedback_scope(self):
        before = self.page()
        outfits = before.context["result"].outfits
        c_order = [sorted(p.item.pk for p in o.items) for o in outfits if o.keys.get("stream") == "C"]
        self.assertContains(before, "Оцінити образ")
        self.assertContains(before, 'id="rating-dialog"')
        first = outfits[0]
        r = self.client.post(reverse("outfits:rating_save"), {"token": first.rating_token, "overall": "5",
                                                              "weather_fit": "4"}, HTTP_X_REQUESTED_WITH="fetch")
        self.assertTrue(r.json()["ok"])
        rating = OutfitRating.objects.get()
        self.assertEqual((rating.strategy, rating.position, rating.rank), (first.keys["stream"], 1, first.rank))
        self.assertAlmostEqual(rating.model_logit, first.logit, places=4)
        self.assertEqual(rating.event, "walk")
        after = self.page()                                                        # нове завантаження сторінки
        # позитивна загальна оцінка діє лише на потік P: перший образ потоку C і його оцінка - ті самі
        self.assertEqual(sorted(p.item.pk for p in after.context["result"].outfits[0].items), c_order[0])
        self.assertEqual(after.context["result"].outfits[0].keys["feedback"], "positive")
        shown = after.context["result"].outfits[0]
        self.assertEqual(shown.rating.pk, rating.pk)                               # той самий образ - та сама оцінка
        self.assertContains(after, "Змінити оцінку")
        self.client.post(reverse("outfits:rating_save"), {"token": shown.rating_token, "overall": "3"})
        self.assertEqual(OutfitRating.objects.count(), 1)
        self.assertEqual(OutfitRating.objects.get().overall, 3)

    def test_ratings_reach_ranking_only_through_feedback(self):
        """Ранжування й конвеєр не читають оцінок напряму: лише outfits/feedback.py, і лише за перемикачем."""
        import inspect
        from outfits import feedback
        from outfits.services import ranking, recommendation
        for module in (ranking, recommendation):
            self.assertNotIn("OutfitRating", inspect.getsource(module))
        self.assertIn("OutfitRating", inspect.getsource(feedback.build))
        res_off = recommendation.run(self.user.profile, recommendation.RecommendationRequest(
            event="walk", day=date(2026, 10, 20), t_min=8, t_max=14), use_feedback=False)
        self.assertTrue(all("feedback" not in o.keys for o in res_off.outfits))


class ConcurrentSaveTests(TransactionTestCase):
    """Справжні одночасні запити (два потоки, окремі з'єднання з PostgreSQL): обидва не бачать запису, обидва
    вставляють; друга вставка чекає на першу, отримує порушення унікальності й повторюється як оновлення.
    serialized_rollback відновлює після тесту дані, створені міграціями (ролі, довідники)."""

    serialized_rollback = True

    def setUp(self):
        from wardrobe.models import Color, Item, Subcategory
        call_command("load_reference_data", stdout=io.StringIO())
        self.user = get_user_model().objects.create_user(email="race@example.net", password="S3cure-pass-123")
        sub, color = Subcategory.objects.order_by("pk")[0], Color.objects.order_by("pk").first()
        item = Item.objects.create(profile=self.user.profile, original_image="r.jpg", subcategory=sub,
                                   season_autumn=True, color=color, formality_min=1, formality_max=2)
        self.payload = dict(BASE, u=self.user.profile.pk, position=1, rank=1, logit=0.5, items=[[item.pk, "top"]])

    def test_two_simultaneous_saves_give_one_record(self):
        import threading
        from django.db import connection
        barrier = threading.Barrier(2, timeout=10)
        real_find = ratings._find
        first_round = {"n": 0}
        lock = threading.Lock()

        def find(profile, key):
            found = real_find(profile, key)
            with lock:
                first_round["n"] += 1
                wait = first_round["n"] <= 2
            if wait:
                barrier.wait()                       # обидва потоки вже перевірили: запису ще немає
            return found
        results, errors = [], []

        def worker(score):
            try:
                results.append(ratings.save_from_card(self.user.profile, self.payload, {"overall": score}))
            except Exception as exc:                 # noqa: BLE001
                errors.append(exc)
            finally:
                connection.close()
        with mock.patch.object(ratings, "_find", side_effect=find):
            threads = [threading.Thread(target=worker, args=(s,)) for s in ("2", "5")]
            for t in threads:
                t.start()
            for t in threads:
                t.join(20)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(created for _, created in results), [False, True])
        self.assertEqual(OutfitRating.objects.count(), 1)
        self.assertEqual(OutfitRatingItem.objects.count(), 1)
