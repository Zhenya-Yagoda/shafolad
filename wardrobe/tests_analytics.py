"""Тести аналітики гардероба й сторінки «Аналітика».

Перевіряються формули (CPW, форматування сум, форми слів), межі періодів, урахування статусів предметів,
порожні стани, лічильники активності й текст персоналізації, ізоляція користувачів, відсутність записів у БД
і стала кількість запитів. Предмети й записи використання створюються безпосередньо в БД цього тесту.
"""
import io
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from outfits.models import OutfitRating, WearRecord, WearRecordItem
from wardrobe import analytics as an
from wardrobe.models import (STATUS_AVAILABLE, STATUS_RETIRED, STATUS_TEMPORARILY_UNAVAILABLE, Color, Item,
                             Subcategory)

TODAY = date(2026, 11, 22)        # фіксована «сьогоднішня» дата: межі періодів не залежать від дня запуску тестів


class Base(TestCase):
    """Довідники, два користувачі (власник аналітики й інший) і допоміжні методи створення даних."""

    def setUp(self):
        call_command("load_reference_data", stdout=io.StringIO())
        User = get_user_model()
        self.user = User.objects.create_user(email="an@example.net", password="S3cure-pass-123")
        self.other_user = User.objects.create_user(email="an-other@example.net", password="S3cure-pass-123")
        self.profile, self.other = self.user.profile, self.other_user.profile
        self.sub = {s.name: s for s in Subcategory.objects.select_related("category")}
        self.color = {c.name: c for c in Color.objects.all()}
        self.client.force_login(self.user)

    def item(self, sub="Футболка", color="Чорний", profile=None, cost=None, status=STATUS_AVAILABLE,
             seasons=("autumn",), added=None):
        """Предмет без завантаження фото; added змінює дату додавання (вона заповнюється автоматично)."""
        it = Item.objects.create(profile=profile or self.profile, original_image="f.jpg", subcategory=self.sub[sub],
                                 color=self.color[color] if color else None, formality_min=1, formality_max=2,
                                 cost=cost, status=status, **{f"season_{s}": True for s in seasons})
        if added:
            Item.objects.filter(pk=it.pk).update(added_at=added)
            it.refresh_from_db()
        return it

    def wear(self, day, *items, profile=None):
        """Підтверджений запис використання за дату з указаними предметами."""
        rec = WearRecord.objects.create(profile=profile or self.profile, worn_on=day)
        WearRecordItem.objects.bulk_create([WearRecordItem(record=rec, item=i, profile=profile or self.profile)
                                            for i in items])
        return rec

    def build(self, period="30"):
        """Показники аналітики власника на фіксовану дату TODAY."""
        return an.build(self.profile, period, today=TODAY)

    def page(self, period=None):
        """Сторінка аналітики, для якої «сьогодні» - TODAY."""
        with mock.patch("django.utils.timezone.localdate", return_value=TODAY):
            return self.client.get(reverse("wardrobe:analytics"), {"period": period} if period else {})


