"""Навігація (templates/base.html): нижня мобільна панель із чотирьох розділів, «Параметри» в шапці, активний
розділ за простором імен маршруту - однаково внизу й угорі; вихід - POST; для гостя й ролі «адміністратор» нижньої
панелі немає."""
import re
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.urls import reverse

from accounts.models import ROLE_ADMIN
from wardrobe import tests_analytics as base             

BOTTOM = [("Гардероб", "wardrobe:item_list"), ("Образи", "outfits:recommendations"), ("Капсули", "capsules:builder"),
          ("Календар", "planner:calendar_period")]
TOP = BOTTOM + [("Додати річ", "wardrobe:item_create"), ("Параметри", "wardrobe:profile_parameters")]


def bottom_nav(html):
    m = re.search(r'<nav class="sl-bottom-nav".*?</nav>', html, re.S)
    return m.group(0) if m else ""


def top_nav(html):
    m = re.search(r'<nav class="sl-nav".*?</nav>', html, re.S)
    return m.group(0) if m else ""


def links(nav):
    """[(адреса, активний, текст)] посилань навігації."""
    out = []
    for attrs, body in re.findall(r"<a ([^>]*)>(.*?)</a>", nav, re.S):
        href = re.search(r'href="([^"]+)"', attrs).group(1)
        text = re.sub(r"<[^>]+>", " ", body)
        out.append((href, 'aria-current="page"' in attrs, " ".join(text.split())))
    return out


