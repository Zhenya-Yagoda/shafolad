"""Аналітика рекомендацій за умовами події на основі знімків SystemEvent.details.
Формує агреговані показники для сторінки «Аналіз рекомендацій» (page) без зміни даних.

Джерело - journal.observed_events():
- outfits_run (success, empty), знімки версій 1 та 2;
- capsule_run (success), знімки версії 1.
Календарні рекомендації не враховуються. Повторні запуски обліковуються окремо.

Відсутні знімки, інші види та непідтримувані версії зараховуються до missing,
некоректна основна структура - до invalid. Такі знімки виключаються з розрахунків.
Відсутні або некоректні окремі ознаки виключаються лише з відповідних показників (excluded).

Активність правил (rule_activity):
    Одиниця спостереження - запуск підбору.
    Частка = кількість запусків з активним правилом / кількість запусків,
    у яких були необхідні передумови для його застосування.

Виконання обмежень (compliance):
    Одиниця спостереження - рекомендований образ із запуску, у якому діяло правило.
    Виконання визначається за відсутністю відповідного порушення (hard_violations).
    Формальність (formality) перевіряється за ознакою f_ok лише у знімках версії 2.

Асоціації (associations):
    Одиниця спостереження - рекомендований образ у режимі lexicographic.
    Для кожної асоціації визначається спільна множина спостережень D:
    N = |D|, n(A), n(B), n(A∩B).
    support = n(A∩B) / N;
    confidence = n(A∩B) / n(A);
    lift = n(A∩B) * N / (n(A) * n(B)).
    Показники обчислюються загалом та окремо для стратегій ранжування C (базова)
    і P (персоналізована). Позначення C не стосується нейронної моделі.
    Відсутність опадів підтверджується лише за rain=False і snow=False.
    Невизначені дані про опади виключаються з відповідних асоціацій.
    Асоціації не встановлюють причинно-наслідкових зв'язків.

Статистика капсул (capsule_stats):
    Кількість речей без аксесуарів, основних образів і комплектів за успішними формуваннями.
    Обчислюються кількість спостережень, сума, середнє, медіана, мінімум і максимум.
    Частка повного виконання вимог обчислюється окремо в administration.metrics.

За нульового знаменника показник не визначений (None).
"""
from __future__ import annotations

import logging
import statistics
from dataclasses import dataclass, field

from django.db.models import Min

from . import journal
from . import models as m

log = logging.getLogger(__name__)
VERSION = 1                       # версія знімків капсул
OUTFIT_VERSIONS = (1, 2)          # знімки образів: 2 = 1 + рівень формальності (f) і o[].f_ok
FORMALITY_VERSION = 2
FORMALITY_LEVELS = ((1, "Повсякденний рівень"), (2, "Напівформальний рівень"), (3, "Формальний рівень"))
STREAMS = ("all", "C", "P")
WM_VALUES = ("outdoor", "travel", None)
_MISSING = object()


# ---------------------------------------------------------------- безпечне читання ознак
def _get(d, *path):
    """Значення за шляхом або _MISSING, якщо проміжне значення не словник чи ключа немає."""
    for key in path:
        if not isinstance(d, dict) or key not in d:
            return _MISSING
        d = d[key]
    return d


def _flag(d, *path):
    """Булева ознака або None (відсутня / некоректна - не визначено, а не False)."""
    v = _get(d, *path)
    return v if isinstance(v, bool) else None


def _all(*values):
    """Тризначна кон'юнкція: False, якщо хоча б одне значення False;
    None, якщо немає False, але є None; інакше True."""
    if any(v is False for v in values):
        return False
    if any(v is None for v in values):
        return None
    return True


def _not(v):
    return None if v is None else not v


def _optional_bool(d, *path):
    """(відоме, значення) для ознак, де None - допустиме значення, що означає відсутність даних (rain, snow, outer_ok):
    відоме, якщо ключ є, а значення None або bool; відсутній ключ чи інший тип - (False, None)."""
    v = _get(d, *path)
    if v is _MISSING or not (v is None or isinstance(v, bool)):
        return False, None
    return True, v


# Коди порушень знімка образів, однакові у версіях 1 і 2 (outfits/services/context_snapshot.py: V_OUTER_REQUIRED, ...).
VIOLATION_CODES = frozenset({"outer_required", "cold_shoes", "cold_outer", "heat_main"})


