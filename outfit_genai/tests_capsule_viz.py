"""ШІ-візуалізація капсули: усі тести без мережі й без витрат (client.generate підмінено).

Перевіряється: комплекти збереженої капсули й стан без звернень до API, згода, кеш (у тому числі однаковий
комплект в іншій капсулі та в картці образу), денний ліміт, повтор після помилки лише з підтвердженням,
підміна номера комплекту, доступ лише власника, колаж в один і два ряди з підписами, збереження попередніх
зображень після зміни вибору, позначка «застарілий», видалення капсули, кнопка лише за наявності ключа.
"""
import io
import shutil
from pathlib import Path
import tempfile
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from PIL import Image

from capsules.models import Capsule, CapsuleItem, CapsuleNeed, CapsuleOutfitItem
from outfits.ratings import sign

from . import capsule_viz, client
from .models import STATUS_DONE, STATUS_FAILED, CapsuleVisualization, GeneratedOutfitImage
from .tests import FAKE, png

TMP_MEDIA_CV = tempfile.mkdtemp(prefix="capviz-test-media-")
User = get_user_model()


def make_item(profile, sub, rgb):
    from wardrobe.models import Color, Item
    item = Item(profile=profile, subcategory=sub, season_autumn=True, color=Color.objects.order_by("pk").first(),
                formality_min=1, formality_max=2)
    item.original_image.save(f"cv{sub.pk}-{rgb[0]}.png", ContentFile(png(rgb)), save=False)
    item.save()
    return item


def make_capsule(profile, outfits, title="Капсула"):
    """outfits: [[[(item, role), ...] - комплект, ...] - образ, ...]. Записи - як після збереження капсули
    поточного формату."""
    snap = []
    cap = Capsule.objects.create(profile=profile, title=title, scenario="city", purpose="travel", weather_mode="season",
                                 params={"version": 3, "kind": "travel", "result": {"outfits": snap}})
    items, pos = {}, 0
    for g, kits in enumerate(outfits):
        lines = []
        for kit in kits:
            need = CapsuleNeed.objects.create(capsule=cap, profile=profile, position=pos, group=g, event="walk",
                                              venue_key="outdoor", condition_label="осінь", covered=True)
            pos += 1
            for n, (item, role) in enumerate(kit):
                CapsuleOutfitItem.objects.create(need=need, item=item, profile=profile, role=role, position=n)
                items[item.pk] = item
            lines.append([{"who": "Прогулянка, справи по місту", "weather": f"комплект {len(lines) + 1}"}])
        snap.append({"groups": [], "missing_conditions": [], "summary": [], "contexts": [["walk"] for _ in kits],
                     "variant_summaries": [[] for _ in kits], "variant_lines": lines,
                     "variant_details": [False for _ in kits]})
    for n, item in enumerate(items.values()):
        CapsuleItem.objects.create(capsule=cap, item=item, profile=profile, position=n)
    cap.params = {"version": 3, "kind": "travel", "result": {"outfits": snap}}
    cap.save()
    return cap


