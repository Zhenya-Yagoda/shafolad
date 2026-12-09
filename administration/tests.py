"""Адміністративна підсистема: доступ, облікові записи,
блокування й відновлення, агрегована статистика, періоди, порожні стани, приватність.
Синтетичні дані - лише в цих тестах."""
import io
from datetime import date, datetime, time, timedelta

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.db import connection
from django.db.models import Model
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import URLPattern, URLResolver, get_resolver, reverse
from django.utils import timezone

from accounts.models import ROLE_ADMIN, Profile
from administration import stats
from administration.views import ACCOUNT_FIELDS, PAGE_SIZE
from capsules.models import Capsule, CapsuleRating
from outfit_genai.models import STATUS_DONE, STATUS_FAILED, STATUS_PENDING, STATUS_UNKNOWN, GeneratedOutfitImage
from outfits.models import OutfitRating, WearRecord, WearRecordItem
from planner.models import PlannedOutfit, PlannerEvent
from wardrobe.models import Color, Item, Subcategory

User = get_user_model()
PASSWORD = "S3cure-pass-123"
TODAY = date(2026, 11, 22)
ADMIN_URLS = ("administration:home", "administration:accounts", "administration:statistics")


def at(day, hh=12, mm=0):
    return timezone.make_aware(datetime.combine(day, time(hh, mm)))


class Base(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email="boss@example.net", password=PASSWORD, role=ROLE_ADMIN)
        self.user = User.objects.create_user(email="olena@example.net", password=PASSWORD)
        self.admin_client = Client()
        self.admin_client.force_login(self.admin)

    def status_url(self, user):
        return reverse("administration:account_status", args=[user.pk])