class FormulaTests(Base):
    """Обчислення й форматування: суми, форми слів, CPW і єдиний підрахунок використань."""

    def test_money_and_plural(self):
        self.assertEqual(an.money(Decimal("3000")), "3 000")        # між розрядами - нерозривний пробіл
        self.assertEqual(an.money(Decimal("75.00")), "75")
        self.assertEqual(an.money(Decimal("37.50")), "37,5")
        self.assertEqual(an.money(Decimal("100") / Decimal("3")), "33,33")
        self.assertEqual(an.money(Decimal("2") / Decimal("3")), "0,67")
        self.assertEqual([an.plural(n, "річ", "речі", "речей") for n in (1, 2, 5, 11, 21, 22, 25, 112)],
                         ["річ", "речі", "речей", "речей", "річ", "речі", "речей", "речей"])

    def test_cost_per_wear(self):
        c = an.cost_per_wear(Decimal("3000.00"), 40)
        self.assertTrue(c.available)
        self.assertEqual(c.value, Decimal("75"))
        self.assertEqual((c.value_text, c.cost_text, c.uses), ("75", "3 000", 40))
        c = an.cost_per_wear(Decimal("100.00"), 3)                     # без передчасного округлення
        self.assertEqual(c.value, Decimal("100") / Decimal("3"))
        self.assertEqual(c.value_text, "33,33")
        self.assertEqual(an.cost_per_wear(Decimal("0"), 2).value_text, "0")
        self.assertEqual(an.cost_per_wear(None, 4).reason, "ціну не задано")
        none = an.cost_per_wear(Decimal("500"), 0)
        self.assertFalse(none.available)
        self.assertEqual(none.reason, "підтверджених використань ще немає")
        self.assertIn("ціну не задано", an.cost_per_wear(None, 0).reason)

    def test_two_records_same_day_are_two_uses_everywhere(self):
        """Картка речі, історія (wear_stats), аналітика й CPW - той самий підрахунок рядків WearRecordItem."""
        from outfits.wear import wear_stats
        shirt = self.item(cost=Decimal("300"))
        jeans = self.item("Джинси")
        day = TODAY - timedelta(days=2)
        self.wear(day, shirt, jeans)
        self.wear(day, shirt)                                          # окремий підтверджений запис того самого дня
        self.wear(TODAY - timedelta(days=40), shirt)
        self.assertEqual(wear_stats(self.profile)[shirt.pk]["count"], 3)
        r = self.client.get(reverse("wardrobe:item_detail", args=[shirt.pk]))
        self.assertEqual(r.context["usage"]["count"], 3)
        self.assertEqual(r.context["cpw"].uses, 3)
        self.assertEqual(r.context["cpw"].value_text, "100")
        self.assertContains(r, "Ціна речі: 300 грн · Зафіксовано використань: 3")
        a = self.build("30")
        self.assertEqual((a.records, a.uses, a.items_with_records), (2, 3, 2))
        top = {t.item.pk: t for t in a.top_items}
        self.assertEqual((top[shirt.pk].uses_period, top[shirt.pk].uses_total), (2, 3))
        self.assertEqual(top[shirt.pk].cpw.value_text, "100")          # CPW - за всю історію, не за період
        self.assertEqual(top[shirt.pk].last, day)
        a_all = self.build("all")
        self.assertEqual((a_all.records, a_all.uses), (3, 4))

    def test_card_reasons_without_price_or_uses(self):
        no_price = self.item()
        self.wear(TODAY, no_price)
        priced = self.item("Джинси", cost=Decimal("1200"))
        r = self.client.get(reverse("wardrobe:item_detail", args=[no_price.pk]))
        self.assertContains(r, "недоступна: ціну не задано")
        r = self.client.get(reverse("wardrobe:item_detail", args=[priced.pk]))
        self.assertContains(r, "недоступна: підтверджених використань ще немає")
        self.assertContains(r, "1 200 грн")


