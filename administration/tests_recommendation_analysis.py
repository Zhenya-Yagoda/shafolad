"""Сторінка «Аналіз рекомендацій» (administration/context_analytics.page) і середні оцінки за критеріями на
сторінці «Статистика». Дані - синтетичні знімки, які легко перевірити вручну; модель C і Gemini не потрібні."""
import re
from datetime import date, timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import ROLE_ADMIN
from administration import context_analytics as ca
from administration import journal
from administration import models as m
from administration.models import SystemEvent
from administration.tests_context_analytics import outfit, snap
from administration.tests_journal import KEY, PASSWORD, start_journal
from capsules.models import CapsuleRating
from outfits.models import OutfitRating

User = get_user_model()
URL = "administration:recommendation_analysis"


@override_settings(SYSTEM_EVENT_HMAC_KEY=KEY)
class AnalysisBase(TestCase):
    def setUp(self):
        journal.reset_state()
        self.addCleanup(journal.reset_state)
        start_journal()
        meta = m.SystemEventJournal.objects.get()
        meta.started_at = timezone.now() - timedelta(days=60)
        meta.save()
        self.fp = meta.key_fingerprint
        self.admin = User.objects.create_user(email="boss@example.net", password=PASSWORD, role=ROLE_ADMIN)
        self.user = User.objects.create_user(email="u@example.net", password=PASSWORD)
        self.client.force_login(self.admin)

    def ev(self, details, action=m.OUTFITS_RUN, outcome=m.SUCCESS, days_ago=0, ref="a"):
        n = len(details["o"]) if isinstance(details, dict) and isinstance(details.get("o"), list) else None
        SystemEvent.objects.create(user_ref=ref * 64, action_type=action,
                                   occurred_at=timezone.now() - timedelta(days=days_ago, minutes=1),
                                   outcome=outcome, requested_count=8 if action == m.OUTFITS_RUN else None,
                                   returned_count=n if action == m.OUTFITS_RUN else None, details=details,
                                   key_fingerprint=self.fp,
                                   requirements_met=False if action == m.CAPSULE_RUN else None)

    def html(self, period="30"):
        r = self.client.get(reverse(URL), {"period": period})
        self.assertEqual(r.status_code, 200)
        return r, r.content.decode()

    @staticmethod
    def section(html, key):
        start = html.index(f'data-adm-section="{key}"')
        end = html.find('data-adm-section="', start + 20)
        return html[start:end if end != -1 else len(html)]


class AccessAndLayoutTests(AnalysisBase):
    def test_only_admin(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse(URL)).status_code, 302)          # гість - на вхід
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse(URL)).status_code, 403)
        self.client.force_login(self.admin)
        _, html = self.html()
        self.assertIn('title="Аналіз рекомендацій" aria-current="page"', html)
        stats = self.client.get(reverse("administration:statistics")).content.decode()
        self.assertIn(reverse(URL), stats)                                      # пункт навігації поруч зі «Статистикою»

    def test_empty_journal_and_not_started(self):
        _, html = self.html()
        self.assertIn("Аналітичних даних ще немає", html)
        for key in ("ra-activity", "ra-compliance", "ra-associations", "ra-capsules"):
            self.assertIn(f'data-adm-empty="{key}"', html)
        self.assertNotIn("None", html)
        m.SystemEventJournal.objects.all().delete()
        _, html = self.html()
        self.assertIn("Журнал подій не запущено", html)

    def test_block_order_and_no_technical_names(self):
        self.ev(snap([outfit("C", outer=True, outer_ok=True)], cool=True, fresh=True))
        _, html = self.html()
        order = [html.index(f'data-adm-section="{k}"') for k in
                 ("ra-summary", "ra-activity", "ra-compliance", "ra-associations", "ra-capsules")]
        self.assertEqual(order, sorted(order))
        table = html[html.index('data-adm="ra-associations"'):html.index('data-adm="ra-assoc-raw"')]
        table = re.sub(r"<[^>]+>", " ", table)                              # лише видимий текст
        for word in ("outer", "outer_ok", "COOL", "FRESH", ">cl<", ">ch<", "lexicographic"):
            self.assertNotIn(word, table)