def _valid_viol(viol) -> bool:
    """Перелік порушень коректний, лише якщо це список відомих кодів (VIOLATION_CODES)."""
    return isinstance(viol, list) and all(isinstance(c, str) and c in VIOLATION_CODES for c in viol)


def _valid_outfits(d) -> bool:
    """Основна структура знімка образів: rule і precip - словники, o - список, wm - відоме значення, rank - словник
    або None. Окремі ознаки й елементи o тут не перевіряються."""
    return (isinstance(d, dict) and isinstance(d.get("rule"), dict) and isinstance(d.get("precip"), dict)
            and isinstance(d.get("o"), list) and "wm" in d and d["wm"] in WM_VALUES
            and (d.get("rank") is None or isinstance(d.get("rank"), dict)))


def _valid_capsule(d) -> bool:
    """items, outfits і kits - невід'ємні цілі числа (не bool)."""
    return isinstance(d, dict) and all(isinstance(d.get(k), int) and not isinstance(d.get(k), bool) and d[k] >= 0
                                       for k in ("items", "outfits", "kits"))


@dataclass
class Sample:
    good: list = field(default_factory=list)     # коректні знімки
    missing: int = 0                             # без знімка, інший вид або непідтримувана версія
    invalid: int = 0                             # знімок підтримуваної версії без основної структури
    users: set = field(default_factory=set)      # псевдоніми user_ref подій із коректними знімками


def _events(action, since=None, until=None):
    qs, _meta = journal.observed_events()
    qs = qs.filter(action_type=action)
    if since is not None:
        qs = qs.filter(occurred_at__gte=since)
    if until is not None:
        qs = qs.filter(occurred_at__lte=until)
    return qs


def _load(action, kind, since=None, until=None, outcomes=(m.SUCCESS, m.EMPTY)) -> Sample:
    """Події action з результатом outcomes за період, розподілені на good / missing / invalid. Підтримувані версії:
    образи - OUTFIT_VERSIONS, капсули - VERSION. Один запит до подій (і читання метаданих журналу)."""
    valid = _valid_outfits if kind == "outfits" else _valid_capsule
    sample = Sample()
    for details, ref in _events(action, since, until).filter(outcome__in=outcomes).values_list("details", "user_ref"):
        versions = OUTFIT_VERSIONS if kind == "outfits" else (VERSION,)
        if not (isinstance(details, dict) and details.get("v") in versions and details.get("kind") == kind):
            sample.missing += 1
        elif not valid(details):
            sample.invalid += 1
        else:
            sample.good.append(details)
            sample.users.add(ref)
    return sample


def _share(n, base):
    return n / base if base else None


# ---------------------------------------------------------------- 1. активність правил
def _rain_base(d):
    known, v = _optional_bool(d, "precip", "rain")
    return (v is not None) if known else None


def _snow_base(d):
    known, v = _optional_bool(d, "precip", "snow")
    return (v is not None) if known else None


BASES = {
    "weather": ("запуски з погодними правилами", lambda d: d["wm"] is not None),
    "seasons": ("запуски з погодою й сезонним фільтром",
                lambda d: _all(d["wm"] is not None, _flag(d, "rule", "seasons"))),
    "rain_data": ("запуски з даними прогнозу про дощ", _rain_base),
    "snow_data": ("запуски з даними прогнозу про сніг", _snow_base),
}
RULES = (
    # ключ, підпис, умова «правило діяло» (True / False / None - не визначено), ключ бази (BASES)
    ("outer_required", "Обов'язковий верхній одяг (холод)", lambda d: _flag(d, "rule", "outer_req"), "weather"),
    ("cold_shoes", "Заборона легкого взуття (холод)", lambda d: _flag(d, "rule", "cold"), "weather"),
    ("cold_outer", "Заборона легкого верхнього одягу (холод)", lambda d: _flag(d, "rule", "cold"), "weather"),
    ("frost", "Утеплення комплекту (мороз)", lambda d: _flag(d, "rule", "frost"), "weather"),
    ("heat", "Заборона теплих основних речей (спека)", lambda d: _flag(d, "rule", "heat"), "weather"),
    ("cold_override", "Сезонний виняток холоду", lambda d: _flag(d, "rule", "cold_override"), "seasons"),
    ("rain", "Дощ (м'який пріоритет ранжування)", lambda d: _get(d, "precip", "rain") is True, "rain_data"),
    ("snow", "Сніг (м'який пріоритет ранжування)", lambda d: _get(d, "precip", "snow") is True, "snow_data"),
)


