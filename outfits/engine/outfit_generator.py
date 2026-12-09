"""Генератор структурно допустимих образів із предметів гардероба.

Модуль не залежить від Django, PyTorch, файлових шляхів і погодних правил. Оцінювання візуальної сумісності
передається як функція score_fn (у застосунку - логіти моделі C). Обмеження за умовами використання одягу
передаються параметрами item_filter (предмети), role_filter (ролі предметів), require_slots (обов'язкові шари
mid або outer) і candidate_filter (образ у цілому) і застосовуються під час формування кандидатів, а не після
вибірки. Тому до оцінювання моделлю потрапляють лише допустимі образи.

Поняття:
- функціональна роль предмета: top (основний верх), mid (середній шар), outer (зовнішній шар), bottom (низ),
  full_body (суцільний одяг), shoes (взуття), accessory (аксесуар); один предмет може мати кілька дозволених ролей;
- група шару (layer_group) визначає допустимі переходи між шарами (основа -> середній шар -> зовнішній шар);
- група аксесуара (accessory_group): з кожної групи в образі не більше одного предмета.

Структурно допустимий образ (множина O_str) відповідає одному з шаблонів:
    A: рівно по одному top, bottom, shoes і без full_body;    B: рівно по одному full_body і shoes;
а також обмеженням n_mid ≤ 1, n_outer ≤ 1, не більше max_accessories аксесуарів і не більше max_items предметів
(у конфігурації - 3 і 8) та допустимим переходам між шарами. Структурна допустимість не гарантує ні посадки одягу,
ні теплового комфорту: їх модуль не оцінює.
"""
from __future__ import annotations

import csv
import itertools
import json
import math
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Iterator, Sequence

CLOTHING_SLOTS = ("top", "mid", "outer", "bottom", "full_body", "shoes")
OPTIONAL_LAYERS = ("mid", "outer")            # необов'язкові шари, які правила можуть зробити обов'язковими
RoleFilter = Callable[["Item", str], bool]
CandidateFilter = Callable[["Candidate"], bool]
LAYER_KINDS = ((), ("mid",), ("outer",), ("mid", "outer"))     # можливий склад шарів - для страт вибірки


# ---------------------------------------------------------------- дані

@dataclass(frozen=True)
class RoleSpec:
    """Рядок таблиці ролей: підкатегорія та її функціональні характеристики."""
    name: str
    code: str
    category: str
    in_generation: bool
    roles: tuple[str, ...]
    layer_group: str | None
    accessory_group: str | None
    polyvore_type: str
    type_status: str


@dataclass(frozen=True)
class Item:
    """Предмет гардероба для генератора."""
    id: str
    code: str
    roles: tuple[str, ...]
    layer_group: str | None
    accessory_group: str | None
    polyvore_type: str
    status: str = "available"


@dataclass(frozen=True)
class StructureConfig:
    """Параметри структури образу й генерації з outfit_structure.json.

    structures - шаблони A і B; base_slots - ролі основи (top або full_body), від якої перевіряються переходи шарів;
    top_to_mid та inner_to_outer - допустимі пари груп шарів; max_candidates, seed, top_n, batch_size і scan_limit -
    параметри генерації за замовчуванням (сервіси застосунку передають власний ліміт кандидатів).
    """

    max_items: int
    structures: dict[str, tuple[str, ...]]
    base_slots: tuple[str, ...]
    max_accessories: int
    top_to_mid: frozenset[tuple[str, str]]
    inner_to_outer: frozenset[tuple[str, str]]
    max_candidates: int
    seed: int
    top_n: int
    batch_size: int
    scan_limit: int = 300000

    @staticmethod
    def from_dict(raw: dict) -> "StructureConfig":
        generation = raw.get("generation", {})
        transitions = raw["layer_transitions"]
        return StructureConfig(
            max_items=int(raw["max_items"]),
            structures={name: tuple(slots) for name, slots in raw["structures"].items()},
            base_slots=tuple(raw["base_slots"]),
            max_accessories=int(raw["accessories"]["max_total"]),
            top_to_mid=frozenset(tuple(p) for p in transitions["top_to_mid"]),
            inner_to_outer=frozenset(tuple(p) for p in transitions["inner_to_outer"]),
            max_candidates=int(generation.get("max_candidates", 5000)),
            seed=int(generation.get("seed", 42)),
            top_n=int(generation.get("top_n", 10)),
            batch_size=int(generation.get("batch_size", 256)),
            scan_limit=int(generation.get("scan_limit", 300000)),
        )


