"""Конвеєр оцінювання кандидатів: структурні правила + жорсткі правила за умовами використання + модель C.

Порядок кроків:
1. Генератор формує структурно допустимі кандидати (повний перебір або стратифікована вибірка).
2. Жорсткі правила (сезон, температура, місце, формальність, шари, взуття) застосовуються ПІД ЧАС формування:
   недопустимі образи не потрапляють у множину кандидатів.
3. Модель C обчислює для кожного допустимого кандидата логіт z_C; оцінка q_vis = σ(z_C).
4. Кандидати впорядковуються за спаданням логіта (q_vis і логіт впорядковують однаково, бо σ зростає).
5. Повертаються перші top_n кандидатів, за потреби з обмеженням повторів предметів (max_item_repeats).

У застосунку (режим ранжування lexicographic за замовчуванням) сервіс передає top_n, що дорівнює ліміту кандидатів,
і без обмеження повторів: модуль повертає всі оцінені кандидати за спаданням логіта, а остаточний відбір
рекомендацій виконує окреме лексикографічне ранжування (services/ranking.py). Відбір топ-N з обмеженням повторів
тут використовує лише режим legacy, залишений для порівняння.

Якщо модель C не повернула коректні оцінки (виняток, неправильна кількість,
нескінченні чи нечислові значення), виникає ScoringError. Якщо після правил кандидатів немає, результат порожній
із поясненням, без заміни випадковими образами.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Callable, Sequence

from . import context_rules as cr
from . import outfit_generator as og


class ScoringError(RuntimeError):
    """Модель C не змогла обчислити коректні оцінки: рекомендація без неї неможлива."""


@dataclass
class Recommendation:
    """Результат конвеєра: оцінені образи й діагностика (кількість кандидатів, режим, причини порожнього результату)."""

    outfits: list[og.ScoredOutfit]
    n_candidates: int                       # скільки допустимих кандидатів оцінено моделлю C
    mode: str                               # exhaustive, sampled або empty
    messages: list[str] = field(default_factory=list)
    stats: dict = field(default_factory=dict)
    seconds: float = 0.0
    rule_pass_share: float | None = None    # частка випадкових структурних образів, що проходять правила (жорсткість)
    pools: dict[str, int] = field(default_factory=dict)         # скільки предметів придатні за ролями після правил
    empty_reason: list[str] = field(default_factory=list)
    score_stats: dict = field(default_factory=dict)             # q_vis усіх допустимих кандидатів: мінімум, медіана, максимум
    requested: int = 0                                          # скільки образів запитано

    @property
    def status(self) -> str:
        """ОК, якщо показано стільки образів, скільки запитано; замало образів; образів немає."""
        if not self.outfits:
            return "образів немає"
        return "ОК" if len(self.outfits) >= self.requested else "замало образів"

    @property
    def empty(self) -> bool:
        """Чи немає жодного образу."""
        return not self.outfits


def checked_scorer(score_fn: Callable[[list[og.Candidate]], Sequence[float]]) -> Callable[[list[og.Candidate]], list[float]]:
    """Обгортка оцінювача моделі C: перевіряє, що оцінки коректні; інакше ScoringError (без запасного варіанта)."""
    def wrapped(candidates: list[og.Candidate]) -> list[float]:
        try:
            scores = [float(x) for x in score_fn(candidates)]
        except Exception as error:               # будь-яка помилка моделі, векторів чи типів
            raise ScoringError(f"Модель C не змогла обчислити оцінки: {error}") from error
        if len(scores) != len(candidates):
            raise ScoringError(f"Модель C повернула {len(scores)} оцінок для {len(candidates)} образів")
        bad = [k for k, x in enumerate(scores) if not math.isfinite(x)]
        if bad:
            raise ScoringError(f"Модель C повернула некоректні оцінки (NaN або нескінченність) для {len(bad)} образів")
        return scores
    return wrapped


def role_pools(items: Sequence[og.Item], constraints: cr.Constraints | None) -> dict[str, int]:
    """Кількість предметів, придатних для кожної ролі одягу після правил (для діагностики)."""
    pools, _ = og._pools(items, constraints.role_filter if constraints is not None else None)
    return {role: len(pools[role]) for role in og.CLOTHING_SLOTS}


def explain_empty(items: Sequence[og.Item], structure: og.StructureConfig, constraints: cr.Constraints | None) -> list[str]:
    """Чесне пояснення, чому після правил не лишилось жодного кандидата (замість підміни випадковими образами)."""
    lines = ["Після структурних і контекстних правил не лишилось жодного допустимого образу."]
    kwargs = constraints.generator_kwargs() if constraints is not None else {}
    lines += og.diagnose([i for i in items if i.status == "available"], structure, kwargs.get("role_filter"), kwargs.get("require_slots", ()))
    pools = role_pools(items, constraints)
    lines.append("Придатних предметів за ролями після правил: " + ", ".join(f"{role} {n}" for role, n in pools.items()) + ".")
    if constraints is not None and constraints.active:
        lines.append("Активні правила: " + "; ".join(constraints.active) + ".")
    return lines


def recommend(items: Sequence[og.Item], structure: og.StructureConfig, score_fn: Callable, constraints: cr.Constraints | None, *,
              top_n: int, max_candidates: int, seed: int, max_item_repeats: int | None = None, mode: str = "auto",
              estimate_strictness: bool = True) -> Recommendation:
    """Допустимі кандидати, оцінені моделлю C і впорядковані за спаданням логіта, з діагностикою.

    Після генерації кожен повернутий образ повторно перевіряється на структурну допустимість і правила (захист
    від внутрішньої помилки). estimate_strictness - оцінити на вибірці з 1000 структурних образів, яка частка
    проходить правила; score_stats - мінімум, медіана й максимум q_vis усіх оцінених кандидатів.
    """
    started = time.perf_counter()
    kwargs = constraints.generator_kwargs() if constraints is not None else {}
    scorer = checked_scorer(score_fn)
    scored_count = [0]
    all_logits: list[float] = []

    def counting(candidates):
        scored_count[0] += len(candidates)
        out = scorer(candidates)
        all_logits.extend(out)
        return out

    result = og.generate(items, structure, counting, top_n=top_n, mode=mode, max_candidates=max_candidates, seed=seed,
                         max_item_repeats=max_item_repeats, **kwargs)
    # Перевірка конвеєра: кожен повернутий образ структурно допустимий і проходить правила
    for outfit in result.outfits:
        c = outfit.candidate
        if og.find_assignment(list(c.items), structure) is None:
            raise RuntimeError("Внутрішня помилка: образ не відповідає структурним правилам")
        if constraints is not None and (not constraints.accepts(c) or constraints.violations(c)):
            raise RuntimeError("Внутрішня помилка: образ порушує контекстні правила")
    share = None
    if estimate_strictness and constraints is not None:
        sample, _ = og.sample_candidates(items, structure, 1000, seed)
        share = sum(1 for c in sample if constraints.accepts(c)) / max(1, len(sample))
    empty_reason: list[str] = []
    if not result.outfits:
        empty_reason = explain_empty(items, structure, constraints)
    score_stats: dict = {}
    if all_logits:
        # q_vis = σ(z); логіт обмежено ±500, щоб exp не переповнювався.
        q = sorted(1.0 / (1.0 + math.exp(-max(min(z, 500.0), -500.0))) for z in all_logits)
        score_stats = {"n": len(q), "q_min": q[0], "q_median": q[len(q) // 2], "q_max": q[-1], "logit_min": min(all_logits), "logit_max": max(all_logits)}
    return Recommendation(list(result.outfits), result.n_candidates, result.mode, list(result.messages), dict(result.stats),
                          time.perf_counter() - started, share, role_pools(items, constraints), empty_reason, score_stats, top_n)


# ---------------------------------------------------------------- картки рекомендацій

def default_values_text(ctx: cr.ContextInput, cfg: dict) -> str:
    """Текст для користувача про значення за замовчуванням події (місце, дорога, формальність), якщо вони діяли."""
    if not ctx.defaults_used:
        return "Усі параметри контексту задано користувачем або календарем."
    labels = {"venue": "місце", "commute": "наявність дороги", "formality": "рівень формальності"}
    parts = [labels[d] for d in ctx.defaults_used if d in labels]
    event = cr.load_event_catalog(cfg)[ctx.event].label if ctx.event else "подія не вказана"
    return f"Застосовано значення за замовчуванням для події «{event}»: " + ", ".join(parts) + ". Змініть їх, якщо вони не відповідають дійсності."