def _rule_activity(sample: Sample) -> dict:
    """Для кожного правила: base - запуски з області правила (BASES), де умова «правило діяло» визначена; n - з них
    запуски, де вона True. Невизначена область чи умова - запуск у excluded."""
    runs = sample.good
    rows = []
    for key, label, active, base_key in RULES:
        base_label, in_base = BASES[base_key]
        n = base = excluded = 0
        for d in runs:
            b = in_base(d)
            if b is None:
                excluded += 1
                continue
            if not b:
                continue
            a = active(d)
            if a is None:
                excluded += 1
                continue
            base += 1
            n += a
        rows.append({"key": key, "label": label, "n": n, "base": base, "base_label": base_label,
                     "share": _share(n, base), "excluded": excluded})
    return {"runs": len(runs), "without_details": sample.missing, "invalid": sample.invalid,
            "outdoor": sum(1 for d in runs if d["wm"] == "outdoor"),
            "travel": sum(1 for d in runs if d["wm"] == "travel"), "rows": rows}


def rule_activity(since=None, until=None) -> dict:
    return _rule_activity(_load(m.OUTFITS_RUN, "outfits", since, until))


# ---------------------------------------------------------------- 2. контроль обмежень
COMPLIANCE = (
    ("outer_required", "Холод: є верхній одяг", lambda d: _flag(d, "rule", "outer_req")),
    ("cold_shoes", "Холод: немає взуття, забороненого як надто легке", lambda d: _flag(d, "rule", "cold")),
    ("cold_outer", "Холод: немає надто легкого верхнього одягу", lambda d: _flag(d, "rule", "cold")),
    ("heat_main", "Спека: немає заборонених теплих основних речей", lambda d: _flag(d, "rule", "heat")),
)


def _compliance(sample: Sample) -> dict:
    """preconditions - образи запусків, де правило діяло, з коректним переліком порушень; fulfilled - образи без коду
    цього правила у viol. Невизначена передумова виключає всі образи запуску; некоректний перелік - лише цей образ
    і лише з контролю."""
    rows = []
    for key, label, pre in COMPLIANCE:
        n_pre = n_ok = excluded = 0
        for d in sample.good:
            p = pre(d)
            if p is None:
                excluded += len(d["o"])
                continue
            if not p:
                continue
            for o in d["o"]:
                viol = _get(o, "viol")
                if not _valid_viol(viol):              # некоректний перелік не означає дотримання
                    excluded += 1
                    continue
                n_pre += 1
                n_ok += key not in viol
        rows.append({"key": key, "label": label, "preconditions": n_pre, "fulfilled": n_ok,
                     "violations": n_pre - n_ok, "share": _share(n_ok, n_pre), "excluded": excluded})
    return {"runs": len(sample.good), "without_details": sample.missing, "invalid": sample.invalid, "rows": rows,
            "note": "Контроль виконання обмежень програми: частка показаних образів без порушення серед образів, "
                    "для яких правило діяло. Правило морозу не контролюється (стан certain/possible/fail - "
                    "внутрішня логіка рушія)."}


def compliance(since=None, until=None) -> dict:
    return _compliance(_load(m.OUTFITS_RUN, "outfits", since, until))


def _formality(sample: Sample) -> dict:
    """Контроль відповідності образів заданому рівню формальності за знімками версії 2.

        Одиниця спостереження - рекомендований образ із заданим рівнем f (1-3).
        checked - образи з коректною ознакою f_ok;
        fulfilled - образи з f_ok=True;
        excluded - образи з відсутньою або некоректною f_ok;
        excluded_runs - запуски з відсутнім ключем f або некоректним рівнем формальності;
        v1_runs - запуски зі знімками версії 1, які не містять f_ok.

        Запуски з f=None пропускаються. Формальність комплектів повторно не обчислюється.
        Знімки версії 1 не враховуються під час перевірки виконання обмеження.
        Дату першого знімка версії 2 визначає page().
        """
    rows = {lvl: {"level": lvl, "label": label, "checked": 0, "fulfilled": 0, "excluded": 0}
            for lvl, label in FORMALITY_LEVELS}
    v1_runs = excluded_runs = 0
    for d in sample.good:
        if d.get("v") != FORMALITY_VERSION:
            v1_runs += 1
            continue
        f = _get(d, "f")
        if f is None:
            continue
        if type(f) is not int or f not in rows:
            excluded_runs += 1
            continue
        row = rows[f]
        for o in d["o"]:
            ok = _flag(o, "f_ok")
            if ok is None:
                row["excluded"] += 1
                continue
            row["checked"] += 1
            row["fulfilled"] += ok
    out = []
    for lvl, _label in FORMALITY_LEVELS:
        r = rows[lvl]
        out.append({**r, "violations": r["checked"] - r["fulfilled"], "share": _share(r["fulfilled"], r["checked"])})
    return {"rows": out, "v1_runs": v1_runs, "excluded_runs": excluded_runs}


