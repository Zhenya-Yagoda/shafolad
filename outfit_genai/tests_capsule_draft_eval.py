"""Тестування оцінювання чернетки капсули засобами ШІ. Виклики client.evaluate підмінено.

Перевіряються підготовка чернетки без зміни БД і створення файлів, незмінність eval_key
після збереження за однакових вхідних даних, наявність власної оцінки та згоди користувача,
виконання запиту поза транзакцією підготовки, повторне використання готових відповідей.

Перевіряються прив'язка оцінок до збереженої капсули, зміна актуальності після зміни фотографій
або результату, обмеження доступу, унікальність записів, одночасні запити, оброблення помилок,
видалення та заміна капсули, атомарність збереження.

Окремо перевіряється повний процес формування обох видів капсул за всіх режимів погоди
за умови доступності моделі C.
"""
import io
import shutil
import tempfile
import threading
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.db.models.signals import post_delete, post_save, pre_save
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from capsules.models import Capsule, CapsuleItem, CapsuleNeed, CapsuleOutfitItem, CapsuleRating
from capsules.ratings import capsule_key, draft_key
from capsules.storage import CapsuleSaveError, put_draft, save_draft
from . import capsule_eval, client, conf
from .models import STATUS_DONE, STATUS_FAILED, STATUS_PENDING, CapsuleAIEvaluation
from . import tests_capsule_eval as base                  
from .tests_capsule_eval import TMP_MEDIA_CE, answer
from .tests_capsule_viz import make_capsule, make_item

User = get_user_model()
WRITE_SQL = ("INSERT", "UPDATE", "DELETE")


def draft_from(cap):
    """Формування чернетки капсули з тестових даних у форматі сесії конструктора (form_universal)."""
    needs = []
    for need in cap.needs.prefetch_related("parts"):
        needs.append({"day": need.day.isoformat() if need.day else None, "group": need.group, "season": need.season,
                      "condition": need.condition_label, "event": need.event, "venue": need.venue,
                      "venue_key": need.venue_key, "formality": need.formality, "t_min": need.t_min,
                      "t_max": need.t_max, "covered": need.covered, "reason": need.reason, "logit": need.logit,
                      "parts": [{"pk": p.item_id, "role": p.role, "removable": p.removable} for p in need.parts.all()]})
    draft = {"title": "Чернетка", "scenario": cap.scenario, "purpose": cap.purpose, "season": cap.season,
             "date_from": None, "date_to": None, "location_name": "", "weather_mode": cap.weather_mode,
             "weather_note": cap.weather_note, "max_items": cap.max_items, "params": dict(cap.params),
             "coverage": cap.coverage, "total_needs": cap.total_needs, "notes": list(cap.notes),
             "items": [{"pk": line.item_id, "acc": line.is_accessory} for line in cap.lines.all()], "needs": needs}
    draft["params"].pop("result_key", None)
    draft["params"]["result_key"] = draft_key(draft)
    return draft