class AccessTests(Base):
    def test_admin_pages_open_for_admin(self):
        self.assertRedirects(self.admin_client.get(reverse("administration:home")), reverse("administration:statistics"))
        for name in ADMIN_URLS[1:]:
            self.assertEqual(self.admin_client.get(reverse(name)).status_code, 200, name)

    def test_guest_is_sent_to_login(self):
        for url in [reverse(n) for n in ADMIN_URLS] + [self.status_url(self.user) + "?action=block"]:
            r = self.client.get(url)
            self.assertEqual(r.status_code, 302, url)
            self.assertTrue(r["Location"].startswith(reverse("accounts:login")), url)
        r = self.client.post(self.status_url(self.user), {"action": "block"})
        self.assertEqual(r.status_code, 302)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)

    def test_regular_user_gets_403_even_with_staff_flags(self):
        staff = User.objects.create_user(email="staff@example.net", password=PASSWORD, is_staff=True, is_superuser=True)
        other = User.objects.create_user(email="victim@example.net", password=PASSWORD)
        for u in (self.user, staff):
            c = Client()
            c.force_login(u)
            for name in ADMIN_URLS:
                self.assertEqual(c.get(reverse(name)).status_code, 403, (u.email, name))
            self.assertEqual(c.get(self.status_url(other) + "?action=block").status_code, 403)
            self.assertEqual(c.post(self.status_url(other), {"action": "block"}).status_code, 403)
        other.refresh_from_db()
        self.assertTrue(other.is_active)

    def test_inactive_admin_has_no_access(self):
        User.objects.filter(pk=self.admin.pk).update(is_active=False)
        r = self.admin_client.get(reverse("administration:statistics"))
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r["Location"].startswith(reverse("accounts:login")))
        self.assertFalse(Client().login(email="boss@example.net", password=PASSWORD))

    def test_admin_login_and_home_lead_to_statistics(self):
        c = Client()
        r = c.post(reverse("accounts:login"), {"username": "boss@example.net", "password": PASSWORD}, follow=True)
        self.assertEqual(r.redirect_chain[-1][0], reverse("administration:statistics"))
        self.assertRedirects(self.admin_client.get(reverse("wardrobe:home")), reverse("administration:statistics"))
        user_client = Client()
        user_client.force_login(self.user)
        self.assertRedirects(user_client.get(reverse("wardrobe:home")), reverse("wardrobe:item_list"))

    def test_admin_cannot_open_any_private_user_page(self):
        """Усі маршрути користувацьких розділів (будь-який метод GET): 403 або 405, без вмісту."""
        checked = []
        for ns in ("wardrobe", "outfits", "capsules", "planner", "outfit_genai"):
            resolver = get_resolver().namespace_dict[ns][1]
            for pattern in resolver.url_patterns:
                if isinstance(pattern, URLResolver):
                    continue
                self.assertIsInstance(pattern, URLPattern)
                name = pattern.name
                if not name or name == "home":
                    continue
                converters = pattern.pattern.converters
                kwargs = {k: ("1" if type(conv).__name__ in ("IntConverter",) else "x") for k, conv in converters.items()}
                try:
                    url = reverse(f"{ns}:{name}", kwargs=kwargs)
                except Exception:  # noqa: BLE001 - маршрут з особливим конвертером
                    url = reverse(f"{ns}:{name}", kwargs={k: "1" for k in converters})
                r = self.admin_client.get(url)
                self.assertIn(r.status_code, (403, 405), f"{ns}:{name} {url} -> {r.status_code}")
                checked.append(name)
        self.assertGreater(len(checked), 30)

    def test_auth_pages_still_work(self):
        for name in ("accounts:login", "accounts:register", "accounts:password_reset"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        r = self.client.post(reverse("accounts:register"), {"email": "new@example.net", "password1": PASSWORD,
                                                            "password2": PASSWORD})
        self.assertRedirects(r, reverse("wardrobe:item_list"), fetch_redirect_response=False)
        self.assertEqual(User.objects.get(email="new@example.net").role, "user")


class NavigationTests(Base):
    def test_admin_header_has_only_admin_links(self):
        html = self.admin_client.get(reverse("administration:accounts")).content.decode()
        nav = html[html.index('<nav class="sl-nav"'):html.index("</nav>", html.index('<nav class="sl-nav"'))]
        self.assertIn(reverse("administration:accounts"), nav)
        self.assertIn(reverse("administration:statistics"), nav)
        self.assertIn('title="Вийти"', nav)
        for private in ("wardrobe:item_list", "outfits:recommendations", "capsules:builder", "planner:calendar_period",
                        "wardrobe:profile_parameters", "wardrobe:item_create"):
            self.assertNotIn(f'href="{reverse(private)}"', html, private)
        self.assertNotIn("sl-bottom-nav", html.split("<body", 1)[1].split(">", 1)[0])
        self.assertNotIn('<nav class="sl-bottom-nav"', html)
        self.assertIn(f'href="{reverse("administration:accounts")}" title="Облікові записи" aria-current="page"', html)
        html = self.admin_client.get(reverse("administration:statistics")).content.decode()
        self.assertIn(f'href="{reverse("administration:statistics")}" title="Статистика" aria-current="page"', html)

    def test_user_navigation_has_no_admin_links(self):
        c = Client()
        c.force_login(self.user)
        html = c.get(reverse("wardrobe:item_list")).content.decode()
        self.assertNotIn("/administration/", html)
        self.assertIn('<nav class="sl-bottom-nav"', html)


class AccountListTests(Base):
    def setUp(self):
        super().setUp()
        self.blocked = User.objects.create_user(email="Taras.Blocked@example.org", password=PASSWORD, is_active=False)
        User.objects.create_user(email="second-admin@example.net", password=PASSWORD, role=ROLE_ADMIN)

    def get(self, **params):
        return self.admin_client.get(reverse("administration:accounts"), params)

    def emails(self, r):
        return [row["email"] for row in r.context["page_obj"]]

    def test_lists_only_regular_users_with_minimal_fields(self):
        r = self.get()
        self.assertEqual(sorted(self.emails(r)), ["Taras.Blocked@example.org", "olena@example.net"])
        self.assertNotContains(r, "boss@example.net")
        self.assertNotContains(r, "second-admin@example.net")
        for row in r.context["page_obj"]:
            self.assertEqual(set(row), set(ACCOUNT_FIELDS))
        self.assertContains(r, "Заблокований")
        self.assertContains(r, "Активний")
        self.assertContains(r, timezone.localtime(self.user.date_joined).strftime("%d.%m.%Y"))

    def test_search_by_email_is_case_insensitive(self):
        self.assertEqual(self.emails(self.get(q="taras.b")), ["Taras.Blocked@example.org"])
        self.assertEqual(self.emails(self.get(q="  EXAMPLE.NET ")), ["olena@example.net"])
        self.assertEqual(self.emails(self.get(q="boss")), [])

    def test_status_filter_and_counts(self):
        self.assertEqual(self.emails(self.get(status="active")), ["olena@example.net"])
        self.assertEqual(self.emails(self.get(status="blocked")), ["Taras.Blocked@example.org"])
        self.assertEqual(len(self.emails(self.get(status="nonsense"))), 2)
        r = self.get(q="example.org")
        self.assertEqual({f["key"]: f["count"] for f in r.context["filters"]}, {"all": 1, "active": 0, "blocked": 1})
        self.assertEqual(self.emails(self.get(q="example.org", status="active")), [])

    def test_empty_states(self):
        r = self.get(q="nobody-here")
        self.assertContains(r, "Нічого не знайдено")
        self.assertContains(r, "«nobody-here»")
        self.assertContains(r, "Скинути пошук")
        User.objects.filter(pk=self.blocked.pk).update(is_active=True)
        r = self.get(status="blocked")
        self.assertContains(r, "Облікових записів зі статусом «заблокований» немає.")
        User.objects.filter(role="user").delete()
        self.assertContains(self.get(), "Облікових записів ще немає")

    def test_search_text_is_escaped(self):
        r = self.get(q='<script>alert(1)</script>')
        self.assertNotContains(r, "<script>alert(1)</script>")
        self.assertContains(r, "&lt;script&gt;")

    def test_pagination_keeps_filters(self):
        for k in range(PAGE_SIZE + 2):
            User.objects.create_user(email=f"bulk{k:02d}@example.com", password=None)
        r = self.get(q="bulk", status="active")
        self.assertEqual(len(self.emails(r)), PAGE_SIZE)
        self.assertEqual(r.context["next_url"], reverse("administration:accounts") + "?q=bulk&status=active&page=2")
        r = self.get(q="bulk", status="active", page="2")
        self.assertEqual(len(self.emails(r)), 2)
        self.assertEqual(self.get(page="999").context["page_obj"].number, 2)          # остання сторінка

    def test_query_count_is_constant(self):
        for k in range(10):
            User.objects.create_user(email=f"q{k}@example.com", password=None)
        with CaptureQueriesContext(connection) as ctx:
            self.get()
        first = len(ctx)
        for k in range(10, 30):
            User.objects.create_user(email=f"q{k}@example.com", password=None)
        with CaptureQueriesContext(connection) as ctx:
            self.get()
        self.assertEqual(len(ctx), first)
        self.assertLessEqual(first, 8)


class StatusChangeTests(Base):
    def setUp(self):
        super().setUp()
        call_command("load_reference_data", stdout=io.StringIO())
        p = self.user.profile
        self.item = Item.objects.create(profile=p, original_image="f.jpg", subcategory=Subcategory.objects.first(),
                                        color=Color.objects.first(), formality_min=1, formality_max=2,
                                        season_autumn=True)
        rec = WearRecord.objects.create(profile=p, worn_on=TODAY)
        WearRecordItem.objects.create(record=rec, item=self.item, profile=p)
        Capsule.objects.create(profile=p, title="капсула", scenario="city", purpose="travel", weather_mode="season",
                               params={})
        OutfitRating.objects.create(profile=p, identity_key="a" * 64, day=TODAY, event="walk", rank=1,
                                    model_logit=0.0, overall=4)
        self.user_client = Client()
        self.user_client.force_login(self.user)

    def snapshot(self):
        p = Profile.objects.get(pk=self.user.pk)
        return (Item.objects.filter(profile=p).count(), WearRecord.objects.filter(profile=p).count(),
                Capsule.objects.filter(profile=p).count(), OutfitRating.objects.filter(profile=p).count(),
                User.objects.get(pk=self.user.pk).password)

    def test_get_shows_confirmation_without_changing_anything(self):
        r = self.admin_client.get(self.status_url(self.user), {"action": "block", "q": "olena", "status": "all"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Заблокувати обліковий запис?")
        self.assertContains(r, "olena@example.net")
        self.assertContains(r, 'name="csrfmiddlewaretoken"')
        self.assertContains(r, '<form method="post"')
        self.assertContains(r, 'name="q" value="olena"')
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)

    def test_block_keeps_data_ends_session_and_login(self):
        before = self.snapshot()
        self.assertEqual(self.user_client.get(reverse("wardrobe:item_list")).status_code, 200)
        r = self.admin_client.post(self.status_url(self.user), {"action": "block", "q": "olena", "status": "active"})
        self.assertRedirects(r, reverse("administration:accounts") + "?q=olena&status=active",
                             fetch_redirect_response=False)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertEqual(self.snapshot(), before)
        # відкрита сесія: наступний запит уже анонімний
        r = self.user_client.get(reverse("wardrobe:item_list"))
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r["Location"].startswith(reverse("accounts:login")))
        self.assertFalse(Client().login(email="olena@example.net", password=PASSWORD))
        r = Client().post(reverse("accounts:login"), {"username": "olena@example.net", "password": PASSWORD})
        self.assertEqual(r.status_code, 200)                                  # форма з помилкою, без входу
        # лист відновлення пароля заблокованому не надсилається 
        Client().post(reverse("accounts:password_reset"), {"email": "olena@example.net"})
        self.assertEqual(len(mail.outbox), 0)

    def test_restore_allows_login_again(self):
        self.admin_client.post(self.status_url(self.user), {"action": "block"})
        r = self.admin_client.get(self.status_url(self.user), {"action": "restore"})
        self.assertContains(r, "Відновити доступ?")
        before = self.snapshot()
        self.admin_client.post(self.status_url(self.user), {"action": "restore"})
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(Client().login(email="olena@example.net", password=PASSWORD))

    def test_get_never_changes_status(self):
        for action in ("block", "restore"):
            self.admin_client.get(self.status_url(self.user), {"action": action})
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)

    def test_post_without_csrf_token_is_rejected(self):
        c = Client(enforce_csrf_checks=True)
        c.force_login(self.admin)
        self.assertEqual(c.post(self.status_url(self.user), {"action": "block"}).status_code, 403)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        page = c.get(self.status_url(self.user), {"action": "block"})
        token = page.context["csrf_token"]
        self.assertEqual(c.post(self.status_url(self.user), {"action": "block", "csrfmiddlewaretoken": str(token)})
                         .status_code, 302)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)

    def test_admin_accounts_cannot_be_changed(self):
        other_admin = User.objects.create_user(email="admin2@example.net", password=PASSWORD, role=ROLE_ADMIN)
        for target in (self.admin, other_admin):
            self.assertEqual(self.admin_client.get(self.status_url(target), {"action": "block"}).status_code, 404)
            self.assertEqual(self.admin_client.post(self.status_url(target), {"action": "block"}).status_code, 404)
            target.refresh_from_db()
            self.assertTrue(target.is_active)

    def test_unknown_action_and_repeated_action(self):
        r = self.admin_client.post(self.status_url(self.user), {"action": "delete"})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(User.objects.filter(pk=self.user.pk, is_active=True).exists())
        self.assertEqual(self.admin_client.get(self.status_url(User(pk=999999)), {"action": "block"}).status_code, 404)
        self.admin_client.post(self.status_url(self.user), {"action": "block"})
        r = self.admin_client.post(self.status_url(self.user), {"action": "block"}, follow=True)
        self.assertContains(r, "уже заблокований")
        self.assertFalse(User.objects.get(pk=self.user.pk).is_active)

    def test_other_http_methods_rejected(self):
        self.assertEqual(self.admin_client.put(self.status_url(self.user)).status_code, 405)
        self.assertEqual(self.admin_client.post(reverse("administration:statistics")).status_code, 405)
        self.assertEqual(self.admin_client.post(reverse("administration:accounts")).status_code, 405)


