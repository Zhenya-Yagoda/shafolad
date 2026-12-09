"""Капсули, читабельність результату: підписи комплектів, «Умови докладно», вилучення речей, сортування й
рядки «Мої капсули». Перевіряється лише подання результату, без алгоритму й бази даних.
"""
import re
import unittest
from datetime import date, datetime, timedelta, timezone as dt_tz
from pathlib import Path
from types import SimpleNamespace

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from .tests_v3 import MODEL_READY, TMP_MEDIA_V3, CapsuleV3RealTests


def forecast(days, t_min, t_max, label="холодно"):
    return SimpleNamespace(t_min=t_min, t_max=t_max, days=tuple(days), label=label)


def manual(t_min, t_max):
    return SimpleNamespace(t_min=t_min, t_max=t_max, days=(), label=f"{t_min}…{t_max} °C, осінь")


class WeatherTextTests(SimpleTestCase):
    """Погода комплекту одним рядком: дні прогнозу, ручні діапазони, сезон."""

    def test_forecast_all_days_and_subset(self):
        from .services_v3 import weather_text
        d = [date(2026, 11, 18) + timedelta(days=i) for i in range(5)]
        conds = (forecast([d[0], d[2], d[3]], 1.8, 9.8), forecast([d[1]], 7.6, 11.9), forecast([d[4]], -0.2, 4.6))
        self.assertEqual(weather_text(conds, (0, 1, 2)), "усі дні (18–22.11) · від 0 до 12 °C")
        self.assertEqual(weather_text(conds, (0, 1)), "18, 19, 20, 21.11 · від 2 до 12 °C")
        self.assertEqual(weather_text(conds, (2,)), "22.11 · від 0 до 5 °C")

    def test_forecast_across_months(self):
        from .services_v3 import weather_text
        conds = (forecast([date(2026, 11, 30)], 1, 3), forecast([date(2026, 12, 1)], 0, 2))
        self.assertEqual(weather_text(conds, (0, 1)), "усі дні (30.11–01.12) · від 0 до 3 °C")
        self.assertEqual(weather_text(conds, (0,)), "30.11 · від 1 до 3 °C")

    def test_manual_ranges_and_long_list(self):
        from .services_v3 import weather_text
        conds = tuple(manual(t, t + 6) for t in range(0, 30, 6))
        self.assertEqual(weather_text(conds[:2], (0, 1)), "0…6 °C, 6…12 °C")
        self.assertEqual(weather_text(conds, range(5)), "усі діапазони · від 0 до 30 °C")
        self.assertEqual(weather_text(conds, (0, 1, 2, 3)), "4 діапазони з 5 · від 0 до 24 °C")

    def test_season_and_single_condition(self):
        from .services_v3 import condition_text, weather_text
        season = SimpleNamespace(t_min=None, t_max=None, days=(), label="осінь, без температури")
        self.assertEqual(weather_text((season,), (0,)), "осінь, без температури")
        self.assertEqual(condition_text(season), "осінь, без температури")
        self.assertEqual(condition_text(forecast([date(2026, 11, 19)], 7.6, 11.9)), "19.11 · від 8 до 12 °C")
        self.assertEqual(condition_text(manual(16, 22)), "16…22 °C")
        self.assertEqual(condition_text(manual(-0.4, 3)), "0…3 °C")       # без «-0»


class KitLinesTests(SimpleTestCase):
    """Рядки підпису комплекту й потреба в «Умови докладно»."""

    def problem(self, conds, n_occ=2, dressy=False):
        occs = tuple(SimpleNamespace(event=e) for e in ("walk", "dining")[:n_occ])
        ctx_index = {(oi, wi): oi * len(conds) + wi for oi in range(n_occ) for wi in range(len(conds))}
        return SimpleNamespace(ctx_index=ctx_index, spec=SimpleNamespace(
            conditions=conds, occasions=occs if not dressy else occs[:1],
            dressy=SimpleNamespace(event="dining") if dressy else None))

    def test_same_weather_merged_different_weather_split(self):
        from .services_v3 import _kit_lines, _needs_details
        labels = {"walk": "Прогулянка", "dining": "Ресторан, театр"}
        conds = (manual(8, 14), manual(14, 20))
        pr = self.problem(conds)
        self.assertEqual(_kit_lines(pr, {0, 1, 2, 3}, labels),
                         [{"who": "Прогулянка; Ресторан, театр", "weather": "8…14 °C, 14…20 °C"}])
        self.assertEqual(_kit_lines(pr, {0, 1, 2}, labels),
                         [{"who": "Прогулянка", "weather": "8…14 °C, 14…20 °C"},
                          {"who": "Ресторан, театр", "weather": "8…14 °C"}])
        self.assertFalse(_needs_details(pr, {0, 1}))                    # нічого не додає до підпису

    def test_details_for_forecast_and_long_lists(self):
        from .services_v3 import _needs_details
        f = (forecast([date(2026, 11, 18)], 1, 9), forecast([date(2026, 11, 19)], 7, 11))
        self.assertTrue(_needs_details(self.problem(f, 1), {0}))
        long = tuple(manual(t, t + 2) for t in range(0, 10, 2))
        self.assertTrue(_needs_details(self.problem(long, 1), set(range(5))))