def formality(since=None, until=None) -> dict:
    return _formality(_load(m.OUTFITS_RUN, "outfits", since, until))


# ---------------------------------------------------------------- 3. асоціації
def _ranked_place(d):
    """Поза режимом lexicographic повертає False (образ не входить до D).
        Інакше повертає rank.venue - ознаку застосування м'яких пріоритетів за місцем події
        (True, False або None за невизначеного значення)."""
    if not isinstance(d.get("rank"), dict):
        return False
    return _flag(d, "rank", "venue")


def _outer_ok_in_domain(o):
    """У D, якщо outer_ok відоме й не None (є верхній одяг відомого утеплення); некоректна ознака - None."""
    known, v = _optional_bool(o, "outer_ok")
    if not known:
        return None
    return v is not None


def _precip_known(d):
    """Чи визначено передумову «дощ або сніг» (тризначна логіка): True - визначено (є дощ чи сніг або обидва False);
    False - про обидва види даних немає (поза D); None - відсутній ключ, некоректне значення або один вид False,
    а інший невідомий (образ виключається). Відсутність даних не підтверджує відсутності опадів."""
    kr, rain = _optional_bool(d, "precip", "rain")
    ks, snow = _optional_bool(d, "precip", "snow")
    if not (kr and ks):
        return None
    if rain is None and snow is None:
        return False
    if rain is True or snow is True or (rain is False and snow is False):
        return True
    return None


def _precip_a(d):
    """A «очікуються опади»: rain або snow True. Застосовується лише в D, тобто коли _precip_known = True."""
    rain, snow = _get(d, "precip", "rain"), _get(d, "precip", "snow")
    return True if (rain is True or snow is True) else False


ASSOCIATIONS = (
    # ключ, підпис, домен (запуск, образ) -> True / False / None, A (запуск), B (образ)
    ("cool_outer", "Прохолодно, outer не обов'язковий → є outer",
     lambda d, o: _all(_ranked_place(d), _flag(d, "rank", "temp"), _not(_flag(d, "rule", "outer_req"))),
     lambda d: _flag(d, "rank", "cool"), lambda o: _flag(o, "outer")),
    ("fresh_warm_outer", "Свіжо, є outer → утеплення outer достатнє",
     lambda d, o: _all(_ranked_place(d), _flag(d, "rank", "temp"), _outer_ok_in_domain(o)),
     lambda d: _flag(d, "rank", "fresh"), lambda o: _flag(o, "outer_ok")),
    ("precip_no_open_shoes", "Опади → немає відкритого взуття",
     lambda d, o: _all(_ranked_place(d), _precip_known(d)),
     _precip_a, lambda o: _not(_flag(o, "open_shoes"))),
    ("cool_no_summer", "Температури, за яких літні речі нижче → немає літніх речей",
     lambda d, o: _all(_ranked_place(d), _flag(d, "rank", "temp")),
     lambda d: _flag(d, "rank", "summer"), lambda o: _not(_flag(o, "summer"))),
)


def counters(pairs) -> dict:
    """pairs - [(a, b)] для образів одного домену D: N = |D|, n(A), n(B), n(A∩B); support = n(A∩B) / N,
    confidence = n(A∩B) / n(A), lift = n(A∩B)·N / (n(A)·n(B)); нульовий знаменник - None."""
    n = len(pairs)
    na = sum(1 for a, _ in pairs if a)
    nb = sum(1 for _, b in pairs if b)
    nab = sum(1 for a, b in pairs if a and b)
    return {"N": n, "nA": na, "nB": nb, "nAB": nab,
            "support": nab / n if n else None,
            "confidence": nab / na if na else None,
            "lift": nab * n / (na * nb) if na and nb else None}