class DraftEvalTests(base.CapsuleEvalTests):
    """Чернетка будується з капсули помічника, а сама капсула видаляється: до збереження її немає в БД."""
    locals().update({name: None for name in dir(base.CapsuleEvalTests) if name.startswith("test_")})

    def setUp(self):
        super().setUp()
        self.draft = draft_from(self.cap)
        self.key = self.draft["params"]["result_key"]
        self.cap.delete()
        self.token = self.put(self.draft)

    def put(self, draft):
        session = self.client.session
        token = put_draft(session, draft)
        session.save()
        return token

    def rate_draft(self, overall=3, token=None, **scores):
        data = {"token": token or self.token, "overall": str(overall), **{k: str(v) for k, v in scores.items()}}
        return self.client.post(reverse("capsules:rating_save"), data, HTTP_X_REQUESTED_WITH="fetch")

    def block(self, token=None):
        return self.client.get(reverse("outfit_genai:capsule_draft_eval_block"), {"token": token or self.token})

    def evaluate(self, token=None, ajax=True, **extra):
        data = {"token": token or self.token, "consent": "1", **extra}
        headers = {"HTTP_X_REQUESTED_WITH": "fetch"} if ajax else {}
        return self.client.post(reverse("outfit_genai:capsule_draft_evaluate"), data, **headers)

    def save(self, token=None, **extra):
        r = self.client.post(reverse("capsules:save"), {"token": token or self.token, "title": "Збережена",
                                                         "mode": "new", **extra})
        self.assertEqual(r.status_code, 302)
        return Capsule.objects.filter(profile=self.profile).order_by("-id").first()

    def target(self, draft=None):
        return capsule_eval.for_draft(self.profile, draft or self.draft, token=self.token)

    # ---------------------------------------------------------------- підготовка без запису в БД
    def test_draft_preparation_writes_nothing(self):
        counts = lambda: [m.objects.count() for m in (Capsule, CapsuleItem, CapsuleNeed, CapsuleOutfitItem,  # noqa
                                                      CapsuleRating, CapsuleAIEvaluation)]
        before, files_before = counts(), sorted(p.name for p in Path(TMP_MEDIA_CE).rglob("*") if p.is_file())
        signals = []
        receiver = lambda sender, **kw: signals.append(sender.__name__)      # noqa: E731
        for sig in (pre_save, post_save, post_delete):
            sig.connect(receiver, weak=False)
            self.addCleanup(sig.disconnect, receiver)
        depth = len(connection.atomic_blocks)
        with CaptureQueriesContext(connection) as queries:
            target = self.target()
            prep = capsule_eval.prepare(self.profile, target)
            capsule_eval.state(self.profile, target)
        self.assertEqual(len(connection.atomic_blocks), depth)                  # жодної відкритої транзакції
        writes = [q["sql"] for q in queries.captured_queries if q["sql"].lstrip().upper().startswith(WRITE_SQL)]
        self.assertEqual(writes, [])
        self.assertFalse(any("SAVEPOINT" in q["sql"].upper() for q in queries.captured_queries))
        self.assertEqual(signals, [])
        self.assertEqual(counts(), before)
        self.assertEqual(sorted(p.name for p in Path(TMP_MEDIA_CE).rglob("*") if p.is_file()), files_before)
        self.assertIsNone(target.capsule)
        self.assertIsNone(target.fields.pk)
        self.assertEqual(prep.result_key, self.key)
        self.api.assert_not_called()

    def test_eval_key_identical_before_and_after_saving(self):
        before = capsule_eval.prepare(self.profile, self.target())
        cap = save_draft(self.profile, self.draft, title="Інша назва")
        after = capsule_eval.prepare(self.profile, cap)
        self.assertEqual(capsule_key(cap), self.key)
        self.assertEqual(after.result_key, before.result_key)
        self.assertEqual(after.prompt, before.prompt)
        self.assertEqual(after.snapshot, before.snapshot)
        self.assertEqual(after.collage_png, before.collage_png)
        self.assertEqual(after.key, before.key)

    # ---------------------------------------------------------------- повний сценарій через HTTP
    def test_draft_flow_rate_evaluate_save_without_second_request(self):
        page = self.block()
        self.assertEqual(page["Cache-Control"], "no-store")
        self.assertContains(page, "data-cai-need-rating")
        self.assertContains(page, "Зберігати капсулу для цього не потрібно")
        self.assertNotContains(page, 'name="consent"')
        self.assertEqual(self.evaluate().status_code, 200)                      # без власної оцінки - відмова
        self.api.assert_not_called()
        self.assertEqual(self.rate_draft(overall=2, compactness=4).json()["ok"], True)
        page = self.block().content.decode()
        self.assertIn('name="consent"', page)
        self.assertIn("data-cai-ajax", page)
        self.assertIn(f'name="token" value="{self.token}"', page)
        self.assertIn("Попросити ШІ оцінити капсулу", page)
        self.api.assert_not_called()                                            # лише кнопкою
        no_consent = self.evaluate(consent="")
        self.assertContains(no_consent, "Підтвердьте передачу фото")
        self.api.assert_not_called()
        done = self.evaluate().content.decode()
        self.assertEqual(self.api.call_count, 1)
        self.assertIn("data-cai-table", done)
        self.assertIn("Загальна оцінка: 4 з 5", done)
        self.assertNotIn('name="consent"', done)
        row = CapsuleAIEvaluation.objects.get()
        self.assertEqual((row.status, row.capsule_id, row.result_key, row.profile_id),
                         (STATUS_DONE, None, self.key, self.profile.pk))
        self.assertEqual((row.user_overall, row.user_compactness), (2, 4))
        self.assertEqual(row.user_rating, CapsuleRating.objects.get())
        self.evaluate()                                                         # повтор - без запиту й дубліката
        self.assertEqual((self.api.call_count, CapsuleAIEvaluation.objects.count()), (1, 1))
        self.assertFalse(Capsule.objects.exists())
        # збереження: той самий запис, зв'язок із капсулою, без нового запиту
        cap = self.save()
        row.refresh_from_db()
        self.assertEqual((row.capsule_id, row.result_key), (cap.pk, self.key))
        self.assertEqual(CapsuleAIEvaluation.objects.count(), 1)
        self.assertEqual(CapsuleRating.objects.get().capsule_id, cap.pk)
        detail = self.client.get(cap.get_absolute_url()).content.decode()
        self.assertIn("data-cai-table", detail)
        self.assertNotIn("Це попередня оцінка", detail)
        self.assertNotIn('name="consent"', detail)
        self.client.post(reverse("outfit_genai:capsule_evaluate", args=[cap.pk]), {"consent": "1"})
        listing = self.client.get(reverse("capsules:rating_list")).content.decode()
        self.assertIn("загальна оцінка – 4 з 5", listing)
        self.assertEqual(listing.count("data-crate-ai>"), 1)
        self.assertEqual((self.api.call_count, CapsuleAIEvaluation.objects.count()), (1, 1))

    def test_draft_state_and_builder_template(self):
        """Перевірка стану блоку оцінювання чернетки та його підключення в шаблоні.
        Повний процес формування капсули перевіряється в DraftEvalRealBuilderTests."""
        ai_eval = capsule_eval.state(self.profile, self.target())
        self.assertTrue(ai_eval["draft"])
        self.assertFalse(ai_eval["rated"])
        self.assertIn(f"token={self.token}", ai_eval["block_url"])
        self.assertEqual(ai_eval["evaluate_url"], reverse("outfit_genai:capsule_draft_evaluate"))
        self.api.assert_not_called()
        root = Path(__file__).resolve().parents[1]
        template = (root / "capsules/templates/capsules/builder_v3.html").read_text(encoding="utf-8")
        self.assertIn('{% if ai_eval %}{% include "outfit_genai/_capsule_eval.html" %}{% endif %}', template)
        self.assertIn("outfit_genai/capsule_eval.js", template)
        js = (root / "outfit_genai/static/outfit_genai/capsule_eval.js").read_text(encoding="utf-8")
        self.assertIn("form[data-cai-ajax]", js)
        self.assertIn("button.disabled = true", js)

    def test_no_js_fallback_redirects_to_ratings(self):
        self.rate_draft()
        r = self.evaluate(ajax=False)
        self.assertRedirects(r, reverse("capsules:rating_list"))
        self.assertEqual(self.api.call_count, 1)
        from django.contrib.messages import get_messages
        self.assertEqual([str(m) for m in get_messages(r.wsgi_request)], ["Оцінку ШІ отримано."])
        self.assertIn("data-crate-ai>", self.client.get(reverse("capsules:rating_list")).content.decode())

    # ---------------------------------------------------------------- актуальність і новий результат
    def test_photo_change_after_draft_eval_marks_previous_after_saving(self):
        from django.core.files.base import ContentFile
        from .tests import png
        self.rate_draft()
        self.evaluate()
        self.t1.original_image.save("changed.png", ContentFile(png((10, 200, 10))), save=True)
        page = self.block().content.decode()
        self.assertIn("Це попередня оцінка", page)
        self.assertIn("Оцінити заново за актуальними даними", page)
        cap = self.save()
        self.assertEqual(self.api.call_count, 1)                                # збереження не запитує
        detail = self.client.get(cap.get_absolute_url()).content.decode()
        self.assertIn("Це попередня оцінка", detail)
        self.assertEqual(CapsuleAIEvaluation.objects.get().capsule_id, cap.pk)

    def test_other_composition_is_other_result(self):
        self.rate_draft()
        self.evaluate()
        other = draft_from(make_capsule(self.profile, [[[(self.t2, "top"), (self.b1, "bottom"), (self.s1, "shoes")]]]))
        token = self.put(other)
        self.assertNotEqual(other["params"]["result_key"], self.key)
        page = self.block(token).content.decode()
        self.assertNotIn("data-cai-table", page)                                # стара оцінка не переноситься
        self.assertIn("data-cai-need-rating", page)
        self.rate_draft(token=token)
        self.evaluate(token=token)
        self.assertEqual(self.api.call_count, 2)
        keys = set(CapsuleAIEvaluation.objects.values_list("result_key", flat=True))
        self.assertEqual(keys, {self.key, other["params"]["result_key"]})

    # ---------------------------------------------------------------- доступ і підміна складу
    def test_access_only_own_draft_and_items(self):
        self.rate_draft()
        url = reverse("outfit_genai:capsule_draft_evaluate")
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.evaluate(token="no-such-token").status_code, 404)
        self.assertEqual(self.client.post(url, {"consent": "1"}).status_code, 404)
        # склад із параметрів запиту не приймається: оцінюється лише серверна чернетка
        self.evaluate(items="999,1000", needs="[]", result_key="x" * 64)
        row = CapsuleAIEvaluation.objects.get()
        self.assertEqual(row.result_key, self.key)
        self.assertEqual([i["pk"] for i in row.snapshot["items"]], [i["pk"] for i in self.draft["items"]])
        # чужа сесія не бачить токена
        self.client.force_login(self.other)
        self.assertEqual(self.block().status_code, 404)
        self.assertEqual(self.evaluate().status_code, 404)
        # чернетка з речами іншого профілю (наприклад, після зміни профілю в тій самій сесії) - відмова
        foreign = dict(self.draft, items=list(self.draft["items"]))
        token = self.put(foreign)
        self.assertEqual(self.block(token).status_code, 404)
        with self.assertRaises(CapsuleSaveError):
            capsule_eval.for_draft(self.other.profile, self.draft)
        self.client.logout()
        self.assertEqual(self.block().status_code, 302)
        self.assertEqual(self.api.call_count, 1)

    # ---------------------------------------------------------------- унікальність і розділення користувачів
    def test_db_uniqueness_and_users_not_mixed(self):
        self.rate_draft()
        self.evaluate()
        row = CapsuleAIEvaluation.objects.get()
        with self.assertRaises(IntegrityError), transaction.atomic():
            CapsuleAIEvaluation.objects.create(profile=self.profile, result_key=self.key, eval_key=row.eval_key,
                                               model=row.model, prompt_version="c2", requested_at=timezone.now())
        # інший користувач із тим самим ключем результату й запиту - окремий рядок, не змішується
        CapsuleAIEvaluation.objects.create(profile=self.other.profile, result_key=self.key, eval_key=row.eval_key,
                                           model=row.model, prompt_version="c2", status=STATUS_DONE, overall=1,
                                           summary="Чужа оцінка.", requested_at=timezone.now(), attempts=1)
        page = self.block().content.decode()
        self.assertIn("Загальна оцінка: 4 з 5", page)
        self.assertNotIn("Чужа оцінка.", page)
        self.assertEqual(capsule_eval.current_for(self.profile, self.key).pk, row.pk)
        self.assertEqual(CapsuleAIEvaluation.objects.filter(profile=self.profile).count(), 1)

    # ---------------------------------------------------------------- помилка, видалення, заміна, атомарність
    def test_gemini_error_leaves_no_partial_or_linked_data(self):
        self.rate_draft()
        self.api.side_effect = client.GenaiFailed("помилка")
        page = self.evaluate().content.decode()
        self.assertIn("Спробувати ще раз", page)
        row = CapsuleAIEvaluation.objects.get()
        self.assertEqual((row.status, row.overall, row.summary, row.capsule_id, row.reasons),
                         (STATUS_FAILED, None, "", None, {}))
        self.assertFalse(Capsule.objects.exists())
        self.assertEqual(CapsuleRating.objects.get().overall, 3)
        cap = self.save()
        self.assertEqual(self.api.call_count, 1)
        self.assertEqual(CapsuleAIEvaluation.objects.get().capsule_id, cap.pk)
        detail = self.client.get(cap.get_absolute_url()).content.decode()
        self.assertNotIn("data-cai-table", detail)
        self.assertIn("Спробувати ще раз", detail)

    def test_delete_capsule_keeps_history_with_set_null(self):
        self.rate_draft()
        self.evaluate()
        cap = self.save()
        self.client.post(reverse("capsules:delete", args=[cap.pk]))
        self.assertFalse(Capsule.objects.filter(pk=cap.pk).exists())
        row = CapsuleAIEvaluation.objects.get()
        self.assertEqual((row.capsule_id, row.result_key, row.status, row.overall), (None, self.key, STATUS_DONE, 4))
        rating = CapsuleRating.objects.get()
        self.assertEqual((rating.capsule_id, row.user_rating_id), (None, rating.pk))
        listing = self.client.get(reverse("capsules:rating_list")).content.decode()
        self.assertIn("data-crate-ai>", listing)
        self.assertEqual(self.api.call_count, 1)

    def test_replace_relinks_only_matching_result(self):
        self.rate_draft()
        self.evaluate()
        cap = self.save()
        other = draft_from(make_capsule(self.profile, [[[(self.t2, "top"), (self.b1, "bottom"), (self.s1, "shoes")]]]))
        Capsule.objects.exclude(pk=cap.pk).delete()
        token = self.put(other)
        self.rate_draft(token=token)
        self.evaluate(token=token)
        replaced = self.save(token=token, mode="replace", replace_id=str(cap.pk))
        self.assertEqual(replaced.pk, cap.pk)
        old = CapsuleAIEvaluation.objects.get(result_key=self.key)
        new = CapsuleAIEvaluation.objects.get(result_key=other["params"]["result_key"])
        self.assertEqual((old.capsule_id, new.capsule_id), (None, cap.pk))     # стара оцінка - не до нового складу
        detail = self.client.get(cap.get_absolute_url()).content.decode()
        self.assertIn("data-cai-table", detail)
        self.assertNotIn("Це попередня оцінка", detail)
        self.assertEqual(self.api.call_count, 2)

    def test_save_is_atomic_with_linking(self):
        self.rate_draft()
        self.evaluate()
        with mock.patch.object(capsule_eval, "link_saved", side_effect=RuntimeError("збій")):
            with self.assertRaises(RuntimeError):
                self.client.post(reverse("capsules:save"), {"token": self.token, "title": "X", "mode": "new"})
        self.assertFalse(Capsule.objects.exists())                             # відкат: ні капсули, ні зв'язків
        self.assertEqual(CapsuleRating.objects.get().capsule_id, None)
        self.assertEqual(CapsuleAIEvaluation.objects.get().capsule_id, None)

    def test_api_call_happens_outside_preparation_and_after_pending_saved(self):
        self.rate_draft()
        depth = len(connection.atomic_blocks)
        seen = {}

        def call(**kw):
            seen["depth"] = len(connection.atomic_blocks)
            seen["row"] = CapsuleAIEvaluation.objects.values_list("status", "capsule_id").get()
            return answer()
        self.api.side_effect = call
        capsule_eval.request(self.profile, self.target(), consent=True)
        self.assertEqual(seen["depth"], depth)                                  # жодна транзакція не відкрита
        self.assertEqual(seen["row"], (STATUS_PENDING, None))                   # pending і лічильник - до запиту
        row = CapsuleAIEvaluation.objects.get()
        self.assertEqual((row.status, row.attempts, row.attempts_on_day), (STATUS_DONE, 1, 1))