class ValuesTests(AnalysisBase):
    def dataset(self):
        self.ev(snap([outfit("C", outer=True), outfit("P", outer=True), outfit("C")], cl="C", outer_req=True,
                     cold=True, cold_override=True))
        self.ev(snap([outfit("C", outer=True), outfit("P"), outfit("P")], cool=True))
        self.ev(snap([outfit("C"), outfit("P")], wm="travel", ch="H", heat=True, seasons=False), ref="b")
        self.ev(snap([outfit("C")], wm=None, cl=None, ch=None, venue=False))
        self.ev({"v": 1, "kind": "capsule", "items": 7, "outfits": 5, "kits": 5}, action=m.CAPSULE_RUN)
        self.ev({"v": 1, "kind": "capsule", "items": 10, "outfits": 4, "kits": 6}, action=m.CAPSULE_RUN, ref="c")
        self.ev(None)                                                       # стара подія без знімка
        self.ev(None, action=m.CAPSULE_RUN)

    def test_values_match_server_functions(self):
        self.dataset()
        r, html = self.html()
        a = r.context["a"]
        since = a["start"]
        self.assertEqual(a["summary"], {"runs": 4, "outfits": 9, "capsules": 2, "users": 3})
        self.assertEqual(a["summary"]["outfits"], sum(e.returned_count for e in SystemEvent.objects.filter(
            action_type=m.OUTFITS_RUN).exclude(details=None)))                  # = фактичні знімки
        self.assertEqual(a["missing"], {"outfits": 1, "outfits_invalid": 0, "capsules": 1, "capsules_invalid": 0})
        act = {x["key"]: x for x in ca.rule_activity(since)["rows"]}
        self.assertEqual((act["outer_required"]["n"], act["outer_required"]["base"]), (1, 3))
        cold = a["activity"]["rows"][0]
        self.assertEqual((cold["label"], cold["n"], cold["base"], cold["share_text"]),
                         ("Обмеження для холодної погоди", 1, 3, "33,3%"))
        self.assertIn("1 із 3 <small>· 33,3%</small>", self.section(html, "ra-activity"))
        rain = next(x for x in a["activity"]["rows"] if x["label"] == "Дощ")
        self.assertTrue(rain["no_data"])
        self.assertIn("Немає даних", self.section(html, "ra-activity"))
        comp = {x["key"]: x for x in ca.compliance(since)["rows"]}
        self.assertEqual([(x["fulfilled"], x["preconditions"]) for x in a["compliance"]],
                         [(comp[k]["fulfilled"], comp[k]["preconditions"]) for k in comp])
        self.assertIn("3 із 3", self.section(html, "ra-compliance"))
        server = {x["key"]: x["all"] for x in ca.associations(since)["rows"]}
        for row in a["associations"]:
            self.assertEqual({k: row[k] for k in ("N", "nA", "nB", "nAB")},
                             {k: server[row["key"]][k] for k in ("N", "nA", "nB", "nAB")})
        cool = next(x for x in a["associations"] if x["key"] == "cool_outer")
        # домен: запуски 2 і 3 (верхній одяг не обов'язковий, місце з погодою або дорогою) -> N=5, n(A)=3, n(B)=1
        self.assertEqual((cool["N"], cool["nA"], cool["nB"], cool["nAB"]), (5, 3, 1, 1))
        self.assertEqual((cool["support_text"], cool["confidence_text"], cool["lift_text"]), ("20%", "33,3%", "1,667"))
        caps = self.section(html, "ra-capsules")
        self.assertIn('data-adm="ra-cap-items">8,5<', caps)
        self.assertIn('data-adm="ra-cap-outfits">4,5<', caps)
        self.assertIn('data-adm="ra-cap-kits">5,5<', caps)
        for word in ("медіан", "мінімум", "максимум", "сума"):
            self.assertNotIn(word, caps.lower())
        self.assertIn('data-adm="ra-missing-outfits"', html)

    def test_undefined_metrics_are_dashes_not_zero(self):
        self.ev(snap([outfit("C", outer=True), outfit("P")]))               # умова «прохолодно» не траплялась
        r, html = self.html()
        cool = next(x for x in r.context["a"]["associations"] if x["key"] == "cool_outer")
        self.assertEqual((cool["N"], cool["nA"], cool["confidence_text"], cool["lift_text"], cool["support_text"]),
                         (2, 0, None, None, "0%"))
        row = html[html.index('data-assoc="cool_outer"'):]
        row = row[:row.index("</tr>")]
        self.assertIn("не визначено", row)
        self.assertNotIn(">0%<", row.replace('data-label="Support">0%<', ""))
        comp = self.section(html, "ra-compliance")
        self.assertIn("0 із 0", comp)
        self.assertIn("не визначено", comp)

    def test_period_filters_all_blocks(self):
        self.ev(snap([outfit(outer=True)], cool=True), days_ago=10)
        self.ev({"v": 1, "kind": "capsule", "items": 3, "outfits": 2, "kits": 2}, action=m.CAPSULE_RUN, days_ago=10)
        self.ev(None, days_ago=10)
        self.ev(snap([outfit(outer=True), outfit()], cool=True))
        a30 = self.html("30")[0].context["a"]
        a7 = self.html("7")[0].context["a"]
        self.assertEqual((a30["summary"]["runs"], a30["summary"]["capsules"], a30["missing"]["outfits"]), (2, 1, 1))
        self.assertEqual((a7["summary"]["runs"], a7["summary"]["capsules"], a7["missing"]["outfits"]), (1, 0, 0))
        self.assertEqual(next(x for x in a7["associations"] if x["key"] == "cool_outer")["N"], 2)
        self.assertEqual(next(x for x in a30["associations"] if x["key"] == "cool_outer")["N"], 3)
        self.assertIn('data-adm-empty="ra-capsules"', self.html("7")[1])
        self.assertTrue(a30["partial"])                                     # знімки є лише з 10 днів тому

    def test_query_count(self):
        self.dataset()
        with CaptureQueriesContext(connection) as q:
            self.html()
        self.assertLessEqual(len(q), 12, [x["sql"][:80] for x in q])

    def test_cold_rules_not_grouped_when_counters_differ(self):
        self.ev(snap([outfit()], cl="C", outer_req=True, cold=True))
        self.ev(snap([outfit()], cl="C", outer_req=False, cold=True))      # неузгоджені дані - окремі рядки
        a = self.html()[0].context["a"]
        labels = [r["label"] for r in a["activity"]["rows"]]
        self.assertNotIn("Обмеження для холодної погоди", labels)
        self.assertIn("Обов'язковий верхній одяг", labels)