class PeriodAndStatusTests(Base):
    """Межі періодів, статуси предметів у показниках, сезони й підкатегорії складу, використання за категоріями."""

    def test_period_boundaries(self):
        it = self.item()
        self.wear(TODAY - timedelta(days=29), it)                       # входить у 30 днів
        self.wear(TODAY - timedelta(days=30), it)                       # не входить
        self.wear(TODAY - timedelta(days=89), it)                       # входить у 90
        self.wear(TODAY - timedelta(days=90), it)
        self.assertEqual(self.build("30").uses, 1)
        self.assertEqual(self.build("90").uses, 3)
        self.assertEqual(self.build("all").uses, 4)
        self.assertEqual(self.build("30").period_start, TODAY - timedelta(days=29))
        self.assertEqual(self.build("bad").period, "30")              # невідомий період - 30 днів

    def test_denominator_statuses_and_added_in_period(self):
        a1 = self.item(added=TODAY - timedelta(days=200))
        a2 = self.item("Джинси", added=TODAY - timedelta(days=5))       # додано в межах періоду
        tmp = self.item("Светр", status=STATUS_TEMPORARILY_UNAVAILABLE, added=TODAY - timedelta(days=200))
        gone = self.item("Кросівки", status=STATUS_RETIRED, added=TODAY - timedelta(days=200))
        self.wear(TODAY - timedelta(days=1), a1, gone)
        self.wear(TODAY - timedelta(days=3), tmp, gone)
        a = self.build("30")
        self.assertEqual((a.total, a.unavailable, a.retired), (3, 1, 1))
        self.assertEqual(a.items_with_records, 2)                     # a1 і тимчасово недоступна; вибула - ні
        self.assertEqual(a.uses, 4)                                    # використання вибулої речі були
        self.assertEqual(a.added_in_period, 1)
        self.assertEqual(self.build("all").added_in_period, 0)
        self.assertIn(gone.pk, [t.item.pk for t in a.top_items])
        r = self.page()
        self.assertContains(r, "записи використання є для <strong>2</strong> з <strong>3</strong> речей")
        self.assertContains(r, "З них 1 річ додано протягом цього періоду")
        self.assertContains(r, "Тимчасово недоступні речі (1) теж враховано")
        self.assertContains(r, "вибула")
        self.assertContains(r, "Речі, що вибули з гардероба (1), не враховуються")

    def test_seasons_overlap_and_composition(self):
        self.item(seasons=("spring", "summer"))
        self.item("Джинси", seasons=("spring", "summer", "autumn", "winter"))
        from wardrobe.models import ORIGIN_POLYVORE
        Item.objects.create(profile=self.profile, original_image="f.jpg", subcategory=self.sub["Пальто"],
                            origin=ORIGIN_POLYVORE, season_winter=True)        # колір не визначено (імпорт)
        self.item("Кросівки", status=STATUS_RETIRED, seasons=("summer",))
        a = self.build()
        seasons = {b.label: b.count for b in a.seasons}
        self.assertEqual(seasons, {"Весна": 2, "Літо": 2, "Осінь": 1, "Зима": 2})
        self.assertGreater(sum(seasons.values()), a.total)            # не сума: одна річ - кілька сезонів
        self.assertEqual(a.total, 3)
        self.assertIn(("не визначено", 1), [(b.label, b.count) for b in a.colors])
        self.assertContains(self.page(), "ці числа не додаються до загальної кількості")

    def test_top_subcategories_and_rest_grouped(self):
        names = ["Футболка", "Сорочка", "Блуза", "Топ", "Лонгслів", "Светр", "Кардиган", "Худі", "Джинси", "Штани",
                 "Кросівки"]
        # 11 підкатегорій: «Футболка» - 4 предмети, решта - по одному; 8 показуються, 3 - у згорнутому блоці.
        for k, name in enumerate(names):
            for _ in range(1 + (k == 0) * 3):
                self.item(name)
        a = self.build()
        self.assertEqual(len(a.top_subcategories), 8)
        self.assertEqual((a.top_subcategories[0].label, a.top_subcategories[0].count, a.top_subcategories[0].share),
                         ("Футболка", 4, 100))
        rest = {name: [b.label for b in bars] for name, bars in a.other_categories}
        self.assertEqual(sum(len(v) for v in rest.values()), 3)
        self.assertEqual(a.other_count, 3)
        self.assertEqual(sum(b.count for b in a.top_subcategories) + a.other_count, a.total)
        self.assertContains(self.page(), "Показати решту підкатегорій (3 речі)")

    def test_usage_by_category_sums_without_duplicates(self):
        """Кілька записів і кілька речей у записі: суми за категоріями = кількість рядків використань."""
        t1, t2 = self.item("Футболка"), self.item("Сорочка")
        j = self.item("Джинси")
        self.wear(TODAY, t1, t2, j)
        self.wear(TODAY - timedelta(days=1), t1, j)
        self.wear(TODAY - timedelta(days=1), t1)
        a = self.build()
        by = {b.label: (b.count, b.note) for b in a.by_category}
        self.assertEqual(by["Верх"][0], 4)
        self.assertEqual(by["Низ"][0], 2)
        self.assertEqual(sum(b.count for b in a.by_category), a.uses)
        self.assertEqual(a.uses, 6)
        self.assertEqual(by["Верх"][1], "футболка, сорочка")         # автоматичний підпис зі складу
        self.assertEqual([t.uses_period for t in a.top_items], [3, 2, 1])