def _associations(sample: Sample) -> dict:
    """Для кожної асоціації окремий D. Образ, що не є словником, або з невизначеним доменом, A чи B - excluded.
    Пара образу входить до «all» і до потоку своєї мітки s (C чи P); confidence_diff_P_minus_C - різниця
    confidence потоків P і C або None."""
    rows = []
    for key, label, domain, cond_a, cond_b in ASSOCIATIONS:
        by_stream = {s: [] for s in STREAMS}
        excluded = 0
        for d in sample.good:
            for o in d["o"]:
                if not isinstance(o, dict):
                    excluded += 1
                    continue
                inside = domain(d, o)
                if inside is False:
                    continue
                a, b = (cond_a(d), cond_b(o)) if inside else (None, None)
                if inside is None or a is None or b is None:
                    excluded += 1
                    continue
                by_stream["all"].append((a, b))
                if o.get("s") in ("C", "P"):
                    by_stream[o["s"]].append((a, b))
        stats = {s: counters(p) for s, p in by_stream.items()}
        c, p = stats["C"]["confidence"], stats["P"]["confidence"]
        rows.append({"key": key, "label": label, **stats, "excluded": excluded,
                     "confidence_diff_P_minus_C": (p - c) if c is not None and p is not None else None})
    return {"runs": len(sample.good), "without_details": sample.missing, "invalid": sample.invalid,
            "ranked_runs": sum(1 for d in sample.good if isinstance(d.get("rank"), dict)), "rows": rows}


def associations(since=None, until=None) -> dict:
    return _associations(_load(m.OUTFITS_RUN, "outfits", since, until))


# ---------------------------------------------------------------- 4. капсули
def capsule_details(draft) -> dict | None:
    """JSON версії 1 для успішного capsule_run: ті самі визначення, що в оцінці капсули (capsules/ratings._counts):
    items - речі без аксесуарів, outfits - різні основні образи, kits - комплекти (варіанти образів)."""
    try:
        from capsules.ratings import _counts
        c = _counts(draft)
        return {"v": VERSION, "kind": "capsule", "items": c["items_count"], "outfits": c["outfits_count"],
                "kits": c["kits_count"]}
    except Exception as exc:  # noqa: BLE001 - аналітика не має ламати формування капсули
        log.error("Знімок капсули не побудовано: %s", type(exc).__name__)
        return None


def _capsule_stats(sample: Sample) -> dict:
    """runs - кількість спостережень (успішні формування з коректним знімком); для items, outfits і kits - сума,
    середнє, медіана, мінімум і максимум; без спостережень - None."""
    snaps = sample.good
    out = {"runs": len(snaps), "without_details": sample.missing, "invalid": sample.invalid}
    for key in ("items", "outfits", "kits"):
        values = [d[key] for d in snaps]
        out[key] = {"sum": sum(values), "mean": statistics.fmean(values) if values else None,
                    "median": statistics.median(values) if values else None,
                    "min": min(values) if values else None, "max": max(values) if values else None}
    return out


def capsule_stats(since=None, until=None) -> dict:
    return _capsule_stats(_load(m.CAPSULE_RUN, "capsule", since, until, outcomes=(m.SUCCESS,)))


def report(since=None, until=None) -> dict:
    """Усі розрахунки за один період; знімки образів завантажуються один раз."""
    outfits = _load(m.OUTFITS_RUN, "outfits", since, until)
    return {"activity": _rule_activity(outfits), "compliance": _compliance(outfits), "formality": _formality(outfits),
            "associations": _associations(outfits),
            "capsules": _capsule_stats(_load(m.CAPSULE_RUN, "capsule", since, until, outcomes=(m.SUCCESS,)))}


def _f(x, digits=3):
    return "–" if x is None else (f"{x:.{digits}f}" if isinstance(x, float) else str(x))


