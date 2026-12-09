"""Тестування оцінювання капсул: прив'язка оцінки до результату, оцінювання до та після збереження,
оновлення без дублікатів, збереження знімка після видалення речі чи капсули, статистика без урахування
пропущених оцінок, ізоляція даних користувачів, перевірка шаблонів і скриптів.

Алгоритм формування капсул не запускається: підготовлена чернетка результату записується безпосередньо в сесію.
"""
import copy
import io
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from . import ratings
from .models import Capsule, CapsuleRating, CapsuleRatingItem
from .storage import put_draft

User = get_user_model()


def make_items(profile, n=4):
    from wardrobe.models import Color, Item, Subcategory
    subs = list(Subcategory.objects.order_by("pk")[:n])
    color = Color.objects.order_by("pk").first()
    return [Item.objects.create(profile=profile, subcategory=s, season_autumn=True, color=color,
                                formality_min=1, formality_max=2) for s in subs]


def make_draft(items, *, outfits=2, t_min=0.0, t_max=8.0, roles=("top", "bottom", "shoes", "outer")):
    parts = [{"pk": it.pk, "role": role, "removable": role == "outer"} for it, role in zip(items, roles)]
    needs = [{"day": None, "group": g, "season": "autumn", "condition": "0…8 °C", "event": "walk", "venue": "",
              "venue_key": "outdoor", "formality": None, "t_min": t_min, "t_max": t_max, "covered": True,
              "reason": "", "logit": 1.5, "parts": parts} for g in range(outfits)]
    params = {"version": 3, "kind": "travel", "travel_variant": "city", "outfits": outfits, "dressy": False,
              "dressy_event": "", "dressy_outfits": 0, "weather_mode": "manual", "season": "autumn",
              "manual_conditions": [{"t_min": t_min, "t_max": t_max}], "max_items": None, "excluded": "",
              "start": None, "days": None,
              "result": {"kind_label": "Подорож: місто", "fully_covered": True, "target": 3,
                         "requirements": [{"label": "Різних образів", "kind": "count", "required": outfits,
                                           "achieved": outfits},
                                          {"label": "Погода", "kind": "weather", "required": 1, "achieved": 1}],
                         "outfits": [{"groups": [0], "missing_conditions": [], "summary": [], "contexts": [["walk"]],
                                      "variant_summaries": [[]], "variant_lines": [[{"who": "Прогулянка",
                                                                                     "weather": ""}]],
                                      "variant_details": [False]} for _ in range(outfits)]}}
    draft = {"title": "Подорож: місто, осінь", "scenario": "city", "purpose": "travel", "season": "autumn",
             "date_from": None, "date_to": None, "location_name": "", "weather_mode": "manual", "weather_note": "",
             "max_items": None, "params": params, "coverage": outfits + 1, "total_needs": outfits + 1, "notes": [],
             "items": [{"pk": it.pk, "acc": False} for it in items], "needs": needs}
    draft["params"]["result_key"] = ratings.draft_key(draft)          # як у конструкторі після формування
    return draft