class EmptyStateTests(Base):
    """Повідомлення сторінки за відсутності даних: предметів, записів, цін або достатньої кількості використань."""

    def test_new_user(self):
        r = self.page()
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'data-an-empty="items"')
        self.assertContains(r, 'data-an-empty="records"')
        self.assertContains(r, "Ви ще не оцінювали образи")
        self.assertNotContains(r, 'data-an="by-category"')

    def test_items_without_records_and_prices(self):
        self.item()
        r = self.page()
        self.assertContains(r, 'data-an-empty="records"')
        self.assertContains(r, 'data-an-empty="cost"')
        self.assertNotContains(r, 'data-an="share"')

    def test_ratings_but_no_records(self):
        self.item()
        OutfitRating.objects.create(profile=self.profile, identity_key="k" * 64, day=TODAY, event="walk",
                                    rank=1, model_logit=0.0, overall=4)
        self.assertContains(self.page(), "Оцінки образів допомагають підбору, але не є записами використання")

    def test_records_only_in_earlier_periods(self):
        it = self.item()
        self.wear(TODAY - timedelta(days=120), it)
        r = self.page("30")
        self.assertContains(r, 'data-an-empty="period"')
        self.assertContains(r, "Останній запис – 25.07.2026")
        self.assertContains(r, 'href="?period=all#an-usage"')
        self.assertNotContains(r, 'data-an="top"')

    def test_few_records_hide_top(self):
        # Обидва предмети мають по одному використанню - перелік найчастіше використовуваних не показується.
        a, b = self.item(), self.item("Джинси")
        self.wear(TODAY, a, b)
        r = self.page()
        self.assertContains(r, 'data-an-empty="top"')
        self.assertNotContains(r, 'data-an="top"')

    def test_cost_coverage(self):
        a = self.item(cost=Decimal("400"))
        self.item("Джинси", cost=Decimal("900"))
        self.item("Светр")
        self.wear(TODAY, a)
        self.wear(TODAY, a)
        res = self.build()
        self.assertEqual((res.with_cost, res.cpw_available), (2, 1))   # Exists - без дублювання через два записи


