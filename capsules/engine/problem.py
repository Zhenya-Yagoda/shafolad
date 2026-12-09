"""Капсульна задача на гардеробі профілю.

Усе, що визначає допустимість і якість, береться з чинних сервісів без змін:
- гардероб: outfits.services.items.build_wardrobe (речі, вектори, підтверджені характеристики);
- умови потреби: outfits.services.recommendation.context_for і build_constraints чинних правил за умовами
  використання одягу (з персональними погодними параметрами профілю);
- м'які пріоритети: outfits.services.ranking (weather_key, open_shoes_key, warm_on_warm_key, а за full_soft -
  preference_key і event_key); опади й історія використання одягу в капсулах не враховуються;
- образи: outfits.engine.outfit_generator.generate (структурні правила) з фактичним режимом exhaustive/sampled;
- сумісність: модель C (engine.scorer); логіти кешуються за складом образу.

Клас CapsuleProblem готує задачу: гардероб, умови потреб, перевірки допустимості, м'які ключі, образи набору
(outfits_of; повний перебір, якщо генератор повернув exhaustive) і кеш моделі C. Оцінку набору (evaluate) і мету
порівняння визначає капсула v3 - UniversalProblem у universal.py.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from .model import BASE_ROLES, Need

ENUM_LIMIT = 3000   # ліміт перебору = чинний MAX_CANDIDATES рекомендацій; понад нього генератор робить вибірку


def _sigmoid(z):
    """q_vis = σ(z) = 1 / (1 + e^(-z)) для логіта моделі C (не калібрована ймовірність)."""
    return float(1.0 / (1.0 + np.exp(-z)))


@dataclass
class NeedCtx:
    """Потреба з її обмеженнями й вхідними даними м'яких ключів."""
    need: Need
    constraints: object                              # правила обгортки умови (м'які ключі - з її умов)
    inputs: object                                   # RankingInputs для м'яких ключів
    extra: tuple = ()                                # додаткові правила другої точки умови прогнозу (або порожньо)

    @property
    def all_constraints(self):
        """Усі набори правил потреби: обгортка й, для умови прогнозу, друга точка."""
        return (self.constraints,) + self.extra


@dataclass
class Evaluation:
    """Оцінка набору речей капсули; key() задає порядок порівняння наборів (менше - краще).

    p - сума q_vis моделі C для вибраних образів; assignment - образ, вибраний для кожної потреби;
    exact - чи образи набору перебрано повністю.
    """
    items: frozenset
    coverage: int
    soft: tuple                                        # векторна сума м'яких ключів (лексикографічно)
    p: float
    assignment: dict = field(default_factory=dict)     # індекс потреби -> ScoredOutfit
    exact: bool = True
    n_outfits: int = 0

    priority: str = "compact"
    # Капсули v3 (universal.py): універсальність U = (різних основ, різних допустимих повних комплектів) і вибрані
    # основи. Якщо universality = () (без урахування універсальності), порядок порівняння не змінюється.
    universality: tuple = ()
    selection: list = field(default_factory=list)
    # Капсули v3: покриття як лексикографічна пара (одиниці груп вимог, різні основи); coverage - їх сума для звітів.
    # Якщо поле порожнє, порівняння йде за coverage.
    coverage_parts: tuple = ()

    def cover_key(self):
        """Покриття для порівняння (більше - краще): пара v3 або, якщо її немає, одне число coverage."""
        return self.coverage_parts or (self.coverage,)

    def key(self):
        """Лексикографічний ключ: покриття, кількість речей і м'які ключі (порядок залежить від priority),
        універсальність, сумісність p.
        """
        neg_u = tuple(-x for x in self.universality)
        neg_cov = tuple(-x for x in self.cover_key())
        if self.priority == "context":       # покриття → доречність (м'які ключі) → кількість речей → сумісність
            return (*neg_cov, self.soft, len(self.items), neg_u, -round(self.p, 9))
        return (*neg_cov, len(self.items), self.soft, neg_u, -round(self.p, 9))