def load_config(path: Path) -> StructureConfig:
    """Читає параметри структури образу з JSON-файлу."""
    return StructureConfig.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


def load_role_table(path: Path) -> dict[str, RoleSpec]:
    """Таблиця ролей підкатегорій за стабільним кодом (configs\\subcategory_roles.csv)."""
    table: dict[str, RoleSpec] = {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f, delimiter=";"):
            roles = tuple(r for r in row["roles"].split("|") if r)
            table[row["code"]] = RoleSpec(
                name=row["name"], code=row["code"], category=row["category"], in_generation=row["in_generation"] == "1",
                roles=roles, layer_group=row["layer_group"] or None, accessory_group=row["accessory_group"] or None,
                polyvore_type=row["polyvore_type"], type_status=row["type_status"])
    return table


def make_item(item_id: str, spec: RoleSpec, polyvore_type: str | None = None, status: str = "available") -> Item:
    """Предмет за рядком таблиці ролей. Для предметів Polyvore передається фактичний тип із даних."""
    return Item(str(item_id), spec.code, spec.roles, spec.layer_group, spec.accessory_group,
                polyvore_type or spec.polyvore_type, status)


@dataclass(frozen=True)
class Candidate:
    """Структурно допустимий образ: шаблон (A або B), предмети й призначені їм ролі (в одному порядку)."""
    structure: str
    items: tuple[Item, ...]
    roles: tuple[str, ...]

    @property
    def ids(self) -> frozenset[str]:
        """Набір id предметів: однаковий набір предметів вважається одним образом."""
        return frozenset(i.id for i in self.items)

    @property
    def size(self) -> int:
        return len(self.items)

    def role_of(self) -> dict[str, str]:
        """Призначена роль кожного предмета образу за його id."""
        return {i.id: r for i, r in zip(self.items, self.roles)}


@dataclass(frozen=True)
class ScoredOutfit:
    """Допустимий образ разом з логітом моделі сумісності z_C."""

    candidate: Candidate
    logit: float

    @property
    def q_vis(self) -> float:
        """q_vis = σ(z_C) = 1 / (1 + e^(-z_C)) - оцінка візуальної сумісності в (0, 1), а не калібрована ймовірність.

        Дві гілки формули дають той самий результат, але не переповнюють exp для великих |z|.
        """
        z = self.logit
        return 1.0 / (1.0 + math.exp(-z)) if z >= 0 else math.exp(z) / (1.0 + math.exp(z))


@dataclass
class GenerationResult:
    """Результат генерації: відібрані оцінені образи, кількість оцінених кандидатів, режим і діагностика."""

    outfits: list[ScoredOutfit]
    n_candidates: int
    mode: str                      # "exhaustive", "sampled" або "empty"
    messages: list[str] = field(default_factory=list)
    strata: dict[str, int] = field(default_factory=dict)
    stats: dict[str, int] = field(default_factory=dict)


# ---------------------------------------------------------------- допустимість

def _transition_ok(pairs: frozenset[tuple[str, str]], lower: str | None, upper: str | None) -> bool:
    """Чи можна вдягти шар групи upper поверх шару групи lower."""
    return lower is not None and upper is not None and (lower, upper) in pairs


def _assignment_ok(clothing: Sequence[Item], roles: Sequence[str], structure: str, cfg: StructureConfig) -> bool:
    """Перевіряє призначення ролей одягу для шаблону.

    Обов'язкові ролі шаблону - рівно по одній, mid і outer - не більше одного, інших ролей немає, переходи
    основа -> mid і (mid або основа) -> outer допустимі.
    """
    required = cfg.structures[structure]
    counts = {r: roles.count(r) for r in set(roles)}
    if any(counts.get(r, 0) != 1 for r in required):
        return False
    if counts.get("mid", 0) > 1 or counts.get("outer", 0) > 1:
        return False
    if any(r not in required and r not in ("mid", "outer") for r in roles):
        return False
    by_role = {r: i for i, r in zip(clothing, roles)}
    base = next(by_role[s] for s in cfg.base_slots if s in required)
    mid, outer = by_role.get("mid"), by_role.get("outer")
    if mid is not None and not _transition_ok(cfg.top_to_mid, base.layer_group, mid.layer_group):
        return False
    inner = mid if mid is not None else base
    if outer is not None and not _transition_ok(cfg.inner_to_outer, inner.layer_group, outer.layer_group):
        return False
    return True


