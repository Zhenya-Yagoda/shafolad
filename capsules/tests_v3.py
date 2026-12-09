"""Капсули, інтерфейс: форма двох видів капсул, сторінка, збереження, відновлення, виключення, «Дошка образу».

Синтетичні тести не вимагають torch. Інтеграційні працюють на справжньому конвеєрі (гардероб, правила за умовами
використання одягу, генератор, модель C) і перевіряють, що для кожної умови показано фактично допустимий комплект.
"""
import io
import json
import re
import shutil
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from .forms_v3 import CapsuleV3Form, VARIANT_DEFAULTS, encode_json, occasions_of
from .models import Capsule

try:
    from outfits.tests import MODEL_READY, make_export
except Exception:  # noqa: BLE001
    MODEL_READY = False


def form_data(**kw):
    data = {"kind": "travel", "travel_variant": "city", "outfits": "5", "dressy": "on", "dressy_event": "dining",
            "dressy_outfits": "1", "weather_mode": "season", "season": "autumn"}
    data.update(kw)
    return {k: v for k, v in data.items() if v is not None}


class CapsuleV3FormTests(SimpleTestCase):
    """Перевірка форми й перетворення параметрів на постановку алгоритму."""

    def valid(self, **kw):
        form = CapsuleV3Form(form_data(**kw))
        self.assertTrue(form.is_valid(), form.errors)
        return form.cleaned_data

    def test_variants_map_to_occasions_without_hidden_needs(self):
        self.assertEqual(occasions_of(self.valid()), [("walk", None)])
        self.assertEqual(occasions_of(self.valid(travel_variant="sea", dressy=None)), [("walk", None)])
        # Ділова поїздка - лише робота у вибраному дрескоді (без обов'язкової прогулянки).
        self.assertEqual(occasions_of(self.valid(travel_variant="business", work_formality="3")), [("work", 3)])
        seasonal = dict(kind="seasonal", travel_variant=None)
        self.assertEqual(occasions_of(self.valid(**seasonal, character="casual")), [("walk", None)])
        self.assertEqual(occasions_of(self.valid(**seasonal, character="work", work_event="study")), [("study", None)])
        self.assertEqual(occasions_of(self.valid(**seasonal, character="mixed")), [("walk", None), ("work", None)])
        # Особливі події більше не вмикаються автоматично для жодного варіанта.
        self.assertFalse(any(d["dressy"] for d in VARIANT_DEFAULTS.values()))

    def test_dressy_is_part_of_n(self):
        form = CapsuleV3Form(form_data(outfits="3", dressy_outfits="4"))
        self.assertIn("dressy_outfits", form.errors)
        self.assertEqual(self.valid(outfits="3", dressy_outfits="3")["dressy_outfits"], 3)
        off = self.valid(dressy=None, dressy_outfits="9")
        self.assertEqual((off["dressy_event"], off["dressy_outfits"]), ("", 0))

    def test_work_formality_uses_existing_options_only(self):
        self.assertIn("work_formality", CapsuleV3Form(form_data(
            kind="seasonal", character="work", work_event="study", work_formality="3")).errors)
        self.assertEqual(self.valid(kind="seasonal", character="work", work_event="study",
                                    work_formality="2")["work_formality"], 2)
        self.assertIsNone(self.valid(work_formality="3")["work_formality"])        # місто: формальність не задається

    def test_manual_conditions_are_checked(self):
        ok = self.valid(weather_mode="manual", manual_conditions=encode_json([{"t_min": -5, "t_max": 2},
                                                                              {"t_min": 14, "t_max": 20}]))
        self.assertEqual(ok["manual_conditions"], [{"t_min": -5.0, "t_max": 2.0}, {"t_min": 14.0, "t_max": 20.0}])
        for bad in ([], [{"t_min": 5, "t_max": 1}], [{"t_min": 1, "t_max": 5}, {"t_min": 1, "t_max": 5}],
                    [{"t_min": "x", "t_max": 5}], [{"t_min": 1, "t_max": 2}] * 7, "<script>"):
            raw = bad if isinstance(bad, str) else encode_json(bad)
            self.assertIn("manual_conditions", CapsuleV3Form(form_data(weather_mode="manual",
                                                                       manual_conditions=raw)).errors, bad)
        self.assertIn("season", CapsuleV3Form(form_data(weather_mode="manual", season="",
                                                        manual_conditions=encode_json([{"t_min": 1, "t_max": 5}]))).errors)

    def test_forecast_needs_city_and_horizon(self):
        today = timezone.localdate()
        common = dict(weather_mode="forecast", start=today.isoformat(), days="4")
        self.assertIn("city", CapsuleV3Form(form_data(**common)).errors)
        city = dict(city="Київ", city_label="Київ, Україна", city_lat="50.4", city_lon="30.5")
        self.valid(**common, **city)
        self.assertIn("start", CapsuleV3Form(form_data(**dict(common, start=(today - timedelta(days=1)).isoformat()),
                                                       **city)).errors)
        self.assertIn("days", CapsuleV3Form(form_data(**dict(common, start=(today + timedelta(days=13)).isoformat(),
                                                             days="14"), **city)).errors)

    def test_season_mode_conditions_have_no_temperature(self):
        from .services_v3 import SEASON_NOTE, conditions_from_form
        conds, note = conditions_from_form(self.valid())
        self.assertEqual(len(conds), 1)
        self.assertIsNone(conds[0].t_min)
        self.assertEqual(note, SEASON_NOTE)
        self.assertIn("без урахування конкретної температури", note)