def print_report(since=None):
    """Зручне виведення в Django shell."""
    r = report(since)
    a = r["activity"]
    print(f"АКТИВНІСТЬ ПРАВИЛ: запусків зі знімком {a['runs']} (надворі {a['outdoor']}, у дорозі {a['travel']}), "
          f"без знімка {a['without_details']}, з неповним знімком {a['invalid']}")
    for row in a["rows"]:
        print(f"  {row['label']}: {row['n']} з {row['base']} ({row['base_label']}), частка {_f(row['share'])}"
              + (f", виключено {row['excluded']}" if row["excluded"] else ""))
    c = r["compliance"]
    print("КОНТРОЛЬ ОБМЕЖЕНЬ ПРОГРАМИ (одиниця - показаний образ):")
    for row in c["rows"]:
        print(f"  {row['label']}: виконано {row['fulfilled']} з {row['preconditions']}, порушень {row['violations']}, "
              f"частка {_f(row['share'])}")
    fm = r["formality"]
    print(f"ФОРМАЛЬНІСТЬ (межа комплекту не нижча за заданий рівень; знімки версії 2, запусків версії 1 поза "
          f"контролем: {fm['v1_runs']}):")
    for row in fm["rows"]:
        print(f"  {row['label']}: виконано {row['fulfilled']} з {row['checked']}, порушень {row['violations']}, "
              f"частка {_f(row['share'])}" + (f", виключено {row['excluded']}" if row["excluded"] else ""))
    s = r["associations"]
    print(f"АСОЦІАЦІЇ (образи режиму lexicographic; запусків із ранжуванням {s['ranked_runs']}):")
    for row in s["rows"]:
        print(f"  {row['label']}" + (f" (виключено {row['excluded']})" if row["excluded"] else ""))
        for st in STREAMS:
            x = row[st]
            print(f"    {st:>3}: N={x['N']} n(A)={x['nA']} n(B)={x['nB']} n(A∩B)={x['nAB']} "
                  f"support={_f(x['support'])} confidence={_f(x['confidence'])} lift={_f(x['lift'])}")
        print(f"    confidence P − C: {_f(row['confidence_diff_P_minus_C'])}")
    k = r["capsules"]
    print(f"КАПСУЛИ: успішних формувань зі знімком {k['runs']}, без знімка {k['without_details']}")
    for key, label in (("items", "речі"), ("outfits", "образи"), ("kits", "комплекти")):
        x = k[key]
        print(f"  {label}: сума {x['sum']}, середнє {_f(x['mean'], 2)}, медіана {_f(x['median'], 2)}, "
              f"мін {_f(x['min'])}, макс {_f(x['max'])}")
    return r


# ================================================================ подання для сторінки «Аналіз рекомендацій»
def pct_text(value, digits=1):
    """Частка 0..1 -> «36,4%» (кінцевий «,0» прибирається: «50%»); None - None (не 0)."""
    if value is None:
        return None
    text = f"{value * 100:.{digits}f}".replace(".", ",")
    if "," in text:
        text = text.rstrip("0").rstrip(",")
    return text + "%"


def num_text(value, digits=3):
    return None if value is None else f"{value:.{digits}f}".replace(".", ",")


def _item_names(codes):
    """Назви підкатегорій для кодів довідника рушія (як у формі параметрів); невідомий код - пропускається."""
    try:
        from outfits.services.engine import get_rules
        names = {sp.code: sp.name for sp in get_rules().roles.values()}
    except Exception:  # noqa: BLE001 - назви лише для підпису
        return []
    return [names[c].lower() for c in codes if c in names]


def _join(names):
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " і " + names[-1]


def association_texts() -> dict:
    """Назви й області спостережень асоціацій для адміністратора (без технічних позначень). Переліки речей
    беруться з тих самих налаштувань, що й ранжування (ranking.json, context_rules.json)."""
    summer, open_shoes = [], []
    try:
        from outfits.services.engine import get_rules
        from outfits.services.ranking import load_ranking_config
        summer = list((load_ranking_config().get("open_shoes_priority") or {}).get("codes", []))
        open_shoes = list((get_rules().cfg.get("precipitation") or {}).get("open_shoe_codes",
                                                                           ["sandals", "flat_sandals"]))
    except Exception:  # noqa: BLE001
        pass
    summer_names = _item_names(summer) or ["літні речі"]
    open_names = _item_names(open_shoes) or ["відкрите взуття"]
    warm = _warmth_names()
    return {
        "cool_outer": (
            "Прохолодна погода → наявність верхнього одягу",
            "Область: образи із запусків надворі або з дорогою, коли верхній одяг не обов'язковий за правилами "
            "холоду. Умова: максимальна температура нижча за поріг прохолодної погоди (персональні межі "
            "користувача на момент запуску). Наслідок: в образі є верхній одяг."),
        "fresh_warm_outer": (
            f"Низька температура → верхній одяг {warm} рівня утеплення",
            "Область: образи з верхнім одягом відомого утеплення із запусків надворі або з дорогою. Умова: максимальна "
            "температура нижча за поріг прохолодної погоди, а мінімальна – за поріг свіжої погоди; сюди входять і "
            f"холодні та морозні дні. Наслідок: верхній одяг {warm} рівня утеплення (підтвердженого користувачем "
            "або типового для підкатегорії), а не легкого."),
        "precip_no_open_shoes": (
            "Дощ або сніг → відсутність відкритого взуття",
            "Область: образи із запусків надворі або з дорогою, для яких прогноз однозначно визначає наявність "
            "чи відсутність опадів. Умова: очікується дощ або сніг. Наслідок: в образі немає відкритого взуття ("
            f"{', '.join(open_names)})."),
        "cool_no_summer": (
            "Температура нижча за поріг літніх речей → відсутність речей: " + ", ".join(summer_names),
            "Область: образи із запусків надворі або з дорогою з відомою температурою. Умова: мінімальна температура "
            "нижча за поріг літніх речей і максимальна не досягає порогу спекотного дня (обидва пороги – з "
            f"налаштувань ранжування). Наслідок: в образі немає речей: {', '.join(summer_names)}."),
    }