def _ordered(structure: str, clothing: Sequence[Item], roles: Sequence[str], accessories: Sequence[Item],
             cfg: StructureConfig) -> Candidate:
    """Образ у стабільному порядку: ролі шаблону, mid, outer, потім аксесуари за групою та id."""
    order = list(cfg.structures[structure]) + ["mid", "outer"]
    pairs = sorted(zip(clothing, roles), key=lambda p: order.index(p[1]))
    acc = sorted(accessories, key=lambda i: (i.accessory_group or "", i.id))
    items = tuple(i for i, _ in pairs) + tuple(acc)
    return Candidate(structure, items, tuple(r for _, r in pairs) + ("accessory",) * len(acc))


def find_assignment(items: Sequence[Item], cfg: StructureConfig) -> Candidate | None:
    """Перший допустимий образ із цих предметів або None. Дозволені ролі предметів перебираються в заданому порядку."""
    if len({i.id for i in items}) != len(items) or len(items) > cfg.max_items or not items:
        return None
    accessories = [i for i in items if "accessory" in i.roles]
    clothing = [i for i in items if "accessory" not in i.roles]
    groups = [a.accessory_group for a in accessories]
    if len(accessories) > cfg.max_accessories or None in groups or len(set(groups)) != len(groups):
        return None
    for structure, required in cfg.structures.items():
        allowed = set(required) | {"mid", "outer"}
        choices = [[r for r in i.roles if r in allowed] for i in clothing]
        if any(not c for c in choices):
            continue
        for roles in itertools.product(*choices):
            if _assignment_ok(clothing, roles, structure, cfg):
                return _ordered(structure, clothing, roles, accessories, cfg)
    return None


def is_valid(items: Sequence[Item], cfg: StructureConfig) -> bool:
    """Чи є набір предметів структурно допустимим образом."""
    return find_assignment(items, cfg) is not None


# ---------------------------------------------------------------- перебір

def _pools(pool: Sequence[Item], role_filter: RoleFilter | None = None) -> tuple[dict[str, list[Item]], dict[str, list[Item]]]:
    """Предмети за ролями. role_filter(item, role) визначає, чи може предмет виконувати цю роль у поточному контексті."""
    by_role: dict[str, list[Item]] = {r: [] for r in CLOTHING_SLOTS}
    groups: dict[str, list[Item]] = {}
    for item in sorted(pool, key=lambda i: i.id):
        for role in item.roles:
            if role_filter is not None and not role_filter(item, role):
                continue
            if role in by_role:
                by_role[role].append(item)
            if role == "accessory" and item.accessory_group:
                groups.setdefault(item.accessory_group, []).append(item)
    return by_role, groups


def _check_required(require_slots: Iterable[str]) -> frozenset[str]:
    """Обов'язковими можна зробити лише необов'язкові шари mid і outer."""
    required = frozenset(require_slots)
    unknown = required - set(OPTIONAL_LAYERS)
    if unknown:
        raise ValueError(f"require_slots може містити лише {OPTIONAL_LAYERS}, отримано {sorted(unknown)}")
    return required


def _accessory_sets(groups: dict[str, list[Item]], max_total: int) -> list[tuple[Item, ...]]:
    """Усі набори аксесуарів: від нуля до max_total предметів із різних груп (відсортовані за розміром)."""
    names = sorted(groups)
    result: list[tuple[Item, ...]] = []
    for k in range(0, min(max_total, len(names)) + 1):
        for chosen in itertools.combinations(names, k):
            for combo in itertools.product(*(groups[g] for g in chosen)):
                result.append(tuple(combo))
    return result