class CapsuleV3TextTests(SimpleTestCase):
    """Форми слів і короткі підписи погодних умов."""

    def test_plural_and_short_conditions(self):
        from datetime import date
        from .engine.requirements import Condition, manual_condition, season_condition
        from .services_v3 import plural, short_condition
        self.assertEqual([plural(n, "основа", "основи", "основ") for n in (1, 2, 4, 5, 11, 12, 21, 22, 25)],
                         ["основа", "основи", "основи", "основ", "основ", "основ", "основа", "основи", "основ"])
        self.assertEqual(short_condition(manual_condition(4, 10, "autumn")), "4…10 °C")
        self.assertEqual(short_condition(Condition("forecast", 1.8, 6.5, "autumn", (date(2026, 11, 21),))),
                         "21.11: 1.8…6.5 °C")
        days = tuple(date(2026, 11, d) for d in range(21, 26))
        self.assertEqual(short_condition(Condition("forecast", -0.5, 2.3, "autumn", days)),
                         "21.11–25.11 (5 дн.): -0.5…2.3 °C")
        self.assertEqual(short_condition(season_condition("summer")), season_condition("summer").label)


class CapsuleV3PageTests(TestCase):
    """Сторінка конструктора без моделі C: тексти, некоректні дані, старіші капсули, доступ лише власниці."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="capsule-v3@example.net", password="test-password-123")
        self.client.force_login(self.user)
        self.url = reverse("capsules:builder")

    def test_page_explains_n_dressy_and_season_mode(self):
        page = self.client.get(self.url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "capsules_v3.js")
        self.assertContains(page, "Скільки різних образів потрібно")
        self.assertContains(page, "Ці образи входять до загальної кількості")
        self.assertContains(page, "Як працюють капсули?")
        self.assertContains(page, "Підбір за сезоном речей без урахування конкретної температури")
        self.assertNotContains(page, "Море / відпочинок")                 # прихований варіант
        self.assertNotContains(page, "План по днях")

    def test_invalid_payload_never_reaches_engine(self):
        with mock.patch("capsules.services_v3.form_universal", side_effect=AssertionError("не викликати")):
            resp = self.client.post(self.url, form_data(outfits="0"))
        self.assertIsNone(resp.context["result"])
        self.assertIn("outfits", resp.context["form"].errors)

    def test_previous_version_capsules(self):
        """Капсули старіших форматів: позначка в списку, сторінка з поясненням, порожня форма замість
        перетворення параметрів, видалення; капсула формату version = 3 відкривається звичайно."""
        old = Capsule.objects.create(profile=self.user.profile, title="Календарна", scenario="work_week",
                                     date_from=timezone.localdate(), date_to=timezone.localdate(),
                                     weather_mode="none", params={"scenario": "work_week"})
        v2 = Capsule.objects.create(profile=self.user.profile, title="Друга версія", scenario="", purpose="travel",
                                    season="summer", weather_mode="season", params={"purpose": "travel", "rows": []})
        v3 = Capsule.objects.create(profile=self.user.profile, title="Нова", scenario="city", purpose="travel",
                                    season="autumn", weather_mode="season",
                                    params={"version": 3, "kind": "travel", "result": {}})
        page = self.client.get(reverse("capsules:list"))
        self.assertContains(page, "Попередня версія", count=2)
        self.assertContains(page, f"?from={v3.pk}")
        self.assertNotContains(page, f"?from={old.pk}")
        self.assertNotContains(page, f"?from={v2.pk}")
        for cap in (old, v2):
            detail = self.client.get(cap.get_absolute_url())
            self.assertEqual(detail.status_code, 200)
            self.assertTemplateUsed(detail, "capsules/detail_legacy.html")
            self.assertContains(detail, "Цю капсулу створено попередньою версією конструктора")
            self.assertContains(detail, reverse("capsules:delete", args=[cap.pk]))
            form_page = self.client.get(self.url + f"?from={cap.pk}")
            self.assertEqual(form_page.status_code, 200)
            self.assertContains(form_page, "створено попередньою версією конструктора")
            self.assertIsNone(form_page.context["replace_target"])
            self.assertNotIn("replace_id", form_page.context["form"].initial)
        self.assertTemplateUsed(self.client.get(v3.get_absolute_url()), "capsules/detail_v3.html")
        self.client.post(reverse("capsules:delete", args=[old.pk]))
        self.assertFalse(Capsule.objects.filter(pk=old.pk).exists())
        for name in ("legacy_builder", "builder_v2", "plan", "conditions"):
            with self.assertRaises(NoReverseMatch):
                reverse(f"capsules:{name}")
        other = get_user_model().objects.create_user(email="capsule-v3-legacy@example.net", password="test-password-123")
        self.client.force_login(other)
        self.assertEqual(self.client.get(v2.get_absolute_url()).status_code, 404)
        self.assertEqual(self.client.get(self.url + f"?from={v2.pk}").status_code, 404)

    def test_other_profile_cannot_open_or_reform(self):
        cap = Capsule.objects.create(profile=self.user.profile, title="v3", scenario="city", purpose="travel",
                                     weather_mode="season", params={"version": 3, "result": {}})
        other = get_user_model().objects.create_user(email="capsule-v3-other@example.net", password="test-password-123")
        self.client.force_login(other)
        self.assertEqual(self.client.get(cap.get_absolute_url()).status_code, 404)
        self.assertEqual(self.client.get(self.url + f"?from={cap.pk}").status_code, 404)


TMP_MEDIA_V3 = tempfile.mkdtemp(prefix="capsule-v3-media-")


@unittest.skipUnless(MODEL_READY, r"потрібні torch і outfits\engine\model\model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA_V3, OUTFIT_VISUALIZATION_ENABLED=True)
class CapsuleV3RealTests(TestCase):
    """З моделлю C: допустимість комплектів, підсумки, аксесуари, збереження й відновлення, вилучення речей."""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA_V3, ignore_errors=True)

    def setUp(self):
        from django.core.management import call_command
        call_command("load_reference_data", stdout=io.StringIO())
        call_command("ensure_jewellery_subcategories", stdout=io.StringIO())
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        make_export(tmp / "export")
        self.user = get_user_model().objects.create_user(email="capsule-v3-real@shafolad.local",
                                                         password="S3cure-pass-123")
        call_command("import_polyvore_wardrobe", source=str(tmp / "export"), email=self.user.email,
                     stdout=io.StringIO())
        self.profile = self.user.profile
        self.client.force_login(self.user)
        self.url = reverse("capsules:builder")

    def post(self, **kw):
        data = form_data(outfits="3", dressy=None, weather_mode="manual",
                         manual_conditions=encode_json([{"t_min": 4, "t_max": 10}, {"t_min": 16, "t_max": 22}]))
        data.update(kw)
        resp = self.client.post(self.url, {k: v for k, v in data.items() if v is not None})
        self.assertEqual(resp.status_code, 200)
        self.assertIsNotNone(resp.context["result"],
                             f"Помилка: {resp.context.get('error')}, форма: {resp.context['form'].errors}")
        return resp

    def test_take_list_counts_shown_outfits_and_kits(self):
        """«Що взяти»: для однієї й кількох погодних умов участь - за показаними образами й комплектами;
        знімок participation у params - потенціал допустимих поєднань рушія."""
        from .services_v3 import shown_participation
        for conds in ([{"t_min": 4, "t_max": 10}], [{"t_min": 4, "t_max": 10}, {"t_min": 16, "t_max": 22}]):
            resp = self.post(manual_conditions=encode_json(conds))
            view = resp.context["result"]
            kits_total = sum(len(o.variants) for o in view.outfits)
            expected = dict((i.pk, p) for i, p in shown_participation([i for i, _ in view.items], view.outfits))
            for item, p in view.items:
                self.assertEqual(p, expected[item.pk])
                self.assertLessEqual(p["outfits"], kits_total)
                self.assertLessEqual(p["bases"], len(view.outfits))
                in_kits = sum(1 for o in view.outfits for v in o.variants
                              if item.pk in {x.item.pk for x in v.outfit.items})
                self.assertEqual(p["outfits"], in_kits)
            self.assertEqual(sum(p["bases"] for _, p in view.items),
                             sum(len({x.pk for x in o.base}) for o in view.outfits))

    @staticmethod
    def boards(resp):
        return [json.loads(m) for m in re.findall(r'<script id="sl-board-data-\d+" type="application/json">(.*?)</script>',
                                                  resp.content.decode(), re.S)]

    def solve(self, spec, **kw):
        from .engine.universal import UniversalProblem, solve_universal
        pr = UniversalProblem(self.profile, spec)
        return pr, solve_universal(pr, **kw)

    def test_each_variant_is_admissible_exactly_for_its_conditions(self):
        from outfits.engine import outfit_generator as og
        from .engine.requirements import manual_condition
        from .engine.universal import Occasion, UniversalSpec
        spec = UniversalSpec(3, (manual_condition(4, 10, "autumn"), manual_condition(16, 22, "autumn")),
                             (Occasion("walk"),))
        pr, res = self.solve(spec)
        self.assertTrue(res.outfits)
        for o in res.outfits:
            seen = set()
            for v in o.variants:
                cand = og.Candidate("v", tuple(pr.items[i] for i, _ in v.outfit_roles),
                                    tuple(r for _, r in v.outfit_roles))
                for k in v.contexts:
                    self.assertTrue(pr.admissible(k, cand), (o.base, k))
                    seen.add(k)
                self.assertTrue({i for i, r in v.outfit_roles if r in ("top", "bottom", "full_body")} == set(o.base))
            # Пари умов, де основа недопустима, не показуються як покриті.
            self.assertEqual(seen, set(o.contexts))
            self.assertEqual(set(o.covered_contexts), seen)

    def test_context_cache_matches_direct_rule_checks(self):
        """Кеш пар умов образу (contexts_of) дає ті самі основи й комплекти, що й пряма перевірка правил."""
        from .engine.requirements import manual_condition
        from .engine.universal import Occasion, UniversalProblem, UniversalSpec, context_pools
        spec = UniversalSpec(3, (manual_condition(4, 10, "autumn"), manual_condition(16, 22, "autumn")),
                             (Occasion("walk"),), Occasion("dining"), 1, ("bag",))
        pr = UniversalProblem(self.profile, spec)
        pools, _ = context_pools(pr)
        outfits = [o for pool in pools for o in pool]
        bases, full = pr.bases_of(outfits)
        ref_bases, ref_full = {}, set()
        for o in outfits:
            c = o.candidate
            for k in range(len(pr.needs)):
                if pr.admissible(k, c) and pr.accessory_feasible(k, c):
                    ref_full.add((c.structure, frozenset(i.id for i in c.items)))
                    s = pr.soft(k, c)
                    cur = ref_bases.setdefault(pr.base_of(c), {}).get(k)
                    if cur is None or (s, -o.logit) < (cur[0], -cur[1].logit):
                        ref_bases[pr.base_of(c)][k] = (s, o)
        self.assertEqual(full, ref_full)
        self.assertEqual({b: {k: (s, o.candidate.ids) for k, (s, o) in rec.items()} for b, rec in bases.items()},
                         {b: {k: (s, o.candidate.ids) for k, (s, o) in rec.items()} for b, rec in ref_bases.items()})

    def test_compact_summaries_shared_items_and_days_warning(self):
        today = timezone.localdate()

        def forecast(*args, **kwargs):
            return SimpleNamespace(t_min=2, t_max=5)
        with mock.patch("outfits.weather.forecast", side_effect=forecast):
            resp = self.post(weather_mode="forecast", start=today.isoformat(), days="2", outfits="3",
                             city="Київ", city_label="Київ, Україна", city_lat="50.4", city_lon="30.5")
        result = resp.context["result"]
        self.assertTrue(result.warnings and "більше образів, ніж днів" in result.warnings[0])
        self.assertContains(resp, "Ви вибрали більше образів, ніж днів")
        for o in result.outfits:
            self.assertTrue(o.summary)
            for v in o.variants:
                occasion = v.contexts[0].split(" · ")[0]          # назва ситуації комплекту
                self.assertTrue(v.summary and all(line.startswith(occasion) and "°C" in line for line in v.summary))
        shared = {it.pk for it in result.shared}
        for o in result.outfits:
            for v in o.variants:
                self.assertTrue(shared <= {p.item.pk for p in v.outfit.items})
        self.assertEqual(set(result.timing), {"forecast", "prepare", "engine", "page"})
        manual = self.post().context["result"]       # дві ручні умови: підсумок «усі погодні умови»
        lines = [line for o in manual.outfits for line in o.summary]
        self.assertTrue(lines and all("°C" in line for line in lines))
        self.assertFalse(any("(2)" in line for line in lines))
        self.assertFalse(self.post(outfits="2").context["result"].warnings)

    def test_missing_accessory_blocks_full_coverage(self):
        from .engine import universal
        from .engine.requirements import manual_condition
        from .engine.universal import Occasion, UniversalSpec
        real = universal.choose_accessories

        def drop_first(problem, ev, groups):
            chosen, per_pick, missing, per_pair, missing_pair = real(problem, ev, groups)
            first = sorted(per_pair)[0]
            per_pair[first] = []
            missing_pair[first] = set(groups)
            missing.setdefault(first[0], set()).update(groups)
            return chosen, per_pick, missing, per_pair, missing_pair
        spec = UniversalSpec(2, (manual_condition(16, 22, "autumn"),), (Occasion("walk"),), accessories=("bag",))
        _, full = self.solve(spec)
        if not full.fully_covered:
            self.skipTest("тестовий гардероб не дає повної капсули з сумкою")
        with mock.patch.object(universal, "choose_accessories", side_effect=drop_first):
            _, res = self.solve(spec)
        self.assertFalse(res.fully_covered)
        acc = [r for r in res.requirements if r.kind == "accessories"][0]
        self.assertLess(acc.achieved, acc.required)
        broken = [v for o in res.outfits for v in o.variants if not v.complete]
        self.assertTrue(broken)
        for o in res.outfits:
            for v in o.variants:
                if not v.complete:
                    self.assertFalse(set(v.contexts) & set(o.covered_contexts))

    def test_page_save_detail_restore_and_board(self):
        resp = self.post()
        result = resp.context["result"]
        self.assertTrue(result.outfits)
        self.assertContains(resp, "Виконання вимог")
        self.assertContains(resp, "Різних образів:")
        self.assertContains(resp, "Комплектів:")
        self.assertContains(resp, "повних комплектів")
        variants = [v for o in result.outfits for v in o.variants]
        payloads = self.boards(resp)
        self.assertEqual(len(payloads), len(variants))
        self.assertEqual([p["venue"] for p in payloads], [v.result.venue_key for v in variants])
        self.assertEqual(len({p["rank"] for p in payloads}), len(payloads))
        for v in variants:
            self.assertTrue(all("°C" in c for c in v.contexts))
        resp_saved = self.client.post(reverse("capsules:save"), {"token": resp.context["draft_token"],
                                                                 "title": "Осінь", "mode": "new"})
        cap = Capsule.objects.get(profile=self.profile)
        self.assertRedirects(resp_saved, cap.get_absolute_url())
        self.assertEqual((cap.params["version"], cap.purpose, cap.scenario), (3, "travel", "city"))
        self.assertTrue(cap.params["result"]["engine_notes"])
        self.assertEqual(list(cap.notes), list(result.notes))
        self.assertIsNone(cap.date_from)
        self.assertEqual(cap.coverage, result.coverage)
        self.assertEqual(cap.needs.count(), sum(len(v.contexts) for v in variants))
        with mock.patch("capsules.engine.universal.solve_universal", side_effect=AssertionError("не перераховувати")):
            detail = self.client.get(cap.get_absolute_url())
        self.assertEqual(detail.status_code, 200)
        saved = detail.context["result"]
        self.assertEqual([[v.contexts for v in o.variants] for o in saved.outfits],
                         [[v.contexts for v in o.variants] for o in result.outfits])
        self.assertEqual([(r.label, r.achieved) for r in saved.requirements],
                         [(r.label, r.achieved) for r in result.requirements])
        self.assertEqual(len(self.boards(detail)), len(payloads))
        restored = self.client.get(self.url + f"?from={cap.pk}")
        form = restored.context["form"]
        self.assertEqual(json.loads(form["manual_conditions"].value()),
                         [{"t_min": 4.0, "t_max": 10.0}, {"t_min": 16.0, "t_max": 22.0}])
        self.assertEqual(str(form["outfits"].value()), "3")
        self.assertEqual(form["replace_id"].value(), cap.pk)
        again = self.post(replace_id=str(cap.pk))
        self.client.post(reverse("capsules:save"), {"token": again.context["draft_token"], "mode": "replace",
                                                    "replace_id": cap.pk, "title": "Осінь 2"})
        self.assertEqual(Capsule.objects.filter(profile=self.profile).count(), 1)
        self.assertEqual(Capsule.objects.get(pk=cap.pk).title, "Осінь 2")

    def test_exclusion_changes_candidates(self):
        first = self.post().context["result"]
        victim = first.items[0][0].pk
        second = self.post(excluded=str(victim)).context["result"]
        used = {it.pk for it, _ in second.items} | {it.pk for it in second.accessories} | \
            {p.item.pk for o in second.outfits for v in o.variants for p in v.outfit.items}
        self.assertNotIn(victim, used)

    def test_business_trip_requirements_and_forecast_dates(self):
        # Режим «за прогнозом» групує дні за сезоном дати: якщо поїздка припадає на межу сезонів (напр. 30.11-1.12),
        # погодних вимог законно дві. Тест перевіряє один сезон, тому «сьогодні» фіксується всередині осені.
        real_localdate = timezone.localdate
        today = date(2026, 11, 24)
        patcher = mock.patch("django.utils.timezone.localdate",
                             side_effect=lambda *a, **k: real_localdate(*a, **k) if a or k else today)
        patcher.start()
        self.addCleanup(patcher.stop)

        def forecast(*args, **kwargs):
            return SimpleNamespace(t_min=forecast.temps[0], t_max=forecast.temps[1])
        forecast.temps = (17, 23)
        with mock.patch("outfits.weather.forecast", side_effect=forecast):
            resp = self.post(travel_variant="business", weather_mode="forecast", start=today.isoformat(), days="2",
                             city="Київ", city_label="Київ, Україна", city_lat="50.4", city_lon="30.5")
        reqs = resp.context["result"].requirements
        self.assertEqual([r.kind for r in reqs], ["total", "weather"])          # лише робота, без прогулянки
        self.assertTrue(reqs[1].label.startswith("Робота, офіс"))
        self.client.post(reverse("capsules:save"), {"token": resp.context["draft_token"], "mode": "new", "title": ""})
        cap = Capsule.objects.get(profile=self.profile)
        self.assertEqual((cap.date_from, cap.date_to), (today, today + timedelta(days=1)))
        self.assertEqual(cap.location_name, "Київ, Україна")

    def test_season_mode_result_carries_explanation(self):
        resp = self.post(weather_mode="season", manual_conditions=None)
        self.assertContains(resp, "Підбір за сезоном речей без урахування конкретної температури")
        self.assertEqual([r.kind for r in resp.context["result"].requirements], ["total", "weather"])