class StatisticsTests(Base):
    """Точність агрегатів і періоди: TODAY = 22.11.2026, 7 днів = з 16.11 00:00 (Київ), 30 днів = з 24.10."""

    def setUp(self):
        super().setUp()
        call_command("load_reference_data", stdout=io.StringIO())
        self.sub, self.color = Subcategory.objects.first(), Color.objects.first()
        self.u2 = User.objects.create_user(email="u2@example.net", password=PASSWORD)
        self.u3 = User.objects.create_user(email="u3@example.net", password=PASSWORD, is_active=False)
        User.objects.filter(pk=self.user.pk).update(date_joined=at(TODAY - timedelta(days=6), 0, 1))     # у 7 днях
        User.objects.filter(pk=self.u2.pk).update(date_joined=at(TODAY - timedelta(days=7), 23, 59))     # поза 7 днями
        User.objects.filter(pk=self.u3.pk).update(date_joined=at(TODAY - timedelta(days=40)))
        User.objects.filter(pk=self.admin.pk).update(date_joined=at(TODAY))
        self.p1, self.p2, self.p3 = self.user.profile, self.u2.profile, self.u3.profile

    def item(self, profile, added):
        it = Item.objects.create(profile=profile, original_image="f.jpg", subcategory=self.sub, color=self.color,
                                 formality_min=1, formality_max=2, season_autumn=True)
        Item.objects.filter(pk=it.pk).update(added_at=added)
        return it

    def outfit_rating(self, profile, key, overall, created, updated=None):
        r = OutfitRating.objects.create(profile=profile, identity_key=key * 64, day=TODAY, event="walk", rank=1,
                                        model_logit=0.0, overall=overall)
        OutfitRating.objects.filter(pk=r.pk).update(created_at=created, updated_at=updated or created)

    def capsule_rating(self, profile, key, overall, created, capsule=None, updated=None):
        r = CapsuleRating.objects.create(profile=profile, result_key=key * 64, capsule=capsule, kind="travel",
                                         weather_mode="season", outfits_requested=3, items_count=5,
                                         accessories_count=0, outfits_count=3, kits_count=3, coverage=3,
                                         total_needs=3, overall=overall)
        CapsuleRating.objects.filter(pk=r.pk).update(created_at=created, updated_at=updated or created)

    def fill(self):
        d = TODAY
        self.item(self.p1, d)
        self.item(self.p1, d - timedelta(days=6))
        self.item(self.p2, d - timedelta(days=7))
        self.item(self.p3, d - timedelta(days=60))
        cap = Capsule.objects.create(profile=self.p1, title="СекретнаКапсула", scenario="city", purpose="travel",
                                     weather_mode="season", params={})
        Capsule.objects.filter(pk=cap.pk).update(created_at=at(d - timedelta(days=10)))
        for day, created in ((d, at(d)), (d - timedelta(days=20), at(d - timedelta(days=8))),
                             (d - timedelta(days=40), at(d - timedelta(days=40)))):
            w = WearRecord.objects.create(profile=self.p1, worn_on=day)
            WearRecord.objects.filter(pk=w.pk).update(created_at=created)
        ev = PlannerEvent.objects.create(profile=self.p1, title="СекретнаПодія", day=d, event_type="walk")
        for day, slot in ((d, "main"), (d + timedelta(days=2), "main"), (d - timedelta(days=1), "main")):
            PlannedOutfit.objects.create(profile=self.p1, day=day, slot=slot, group_key=str(ev.pk),
                                         source="recommended", shown_position=1, rank=1, confirmed_at=at(d))
        # оцінки образів: 5, 4, 4 (p1), 2 (p2); створення/оновлення на межах періоду
        self.outfit_rating(self.p1, "a", 5, at(d - timedelta(days=6), 0, 0))                       # межа 7 днів: у періоді
        self.outfit_rating(self.p1, "b", 4, at(d - timedelta(days=7), 23, 59))                     # поза 7 днями
        self.outfit_rating(self.p1, "c", 4, at(d - timedelta(days=20)), updated=at(d - timedelta(days=1)))
        self.outfit_rating(self.p2, "d", 2, at(d - timedelta(days=50)))
        # оцінки капсул: 3 (прив'язана), 1 (без капсули)
        self.capsule_rating(self.p1, "e", 3, at(d - timedelta(days=2)), capsule=cap)
        self.capsule_rating(self.p3, "f", 1, at(d - timedelta(days=100)), updated=at(d - timedelta(days=29)))
        mk = GeneratedOutfitImage.objects.create
        mk(profile=self.p1, cache_key="1", model="m", prompt_version="v", status=STATUS_DONE, requested_at=at(d), attempts=2)
        mk(profile=self.p1, cache_key="2", model="m", prompt_version="v", status=STATUS_DONE, requested_at=at(d), attempts=1)
        mk(profile=self.p2, cache_key="3", model="m", prompt_version="v", status=STATUS_FAILED, requested_at=at(d), attempts=3)
        mk(profile=self.p2, cache_key="4", model="m", prompt_version="v", status=STATUS_UNKNOWN, requested_at=at(d), attempts=1)
        mk(profile=self.p3, cache_key="5", model="m", prompt_version="v", status=STATUS_PENDING, requested_at=at(d), attempts=1)

    def test_accounts_exclude_admins_and_count_new_by_period(self):
        s7 = stats.build("7", today=TODAY)
        self.assertEqual(s7.accounts, {"total": 3, "active": 2, "blocked": 1, "new": 1})
        self.assertEqual(stats.build("30", today=TODAY).accounts["new"], 2)
        s_all = stats.build("all", today=TODAY)
        self.assertNotIn("new", s_all.accounts)
        self.assertEqual(s_all.accounts["total"], 3)

    def test_content_current_state_and_period(self):
        self.fill()
        s7, s30, s_all = (stats.build(p, today=TODAY) for p in ("7", "30", "all"))
        for s in (s7, s30, s_all):                         # поточний стан від періоду не залежить
            self.assertEqual((s.content["items"], s.content["owners"], s.content["capsules"]["total"],
                              s.content["wear"]["total"], s.content["plans_upcoming"]), (4, 3, 1, 3, 2))
        self.assertEqual((s7.content["items_new"], s30.content["items_new"]), (2, 3))
        self.assertEqual((s7.content["capsules"]["new"], s30.content["capsules"]["new"]), (0, 1))
        self.assertEqual((s7.content["wear"]["new"], s30.content["wear"]["new"]), (1, 2))
        self.assertIsNone(s_all.content["items_new"])
        self.assertNotIn("new", s_all.content["wear"])

    def test_outfit_ratings(self):
        self.fill()
        s7, s30, s_all = (stats.build(p, today=TODAY) for p in ("7", "30", "all"))
        r = s7.outfit_ratings
        self.assertEqual((r.total, r.users, r.average), (4, 2, "3,75"))      # (5+4+4+2)/4 = 3,75
        self.assertEqual([d["count"] for d in r.distribution], [0, 1, 0, 2, 1])
        self.assertEqual([d["percent"] for d in r.distribution], [0, 25, 0, 50, 25])
        self.assertEqual([d["width"] for d in r.distribution], [0, 25, 0, 50, 25])   # частка від усіх оцінок
        self.assertEqual((r.created_in_period, r.updated_in_period), (1, 1))  # «a» нова; «c» раніше створена, змінена
        self.assertEqual((s30.outfit_ratings.created_in_period, s30.outfit_ratings.updated_in_period), (3, 0))
        self.assertIsNone(s_all.outfit_ratings.created_in_period)
        self.assertEqual(s_all.outfit_ratings.total, 4)
        self.assertIsNone(r.linked)

    def test_capsule_ratings_link_is_optional(self):
        self.fill()
        r = stats.build("30", today=TODAY).capsule_ratings
        self.assertEqual((r.total, r.users, r.average, r.linked), (2, 2, "2,00", 1))
        self.assertEqual((r.created_in_period, r.updated_in_period), (1, 1))
        Capsule.objects.all().delete()                                      # SET_NULL: оцінка лишається
        r = stats.build("30", today=TODAY).capsule_ratings
        self.assertEqual((r.total, r.linked), (2, 0))

    def test_genai_separates_results_attempts_and_last_state(self):
        self.fill()
        g = stats.build("7", today=TODAY).genai
        self.assertEqual(g, {"records": 5, "done": 2, "users_done": 1, "failed": 1, "unknown": 1, "pending": 1,
                             "attempts": 8})
        self.assertEqual(stats.build("all", today=TODAY).genai, g)

    def test_period_parameter_and_page_lines(self):
        self.fill()
        self.assertEqual(stats.normalize_period("90"), "30")
        r = self.admin_client.get(reverse("administration:statistics"), {"period": "bad"})
        self.assertEqual(r.context["s"].period, "30")
        self.assertContains(r, 'data-adm-period="30" aria-current="true"')
        self.assertContains(r, "Нові реєстрації за 30 днів")
        self.assertContains(r, "Раніше збережені й змінені за 30 днів")
        r = self.admin_client.get(reverse("administration:statistics"), {"period": "all"})
        html = r.content.decode()
        for marker in ('data-adm="new-users"', 'data-adm="items-new"', 'data-adm="outfit-ratings-period"'):
            self.assertNotIn(marker, html)
        self.assertContains(r, 'data-adm="items">4<')
        self.assertContains(r, 'data-adm="outfit-ratings-avg">3,75</span><span class="sl-adm-label">середня з 5</span>')
        self.assertContains(r, "спроб звернення до Gemini для наявних зображень")   # 8 спроб
        self.assertContains(r, 'data-adm="users">3</span><span class="sl-adm-label">користувачі</span>')
        self.assertContains(r, 'data-adm="blocked">1</span><span class="sl-adm-label">заблокований</span>')
        self.assertContains(r, "Журнал подій не запущено")                     # журнальні показники

    def test_empty_system(self):
        User.objects.filter(role="user").delete()
        s = stats.build("30", today=TODAY)
        self.assertEqual(s.accounts, {"total": 0, "active": 0, "blocked": 0, "new": 0})
        self.assertEqual((s.outfit_ratings.total, s.outfit_ratings.average), (0, None))
        self.assertEqual(s.genai["attempts"], 0)
        r = self.admin_client.get(reverse("administration:statistics"))
        self.assertContains(r, "Оцінок образів ще немає.")
        self.assertContains(r, "Оцінок капсул ще немає.")
        self.assertContains(r, "Запитів на ШІ-візуалізацію ще не було.")
        self.assertNotContains(r, "None")

    def test_no_private_content_in_admin_responses(self):
        self.fill()
        GeneratedOutfitImage.objects.filter(cache_key="1").update(image="genai/secret.png")
        Item.objects.filter(profile=self.p1).update(original_image="items/secret-photo.jpg")
        pages = [self.admin_client.get(reverse("administration:statistics"), {"period": p}) for p in ("7", "30", "all")]
        pages.append(self.admin_client.get(reverse("administration:accounts")))
        pages.append(self.admin_client.get(self.status_url(self.user), {"action": "block"}))
        for r in pages:
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r["Content-Type"].startswith("text/html"))
            html = r.content.decode()
            for private in ("<img", "/media/", "secret", "СекретнаКапсула", "СекретнаПодія", self.sub.name,
                            "identity_key", "result_key"):
                self.assertNotIn(private, html, private)
        for r in pages[:3]:
            html = r.content.decode()
            for email in ("olena@example.net", "u2@example.net", "u3@example.net"):
                self.assertNotIn(email, html)

    def test_statistics_context_holds_only_numbers_and_text(self):
        self.fill()

        def walk(value, path="s"):
            self.assertNotIsInstance(value, Model, path)
            if isinstance(value, dict):
                for k, v in value.items():
                    walk(v, f"{path}.{k}")
            elif isinstance(value, (list, tuple)):
                for k, v in enumerate(value):
                    walk(v, f"{path}[{k}]")
            elif hasattr(value, "__dataclass_fields__"):
                for k in value.__dataclass_fields__:
                    walk(getattr(value, k), f"{path}.{k}")
            else:
                self.assertIsInstance(value, (int, str, date, type(None)), path)

        walk(stats.build("7", today=TODAY))

    def test_statistics_query_count(self):
        self.fill()
        with CaptureQueriesContext(connection) as ctx:
            stats.build("30", today=TODAY)
        self.assertLessEqual(len(ctx), 10)