class IncompleteSnapshotTests(AnalysisBase):
    def test_incomplete_snapshots_do_not_break_and_are_not_false(self):
        good = snap([outfit("C", outer=True)], cool=True, cl="C", outer_req=True, cold=True)
        no_rule = snap([outfit()]); del no_rule["rule"]                     # без основної структури - цілком
        no_flag = snap([outfit("C", outer=True)], cool=True); del no_flag["rule"]["outer_req"]
        bad_outfit = snap(["зіпсовано", {"s": "P"}], cool=True)            # образ не словник / без ознак
        self.ev(good)
        self.ev(no_rule)
        self.ev(no_flag)
        self.ev(bad_outfit)
        self.ev({"v": 1, "kind": "capsule", "items": "7", "outfits": 5, "kits": 5}, action=m.CAPSULE_RUN)
        r, html = self.html()
        a = r.context["a"]
        self.assertEqual(a["missing"]["outfits_invalid"], 1)
        self.assertEqual(a["missing"]["capsules_invalid"], 1)
        act = {x["key"]: x for x in ca.rule_activity()["rows"]}
        # відсутня ознака outer_req не стала False: запуск виключено з області, а не додано до знаменника
        self.assertEqual((act["outer_required"]["n"], act["outer_required"]["base"], act["outer_required"]["excluded"]),
                         (1, 2, 1))
        self.assertEqual((act["cold_shoes"]["base"], act["cold_shoes"]["excluded"]), (4 - 1, 0))
        assoc = {x["key"]: x for x in ca.associations()["rows"]}
        # cool_outer: домен потребує outer_req (у no_flag відсутня) - образ виключено; зіпсовані образи - теж
        self.assertEqual(assoc["cool_outer"]["all"]["N"], 0)
        self.assertEqual(assoc["cool_outer"]["excluded"], 3)
        comp = {x["key"]: x for x in ca.compliance()["rows"]}
        self.assertEqual(comp["outer_required"]["excluded"], 1)
        self.assertIn("з неповними даними", html)
        self.assertEqual(SystemEvent.objects.exclude(details=None).count(), 5)  # накопичені записи не змінено

    def test_invalid_violation_list_excluded_only_from_compliance(self):
        bad = [outfit("C", outer=True, viol=["невідомий"]), outfit("P", outer=True), outfit("C", outer=True)]
        bad[1]["viol"] = [1]                                                # не рядок
        bad[2]["viol"] = ["outer_required"]                                 # коректне порушення
        self.ev(snap(bad, cl="C", outer_req=True, cold=True, cool=True))
        self.ev(snap([outfit("C", outer=True)], cl="C", outer_req=True, cold=True))
        comp = {x["key"]: x for x in ca.compliance()["rows"]}
        # два образи з некоректним переліком не зараховано як «виконано»: вони виключені з контролю
        self.assertEqual((comp["outer_required"]["preconditions"], comp["outer_required"]["fulfilled"],
                          comp["outer_required"]["violations"], comp["outer_required"]["excluded"]), (2, 1, 1, 2))
        self.assertEqual((comp["cold_shoes"]["preconditions"], comp["cold_shoes"]["excluded"]), (2, 2))
        # інші розрахунки ті самі образи враховують: активність і асоціації viol не використовують
        act = {x["key"]: x for x in ca.rule_activity()["rows"]}
        self.assertEqual((act["outer_required"]["n"], act["outer_required"]["base"]), (2, 2))
        summer = next(x for x in ca.associations()["rows"] if x["key"] == "cool_no_summer")
        self.assertEqual((summer["all"]["N"], summer["excluded"]), (4, 0))
        self.assertEqual(SystemEvent.objects.get(pk=SystemEvent.objects.order_by("pk").first().pk).details["o"][1]["viol"], [1])

    def test_precipitation_partial_data(self):
        self.ev(snap([outfit("C"), outfit("P", open_shoes=True)], rain=True, snow=None, precip=True))  # дощ є
        self.ev(snap([outfit("C")], rain=False, snow=None))                  # не визначено -> виключено
        self.ev(snap([outfit("C", open_shoes=True)], rain=None, snow=None))  # без даних -> поза D
        self.ev(snap([outfit("C"), outfit("P")], rain=False, snow=False))    # опадів немає (A = ні)
        self.ev(snap([outfit("C")], rain=None, snow=True, precip=True))      # сніг є
        row = next(x for x in ca.associations()["rows"] if x["key"] == "precip_no_open_shoes")
        x = row["all"]
        self.assertEqual((x["N"], x["nA"], x["nB"], x["nAB"], row["excluded"]), (5, 3, 4, 2, 1))
        self.assertAlmostEqual(x["lift"], 2 * 5 / (3 * 4))
        act = {r["key"]: r for r in ca.rule_activity()["rows"]}
        self.assertEqual((act["rain"]["n"], act["rain"]["base"]), (1, 3))
        self.assertEqual((act["snow"]["n"], act["snow"]["base"]), (1, 2))