class NavigationTests(base.Base):
    def setUp(self):
        super().setUp()
        from capsules.models import Capsule
        from outfits.models import WearRecord
        self.item_obj = self.item(cost=Decimal("100"))
        self.record = WearRecord.objects.create(profile=self.profile, worn_on=date.today())
        self.capsule = Capsule.objects.create(profile=self.profile, title="Т", scenario="trip", weather_mode="season")

    def html(self, url):
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200, url)
        return r.content.decode()

    def test_bottom_nav_has_exactly_four_sections(self):
        nav = links(bottom_nav(self.html(reverse("wardrobe:item_list"))))
        self.assertEqual([(href, text) for href, _, text in nav], [(reverse(n), label) for label, n in BOTTOM])
        html = bottom_nav(self.html(reverse("wardrobe:item_list")))
        self.assertNotIn(reverse("wardrobe:item_create"), html)
        self.assertNotIn(reverse("wardrobe:profile_parameters"), html)
        self.assertNotIn("sl-bottom-add", html)

    def test_header_keeps_desktop_links_params_and_post_logout(self):
        html = self.html(reverse("wardrobe:item_list"))
        top = top_nav(html)
        self.assertEqual([(href, text) for href, _, text in links(top)],
                         [(reverse("wardrobe:item_list"), "Гардероб"), (reverse("outfits:recommendations"), "Образи"),
                          (reverse("capsules:builder"), "Капсули"), (reverse("planner:calendar_period"), "Календар"),
                          (reverse("wardrobe:item_create"), "Додати річ"),
                          (reverse("wardrobe:profile_parameters"), "Параметри Параметри")])
        params = re.search(r'<a class="sl-nav-link sl-nav-params"[^>]*>.*?</a>', top, re.S).group(0)
        self.assertNotIn("d-none d-xl-inline-flex", params)             # видно й на телефоні
        self.assertIn('title="Параметри"', params)
        self.assertIn('<span class="visually-hidden d-sm-none">Параметри</span>', params)
        self.assertRegex(top, r'<form method="post" action="' + reverse("accounts:logout") + r'"[^>]*>\s*<input type="hidden" name="csrfmiddlewaretoken"')
        self.assertIn('title="Вийти"', top)
        for href in (reverse("wardrobe:item_list"), reverse("outfits:recommendations"), reverse("capsules:builder"),
                     reverse("planner:calendar_period"), reverse("wardrobe:item_create")):
            link = re.search(r'<a class="([^"]*)" href="' + re.escape(href) + '"', top).group(1)
            self.assertIn("d-none d-xl-inline-flex", link)                # на телефоні - лише нижня панель

    def active(self, url):
        html = self.html(url)
        bottom = [text for _, on, text in links(bottom_nav(html)) if on]
        top = [text.split(" ")[0] if text.startswith("Параметри") else text
               for _, on, text in links(top_nav(html)) if on]
        return bottom, top

    def test_active_section_on_nested_pages(self):
        today = date.today()
        cases = [
            (reverse("wardrobe:item_list"), ["Гардероб"], ["Гардероб"]),
            (reverse("wardrobe:analytics"), ["Гардероб"], ["Гардероб"]),
            (reverse("wardrobe:item_detail", args=[self.item_obj.pk]), ["Гардероб"], ["Гардероб"]),
            (reverse("wardrobe:item_edit", args=[self.item_obj.pk]), ["Гардероб"], ["Гардероб"]),
            (reverse("wardrobe:item_create"), ["Гардероб"], ["Додати річ"]),   # угорі - лише «Додати річ»
            (reverse("wardrobe:profile_parameters"), [], ["Параметри"]),
            (reverse("outfits:recommendations"), ["Образи"], ["Образи"]),
            (reverse("outfits:wear_list"), ["Образи"], ["Образи"]),
            (reverse("outfits:wear_create"), ["Образи"], ["Образи"]),
            (reverse("outfits:wear_edit", args=[self.record.pk]), ["Образи"], ["Образи"]),
            (reverse("outfits:rating_list"), ["Образи"], ["Образи"]),
            (reverse("outfit_genai:gallery"), ["Образи"], ["Образи"]),
            (reverse("capsules:builder"), ["Капсули"], ["Капсули"]),
            (reverse("capsules:list"), ["Капсули"], ["Капсули"]),
            (reverse("capsules:detail", args=[self.capsule.pk]), ["Капсули"], ["Капсули"]),
            (reverse("capsules:rating_list"), ["Капсули"], ["Капсули"]),
            (reverse("planner:calendar_period"), ["Календар"], ["Календар"]),
            (reverse("planner:calendar_day", args=[(today + timedelta(days=1)).isoformat()]), ["Календар"], ["Календар"]),
            (reverse("planner:calendar_event_new"), ["Календар"], ["Календар"]),
        ]
        for url, bottom, top in cases:
            with self.subTest(url=url):
                self.assertEqual(self.active(url), (bottom, top))

    def test_logout_still_post(self):
        self.assertEqual(self.client.get(reverse("accounts:logout")).status_code, 405)
        r = self.client.post(reverse("accounts:logout"))
        self.assertEqual(r.status_code, 302)
        html = self.client.get(reverse("accounts:login")).content.decode()
        self.assertEqual(bottom_nav(html), "")

    def test_guest_and_admin_role_unchanged(self):
        self.client.logout()
        html = self.client.get(reverse("accounts:login")).content.decode()
        self.assertEqual(bottom_nav(html), "")
        self.assertEqual([text for _, _, text in links(top_nav(html))], ["Вхід", "Реєстрація"])
        self.assertNotIn(reverse("wardrobe:profile_parameters"), html)
        admin = get_user_model().objects.create_user(email="nav-admin@example.net", password="S3cure-pass-123",
                                                     role=ROLE_ADMIN)
        self.client.force_login(admin)
        html = self.client.get(reverse("wardrobe:home"), follow=True).content.decode()   # -> «Статистика»
        self.assertEqual(bottom_nav(html), "")
        self.assertNotIn(reverse("wardrobe:profile_parameters"), html)
        self.assertIn('title="Вийти"', html)

    def test_css_breakpoint_touch_targets_and_four_columns(self):
        """Межа 1200 px: нижня панель (4 колонки, єдине визначення) і відступ вмісту - до 1199,98 px;
        область натискання в шапці - там само; липкі панелі календаря й капсул - над нижньою панеллю."""
        css = open("wardrobe/static/shafolad/css/shafolad.css", encoding="utf-8").read()
        nav = css[css.index(".sl-bottom-nav {"):css.index("}", css.index(".sl-bottom-nav {"))]
        self.assertIn("grid-template-columns: repeat(4, minmax(0, 1fr));", nav)
        self.assertNotIn("repeat(3, 1fr)", css)
        self.assertNotIn(".sl-bottom-nav { grid-template-columns", css)                  # без повторного визначення
        self.assertRegex(css, r"@media \(min-width: 1200px\) \{\s*\.sl-bottom-nav \{ display: none; \}\s*"
                              r"body\.sl-has-bottom-nav main \{ padding-bottom: 3rem; \}")
        self.assertIn("body.sl-has-bottom-nav main { padding-bottom: calc(84px + env(safe-area-inset-bottom, 0px)); }", css)
        self.assertRegex(css, r"@media \(max-width: 1199\.98px\) \{\s*\.sl-nav \.sl-nav-link \{ min-width: 44px; min-height: 44px;")
        self.assertRegex(css, r"body\.sl-has-bottom-nav \.sl-planner-run,\s*body\.sl-has-bottom-nav \.sl-exclude-bar \{ bottom: calc\(62px")
        self.assertNotIn("sl-bottom-add", css)
        self.assertNotRegex(css, r"\.sl-bottom-nav \{ display: none; \}[^@]*@media \(min-width: 768px\)")
        self.assertNotIn("min-width: 768px) {\n  .sl-bottom-nav", css)
        html = self.html(reverse("wardrobe:item_list"))
        self.assertNotIn("d-md-inline-flex", top_nav(html))
        self.assertIn("meta name=\"viewport\" content=\"width=device-width, initial-scale=1, viewport-fit=cover\"", html)