class CapsuleProblem:
    """Гардероб, потреби з умовами використання одягу, перевірки допустимості, м'які ключі й кеш моделі C.

    Основа для UniversalProblem.
    """

    def __init__(self, profile, needs, *, candidate_ids=None, priority="compact", full_soft=True, base_roles=BASE_ROLES):
        from outfits.engine import context_rules as cr
        from outfits.services.engine import get_engine
        from outfits.services.items import build_wardrobe
        from outfits.services.recommendation import RecommendationRequest, _ranking_inputs, context_for, venue_key_of
        from wardrobe.digitization import config as digit_config

        self.priority = priority          # "compact" (чинний порядок) або "context" (доречність перед кількістю)
        self.full_soft = full_soft        # True: усі м'які ключі потоку P (+ уподобання, пріоритет події)
        self.base_roles = tuple(base_roles)   # ролі, що визначають «іншу основу» образу
        engine = get_engine()                      # модель C і правила (помилка, якщо модель недоступна)
        from outfits.services.weather_settings import rules_for
        self.rules, self.scorer = rules_for(profile, engine.rules), engine.scorer   # погодні параметри профілю
        self.wardrobe = build_wardrobe(profile, digit_config.fashionclip_revision())
        self.needs = list(needs)
        self.ctx = []
        excluded = set()
        for n in self.needs:
            ctx = context_for(RecommendationRequest(event=n.event, day=n.rule_day, t_min=n.t_min, t_max=n.t_max,
                                                    formality=n.formality, venue=n.venue), self.rules)
            inputs, excl = _ranking_inputs(profile, self.wardrobe, ctx, venue_key_of(ctx), self.rules)
            excluded |= set(excl)
            self.ctx.append((ctx, inputs))
        # Виключені підкатегорії - жорстке обмеження, як у режимі рекомендацій.
        items = [i for i in self.wardrobe.items if self.wardrobe.by_id[i.id].subcategory_id not in excluded
                 and i.status == "available"]
        if candidate_ids is not None:
            allowed = set(candidate_ids)
            items = [i for i in items if i.id in allowed]
        self.items = {i.id: i for i in items}
        self.core = [i for i in items if any(r != "accessory" for r in i.roles)]
        self.accessories = [i for i in items if i.roles == ("accessory",)]
        self.need_ctx = []
        for n, (ctx, inputs) in zip(self.needs, self.ctx):
            con = cr.build_constraints(items, ctx, self.rules.reference, self.rules.cfg,
                                       self.wardrobe.confirmed_warmth, self.wardrobe.overrides)
            extra = ()
            if n.t_min_max is not None and n.t_min is not None and n.t_min_max > n.t_min:
                # Друга точка умови прогнозу: найтепліший ранок і найтепліший день групи. Разом з обгорткою
                # рівносильна перевірці кожного дня групи (capsules.engine.requirements, tests_two_point).
                ctx2 = context_for(RecommendationRequest(event=n.event, day=n.rule_day, t_min=n.t_min_max,
                                                         t_max=n.t_max, formality=n.formality, venue=n.venue),
                                   self.rules)
                extra = (cr.build_constraints(items, ctx2, self.rules.reference, self.rules.cfg,
                                              self.wardrobe.confirmed_warmth, self.wardrobe.overrides),)
            self.need_ctx.append(NeedCtx(n, con, inputs, extra))
        self._logits = {}
        self._adm = {}
        self.model_calls = 0
        self.evaluations = 0

    # ---------------------------------------------------------------- модель C з кешем
    def score_fn(self, candidates):
        """Логіти моделі C з кешем за складом образу (відсортовані id речей).

        Склади, оцінені в попередніх викликах, повторно не оцінюються; однаковий новий склад, що трапився кілька
        разів в одному пакеті, оцінюється для кожного входження.
        """
        out, todo = [None] * len(candidates), []
        for k, c in enumerate(candidates):
            key = tuple(sorted(i.id for i in c.items))
            if key in self._logits:
                out[k] = self._logits[key]
            else:
                todo.append((k, key, c))
        if todo:
            batch = [(np.stack([self.wardrobe.vectors[i.id] for i in c.items]), [i.polyvore_type for i in c.items])
                     for _, _, c in todo]
            logits = self.scorer.logit_many(batch)
            self.model_calls += len(todo)
            for (k, key, _), z in zip(todo, logits):
                self._logits[key] = out[k] = float(z)
        return out

    # ---------------------------------------------------------------- допустимість і м'які ключі
    def admissible(self, idx, cand):
        """Чи допустимий образ для потреби idx (результат кешується за складом із ролями)."""
        key = (idx, cand.structure, tuple(sorted(zip((i.id for i in cand.items), cand.roles))))
        hit = self._adm.get(key)
        if hit is None:
            hit = self._adm[key] = self._admissible(idx, cand)
        return hit

    def _admissible(self, idx, cand):
        """Допустимість образу для потреби: усі набори правил потреби (для умови прогнозу - дві точки)."""
        return all(self._admissible_for(con, cand) for con in self.need_ctx[idx].all_constraints)

    @staticmethod
    def _admissible_for(con, cand):
        if con.role_filter is not None and not all(con.role_filter(i, r) for i, r in zip(cand.items, cand.roles)):
            return False
        if not set(con.require_slots) <= set(cand.roles):
            return False
        return con.candidate_filter is None or con.candidate_filter(cand)

    def with_accessory(self, cand, acc):
        """Той самий образ із доданим аксесуаром."""
        from outfits.engine import outfit_generator as og
        return og.Candidate(cand.structure, cand.items + (acc,), cand.roles + ("accessory",))

    def accessory_feasible(self, idx, cand):
        """Для кожної необхідної групи потреби існує хоча б один доступний аксесуар, допустимий з цим образом."""
        for g in self.needs[idx].accessories:
            if not any(self.admissible(idx, self.with_accessory(cand, a))
                       for a in self.accessories if a.accessory_group == g):
                return False
        return True

    def item_usable(self, idx, item):
        """Річ можна використати для потреби в одній і тій самій ролі за всіма її наборами правил."""
        cons = self.need_ctx[idx].all_constraints
        return any(all(c.role_filter is None or c.role_filter(item, r) for c in cons) for r in item.roles)

    def soft(self, idx, cand):
        """М'які пріоритети як вектор у порядку ranking.py: (погода..., літні речі, тепле на тепле).

        Порівнюється лексикографічно, як у ранжуванні; компоненти не підсумовуються між собою.
        """
        from outfits.services.ranking import (event_key, open_shoes_key, preference_key, warm_on_warm_key,
                                              weather_key)
        inp = self.need_ctx[idx].inputs
        vec = tuple(int(x) for x in weather_key(cand, inp)) + (int(open_shoes_key(cand, inp)),
                                                               int(warm_on_warm_key(cand, inp)))
        if self.full_soft:                # порядок потоку P ранжування (без опадів і частоти використання)
            vec += tuple(int(x) for x in preference_key(cand, inp)) + (int(event_key(cand, inp)),)
        return vec

    def base_of(self, cand):
        """Основа образу: речі в ролях base_roles (середній шар, взуття й аксесуари не створюють нової основи)."""
        return frozenset(i.id for i, r in zip(cand.items, cand.roles) if r in self.base_roles)

    # ---------------------------------------------------------------- образи набору
    def outfits_of(self, ids, constraints=None):
        """Структурно допустимі образи з основного одягу набору; повертає (образи, exact).

        exact = True, якщо генератор перебрав усі образи (режим не sampled); понад ENUM_LIMIT кандидатів генератор
        робить вибірку. constraints - необов'язкові обмеження генератора для однієї потреби.
        """
        from outfits.engine import outfit_generator as og
        items = [self.items[i] for i in ids if i in self.items and self.items[i].roles != ("accessory",)]
        kw = constraints.generator_kwargs() if constraints is not None else {}
        res = og.generate(items, self.rules.structure, self.score_fn, top_n=10 ** 9, mode="auto",
                          max_candidates=ENUM_LIMIT, **kw)
        return res.outfits, res.mode != "sampled"
