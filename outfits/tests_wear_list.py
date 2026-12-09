"""Сторінка «Історія використання»: компактні картки записів, підсумки, розгортання складу, посилання, порожній
стан, ізоляція, без записів у БД і без N+1. Механізм реєстрації й редагування не змінюється."""
from datetime import timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from outfits.models import WearRecord, WearRecordItem
from outfits.wear import WEAR_PREVIEW
from wardrobe import tests_analytics as base             # модуль

TODAY = base.TODAY
NAMES = ["Футболка", "Сорочка", "Джинси", "Штани", "Кросівки", "Пальто", "Светр", "Кардиган", "Шарф"]


class WearListTests(base.Base):
    """Сторінка історії використання: картки записів, підсумки, ізоляція й кількість запитів."""

    def list_page(self):
        return self.client.get(reverse("outfits:wear_list"))

    def test_empty_state(self):
        r = self.list_page()
        self.assertContains(r, "Записів ще немає")
        self.assertNotContains(r, "data-wear-record")

    def test_compact_records_summary_and_order(self):
        items = [self.item(n) for n in NAMES]
        old = self.wear(TODAY - timedelta(days=5), *items[:2])
        big = self.wear(TODAY, *items)                                   # 9 речей - більше за попередній перегляд
        html = self.list_page().content.decode()
        self.assertIn('data-wear="records">2<', html)
        self.assertIn('data-wear="uses">11<', html)
        self.assertLess(html.index(f'id="wear-{big.pk}"'), html.index(f'id="wear-{old.pk}"'))   # новіші вгорі
        card = html[html.index(f'id="wear-{big.pk}"'):html.index(f'id="wear-{old.pk}"')]
        thumbs = card[card.index("data-wear-thumbs"):card.index("data-wear-details")]
        self.assertEqual(thumbs.count("<img"), WEAR_PREVIEW)
        self.assertIn(f"+{len(NAMES) - WEAR_PREVIEW}", thumbs)
        self.assertIn("9 речей", card)
        self.assertIn(f"Показати всі ({len(NAMES)})", card)
        details = card[card.index("data-wear-details"):]
        self.assertEqual(details.count("<img"), len(NAMES))              # розгорнуто - усі речі з назвами
        for it in items:
            self.assertIn(reverse("wardrobe:item_detail", args=[it.pk]), details)
        self.assertIn(reverse("outfits:wear_edit", args=[big.pk]), card)
        small = html[html.index(f'id="wear-{old.pk}"'):]
        self.assertIn("Показати назви", small)
        self.assertIn("2 речі", small)
        self.assertNotIn('class="sl-wear-more"', small)

    def test_isolation_queries_and_no_writes(self):
        mine = [self.item(n) for n in NAMES[:4]]
        theirs = self.item("Джинси", profile=self.other)
        self.wear(TODAY, theirs, profile=self.other)
        for k in range(3):
            self.wear(TODAY - timedelta(days=k), *mine)
        with CaptureQueriesContext(connection) as few:
            self.list_page()
        for k in range(3, 20):
            self.wear(TODAY - timedelta(days=k), *mine[: 1 + k % 4])
        before = (WearRecord.objects.count(), WearRecordItem.objects.count())
        with CaptureQueriesContext(connection) as many:
            r = self.list_page()
        self.assertEqual(len(few.captured_queries), len(many.captured_queries))   # без N+1
        self.assertEqual((WearRecord.objects.count(), WearRecordItem.objects.count()), before)
        self.assertEqual([q["sql"] for q in many.captured_queries
                          if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
                          and "django_session" not in q["sql"]], [])
        self.assertNotContains(r, reverse("wardrobe:item_detail", args=[theirs.pk]))
        self.assertContains(r, 'data-wear="records">20<')
