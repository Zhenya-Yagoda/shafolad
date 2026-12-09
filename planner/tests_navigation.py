"""Тестування навігації та підписів образів у календарі.

Перевіряються заголовки кешування, формування компактних підписів за збереженими знімками подій
без додаткових запитів до БД, відповідність навігаційних посилань карткам підтверджених образів,
узгодженість версій статичних ресурсів і відсутність автоматичної прокрутки в коді збереження.

Фактичну поведінку JavaScript у браузері ці тести не перевіряють.
"""
import re
from datetime import date, time
from pathlib import Path
from unittest import mock

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags

from .models import PlannedOutfit, PlannedOutfitEvent
from .services.plans import event_snapshot
from .tests import Base, make_event

TODAY = date(2026, 11, 20)
DAY = date(2026, 11, 24)
ROOT = Path(__file__).resolve().parent


def make_plan(profile, day, slot, events, *, separate=False):
    plan = PlannedOutfit.objects.create(
        profile=profile, day=day, slot=slot, separate=separate, group_key=",".join(str(e.pk) for e in events),
        source="recommended", shown_position=1, rank=1, confirmed_at=timezone.now())
    PlannedOutfitEvent.objects.bulk_create([PlannedOutfitEvent(plan=plan, event=e, snapshot=event_snapshot(e))
                                            for e in events])
    return plan


class CalendarNavigationTests(Base):
    """Календар: кешування, підписи підтверджених образів, посилання на картки, ізоляція даних."""

    def setUp(self):
        super().setUp()
        p = mock.patch("django.utils.timezone.localdate", return_value=TODAY)
        p.start()
        self.addCleanup(p.stop)

    def period(self):
        return self.client.get(reverse("planner:calendar_period") + f"?start={DAY:%Y-%m-%d}&days=7")

    def test_period_is_revalidated_on_return(self):
        response = self.period()
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-cache", response["Cache-Control"])
        self.assertIn("private", response["Cache-Control"])
        self.assertNotIn("no-store", response["Cache-Control"])     # кеш «Назад» дозволено - скрипт оновлює сторінку
        self.assertContains(response, "data-planner-period")
        self.assertContains(response, "planner/planner.js")

    def test_labels_from_event_links(self):
        work = make_event(self.profile, title="Робота", day=DAY, start_time=time(9), end_time=time(17))
        study = make_event(self.profile, title="Навчання", day=DAY, event_type="study", start_time=time(18),
                           end_time=time(20))
        party = make_event(self.profile, title="Вечірка", day=DAY, event_type="party", start_time=time(21),
                           end_time=time(23), separate_outfit=True)
        main = make_plan(self.profile, DAY, "main", [work, study])
        sep = make_plan(self.profile, DAY, f"event-{party.pk}", [party], separate=True)
        alone = make_event(self.profile, title="Прогулянка", day=date(2026, 11, 25), event_type="walk",
                           start_time=None, end_time=None)
        single = make_plan(self.profile, date(2026, 11, 25), "main", [alone])
        html = self.period().content.decode()
        text = strip_tags(html)
        self.assertIn("Основний образ: «Робота» і «Навчання»", text)                         # є окремий того дня
        self.assertIn('title="«Робота» (09:00–17:00), «Навчання» (18:00–20:00)"', html)
        self.assertIn("Окремий образ: «Вечірка», 21:00–23:00", text)
        self.assertIn("Образ дня: «Прогулянка», весь день", text)                           # окремого немає
        for plan in (main, sep, single):
            day_url = reverse("planner:calendar_day", args=[plan.day.isoformat()])
            self.assertIn(f'href="{day_url}#plan-{plan.pk}"', html)
        # окремий образ ще не збережено, але подію позначено «Окремий образ» - основний так і називається
        sep.delete()
        self.assertIn("Основний образ: «Робота» і «Навчання»", strip_tags(self.period().content.decode()))

    def test_many_events_compact_and_snapshot_after_rename(self):
        events = [make_event(self.profile, title=t, day=DAY, start_time=time(8 + 2 * k), end_time=time(9 + 2 * k))
                  for k, t in enumerate(("Робота", "Обід", "Зустріч", "Тренування"))]
        make_plan(self.profile, DAY, "main", events)
        events[0].title = "Нова назва"
        events[0].save()
        html = self.period().content.decode()
        # знімок на момент підтвердження
        self.assertIn("Образ дня: «Робота», «Обід» та ще 2", strip_tags(html))
        self.assertIn("«Тренування» (14:00–15:00)", html)                                    # повний перелік - у title
        events[1].delete()                                                                    # зв'язок порожній, знімок лишився
        self.assertIn("«Робота», «Обід» та ще 2", self.period().content.decode())

    def test_labels_add_no_queries(self):
        """Перевіряє, що формування підписів із попередньо завантажених знімків не збільшує
        кількість запитів до БД. Запит профілю для кожного плану належить перевірці актуальності.
        """
        from . import views

        def count():
            with CaptureQueriesContext(connection) as q:
                self.period()
            return len(q.captured_queries)
        for k in range(4):
            d = date(2026, 11, 24 + k)
            events = [make_event(self.profile, title=f"E{k}{n}", day=d) for n in range(3)]
            make_plan(self.profile, d, "main", events[:2])
            make_plan(self.profile, d, f"event-{events[2].pk}", events[2:], separate=True)
        with_labels = count()
        with mock.patch.object(views, "_label_plan", lambda pv, has_separate: None):
            without = count()
        self.assertEqual(with_labels, without)

    def test_calendar_links_lead_to_existing_plan_cards(self):
        """Кожне посилання з календаря (#plan-<номер>) веде до сторінки дня, де є елемент із таким id."""
        work = make_event(self.profile, title="Робота", day=DAY)
        party = make_event(self.profile, title="Вечірка", day=DAY, event_type="party", start_time=time(19),
                           end_time=time(23), separate_outfit=True)
        make_plan(self.profile, DAY, "main", [work])
        make_plan(self.profile, DAY, f"event-{party.pk}", [party], separate=True)
        past = make_event(self.profile, title="Минуле", day=date(2026, 11, 19))
        make_plan(self.profile, date(2026, 11, 19), "main", [past])
        hrefs = set()
        for start in ("2026-11-24", "2026-11-17"):
            html = self.client.get(reverse("planner:calendar_period") + f"?start={start}&days=7").content.decode()
            hrefs |= set(re.findall(r'href="([^"]+#plan-\d+)"', html))
        self.assertEqual(len(hrefs), 3)
        for href in hrefs:
            path, anchor = href.split("#")
            page = self.client.get(path)
            self.assertEqual(page.status_code, 200, href)
            self.assertContains(page, f'id="{anchor}"', count=1)
        # план без поточних подій (подію видалено) теж має картку на сторінці дня
        work.delete()
        html = self.period().content.decode()
        href = re.findall(r'href="([^"]+#plan-\d+)"', html)[0]
        self.assertContains(self.client.get(href.split("#")[0]), f'id="{href.split("#")[1]}"')

    def test_other_profile_plans_not_shown(self):
        other_event = make_event(self.other.profile, title="Чужа подія", day=DAY)
        make_plan(self.other.profile, DAY, "main", [other_event])
        html = self.period().content.decode()
        self.assertNotIn("Чужа подія", html)
        self.assertNotIn("#plan-", html)