def _warmth_names():
    """«середнього або теплого» за чинною шкалою утеплення (рівні 2 і 3), без числових позначень."""
    try:
        from outfits.engine.context_rules import WARMTH_NAMES
        forms = {"середній": "середнього", "теплий": "теплого"}
        names = [forms.get(WARMTH_NAMES[k], WARMTH_NAMES[k]) for k in (2, 3)]
        return " або ".join(names)
    except Exception:  # noqa: BLE001
        return "середнього або теплого"


def _bar_row(label, n, base, share, *, no_data_text="Немає даних"):
    return {"label": label, "n": n, "base": base, "share_text": pct_text(share),
            "width": round(share * 100) if share is not None else 0, "no_data": not base, "no_data_text": no_data_text}


ACTIVITY_LABELS = {
    "frost": "Утеплення комплекту в мороз",
    "heat": "Обмеження теплих основних речей у спеку",
    "cold_override": "Сезонний виняток для холоду",
    "rain": "Дощ",
    "snow": "Сніг",
}
COLD_KEYS = ("outer_required", "cold_shoes", "cold_outer")
COLD_LABELS = {"outer_required": "Обов'язковий верхній одяг", "cold_shoes": "Обмеження легкого взуття",
               "cold_outer": "Обмеження легкого верхнього одягу"}
COMPLIANCE_LABELS = {
    "outer_required": "Холод: в образі є верхній одяг",
    "cold_shoes": "Холод: немає взуття, забороненого як надто легке",
    "cold_outer": "Холод: немає надто легкого верхнього одягу",
    "heat_main": "Спека: немає заборонених теплих основних речей",
}


def _activity_view(act: dict) -> dict:
    rows = {r["key"]: r for r in act["rows"]}
    cold = [rows[k] for k in COLD_KEYS]
    # Три правила холоду мають у рушії одну умову (клас мінімальної температури «холодно» або «мороз») і одну
    # область (запуски з погодними правилами). Групуються лише якщо лічильники справді однакові.
    same = all((r["n"], r["base"], r["excluded"]) == (cold[0]["n"], cold[0]["base"], cold[0]["excluded"]) for r in cold)
    out = []
    if same:
        row = _bar_row("Обмеження для холодної погоди", cold[0]["n"], cold[0]["base"], cold[0]["share"])
        row["note"] = "обов'язковий верхній одяг, заборона надто легкого взуття й надто легкого верхнього одягу"
        out.append(row)
    else:
        out += [_bar_row(COLD_LABELS[r["key"]], r["n"], r["base"], r["share"]) for r in cold]
    for key in ("frost", "heat", "cold_override", "rain", "snow"):
        r = rows[key]
        out.append(_bar_row(ACTIVITY_LABELS[key], r["n"], r["base"], r["share"]))
    details = [{"label": COLD_LABELS.get(r["key"]) or ACTIVITY_LABELS[r["key"]], "n": r["n"], "base": r["base"],
                "base_label": r["base_label"], "share_text": pct_text(r["share"]), "excluded": r["excluded"]}
               for r in act["rows"]]
    return {"rows": out, "grouped": same, "details": details}