class StaticLayoutTests(SimpleTestCase):
    """Скрипт вилучення речей і стан повторного формування."""

    def read(self, rel):
        return (Path(settings.BASE_DIR) / "capsules" / rel).read_text(encoding="utf-8")

    def test_exclude_marks_items_and_runs_once(self):
        js = self.read("static/capsules/capsules_v3.js")
        self.assertIn("data-exclude-apply", js)
        self.assertIn("Формуємо капсулу знову…", js)
        self.assertIn("Вилучено речей: ", js)
        # клік по «Вилучити» лише позначає річ; новий підбір - тільки з панелі
        handler = js[js.index("var ex = e.target.closest"):js.index("data-exclude-cancel]\")) {")]
        self.assertNotIn("rerun()", handler)

    def test_busy_state_only_after_real_submit(self):
        js = self.read("static/capsules/capsules_v3.js")
        rerun = js[js.index("function rerun("):js.index("function renderPending(")]
        # кнопки блокуються в обробнику submit, а не перед requestSubmit: скасоване надсилання їх не блокує
        self.assertLess(rerun.index("form.requestSubmit()"), rerun.index("setBusy(true)"))
        self.assertIn("else { setBusy(true); form.submit(); }", rerun)   # form.submit() не викликає подію submit
        self.assertIn("if (!sending) {", rerun)                         # надсилання не відбулося:
        self.assertIn("if (field) field.value = previous;", rerun)       # поле вилучених повертається
        submit = js[js.index('form.addEventListener("submit"'):]
        self.assertIn("if (!e.defaultPrevented) setBusy(true);", submit)
        self.assertIn("if (sending) { e.preventDefault(); return; }", submit)
        self.assertIn('addEventListener("pageshow"', submit)
        self.assertIn("setBusy(false)", submit)