@override_settings(MEDIA_ROOT=TMP_MEDIA_CE, GEMINI_API_KEY="test-key-not-real", GENAI_CAPSULE_EVAL_DAILY_LIMIT=1)
class DraftEvalConcurrencyTests(TransactionTestCase):
    """Два одночасні запити оцінки тієї самої чернетки (окремі з'єднання з PostgreSQL): один запит до API, один
    запис, ліміт не перевищено. Друге звернення отримує «Оцінка вже готується»."""
    serialized_rollback = True          # як у outfits.tests_ratings.ConcurrentSaveTests: дані міграцій відновлюються

    def setUp(self):
        from wardrobe.models import Subcategory
        call_command("load_reference_data", stdout=io.StringIO())
        self.user = User.objects.create_user(email="capeval-conc@example.net", password="S3cure-pass-123")
        self.profile = self.user.profile
        subs = list(Subcategory.objects.order_by("pk")[:3])
        a, b, c = [make_item(self.profile, s, (60 * k + 20, 90, 120)) for k, s in enumerate(subs)]
        cap = make_capsule(self.profile, [[[(a, "top"), (b, "bottom"), (c, "shoes")]]])
        self.draft = draft_from(cap)
        cap.delete()
        CapsuleRating.objects.create(profile=self.profile, result_key=self.draft["params"]["result_key"],
                                     kind="travel", weather_mode="season", outfits_requested=1, items_count=3,
                                     accessories_count=0, outfits_count=1, kits_count=1, coverage=1, total_needs=1,
                                     overall=3)

    def test_parallel_requests_one_call_one_row(self):
        started, release = threading.Event(), threading.Event()

        def slow(**kw):
            started.set()
            release.wait(10)
            return answer()
        outcomes = []

        def worker():
            try:
                target = capsule_eval.for_draft(self.profile, self.draft)
                row, called = capsule_eval.request(self.profile, target, consent=True)
                outcomes.append(("ok", called))
            except capsule_eval.GenaiError as exc:
                outcomes.append(("error", str(exc)))
            finally:
                connection.close()
        with mock.patch.object(client, "evaluate", side_effect=slow) as api:
            first = threading.Thread(target=worker)
            first.start()
            self.assertTrue(started.wait(10))
            second = threading.Thread(target=worker)
            second.start()
            second.join(10)
            release.set()
            first.join(10)
        self.assertEqual(api.call_count, 1)
        self.assertIn(("ok", True), outcomes)
        self.assertTrue(any(kind == "error" and "вже готується" in text for kind, text in outcomes), outcomes)
        self.assertEqual(CapsuleAIEvaluation.objects.count(), 1)
        self.assertEqual(CapsuleAIEvaluation.objects.get().status, STATUS_DONE)
        self.assertEqual(capsule_eval.used_today(self.profile), 1)
        self.assertFalse(Capsule.objects.exists())


