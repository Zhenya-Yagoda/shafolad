"""Тестування підписів рекомендованого образу й нумерованих альтернатив,
відображення ознаки персоналізації лише за наявності персональних даних
та станів перемикачів подій календаря."""
import io
from datetime import date, time
from unittest import mock

from django.core.management import call_command
from django.urls import reverse

from outfits.services.day_outfits import GroupResult
from outfits.services.recommendation import OutfitView

from .tests import Base, make_event

TODAY = date(2026, 11, 20)


def result(*streams):
    return GroupResult(outfits=[OutfitView(n, 0.5, [], [], {"stream": s}, 0.0) for n, s in enumerate(streams, start=1)])


class LabelTests(Base):
    """Підписи образів і перемикачі подій на сторінках календаря."""

    def setUp(self):
        super().setUp()
        p = mock.patch("django.utils.timezone.localdate", return_value=TODAY)
        p.start()
        self.addCleanup(p.stop)

    def pages(self):
        with mock.patch("outfits.services.day_outfits.run_group", side_effect=lambda *a, **k: result("C", "P", "C")):
            frag = self.client.get(reverse("planner:calendar_day_fragment", args=["2026-11-24"]) + "?run=1")
            day = self.client.get(reverse("planner:calendar_day", args=["2026-11-24"]) + "?run=1")
        return frag, day

    def test_no_stream_codes_and_numbered_alternatives(self):
        make_event(self.profile, t_min=1, t_max=5)
        frag, day = self.pages()
        for page in (frag, day):
            html = page.content.decode()
            self.assertIn("Рекомендований образ", html)
            self.assertIn("Альтернатива 1", html)
            self.assertIn("Альтернатива 2", html)
            self.assertNotIn("з урахуванням уподобань", html)          # персональних даних немає

    def test_personal_caption_only_for_p_with_personal_data(self):
        from wardrobe.models import PREF_PREFERRED, Color, ProfileColor
        call_command("load_reference_data", stdout=io.StringIO())
        ProfileColor.objects.create(profile=self.profile, color=Color.objects.first(), preference=PREF_PREFERRED)
        make_event(self.profile, t_min=1, t_max=5)
        frag, day = self.pages()
        self.assertContains(frag, "з урахуванням уподобань", count=1)       # лише альтернатива з потоку P
        self.assertContains(day, "з урахуванням уподобань", count=1)

    def test_event_switches_show_state(self):
        on = make_event(self.profile, title="Робота", t_min=1, t_max=5)
        off = make_event(self.profile, title="Кава", included=False, start_time=time(19), end_time=time(20))
        page = self.client.get(reverse("planner:calendar_period") + "?start=2026-11-24")
        html = page.content.decode()
        self.assertEqual(html.count('role="switch"'), 4)
        self.assertIn(f'form="toggle-inc-{on.pk}" role="switch" aria-checked="true"', html)
        self.assertIn(f'form="toggle-inc-{off.pk}" role="switch" aria-checked="false"', html)
        self.assertIn(f'form="toggle-sep-{off.pk}" role="switch" aria-checked="false" disabled', html)
        self.assertIn("Змінити", html)
        self.assertIn(reverse("planner:calendar_event_delete", args=[on.pk]), html)
        self.assertContains(page, "Видалити", count=2)
        # перемикач і далі змінює стан тією самою POST-дією
        self.client.post(reverse("planner:calendar_event_toggle", args=[on.pk]), {"field": "separate_outfit"})
        on.refresh_from_db()
        self.assertTrue(on.separate_outfit)
        page = self.client.get(reverse("planner:calendar_period") + "?start=2026-11-24")
        self.assertContains(page, f'form="toggle-sep-{on.pk}" role="switch" aria-checked="true"')