class SortTests(TestCase):
    """Сортування «Мої капсули» і розмітка рядків."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(email="capsule-sort@example.net",
                                                         password="test-password-123")
        self.client.force_login(self.user)
        from .models import Capsule
        base = datetime(2026, 11, 1, tzinfo=dt_tz.utc)
        rows = (("Сезонна стара", "seasonal", None, 1), ("Поїздка пізня", "travel", date(2026, 12, 20), 2),
                ("Сезонна нова", "seasonal", None, 4), ("Поїздка рання", "travel", date(2026, 11, 25), 3))
        for title, purpose, start, n in rows:
            cap = Capsule.objects.create(profile=self.user.profile, title=title, purpose=purpose, scenario="city",
                                         weather_mode="forecast" if start else "season", date_from=start,
                                         date_to=start, params={"version": 3, "result": {}})
            Capsule.objects.filter(pk=cap.pk).update(created_at=base + timedelta(days=n))

    def titles(self, sort=None):
        url = reverse("capsules:list") + (f"?sort={sort}" if sort else "")
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        return re.findall(r'<h2 class="h6 mb-1"><a href="[^"]+">([^<]+)</a>', page.content.decode())

    def test_orders(self):
        self.assertEqual(self.titles(), ["Сезонна нова", "Поїздка рання", "Поїздка пізня", "Сезонна стара"])
        self.assertEqual(self.titles("new"), self.titles())
        self.assertEqual(self.titles("date"), ["Поїздка рання", "Поїздка пізня", "Сезонна нова", "Сезонна стара"])
        self.assertEqual(self.titles("kind"), ["Поїздка рання", "Поїздка пізня", "Сезонна нова", "Сезонна стара"])
        self.assertEqual(self.titles("bogus"), self.titles())

    def test_rows_layout_and_selected_sort(self):
        page = self.client.get(reverse("capsules:list") + "?sort=date")
        self.assertContains(page, 'class="sl-card sl-capsule-row"', count=4)
        self.assertContains(page, '<option value="date" selected>')
        self.assertContains(page, "sl-capsule-row-actions")


@unittest.skipUnless(MODEL_READY, r"потрібні torch і outfits\engine\model\model_seed42.pt")
@override_settings(MEDIA_ROOT=TMP_MEDIA_V3, OUTFIT_VISUALIZATION_ENABLED=True)
class ResultLayoutTests(TestCase):
    """З моделлю C: нумерація комплектів, панель вилучення, підписи у збереженій капсулі."""

    setUp = CapsuleV3RealTests.setUp
    post = CapsuleV3RealTests.post

    def test_kits_numbered_without_fit_line_and_exclude_bar(self):
        resp = self.post()
        html = resp.content.decode()
        result = resp.context["result"]
        self.assertNotIn("Підходить для:", html)
        self.assertIn("data-exclude-bar", html)
        self.assertIn('aria-pressed="false">Вилучити</button>', html)
        self.assertIn("data-capsule-busy", html)
        for o in result.outfits:
            for n, v in enumerate(o.variants, 1):
                head = re.search(rf'id="capsule-variant-{v.rank}">(.*?)</h4>', html, re.S).group(1)
                self.assertTrue(head.startswith(f"Комплект {n}"), head)
                self.assertTrue(v.lines)
                self.assertFalse(v.details)                             # дві ручні умови: подробиці не потрібні
        self.assertNotIn("Умови докладно", html)
        weather = [r.label for r in result.requirements if r.kind == "weather"]
        self.assertTrue(weather and all("°C" in w and "осінь" not in w for w in weather))

    def test_saved_capsule_keeps_lines_and_old_snapshot_still_renders(self):
        from .models import Capsule
        resp = self.post()
        self.client.post(reverse("capsules:save"), {"token": resp.context["draft_token"], "title": "L", "mode": "new"})
        cap = Capsule.objects.get(profile=self.profile, title="L")
        page = self.client.get(cap.get_absolute_url())
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, "data-exclude-bar")
        first = resp.context["result"].outfits[0].variants[0]
        self.assertContains(page, first.lines[0]["weather"])
        # знімок без рядкових підписів (попередній формат): показуються стислі підписи з «Умови докладно»
        params = cap.params
        for o in params["result"]["outfits"]:
            o.pop("variant_lines", None)
            o.pop("variant_details", None)
        Capsule.objects.filter(pk=cap.pk).update(params=params)
        old = self.client.get(cap.get_absolute_url())
        self.assertEqual(old.status_code, 200)
        self.assertContains(old, "Умови докладно")


class KitGridClassTests(SimpleTestCase):
    """Клас сітки комплектів за їх кількістю (шаблон і CSS) і заголовок довідки без значка."""

    def test_grid_class_by_kit_count(self):
        from django.template import Context, Template
        tpl = Template('{% for o in outfits %}<div class="sl-kit-grid sl-kits-{% if o.variants|length >= 5 %}many'
                       '{% else %}{{ o.variants|length }}{% endif %}">{% endfor %}')
        outfits = [SimpleNamespace(variants=[0] * n) for n in (1, 2, 3, 4, 5, 7)]
        html = tpl.render(Context({"outfits": outfits}))
        self.assertEqual(re.findall(r"sl-kits-(\w+)", html), ["1", "2", "3", "4", "many", "many"])
        result = (Path(settings.BASE_DIR) / "capsules/templates/capsules/_universal_result.html").read_text(
            encoding="utf-8")
        self.assertIn('sl-kits-{% if o.variants|length >= 5 %}many{% else %}{{ o.variants|length }}{% endif %}', result)
        css = (Path(settings.BASE_DIR) / "capsules/static/capsules/capsules_v3.css").read_text(encoding="utf-8")
        self.assertIn(".sl-kit-grid.sl-kits-1 { grid-template-columns: 1fr; }", css)
        self.assertIn(".sl-kit-grid.sl-kits-2, .sl-kit-grid.sl-kits-4", css)

    def test_help_summary_has_no_icon(self):
        page = (Path(settings.BASE_DIR) / "capsules/templates/capsules/builder_v3.html").read_text(encoding="utf-8")
        self.assertIn('<summary class="sl-params-summary">Як працюють капсули?</summary>', page)