@override_settings(MEDIA_ROOT=TMP_MEDIA_CV, GEMINI_API_KEY="test-key-not-real", GENAI_DAILY_LIMIT=5)
class CapsuleVizTests(TestCase):
    """Стан, генерація, кеш, ліміт, повтор, доступ, колаж і його актуальність (client.generate підмінено)."""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA_CV, ignore_errors=True)

    def setUp(self):
        from wardrobe.models import Subcategory
        call_command("load_reference_data", stdout=io.StringIO())
        self.user = User.objects.create_user(email="capviz@example.net", password="S3cure-pass-123")
        self.other = User.objects.create_user(email="capviz-other@example.net", password="S3cure-pass-123")
        self.profile = self.user.profile
        subs = list(Subcategory.objects.order_by("pk")[:6])
        self.t1, self.t2, self.b1, self.s1, self.o1, self.b2 = [
            make_item(self.profile, s, (40 * k + 20, 90, 120)) for k, s in enumerate(subs)]
        self.cap = make_capsule(self.profile, [
            [[(self.t1, "top"), (self.b1, "bottom"), (self.s1, "shoes")],
             [(self.t1, "top"), (self.b1, "bottom"), (self.s1, "shoes"), (self.o1, "outer")]],
            [[(self.t2, "top"), (self.b1, "bottom"), (self.s1, "shoes")]],
        ])
        patcher = mock.patch.object(client, "generate", return_value=FAKE)       # жодних реальних запитів
        self.api = patcher.start()
        self.addCleanup(patcher.stop)
        self.client.force_login(self.user)

    def url(self, name, cap=None):
        return reverse(f"outfit_genai:{name}", args=[(cap or self.cap).pk])

    def state(self, cap=None):
        r = self.client.get(self.url("capsule_state", cap))
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def gen(self, kit, cap=None, **extra):
        data = {"kit": str(kit), "consent": "1"}
        data.update(extra)
        return self.client.post(self.url("capsule_generate", cap), data)

    # ---------------------------------------------------------------- стан і генерація
    def test_state_lists_kits_without_api_calls(self):
        s = self.state()
        self.assertEqual([(k["id"], k["outfit"], k["kit"]) for k in s["kits"]], [(1, 1, 1), (2, 1, 2), (3, 2, 1)])
        self.assertEqual({k["status"] for k in s["kits"]}, {"none"})
        self.assertEqual((s["used"], s["limit"], s["remaining"], s["collage_max"]), (0, 5, 5, 10))
        self.assertIn("outer", [i["role"] for i in s["kits"][1]["items"]])
        self.api.assert_not_called()

    def test_consent_required_and_kit_ids_validated(self):
        r = self.client.post(self.url("capsule_generate"), {"kit": "1"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("Підтвердьте", r.json()["message"])
        for bad in ("99", "abc", ""):
            self.assertEqual(self.gen(bad).status_code, 400)
        self.api.assert_not_called()

    def test_generate_then_cache_and_same_kit_in_other_capsule_or_card(self):
        r = self.gen(1)
        self.assertTrue(r.json()["ok"] and r.json()["created"])
        self.assertEqual(self.api.call_count, 1)
        self.assertEqual(self.state()["kits"][0]["status"], STATUS_DONE)
        self.assertFalse(self.gen(1).json()["created"])                         # повтор - з кешу
        other = make_capsule(self.profile, [[[(self.s1, "shoes"), (self.b1, "bottom"), (self.t1, "top")]]], "Інша")
        self.assertEqual(self.state(other)["kits"][0]["status"], STATUS_DONE)  # той самий склад - готово
        self.assertFalse(self.gen(1, other).json()["created"])
        token = sign({"u": self.profile.pk, "items": [[self.t1.pk, "top"], [self.b1.pk, "bottom"], [self.s1.pk, "shoes"]]})
        look = self.client.post(reverse("outfit_genai:lookup"), {"token": token}).json()
        self.assertEqual(look["state"], STATUS_DONE)                             # картка образу бачить той самий кеш
        self.assertEqual(self.api.call_count, 1)
        self.assertEqual(GeneratedOutfitImage.objects.count(), 1)

    @override_settings(GENAI_DAILY_LIMIT=2)
    def test_daily_limit_keeps_ready_images(self):
        self.gen(1)
        self.gen(2)
        r = self.gen(3)
        self.assertEqual(r.status_code, 400)
        self.assertIn("ліміту", r.json()["message"])
        s = self.state()
        self.assertEqual([k["status"] for k in s["kits"]], [STATUS_DONE, STATUS_DONE, "none"])
        self.assertEqual((s["used"], s["remaining"]), (2, 0))
        self.assertEqual(self.api.call_count, 2)

    def test_retry_after_failure_only_with_confirmation(self):
        self.api.side_effect = client.GenaiFailed("відмова")
        self.assertEqual(self.gen(3).status_code, 409)
        self.assertEqual(self.state()["kits"][2]["status"], STATUS_FAILED)
        self.api.side_effect = None
        self.api.return_value = FAKE
        r = self.gen(3)
        self.assertEqual(r.status_code, 409)                                    # без підтвердження - без запиту
        self.assertEqual(r.json()["state"], STATUS_FAILED)
        self.assertEqual(self.api.call_count, 1)
        self.assertTrue(self.gen(3, confirm_retry="1").json()["ok"])
        self.assertEqual(self.api.call_count, 2)

    def test_pending_blocks_duplicate(self):
        self.gen(1)
        row = GeneratedOutfitImage.objects.get()
        GeneratedOutfitImage.objects.filter(pk=row.pk).update(status="pending")
        prep, _, _ = capsule_viz.kit_state(self.profile, capsule_viz.capsule_kits(self.cap)[0])
        self.assertEqual(prep.cache_key, row.cache_key)
        r = self.gen(1)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.api.call_count, 1)

    def test_owner_only(self):
        self.gen(1)
        self.client.post(self.url("capsule_collage"), {"kits": "1"})
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.url("capsule_state")).status_code, 404)
        self.assertEqual(self.gen(1).status_code, 404)
        self.assertEqual(self.client.post(self.url("capsule_collage"), {"kits": "1"}).status_code, 404)
        self.assertEqual(self.client.get(self.url("capsule_collage_file")).status_code, 404)

    # ---------------------------------------------------------------- колаж
    def test_collage_snapshot_and_selection_change_keeps_images(self):
        self.assertEqual(self.client.post(self.url("capsule_collage"), {"kits": "1"}).status_code, 400)  # ще немає
        self.gen(1)
        r = self.client.post(self.url("capsule_collage"), {"kits": "1"}).json()
        self.assertTrue(r["ok"])
        viz = CapsuleVisualization.objects.get()
        first_file = viz.collage.name
        self.assertEqual(viz.selection, [1])
        panel = viz.panels[0]
        self.assertEqual((panel["tag"], panel["outfit"], panel["kit_no"]), ("1.1", 1, 1))
        self.assertEqual({i["role"] for i in panel["items"]}, {"top", "bottom", "shoes"})
        self.assertTrue(all(i["subcategory"] for i in panel["items"]))
        self.gen(3)                                                               # пізніше - ще один комплект
        self.client.post(self.url("capsule_collage"), {"kits": "1,3"})
        viz.refresh_from_db()
        self.assertEqual(viz.selection, [1, 3])
        self.assertNotEqual(viz.collage.name, first_file)
        self.assertFalse(viz.collage.storage.exists(first_file))                 # старий файл колажу прибрано
        self.assertEqual(GeneratedOutfitImage.objects.count(), 2)                # зображення комплектів лишилися
        self.assertEqual(self.api.call_count, 2)
        self.assertEqual(CapsuleVisualization.objects.count(), 1)
        f = self.client.get(self.url("capsule_collage_file") + "?download=1")
        self.assertEqual(f.status_code, 200)
        self.assertIn("attachment", f["Content-Disposition"])
        with mock.patch("django.http.response.signals.request_finished.send"):
            f.close()

    def test_collage_selection_validation(self):
        self.gen(1)
        for bad in ("", "1,1", "x", "99"):
            self.assertEqual(self.client.post(self.url("capsule_collage"), {"kits": bad}).status_code, 400, bad)

    def test_stale_after_capsule_change_and_delete_cascade(self):
        self.gen(1)
        self.client.post(self.url("capsule_collage"), {"kits": "1"})
        self.assertFalse(self.state()["collage"]["stale"])
        need = self.cap.needs.order_by("position").first()
        CapsuleOutfitItem.objects.filter(need=need, item=self.s1).delete()       # склад капсули змінився
        self.assertTrue(self.state()["collage"]["stale"])
        viz = CapsuleVisualization.objects.get()
        name, storage = viz.collage.name, viz.collage.storage
        self.cap.delete()
        self.assertFalse(CapsuleVisualization.objects.exists())
        self.assertFalse(storage.exists(name))
        self.assertEqual(GeneratedOutfitImage.objects.count(), 1)                # зображення комплекту лишилося

    def test_labels_change_keeps_collage_current_and_snapshot(self):
        """Змінилися лише погода чи ситуації, речі ті самі: колаж актуальний, підписи панелей - знімок на момент
        складання; нових запитів немає."""
        self.gen(1)
        self.client.post(self.url("capsule_collage"), {"kits": "1"})
        old_label = CapsuleVisualization.objects.get().panels[0]["label"]
        params = self.cap.params
        params["result"]["outfits"][0]["variant_lines"][0] = [{"who": "Вечірка, святкування (особлива подія)",
                                                               "weather": "від -5 до 0 °C"}]
        Capsule.objects.filter(pk=self.cap.pk).update(params=params)
        s = self.state()
        self.assertFalse(s["collage"]["stale"])
        self.assertEqual(s["kits"][0]["status"], STATUS_DONE)                    # зображення придатне
        self.assertIn("від -5 до 0 °C", s["kits"][0]["label"])                  # поточний підпис комплекту
        self.assertEqual(s["collage"]["panels"][0]["label"], old_label)          # знімок колажу не змінено
        self.assertEqual(self.api.call_count, 1)

    def test_items_change_marks_stale_and_old_collage_kept_until_new(self):
        self.gen(1)
        self.client.post(self.url("capsule_collage"), {"kits": "1"})
        viz = CapsuleVisualization.objects.get()
        old_name = viz.collage.name
        need = self.cap.needs.order_by("position").first()
        CapsuleOutfitItem.objects.filter(need=need, item=self.s1).update(item=self.b2)     # інша річ у комплекті
        s = self.state()
        self.assertTrue(s["collage"]["stale"])
        self.assertEqual(s["kits"][0]["status"], "none")                         # новий склад - нове зображення
        self.assertTrue(viz.collage.storage.exists(old_name))                    # старий колаж лишився
        self.assertEqual(self.client.post(self.url("capsule_collage"), {"kits": "1"}).status_code, 400)
        viz.refresh_from_db()
        self.assertEqual(viz.collage.name, old_name)                             # невдале складання не чіпає старий
        self.gen(1)
        self.assertTrue(self.client.post(self.url("capsule_collage"), {"kits": "1"}).json()["ok"])
        viz.refresh_from_db()
        self.assertNotEqual(viz.collage.name, old_name)
        self.assertFalse(self.state()["collage"]["stale"])

    def test_same_items_same_image_regardless_of_context(self):
        """Ключ ШІ-зображення залежить від речей і ролей, а не від погоди чи ситуації (як і в «Образах на день»)."""
        from . import services
        kit = capsule_viz.capsule_kits(self.cap)[0]
        key = services.prepare(self.profile, kit.payload(self.profile)).cache_key
        token = sign({"u": self.profile.pk, "day": "2026-07-01", "event": "party", "t_min": 25, "t_max": 31,
                      "items": [[self.t1.pk, "top"], [self.b1.pk, "bottom"], [self.s1.pk, "shoes"]]})
        payload = services.card_payload(self.profile, token)
        self.assertEqual(services.prepare(self.profile, payload).cache_key, key)

    def test_detail_page_button_only_with_key(self):
        page = self.client.get(self.cap.get_absolute_url())
        self.assertContains(page, "ШІ-візуалізація капсули")
        self.assertContains(page, "Погоджуюся передати фото речей вибраних комплектів у Google")
        with override_settings(GEMINI_API_KEY=""):
            page = self.client.get(self.cap.get_absolute_url())
            self.assertNotContains(page, "data-capviz")
            self.assertEqual(self.client.get(self.url("capsule_state")).status_code, 404)

    def test_old_capsule_versions_rejected(self):
        old = Capsule.objects.create(profile=self.profile, title="Стара", scenario="x", purpose="",
                                     weather_mode="manual", params={"scenario": "x"})
        r = self.client.get(self.url("capsule_state", old))
        self.assertEqual(r.status_code, 400)