try:
    from outfits.tests import MODEL_READY, make_export
except Exception:  # noqa: BLE001
    MODEL_READY = False


@unittest.skipUnless(MODEL_READY, r"потрібні torch і outfits\engine\model\model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA_CE, GEMINI_API_KEY="test-key-not-real", GENAI_CAPSULE_EVAL_DAILY_LIMIT=20)
class DraftEvalRealBuilderTests(TestCase):
    """Справжній конвеєр конструктора: подорож і сезонна капсула, усі режими погоди. Для кожного - оцінка чернетки,
    збереження, той самий eval_key і жодного другого запиту."""

    def setUp(self):
        from capsules.forms_v3 import encode_json
        call_command("load_reference_data", stdout=io.StringIO())
        call_command("ensure_jewellery_subcategories", stdout=io.StringIO())
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        make_export(tmp / "export")
        self.user = User.objects.create_user(email="capeval-real@shafolad.local", password="S3cure-pass-123")
        call_command("import_polyvore_wardrobe", source=str(tmp / "export"), email=self.user.email,
                     stdout=io.StringIO())
        self.profile = self.user.profile
        self.client.force_login(self.user)
        self.manual = encode_json([{"t_min": 4, "t_max": 10}, {"t_min": 16, "t_max": 22}])
        patcher = mock.patch.object(client, "evaluate", return_value=answer())
        self.api = patcher.start()
        self.addCleanup(patcher.stop)

    def cases(self):
        today = timezone.localdate().isoformat()
        city = {"city": "Київ", "city_label": "Київ, Україна", "city_lat": "50.4", "city_lon": "30.5"}
        base = {"outfits": "3", "season": "autumn"}
        return [
            ("travel city season", {"kind": "travel", "travel_variant": "city", "weather_mode": "season"}),
            ("travel city manual", {"kind": "travel", "travel_variant": "city", "weather_mode": "manual",
                                    "manual_conditions": self.manual}),
            ("travel city forecast", {"kind": "travel", "travel_variant": "city", "weather_mode": "forecast",
                                      "start": today, "days": "3", **city}),
            ("travel business forecast", {"kind": "travel", "travel_variant": "business",
                                          "weather_mode": "forecast", "start": today, "days": "2", **city}),
            ("seasonal casual season", {"kind": "seasonal", "character": "casual", "weather_mode": "season"}),
            ("seasonal work manual", {"kind": "seasonal", "character": "work", "work_event": "work",
                                      "weather_mode": "manual", "manual_conditions": self.manual}),
        ], base

    def test_empty_result_offers_no_rating_and_no_ai(self):
        # Літо (сезон дати) і 6…12 °C: у синтетичному гардеробі немає жодного допустимого образу - порожній результат
        real_localdate = timezone.localdate
        patcher = mock.patch("django.utils.timezone.localdate",
                             side_effect=lambda *a, **k: real_localdate(*a, **k) if a or k else date(2027, 7, 15))
        patcher.start()
        self.addCleanup(patcher.stop)
        cases, base = self.cases()
        with mock.patch("outfits.weather.forecast", side_effect=lambda *a, **k: SimpleNamespace(t_min=6, t_max=12)):
            resp = self.client.post(reverse("capsules:builder"), {**base, **dict(cases)["travel city forecast"]})
        self.assertEqual(resp.context["result"].outfits, [])
        self.assertContains(resp, "Жодного допустимого образу не знайдено")      # пояснення причини лишається
        for marker in ("data-capsule-rating", "Оцініть капсулу", "capsule-ai-eval", "data-cai-need-rating"):
            self.assertNotContains(resp, marker)
        token = resp.context["draft_token"]
        r = self.client.post(reverse("capsules:rating_save"), {"token": token, "overall": "4"},
                             HTTP_X_REQUESTED_WITH="fetch")
        self.assertEqual((r.status_code, r.json()["message"]),
                         (400, "Капсула не містить жодного образу, тому її не можна оцінити."))
        done = self.client.post(reverse("outfit_genai:capsule_draft_evaluate"), {"token": token, "consent": "1"},
                                HTTP_X_REQUESTED_WITH="fetch")
        self.assertContains(done, "Капсула не містить жодного образу, тому оцінка ШІ недоступна.")
        self.assertNotContains(done, "data-cai-need-rating")                  # не «спершу збережіть оцінку»
        self.assertNotContains(done, 'name="consent"')
        self.api.assert_not_called()
        self.assertFalse(CapsuleAIEvaluation.objects.exists())

    def test_all_kinds_and_weather_modes(self):
        # Режим «за прогнозом» бере сезон із дат поїздки (з «сьогодні»), а підставний прогноз сталий - 6…12 °C.
        # Щоб сезон і температура були узгоджені за будь-якої дати запуску, «сьогодні» фіксується в осені.
        real_localdate = timezone.localdate
        fixed_today = date(2026, 11, 24)
        patcher = mock.patch("django.utils.timezone.localdate",
                             side_effect=lambda *a, **k: real_localdate(*a, **k) if a or k else fixed_today)
        patcher.start()
        self.addCleanup(patcher.stop)
        cases, base = self.cases()

        def forecast(*args, **kwargs):
            return SimpleNamespace(t_min=6, t_max=12)
        for name, data in cases:
            with self.subTest(name), mock.patch("outfits.weather.forecast", side_effect=forecast):
                calls = self.api.call_count
                resp = self.client.post(reverse("capsules:builder"), {**base, **data})
                self.assertIsNotNone(resp.context["result"], f"{name}: {resp.context.get('error')} "
                                                             f"{resp.context['form'].errors}")
                token, ai_eval = resp.context["draft_token"], resp.context["ai_eval"]
                self.assertTrue(ai_eval and ai_eval["draft"])
                self.assertContains(resp, "data-cai-need-rating")
                self.assertEqual(self.client.post(reverse("capsules:rating_save"), {"token": token, "overall": "4"},
                                                  HTTP_X_REQUESTED_WITH="fetch").status_code, 200)
                block = self.client.get(reverse("outfit_genai:capsule_draft_eval_block"), {"token": token})
                self.assertContains(block, 'name="consent"')
                done = self.client.post(reverse("outfit_genai:capsule_draft_evaluate"),
                                        {"token": token, "consent": "1"}, HTTP_X_REQUESTED_WITH="fetch")
                self.assertContains(done, "data-cai-table")
                self.assertEqual(self.api.call_count, calls + 1)
                row = CapsuleAIEvaluation.objects.order_by("-id").first()
                self.assertIsNone(row.capsule_id)
                for date_like in ("." + str(timezone.localdate().month).zfill(2), timezone.localdate().isoformat()):
                    self.assertNotIn(date_like, self.api.call_args.kwargs["prompt"])
                self.client.post(reverse("capsules:save"), {"token": token, "title": name, "mode": "new"})
                cap = Capsule.objects.get(profile=self.profile, title=name)
                self.assertEqual(capsule_eval.prepare(self.profile, cap).key, row.eval_key)
                row.refresh_from_db()
                self.assertEqual(row.capsule_id, cap.pk)
                detail = self.client.get(cap.get_absolute_url()).content.decode()
                self.assertIn("data-cai-table", detail)
                self.assertNotIn("Це попередня оцінка", detail)
                self.assertEqual(self.api.call_count, calls + 1)
        self.assertEqual(CapsuleAIEvaluation.objects.filter(profile=self.profile).count(), len(cases))
        self.assertEqual(conf.CAPSULE_EVAL_PROMPT_VERSION, "c2")