class CapsuleRatingTests(TestCase):
    """Відбиток, оцінка до й після збереження, порожній і частковий результат, знімок, доступ, статистика."""

    def setUp(self):
        call_command("load_reference_data", stdout=io.StringIO())
        self.user = User.objects.create_user(email="crate@example.net", password="S3cure-pass-123")
        self.other = User.objects.create_user(email="crate-other@example.net", password="S3cure-pass-123")
        self.profile = self.user.profile
        self.items = make_items(self.profile)
        self.client.force_login(self.user)

    def put(self, draft):
        session = self.client.session
        token = put_draft(session, draft)
        session.save()
        return token

    def rate(self, data, ajax=True):
        headers = {"HTTP_X_REQUESTED_WITH": "fetch"} if ajax else {}
        return self.client.post(reverse("capsules:rating_save"), data, **headers)

    def save_capsule(self, token, **extra):
        r = self.client.post(reverse("capsules:save"), {"token": token, "title": "Моя капсула", "mode": "new", **extra})
        self.assertEqual(r.status_code, 302)
        return Capsule.objects.filter(profile=self.profile).order_by("-id").first()

    # ---------------------------------------------------------------- відбиток результату
    def test_key_depends_on_result_not_on_title_or_exclusions(self):
        a = make_draft(self.items)
        b = copy.deepcopy(a)
        b["title"], b["params"]["excluded"] = "Інша назва", "999"
        b["params"]["result"]["warnings"] = ["примітка"]
        self.assertEqual(ratings.draft_key(a), ratings.draft_key(b))
        self.assertNotEqual(ratings.draft_key(a), ratings.draft_key(make_draft(self.items[:3])))      # інший склад
        self.assertNotEqual(ratings.draft_key(a), ratings.draft_key(make_draft(self.items, t_min=5)))  # інша погода
        self.assertNotEqual(ratings.draft_key(a), ratings.draft_key(make_draft(self.items, outfits=3)))

    # ---------------------------------------------------------------- до збереження -> після збереження
    def test_rate_draft_then_save_shows_same_rating(self):
        token = self.put(make_draft(self.items))
        r = self.rate({"token": token, "overall": "4", "weather_fit": "5", "compactness": ""})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()["overall"], r.json()["weather_fit"], r.json()["compactness"]), (4, 5, None))
        rating = CapsuleRating.objects.get(profile=self.profile)
        self.assertIsNone(rating.capsule)
        self.assertEqual((rating.items_count, rating.outfits_count, rating.kits_count, rating.coverage,
                          rating.total_needs, rating.outfits_requested, rating.kind, rating.weather_mode),
                         (4, 2, 2, 3, 3, 2, "travel", "manual"))
        self.assertEqual(rating.lines.count(), 4)
        cap = self.save_capsule(token)
        rating.refresh_from_db()
        self.assertEqual(rating.capsule, cap)
        page = self.client.get(cap.get_absolute_url())
        self.assertContains(page, "Оцініть капсулу")
        self.assertContains(page, 'name="capsule" value="%d"' % cap.pk)
        self.assertContains(page, 'id="crate-overall-4" value="4" checked')
        self.assertContains(page, "Оновити оцінку")

    def test_repeat_rating_updates_without_duplicates(self):
        token = self.put(make_draft(self.items))
        self.rate({"token": token, "overall": "2"})
        r = self.rate({"token": token, "overall": "5", "sufficiency": "3"})
        self.assertEqual(r.json()["message"], "Оцінку оновлено.")
        self.assertEqual(CapsuleRating.objects.count(), 1)
        self.assertEqual(CapsuleRatingItem.objects.count(), 4)
        # той самий результат, сформований ще раз (нова чернетка), - та сама оцінка
        token2 = self.put(make_draft(self.items))
        self.rate({"token": token2, "overall": "4"})
        self.assertEqual(CapsuleRating.objects.get().overall, 4)

    # ---------------------------------------------------------------- порожній і частковий результат
    def test_empty_capsule_is_not_rated(self):
        empty = make_draft([], outfits=0)
        empty["params"]["result"]["fully_covered"] = False
        token = self.put(empty)
        r = self.rate({"token": token, "overall": "4"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["message"], ratings.EMPTY_CAPSULE)            # причина - немає образів
        self.assertNotIn("вже немає у вашому гардеробі", r.json()["message"])
        self.assertFalse(CapsuleRating.objects.exists())
        cap = self.save_capsule(token)                                          # збережена порожня капсула
        self.assertIsNotNone(cap)
        page = self.client.get(cap.get_absolute_url())
        self.assertNotContains(page, "data-capsule-rating")
        self.assertNotContains(page, "Оцініть капсулу")
        self.assertNotContains(page, "capsule-ai-eval")
        r = self.rate({"capsule": str(cap.pk), "overall": "4"})
        self.assertEqual((r.status_code, r.json()["message"]), (400, ratings.EMPTY_CAPSULE))
        self.assertFalse(CapsuleRating.objects.exists())

    def test_partial_capsule_with_one_outfit_is_rated(self):
        partial = make_draft(self.items, outfits=1)
        partial["params"]["result"]["fully_covered"] = False
        partial["params"]["result"]["requirements"][0].update(required=3, achieved=1)
        partial["params"]["result_key"] = ratings.draft_key(partial)
        token = self.put(partial)
        r = self.rate({"token": token, "overall": "3"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(CapsuleRating.objects.get().outfits_count, 1)
        cap = self.save_capsule(token)
        page = self.client.get(cap.get_absolute_url())
        self.assertContains(page, "Оцініть капсулу")
        self.assertContains(page, "Оновити оцінку")

    def test_new_result_after_reform_is_not_rated(self):
        token = self.put(make_draft(self.items))
        self.rate({"token": token, "overall": "5"})
        cap = self.save_capsule(token)
        # повторне формування з іншим складом і заміна збереженої капсули
        token2 = self.put(make_draft(self.items[:3]))
        self.save_capsule(token2, mode="replace", replace_id=str(cap.pk))
        self.assertEqual(Capsule.objects.count(), 1)
        old = CapsuleRating.objects.get()
        self.assertIsNone(old.capsule)                                   # стара оцінка не переноситься
        page = self.client.get(cap.get_absolute_url())
        self.assertContains(page, "Зберегти оцінку")
        self.assertNotContains(page, " checked required")
        r = self.rate({"capsule": str(cap.pk), "overall": "3"})
        self.assertEqual(r.json()["message"], "Оцінку збережено.")
        self.assertEqual(CapsuleRating.objects.count(), 2)
        self.assertEqual(CapsuleRating.objects.get(capsule=cap).items_count, 3)

    def test_saved_capsule_without_key_can_be_rated(self):
        token = self.put(make_draft(self.items))
        cap = self.save_capsule(token)
        cap.params.pop("result_key")                                     # капсула без result_key у params
        cap.save()
        r = self.rate({"capsule": str(cap.pk), "overall": "4"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(ratings.find(self.profile, ratings.capsule_key(cap)).capsule, cap)
        self.assertEqual(ratings.capsule_key(cap), ratings.capsule_key(Capsule.objects.get(pk=cap.pk)))

    def test_snapshot_survives_item_and_capsule_deletion(self):
        token = self.put(make_draft(self.items))
        self.rate({"token": token, "overall": "4"})
        name = self.items[0].subcategory.name
        self.items[0].delete()
        line = CapsuleRatingItem.objects.get(ordinal=0)
        self.assertIsNone(line.item)
        self.assertEqual(line.subcategory_name, name)
        token2 = self.put(make_draft(self.items[1:]))
        self.rate({"token": token2, "overall": "3"})
        cap = self.save_capsule(token2)
        cap.delete()
        self.assertEqual(CapsuleRating.objects.count(), 2)
        self.assertEqual(CapsuleRating.objects.filter(capsule__isnull=True).count(), 2)
        page = self.client.get(reverse("capsules:rating_list"))
        self.assertContains(page, "річ видалено")

    # ---------------------------------------------------------------- перевірка введення й доступ
    def test_validation(self):
        token = self.put(make_draft(self.items))
        for bad in ({"overall": ""}, {"overall": "6"}, {"overall": "0"}, {"overall": "a"},
                    {"overall": "3", "weather_fit": "7"}):
            r = self.rate({"token": token, **bad})
            self.assertEqual(r.status_code, 400, bad)
        self.assertEqual(self.rate({"token": "missing", "overall": "3"}).status_code, 400)
        self.assertFalse(CapsuleRating.objects.exists())
        r = self.rate({"token": token, "overall": "3"}, ajax=False)           # без скрипту - перехід до списку
        self.assertRedirects(r, reverse("capsules:rating_list"))

    def test_owner_only(self):
        token = self.put(make_draft(self.items))
        cap = self.save_capsule(token)
        self.rate({"capsule": str(cap.pk), "overall": "4"})
        rating = CapsuleRating.objects.get()
        self.client.force_login(self.other)
        self.assertEqual(self.rate({"capsule": str(cap.pk), "overall": "1"}).status_code, 404)
        self.assertEqual(self.client.post(reverse("capsules:rating_edit", args=[rating.pk]), {"overall": "1"}).status_code, 404)
        self.assertEqual(self.client.post(reverse("capsules:rating_delete", args=[rating.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("capsules:rating_list")).context["stats"]["total"], 0)
        self.assertEqual(CapsuleRating.objects.get().overall, 4)

    def test_edit_and_delete_from_list(self):
        token = self.put(make_draft(self.items))
        cap = self.save_capsule(token)
        self.rate({"capsule": str(cap.pk), "overall": "4", "combinability": "2"})
        rating = CapsuleRating.objects.get()
        r = self.client.post(reverse("capsules:rating_edit", args=[rating.pk]), {"overall": "5", "combinability": ""})
        self.assertRedirects(r, reverse("capsules:rating_list"))
        rating.refresh_from_db()
        self.assertEqual((rating.overall, rating.combinability), (5, None))
        self.client.post(reverse("capsules:rating_delete", args=[rating.pk]))
        self.assertFalse(CapsuleRating.objects.exists())
        self.assertTrue(Capsule.objects.filter(pk=cap.pk).exists())

    # ---------------------------------------------------------------- статистика
    def test_statistics_skip_missing_scales(self):
        for n, data in enumerate(({"overall": "5", "weather_fit": "4"}, {"overall": "3"},
                                  {"overall": "4", "weather_fit": "2", "compactness": "5"})):
            token = self.put(make_draft(self.items[: 4 - n % 2], t_min=float(n)))
            self.assertEqual(self.rate({"token": token, **data}).status_code, 200)
        stats = ratings.statistics(self.profile)
        by = {c["name"]: c for c in stats["criteria"]}
        self.assertEqual((stats["total"], by["overall"]["n"], by["overall"]["avg"]), (3, 3, 4.0))
        self.assertEqual((by["weather_fit"]["n"], by["weather_fit"]["avg"]), (2, 3.0))   # пропуск - не 0
        self.assertEqual((by["compactness"]["n"], by["compactness"]["avg"]), (1, 5.0))
        self.assertEqual((by["sufficiency"]["n"], by["sufficiency"]["avg"]), (0, None))
        self.assertEqual(stats["high"], 2)
        page = self.client.get(reverse("capsules:rating_list"))
        self.assertContains(page, "Оцінено результатів: 3")
        self.assertContains(page, "Пропущені необов'язкові шкали не враховуються в середньому")
        self.assertContains(page, "2 відповіді")                         # кількість відповідей біля критерію

    def test_links_to_rated_capsules(self):
        self.assertContains(self.client.get(reverse("capsules:list")), reverse("capsules:rating_list"))
        self.assertContains(self.client.get(reverse("capsules:builder")), reverse("capsules:rating_list"))
        self.assertContains(self.client.get(reverse("capsules:rating_list")), "Оцінок ще немає")


class RatingTemplatesTests(SimpleTestCase):
    """Шаблон форми оцінки: шість шкал, без коментаря, «не оцінювати» лише для необов'язкових."""

    def read(self, rel):
        return (Path(settings.BASE_DIR) / rel).read_text(encoding="utf-8")

    def test_six_scales_no_comment(self):
        self.assertEqual([s[0] for s in ratings.SCALES],
                         ["overall", "weather_fit", "purpose_fit", "combinability", "compactness", "sufficiency"])
        form = self.read("capsules/templates/capsules/_rating_form.html")
        self.assertNotIn("textarea", form)
        self.assertNotIn('name="comment"', form)
        self.assertNotIn("comment", [f.name for f in CapsuleRating._meta.get_fields()])
        self.assertIn('{% if not s.required %}', form)                       # «не оцінювати» лише для необов'язкових


class FormDefaultsScriptTests(SimpleTestCase):
    """Кількість днів не змінює кількість образів; типові значення варіанта не перезаписують змінені поля."""

    def test_days_do_not_change_outfits(self):
        js = (Path(settings.BASE_DIR) / "capsules/static/capsules/capsules_v3.js").read_text(encoding="utf-8")
        self.assertNotIn("suggestFromDays", js)
        self.assertNotIn("Math.min(10, Math.max(3, days))", js)
        self.assertIn("q('[name=\"days\"]').addEventListener(\"change\", sync);", js)
        apply = js[js.index("function applyDefaults()"):js.index("function markTouchedFromValues()")]
        self.assertIn("if (touched[name]) return;", apply)
        self.assertIn("if (e.isTrusted) touched[pair[0]] = true;", js)