class StaticAssetsTests(Base):
    """Версії статичних файлів, панель групового збереження й поведінка скрипта у вихідному коді."""

    def test_same_versions_in_calendar_templates(self):
        versions = set()
        for name in ("period.html", "plan.html", "day.html", "event_form.html"):
            text = (ROOT / "templates" / "planner" / name).read_text(encoding="utf-8")
            found = re.findall(r"planner/planner\.(css|js)' %\}\?v=(\d+)", text)
            self.assertTrue(found, name)
            versions |= {v for _, v in found}
        self.assertEqual(len(versions), 1, versions)

    def test_batch_bar_and_script(self):
        plan_html = (ROOT / "templates" / "planner" / "plan.html").read_text(encoding="utf-8")
        self.assertIn("data-batch-details", plan_html)
        self.assertIn("data-batch-calendar", plan_html)
        js = (ROOT / "static" / "planner" / "planner.js").read_text(encoding="utf-8")
        show = js[js.index("function showResult"):js.index("function openReplace")]
        self.assertNotIn("scrollIntoView", show)                    # без автоматичної прокрутки до переліку
        self.assertIn("keepPosition(", show)
        self.assertIn('result.scrollIntoView({block: "start"})', js)   # лише за кнопкою «Подробиці»
        reload_part = js[js.index("var periodPage"):]
        self.assertIn("e.persisted || fromHttpCache()", reload_part)  # лише копія з кешу, без циклу
        self.assertIn('nav.type === "back_forward"', reload_part)

    def test_plan_page_renders_bar_links(self):
        response = self.client.get(reverse("planner:calendar_plan") + "?day=2026-11-24")
        self.assertContains(response, 'data-batch-calendar')
        self.assertContains(response, reverse("planner:calendar_period") + "?start=2026-11-24")
        self.assertContains(response, 'id="batch-result"')