class ActivityTests(Base):
    """Лічильники активності й текст про врахування оцінок за різних налаштувань ранжування."""

    def test_counts_without_duplicates_and_isolation(self):
        from capsules.models import Capsule
        from outfit_genai.models import GeneratedOutfitImage
        from planner.models import PlannedOutfit
        from django.utils import timezone
        now = timezone.now()
        for k, prof in enumerate((self.profile, self.profile, self.other)):
            OutfitRating.objects.create(profile=prof, identity_key=f"{k}" * 64, day=TODAY, event="walk", rank=1,
                                        model_logit=0.0, overall=3)
        for day, slot, prof in ((TODAY, "main", self.profile), (TODAY + timedelta(days=3), "main", self.profile),
                                (TODAY - timedelta(days=1), "main", self.profile), (TODAY, "main", self.other)):
            PlannedOutfit.objects.create(profile=prof, day=day, slot=slot, separate=False, group_key="1",
                                         source="recommended", shown_position=1, rank=1, confirmed_at=now)
        for prof in (self.profile, self.profile, self.other):
            Capsule.objects.create(profile=prof, title="Відрядження", scenario="trip", weather_mode="season")
        for k, (status, prof) in enumerate((("done", self.profile), ("done", self.profile), ("failed", self.profile),
                                            ("done", self.other))):
            GeneratedOutfitImage.objects.create(profile=prof, cache_key=f"{k}" * 64, model="m", prompt_version="v",
                                                status=status, requested_at=now)
        counts, _ = an.activity(self.profile, TODAY)
        self.assertEqual(counts["ratings"], 2)
        self.assertEqual(counts["plans"], 2)                            # сьогодні й далі; минулі - ні
        self.assertEqual(counts["images"], 2)                           # лише готові
        self.assertEqual(counts["capsules"], 2)
        other_counts, _ = an.activity(self.other, TODAY)
        self.assertEqual(other_counts, {"ratings": 1, "plans": 1, "capsules": 1, "images": 1})
        with mock.patch("outfit_genai.conf.enabled", return_value=False):
            r = self.page()
        self.assertContains(r, 'data-an="ratings">2<')
        self.assertContains(r, 'data-an="plans">2<')
        self.assertContains(r, 'data-an="capsules">2<')
        self.assertContains(r, 'data-an="images">2<')               # готові є - показуються й без ШІ
        self.assertContains(r, "<span class=\"sl-an-label\">оцінки образів</span>")
        self.assertContains(r, "скасовані й замінені плани не враховуються")

    def personalization(self, enabled, calendar, ratings):
        """Текст персоналізації з підміненими перемикачами врахування оцінок."""
        cfg = {"rating_feedback": {"enabled": enabled, "calendar": calendar}}
        with mock.patch("outfits.services.ranking.load_ranking_config", return_value=cfg):
            return an.personalization_text(ratings)

    def test_personalization_text_follows_switches(self):
        both = self.personalization(True, True, 3)
        self.assertIn("на сторінці «Образи» та в календарі", both)
        self.assertIn("жоден образ не забороняється", both)
        only = self.personalization(True, False, 3)
        self.assertIn("на сторінці «Образи» за схожих умов", only)
        self.assertNotIn("календар", only)
        self.assertIn("у календарі", self.personalization(False, True, 3))
        self.assertIn("не змінюють порядок рекомендацій", self.personalization(False, False, 3))
        self.assertIn("вимкнено", self.personalization(False, False, 0))
        none = self.personalization(True, False, 0)
        self.assertIn("Ви ще не оцінювали образи", none)


class SafetyTests(Base):
    """Ізоляція користувачів, доступ лише для GET після входу, відсутність записів у БД, стала кількість запитів."""

    def test_isolation_between_users(self):
        mine = self.item(cost=Decimal("200"))
        theirs = self.item("Джинси", profile=self.other, cost=Decimal("999"))
        self.wear(TODAY, mine)
        for _ in range(3):
            self.wear(TODAY, theirs, profile=self.other)
        a = self.build()
        self.assertEqual((a.total, a.records, a.uses, a.with_cost), (1, 1, 1, 1))
        self.assertEqual([t.item.pk for t in a.top_items], [mine.pk])
        r = self.client.get(reverse("wardrobe:item_detail", args=[theirs.pk]))
        self.assertEqual(r.status_code, 404)

    def test_login_required_and_get_only(self):
        self.assertEqual(self.client.post(reverse("wardrobe:analytics")).status_code, 405)
        self.client.logout()
        r = self.client.get(reverse("wardrobe:analytics"))
        self.assertEqual(r.status_code, 302)

    def test_page_writes_nothing_and_query_count(self):
        items = [self.item(n, cost=Decimal("100")) for n in ("Футболка", "Сорочка", "Джинси", "Штани", "Кросівки",
                                                              "Пальто", "Светр")]
        for k in range(12):
            self.wear(TODAY - timedelta(days=k), *items[k % 3: k % 3 + 3])
        models = (Item, WearRecord, WearRecordItem, OutfitRating)
        before = [m.objects.count() for m in models]
        with CaptureQueriesContext(connection) as small:
            self.page("all")
        # Більше даних - та сама кількість запитів: показники рахуються агрегатами, а не циклом по записах.
        for k in range(12, 40):
            self.wear(TODAY - timedelta(days=k), *items[k % 5: k % 5 + 2])
        with CaptureQueriesContext(connection) as big:
            r = self.page("all")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(small.captured_queries), len(big.captured_queries))
        self.assertLessEqual(len(big.captured_queries), 25)
        # Сторінка не змінює БД; оновлення сесії Django до змін даних не належить.
        writes = [q["sql"] for q in big.captured_queries
                  if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
                  and "django_session" not in q["sql"]]
        self.assertEqual(writes, [])
        after_counts = [m.objects.count() for m in models]
        self.assertEqual(after_counts[0], before[0])
        self.assertEqual(after_counts[3], before[3])

    def test_wardrobe_tabs(self):
        r = self.client.get(reverse("wardrobe:item_list"))
        self.assertContains(r, 'class="sl-wardrobe-tabs"')
        self.assertContains(r, reverse("wardrobe:analytics"))
        r = self.page()
        html = r.content.decode()
        tabs = html[html.index('class="sl-wardrobe-tabs"'):html.index("</nav>", html.index('class="sl-wardrobe-tabs"'))]
        self.assertEqual(tabs.count('aria-current="page"'), 1)
        self.assertIn('href="' + reverse("wardrobe:analytics") + '" aria-current="page"', tabs)