class ComposeTests(SimpleTestCase):
    """Розкладка колажу й розбір вибору комплектів."""

    def imgs(self, n):
        return [Image.new("RGB", (300, 400), (20 * k, 100, 150)) for k in range(n)]

    def test_rows_and_limits(self):
        h1 = capsule_viz.compose(self.imgs(5), [str(k) for k in range(5)]).height
        h2 = capsule_viz.compose(self.imgs(6), [str(k) for k in range(6)]).height
        row = capsule_viz.PANEL_H + capsule_viz.LABEL_H
        self.assertEqual(h1, row + 2 * capsule_viz.GAP)                          # до 5 - один ряд
        self.assertEqual(h2, 2 * row + 3 * capsule_viz.GAP)                      # 6-10 - два ряди
        self.assertEqual(capsule_viz.compose(self.imgs(10), [str(k) for k in range(10)]).height, h2)
        with self.assertRaises(capsule_viz.CapsuleVizError):
            capsule_viz.compose(self.imgs(11), [str(k) for k in range(11)])
        with self.assertRaises(capsule_viz.CapsuleVizError):
            capsule_viz.compose([], [])

    def test_parse_selection(self):
        self.assertEqual(capsule_viz.parse_selection("3,1"), [3, 1])
        for bad in ("1,1", "a"):
            with self.assertRaises(capsule_viz.CapsuleVizError):
                capsule_viz.parse_selection(bad)