class CriteriaStatisticsTests(TestCase):
    def setUp(self):
        admin = User.objects.create_user(email="boss@example.net", password=PASSWORD, role=ROLE_ADMIN)
        self.p = User.objects.create_user(email="u@example.net", password=PASSWORD).profile
        rows = ((5, 5, None, 4), (4, 3, 4, None), (2, 1, None, None))
        for n, (overall, weather, occasion, look) in enumerate(rows, start=1):
            OutfitRating.objects.create(profile=self.p, identity_key=f"k{n}", day=date(2026, 11, n), event="walk",
                                        rank=n, model_logit=0.0, overall=overall, weather_fit=weather, t_min=5, t_max=10,
                                        occasion_fit=occasion, look=look)
        for n, (overall, compact) in enumerate(((4, 5), (3, None)), start=1):
            CapsuleRating.objects.create(profile=self.p, result_key=f"r{n}", kind="travel", weather_mode="season",
                                         outfits_requested=2, items_count=4, accessories_count=0, outfits_count=2,
                                         kits_count=2, coverage=3, total_needs=3, overall=overall,
                                         weather_fit=4, compactness=compact)
        self.client.force_login(admin)

    def page(self):
        return self.client.get(reverse("administration:statistics")).content.decode()

    def test_averages_counts_and_distribution(self):
        html = self.page()
        block = html[html.index('data-adm-section="outfit-ratings"'):html.index('data-adm-section="capsule-ratings"')]
        crit = block[block.index('data-adm="outfit-ratings-criteria"'):block.index("</ul>", block.index(
            'data-adm="outfit-ratings-criteria"'))]
        self.assertIn('data-criterion="weather_fit"', crit)
        self.assertIn("<span data-adm-avg>3,00</span> <small>· 3 відповіді</small>", crit)    # (5+3+1)/3
        self.assertIn("<span data-adm-avg>4,00</span> <small>· 1 відповідь</small>", crit)   # occasion: лише одна
        self.assertEqual(re.findall(r'style="width: (\d+)%"', crit), ["60", "80", "80"])
        self.assertNotIn("Загальна оцінка", crit)                             # загальну не дублюємо
        dist = block[block.index('data-adm="outfit-ratings-criteria-dist"'):]
        row = dist[dist.index('<tr data-criterion="weather_fit"'):]
        row = row[:row.index("</tr>")]
        self.assertEqual(re.findall(r'data-label="(\d)">(\d+)<', row), [("1", "1"), ("2", "0"), ("3", "1"), ("4", "0"),
                                                                         ("5", "1")])
        self.assertIn("<strong>3</strong>", row)
        caps = html[html.index('data-adm-section="capsule-ratings"'):html.index('data-adm-section="ai-agreement"')]
        self.assertIn('data-criterion="compactness"', caps)
        self.assertIn("<span data-adm-avg>5,00</span> <small>· 1 відповідь</small>", caps)  # пропуск не є нулем
        purpose = caps[caps.index('<li data-criterion="purpose_fit"'):]
        self.assertIn("немає відповідей", purpose[:purpose.index("</li>")])
        self.assertEqual(caps.count('<li data-criterion='), 5)

    def test_no_extra_queries(self):
        with CaptureQueriesContext(connection) as with_criteria:
            self.page()
        with mock.patch("outfits.ratings.CRITERIA", (("overall", "Загальна оцінка"),)), \
                mock.patch("capsules.ratings.SCALES", (("overall", "Загальна оцінка", ""),)):
            with CaptureQueriesContext(connection) as without:
                html = self.page()
        self.assertNotIn('data-adm="outfit-ratings-criteria"', html)
        self.assertEqual(len(with_criteria), len(without))