def page(period=None, now=None) -> dict:
    """Формування агрегованих показників сторінки «Аналіз рекомендацій» за вибраним періодом.

        Часове вікно: від max(початок періоду, початок спостереження) до now.
        Кількість запитів до БД не залежить від кількості подій.
        Повертаються лише агреговані показники та кількість різних псевдонімів (summary.users).
        """
    from django.utils import timezone

    from .metrics import _day_start
    from .stats import PERIOD_LABELS, PERIOD_PHRASES, PERIODS, normalize_period
    period = normalize_period(period)
    now = now or timezone.now()
    base = {"period": period, "periods": [(k, PERIOD_LABELS[k]) for k in PERIODS],
            "period_phrase": PERIOD_PHRASES[period]}
    observed, meta = journal.observed_events()
    if meta is None:
        return {**base, "available": False,
                "reason": "Журнал подій не запущено: аналітичні дані рекомендацій ще не накопичуються."}
    obs_start = max(meta.started_at, meta.retained_from) if meta.retained_from else meta.started_at
    days = PERIODS[period]
    today = timezone.localtime(now).date()
    from datetime import timedelta
    requested = _day_start(today - timedelta(days=days - 1)) if days else None
    start = max(requested, obs_start) if requested else obs_start
    data_start = observed.filter(details__v__in=OUTFIT_VERSIONS + (VERSION,)).aggregate(first=Min("occurred_at"))["first"]
    formality_start = observed.filter(action_type=m.OUTFITS_RUN, details__v=FORMALITY_VERSION).aggregate(
        first=Min("occurred_at"))["first"]

    outfits = _load(m.OUTFITS_RUN, "outfits", start, now)
    capsules = _load(m.CAPSULE_RUN, "capsule", start, now, outcomes=(m.SUCCESS,))
    act = _rule_activity(outfits)
    comp = _compliance(outfits)
    form = _formality(outfits)
    assoc = _associations(outfits)
    caps = _capsule_stats(capsules)

    texts = association_texts()
    assoc_rows = []
    for r in assoc["rows"]:
        name, domain = texts[r["key"]]
        x = r["all"]
        assoc_rows.append({"key": r["key"], "name": name, "domain": domain, "excluded": r["excluded"], **x,
                           "support_text": pct_text(x["support"]), "confidence_text": pct_text(x["confidence"]),
                           "lift_text": num_text(x["lift"])})
        assoc_rows[-1]["metrics"] = [("Support", assoc_rows[-1]["support_text"]),
                                     ("Confidence", assoc_rows[-1]["confidence_text"]),
                                     ("Lift", assoc_rows[-1]["lift_text"])]
    comp_rows = [{"key": r["key"], "label": COMPLIANCE_LABELS[r["key"]], "fulfilled": r["fulfilled"],
                  "preconditions": r["preconditions"], "violations": r["violations"],
                  "share_text": pct_text(r["share"]), "excluded": r["excluded"]} for r in comp["rows"]]
    from .stats import decimal_text
    caps_view = {"runs": caps["runs"],
                 **{k: (decimal_text(caps[k]["mean"], 1) if caps[k]["mean"] is not None else None)
                    for k in ("items", "outfits", "kits")}}
    return {
        **base, "available": True, "obs_start": obs_start, "start": start, "requested": requested, "now": now,
        "data_start": data_start,
        # Вибраний період охоплено не повністю, якщо він починається раніше за перший аналітичний знімок
        # (раніші події не мають потрібних даних) або раніше за початок журналу.
        "partial": data_start is None or (requested or obs_start) < data_start or (requested is not None and requested < obs_start),
        "summary": {"runs": len(outfits.good), "outfits": sum(len(d["o"]) for d in outfits.good),
                    "capsules": len(capsules.good), "users": len(outfits.users | capsules.users)},
        "missing": {"outfits": outfits.missing, "outfits_invalid": outfits.invalid,
                    "capsules": capsules.missing, "capsules_invalid": capsules.invalid},
        "activity": _activity_view(act), "outdoor": act["outdoor"], "travel": act["travel"],
        "no_weather": act["runs"] - act["outdoor"] - act["travel"],
        "compliance": comp_rows, "associations": assoc_rows, "capsules": caps_view,
        "formality": [{**r, "share_text": pct_text(r["share"])} for r in form["rows"]],
        "formality_start": formality_start, "formality_v1_runs": form["v1_runs"],
    }