class UxTests(Base):
    """Подання сторінки: якір періоду, компактний топ-5 з фото, формула вартості з прикладом на власній речі."""

    def test_period_links_keep_usage_section(self):
        it = self.item()
        self.wear(TODAY, it)
        html = self.page().content.decode()
        for code in ("30", "90", "all"):
            self.assertIn(f'href="?period={code}#an-usage"', html)
        self.assertIn('class="sl-section-title sl-an-anchor" id="an-usage"', html)
        css = open("wardrobe/static/shafolad/css/analytics.css", encoding="utf-8").read()
        self.assertIn(".sl-an-anchor { scroll-margin-top: 5rem; }", css)

    def test_top_items_have_photo_and_link(self):
        a, b = self.item(cost=Decimal("600")), self.item("Джинси")
        for k in range(3):
            self.wear(TODAY - timedelta(days=k), a, b)
        self.wear(TODAY, a)
        html = self.page().content.decode()
        top = html[html.index('data-an="top"'):html.index("</ol>", html.index('data-an="top"'))]
        self.assertEqual(top.count('class="sl-an-thumb"'), 2)
        for it in (a, b):
            self.assertIn(reverse("wardrobe:item_photo", args=[it.pk]), top)
            self.assertIn(reverse("wardrobe:item_detail", args=[it.pk]), top)
        self.assertIn("Одне використання: <strong>150 грн</strong>", top)     # 600 / 4
        self.assertIn("За період: <strong>4</strong> · усього 4", top)
        self.assertEqual(top.count("Одне використання"), 1)                    # без ціни - рядка немає

    def test_cpw_formula_with_own_example_or_neutral(self):
        r = self.page()
        self.assertContains(r, "Кількість підтверджених використань")
        self.assertContains(r, "Приклад з'явиться")
        self.assertContains(r, "Розрахунок базується лише на записах використання, внесених у систему")
        a = self.item(cost=Decimal("1950"))
        b = self.item("Джинси", cost=Decimal("100"))
        for k in range(13):
            self.wear(TODAY - timedelta(days=k), a)
        self.wear(TODAY, b)
        res = self.build()
        item, cpw = res.cpw_example
        self.assertEqual((item.pk, cpw.uses, cpw.value_text), (a.pk, 13, "150"))   # річ із найбільшою кількістю
        html = self.page().content.decode()
        formula = html[html.index('data-an="cpw-formula"'):html.index('data-an="cpw-example"')]
        self.assertIn("<strong>1\u00a0950 грн</strong>", formula)
        self.assertIn("<strong>13</strong>", formula)
        self.assertIn("<strong>150 грн</strong>", formula)
        self.assertIn(reverse("wardrobe:item_detail", args=[a.pk]), html[html.index('data-an="cpw-example"'):])

    def test_cpw_example_ignores_other_profile_and_retired(self):
        mine = self.item(cost=Decimal("300"))
        self.wear(TODAY, mine)
        gone = self.item("Джинси", cost=Decimal("900"), status=STATUS_RETIRED)
        theirs = self.item("Светр", profile=self.other, cost=Decimal("50"))
        for _ in range(5):
            self.wear(TODAY, gone)
            self.wear(TODAY, theirs, profile=self.other)
        self.assertEqual(self.build().cpw_example[0].pk, mine.pk)