def iter_candidates(pool: Sequence[Item], cfg: StructureConfig, role_filter: RoleFilter | None = None,
                    require_slots: Iterable[str] = (), candidate_filter: CandidateFilter | None = None,
                    scan_limit: int | None = None, stats: dict | None = None) -> Iterator[Candidate]:
    """Усі структурно допустимі образи (без дублікатів за набором `item_id`) у детермінованому порядку.

    role_filter звужує ролі предметів, require_slots вимагає наявності шару (mid або outer), candidate_filter
    застосовується до кожного образу під час перебору: набір `item_id` вважається знайденим, лише якщо його прийнято,
    тому набір може бути прийнятий через інше призначення ролей. scan_limit обмежує кількість розглянутих комбінацій.
    """
    required_layers = _check_required(require_slots)
    by_role, groups = _pools(pool, role_filter)
    acc_sets = _accessory_sets(groups, cfg.max_accessories)
    seen: set[frozenset[str]] = set()
    scanned = 0
    for structure, required in cfg.structures.items():
        pools = [by_role[r] for r in required]
        if any(not p for p in pools):
            continue
        base_index = next(k for k, r in enumerate(required) if r in cfg.base_slots)
        # Перебір: основа шаблону -> середній шар (або без нього) -> зовнішній шар (або без нього) -> набір
        # аксесуарів. Варіант «без шару» пропускається, якщо цей шар обов'язковий за умовами використання.
        for core in itertools.product(*pools):
            core_ids = {i.id for i in core}
            if len(core_ids) < len(core):
                continue
            base = core[base_index]
            mids = [m for m in by_role["mid"] if m.id not in core_ids
                    and _transition_ok(cfg.top_to_mid, base.layer_group, m.layer_group)]
            for mid in mids + ([] if "mid" in required_layers else [None]):
                used = core_ids | ({mid.id} if mid else set())
                inner = mid if mid else base
                outers = [o for o in by_role["outer"] if o.id not in used
                          and _transition_ok(cfg.inner_to_outer, inner.layer_group, o.layer_group)]
                for outer in outers + ([] if "outer" in required_layers else [None]):
                    clothing = list(core) + ([mid] if mid else []) + ([outer] if outer else [])
                    roles = list(required) + (["mid"] if mid else []) + (["outer"] if outer else [])
                    room = cfg.max_items - len(clothing)
                    for acc in acc_sets:
                        if len(acc) > room:          # набори впорядковано за розміром: далі лише більші
                            break
                        scanned += 1
                        if scan_limit is not None and scanned > scan_limit:
                            if stats is not None:
                                stats["scanned"] = scanned
                                stats["scan_exceeded"] = 1
                            return
                        ids = frozenset(i.id for i in clothing) | frozenset(a.id for a in acc)
                        if ids in seen:
                            continue
                        candidate = _ordered(structure, clothing, roles, acc, cfg)
                        if candidate_filter is not None and not candidate_filter(candidate):
                            continue
                        seen.add(ids)
                        yield candidate
    if stats is not None:
        stats["scanned"] = scanned