class CaptionsLayoutTests(AnalysisBase):
    """Оформлення: короткі підписи без розгортання, групи перевірок, без дублювання лічильників активності."""

    def test_captions_groups_and_no_duplicates(self):
        self.ev(snap([outfit("C", outer=True)], cl="C", outer_req=True, cold=True, rain=False, snow=False))
        self.ev({"v": 1, "kind": "capsule", "items": 7, "outfits": 5, "kits": 5}, action=m.CAPSULE_RUN)
        _, html = self.html()
        act = self.section(html, "ra-activity")
        self.assertIn("Частота виникнення умов активації правил під час підбору образів", act)
        self.assertIn("обмеження надто легкого взуття та верхнього одягу", act)
        self.assertIn("допуск осінніх і зимових речей поза їхнім сезоном", act)
        self.assertIn("Відсоток характеризує частоту активації правила", act)
        self.assertIn("були доступні необхідні дані", act)
        self.assertNotIn('data-adm="ra-activity-details"', act)            # лічильники не повторюються
        self.assertEqual(act.count("1 із 1"), 1)
        rain = act[act.index(">Дощ<"):]
        self.assertIn("0 із 1", rain[:rain.index("</li>")])                # нульова активність не прихована
        comp = self.section(html, "ra-compliance")
        self.assertLess(comp.index("Погодні обмеження"), comp.index("Обмеження формальності"))
        self.assertIn("Межа формальності комплекту не нижча за заданий рівень", comp)
        self.assertEqual(comp.count("<tr data-rule="), 4)
        self.assertEqual(comp.count("<tr data-level="), 3)
        assoc = self.section(html, "ra-associations")
        for text in ("частота одночасної появи умови та ознаки", "частота ознаки за виконання умови",
                     "відношення умовної частоти ознаки до її загальної частоти", "Lift більше 1"):
            self.assertIn(text, assoc)
        self.assertEqual(assoc.count("Lift більше 1"), 1)
        self.assertIn('data-adm="ra-assoc-counters"', assoc)
        caps = self.section(html, "ra-capsules")
        for text in ("Без урахування аксесуарів", "Кількість різних базових образів",
                     "З урахуванням варіантів для різних умов",
                     "Середні значення за успішними формуваннями капсул незалежно від їх збереження чи оцінювання"):
            self.assertIn(text, caps)
        self.assertIn('data-adm="ra-cap-items">7,0<', caps)

    def test_ungrouped_cold_rows_have_captions(self):
        self.ev(snap([outfit()], cl="C", outer_req=True, cold=True))
        self.ev(snap([outfit()], cl="C", outer_req=False, cold=True))
        _, html = self.html()
        act = self.section(html, "ra-activity")
        self.assertNotIn("Обмеження для холодної погоди<", act)
        self.assertEqual(act.count("за холодної або морозної мінімальної температури"), 3)