class ScriptRulesTests(SimpleTestCase):
    """Правила скрипта вікна (статично): зупинка без автоматичного колажу, підсумок = фактична черга."""

    def js(self):
        return (Path(settings.BASE_DIR) / "outfit_genai/static/outfit_genai/capsule_viz.js").read_text(encoding="utf-8")

    def test_stop_does_not_build_collage(self):
        js = self.js()
        finish = js[js.index("function finish("):js.index("function start(")]
        stopped = finish[finish.index("if (stopped) {"):finish.index("var readyIds")]
        self.assertNotIn("makeCollage", stopped)
        self.assertIn("return load().then(renderViewer)", stopped)
        self.assertIn("makeCollage(forCollage)", finish)                          # звичайне завершення - так
        self.assertIn("if (running) stopRequested = true;", js)                    # закриття вікна = зупинка

    def test_summary_counts_actual_queue(self):
        js = self.js()
        plan = js[js.index("function plan()"):js.index("function summary()")]
        self.assertIn('var wanted = needs.filter(function (k) { return k.status === "none" || allowRetry; });', plan)
        self.assertIn("var queue = wanted.slice(0, state.remaining);", plan)
        self.assertIn("skippedRetry: allowRetry ? 0 : retry.length", plan)
        summary = js[js.index("function summary()"):js.index('d("[data-capviz-consent-box]").addEventListener')]
        self.assertRegex(summary, r'Нових запитів до Gemini: "\s*\+\s*p\.queue\.length')
        self.assertIn("Невдалі попередні спроби без підтвердження повтору", summary)
        self.assertIn("Через денний ліміт не ввійде до черги", summary)

    def test_final_status_matches_result(self):
        js = self.js()
        finish = js[js.index("function finish("):js.index("function start(")]
        stopped = finish[finish.index("if (stopped) {"):finish.index("var readyIds")]
        self.assertIn('setStatus("stopped"', stopped)                              # зупинка - не «Готово»
        self.assertNotIn('setStatus("done"', stopped)
        self.assertIn('setStatus("failed"', finish)                                # жодного зображення
        self.assertIn('setStatus(errors ? "partial" : "done"', finish)            # з помилками - «Готово частково»
        self.assertIn('setStatus("collage", text + " Складаю колаж…")', finish)
        self.assertIn("progress.value = progress.max;", finish)
        self.assertIn('"Закрити й переглянути"', js)
        tpl = (Path(settings.BASE_DIR) / "outfit_genai/templates/outfit_genai/_capsule_viz.html").read_text(encoding="utf-8")
        self.assertIn("data-capviz-status", tpl)
        self.assertIn("data-capviz-running-hint", tpl)