def sample_candidates(pool: Sequence[Item], cfg: StructureConfig, n: int, seed: int,
                      role_filter: RoleFilter | None = None, require_slots: Iterable[str] = (),
                      candidate_filter: CandidateFilter | None = None,
                      stats: dict | None = None) -> tuple[list[Candidate], dict[str, int]]:
    """Відтворювана вибірка n допустимих образів, рівномірна за стратами: структура, склад шарів, кількість аксесуарів.

    Вибірка не залежить від оцінок моделі. Обов'язкові шари (require_slots) враховуються під час побудови страт,
    role_filter застосовується до пулів, candidate_filter до кожного образу під час вибірки (відхилені образи не
    займають місце в ліміті). stats отримує кількість спроб (draws) і прийнятих образів (accepted).
    Повертає образи та кількість образів у кожній страті.
    """
    required_layers = _check_required(require_slots)
    rng = random.Random(seed)
    by_role, groups = _pools(pool, role_filter)
    group_names = sorted(groups)
    strata = []
    for structure, required in cfg.structures.items():
        if any(not by_role[r] for r in required):
            continue
        for layers in LAYER_KINDS:
            if not required_layers <= set(layers):
                continue
            if any(not by_role[l] for l in layers):
                continue
            for k in range(0, min(cfg.max_accessories, len(group_names)) + 1):
                strata.append((structure, layers, k))
    counters = {"draws": 0, "accepted": 0}
    if stats is not None:
        stats.update(counters)
    if not strata:
        return [], {}
    base_slot = {s: next(r for r in req if r in cfg.base_slots) for s, req in cfg.structures.items()}

    def draw(stratum) -> Candidate | None:
        structure, layers, k = stratum
        required = cfg.structures[structure]
        core = tuple(rng.choice(by_role[r]) for r in required)
        if len({i.id for i in core}) < len(core):
            return None
        base = core[required.index(base_slot[structure])]
        used = {i.id for i in core}
        mid = outer = None
        if "mid" in layers:
            options = [m for m in by_role["mid"] if m.id not in used and _transition_ok(cfg.top_to_mid, base.layer_group, m.layer_group)]
            if not options:
                return None
            mid = rng.choice(options)
            used.add(mid.id)
        if "outer" in layers:
            inner = mid if mid else base
            options = [o for o in by_role["outer"] if o.id not in used and _transition_ok(cfg.inner_to_outer, inner.layer_group, o.layer_group)]
            if not options:
                return None
            outer = rng.choice(options)
        clothing = list(core) + ([mid] if mid else []) + ([outer] if outer else [])
        if len(clothing) + k > cfg.max_items:
            return None
        acc = [rng.choice(groups[g]) for g in rng.sample(group_names, k)]
        roles = list(required) + (["mid"] if mid else []) + (["outer"] if outer else [])
        return _ordered(structure, clothing, roles, acc, cfg)

    found: dict[frozenset[str], Candidate] = {}
    counts: dict[str, int] = {}

    def label(stratum) -> str:
        return f"{stratum[0]}|{'+'.join(stratum[1]) or 'без шарів'}|акс.{stratum[2]}"

    def take(stratum) -> bool:
        counters["draws"] += 1
        candidate = draw(stratum)
        if candidate is None or candidate.ids in found:
            return False
        if candidate_filter is not None and not candidate_filter(candidate):
            return False
        found[candidate.ids] = candidate
        counts[label(stratum)] = counts.get(label(stratum), 0) + 1
        counters["accepted"] += 1
        return True

    # Спочатку кожна страта отримує рівну квоту, потім решта місць добирається з випадкових страт. Кількість
    # спроб обмежено (60 на кожен потрібний образ), щоб вибірка завершувалася й для страт з малою кількістю
    # допустимих комбінацій.
    quota = max(1, n // len(strata))
    for stratum in strata:
        got, attempts = 0, quota * 60
        while got < quota and attempts > 0 and len(found) < n:
            attempts -= 1
            got += take(stratum)
    attempts = (n - len(found)) * 60
    while len(found) < n and attempts > 0:
        attempts -= 1
        take(rng.choice(strata))
    if stats is not None:
        stats.update(counters)
    ordered = sorted(found.values(), key=lambda c: sorted(c.ids))
    return ordered, counts


def build_candidates(pool: Sequence[Item], cfg: StructureConfig, mode: str = "auto", max_candidates: int | None = None,
                     seed: int | None = None, role_filter: RoleFilter | None = None,
                     require_slots: Iterable[str] = (), candidate_filter: CandidateFilter | None = None,
                     stats: dict | None = None, scan_limit: int | None = None) -> tuple[list[Candidate], str, dict[str, int]]:
    """Кандидати для оцінювання (O_eval): повний перебір, якщо їх не більше за ліміт, інакше вибірка за стратами.

    У режимі auto перебір переривається, якщо допустимих кандидатів більше за ліміт або розглянуто понад scan_limit
    комбінацій (захист від повільного перебору при рідкісному проходженні фільтрів); тоді виконується відтворювана
    вибірка розміром до ліміту. Сервіси рекомендацій передають ліміт 3000, scan_limit - 300 000 з конфігурації.
    Повертає (кандидати, режим exhaustive або sampled, кількість образів у стратах вибірки).
    """
    limit = max_candidates or cfg.max_candidates
    seed = cfg.seed if seed is None else seed
    scan_limit = cfg.scan_limit if scan_limit is None else scan_limit
    stats = stats if stats is not None else {}
    if mode in ("auto", "exhaustive"):
        collected: list[Candidate] = []
        enum_stats: dict = {}
        for candidate in iter_candidates(pool, cfg, role_filter, require_slots, candidate_filter,
                                         scan_limit if mode == "auto" else None, enum_stats):
            collected.append(candidate)
            if mode == "auto" and len(collected) > limit:
                break
        else:
            if not enum_stats.get("scan_exceeded"):
                stats.update(enum_stats)
                return collected, "exhaustive", {}
        stats["enumeration_abandoned"] = 1
    sampled, strata = sample_candidates(pool, cfg, limit, seed, role_filter, require_slots, candidate_filter, stats)
    return sampled, "sampled", strata


# ---------------------------------------------------------------- діагностика та головний інтерфейс

def diagnose(pool: Sequence[Item], cfg: StructureConfig, role_filter: RoleFilter | None = None,
             require_slots: Iterable[str] = ()) -> list[str]:
    """Причини, через які образів немає або вони неможливі (порожній перелік, якщо принаймні одна структура можлива)."""
    if not pool:
        return ["Немає доступних предметів для формування образів."]
    required_layers = _check_required(require_slots)
    by_role, _ = _pools(pool, role_filter)
    messages, feasible = [], False
    for structure, required in cfg.structures.items():
        missing = [r for r in required if not by_role[r]]
        if missing:
            messages.append(f"Структура {structure} неможлива: немає придатних предметів із роллю {', '.join(missing)}.")
        else:
            feasible = True
    if not by_role["shoes"]:
        messages.insert(0, "У гардеробі немає взуття, придатного для цього контексту: повний образ неможливий.")
    if feasible:
        absent = [slot for slot in sorted(required_layers) if not by_role[slot]]
        if absent:
            messages.append("Контекст вимагає шару (" + ", ".join(absent) + "), але придатних предметів із такою роллю немає.")
            return messages
    return [] if feasible else messages


def select_diverse(ranked: Sequence[ScoredOutfit], top_n: int, max_repeats: int) -> list[ScoredOutfit]:
    """Жадібний відбір перших top_n образів зі впорядкованого списку з обмеженням повторів.

    Образ додається, лише якщо кожен його предмет трапляється серед уже відібраних менше ніж max_repeats разів.
    """
    chosen: list[ScoredOutfit] = []
    counts: dict[str, int] = {}
    for outfit in ranked:
        if all(counts.get(i.id, 0) < max_repeats for i in outfit.candidate.items):
            chosen.append(outfit)
            for i in outfit.candidate.items:
                counts[i.id] = counts.get(i.id, 0) + 1
            if len(chosen) == top_n:
                break
    return chosen


def generate(items: Sequence[Item], cfg: StructureConfig, score_fn: Callable[[list[Candidate]], Sequence[float]],
             *, item_filter: Callable[[Item], bool] | None = None,
             candidate_filter: CandidateFilter | None = None, top_n: int | None = None,
             mode: str = "auto", max_candidates: int | None = None, seed: int | None = None,
             role_filter: RoleFilter | None = None, require_slots: Iterable[str] = (),
             scan_limit: int | None = None, max_item_repeats: int | None = None) -> GenerationResult:
    """Формує допустимі образи, оцінює їх через score_fn (логіти моделі C) і повертає найкращі за логітом.

    Обмеження за умовами використання застосовуються під час формування, а не після вибірки: item_filter відбирає
    предмети, role_filter звужує ролі предметів, require_slots вимагає шару, candidate_filter перевіряє кожен образ
    у процесі перебору або вибірки. Беруть участь лише предмети зі статусом available.

    Кандидати оцінюються пакетами по batch_size і впорядковуються за спаданням логіта (за рівності - за набором
    id предметів). max_item_repeats (необов'язково): один предмет трапляється у видачі не більше цього числа разів.
    """
    pool = [i for i in items if i.status == "available" and (item_filter is None or item_filter(i))]
    messages = diagnose(pool, cfg, role_filter, require_slots)
    if messages:
        return GenerationResult([], 0, "empty", messages)
    stats: dict = {}
    candidates, used_mode, strata = build_candidates(pool, cfg, mode, max_candidates, seed, role_filter, require_slots,
                                                     candidate_filter, stats, scan_limit)
    if not candidates:
        return GenerationResult([], 0, "empty", ["Жодна комбінація не пройшла структурні правила та фільтри."], strata, stats)
    logits: list[float] = []
    for start in range(0, len(candidates), cfg.batch_size):
        logits.extend(float(x) for x in score_fn(candidates[start:start + cfg.batch_size]))
    scored = [ScoredOutfit(c, z) for c, z in zip(candidates, logits)]
    scored.sort(key=lambda s: (-s.logit, sorted(s.candidate.ids)))
    n = top_n or cfg.top_n
    chosen = select_diverse(scored, n, max_item_repeats) if max_item_repeats else scored[:n]
    return GenerationResult(chosen, len(candidates), used_mode, [], strata, stats)
