"""Формування універсальної капсули з N різних основ образів із покриттям погодних умов і ситуацій.

Постановка
----------
Умови c = (ситуація o, погодна умова w) відповідають окремій потребі problem.needs.
Основа b визначається речами в ролях BASE_ROLES: поєднання верху й низу або суцільний одяг.
Середній шар, верхній одяг, взуття й аксесуари нової основи не створюють.
Основа допустима в умовах c, якщо з речей набору S можна сформувати хоча б один повний образ
із цією основою, який задовольняє структурні правила генератора, умови використання одягу
та вимоги до обов'язкових аксесуарів. B_c(S) - множина таких основ, B(S) - їх об'єднання
за всіма парами умов.

Групи вимог g з мінімумом m_g:
- основна ситуація o₁ у кожній погодній умові w: m = 1;
- кожна додаткова основна ситуація o в будь-якій погодній умові: m = 1;
- особливі виходи o_d у будь-якій погодній умові: m = K, якщо K > 0.

Вибір X ⊆ B(S), |X| ≤ N. Ступінь виконання вимог:
    f(X) = |X| + Σ_g min(|X ∩ B_g(S)|, m_g),       F = N + Σ_g m_g.

Основа належить B_g(S), якщо допустима хоча б в одній парі умов групи. Одна основа може
покривати кілька груп, але в загальній кількості різних основ враховується лише один раз.

Підмножина основ X вибирається точно методом динамічного програмування за сигнатурами основ.
За GROUPS_FIRST максимізується лексикографічна пара (G(X), |X|), а cov(S) = G(X) + |X|
використовується для представлення результатів. Інакше максимізується сумарне покриття f(X).

За GROUPS_FIRST покриття порівнюється лексикографічно як пара (G(X), |X|),
де G(X) = Σ_g min(|X ∩ B_g(S)|, m_g). Спочатку враховується виконання груп вимог,
потім кількість різних основ. Для звітів cov визначається сумою компонентів пари.

Цільова функція
---------------
За GROUPS_FIRST використовується лексикографічна мінімізація:
    (-G(X), -|X|, |S|, Σ м'яких ключів вибраних основ, -U(S), -p),
де p = Σ σ(логіт C) для вибраних основ.

Якщо GROUPS_FIRST = False, перші два критерії замінюються на -cov(S),
де cov(S) = max_X f(X). Цей режим використовується для експериментальних порівнянь.

U(S) = (|B(S)|, кількість різних допустимих повних комплектів) характеризує універсальність
набору. Повні комплекти враховують шари одягу та взуття, але не аксесуари.
За типового пріоритету "compact" використовується наведений порядок критеріїв,
за "context" м'які ключі передують кількості речей (Evaluation.key).

Алгоритм пошуку
---------------
За повного перебору образів додавання речі не зменшує B_c(S) та cov(S), що дозволяє
оцінювати приріст покриття під час жадібного пошуку.

Послідовність solve_universal: формування множин допустимих образів для кожної пари умов,
вибір найкращого образу найобмеженішої пари умов, жадібне додавання речей, локальне
покращення (local_search.improve), вилучення зайвих речей (prune), повторне доповнення
за потреби, добір обов'язкових аксесуарів та подання результату.

Пошук наближений і не гарантує глобального мінімуму кількості речей.
Точний перебір для малих задач реалізовано в exact.py для експериментальних досліджень.
"""
from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass, field

from .model import Need
from .problem import CapsuleProblem, Evaluation, _sigmoid

MAX_OUTFITS = 20                 # N: різних основних образів
MAX_OCCASIONS = 3                # ситуацій основного характеру
TECH_CAP = 30                    # технічна межа пошуку (не оптимальна кількість речей)
MOVE_POOL = 20                   # скільки найкращих образів кожної пари умов розглядається як кроки пошуку
# За повного виконання вимог основним одягом максимум досяжного покриття дорівнює цілі (він не менший за
# досягнуте і не більший за ціль), тож дороге обчислення межі пропускається. False - завжди обчислювати.
SKIP_BOUND_WHEN_COVERED = True
# Пріоритет вимог: покриття - лексикографічна пара (одиниці груп вимог: погодні умови, ситуації, особливі виходи;
# далі різні основи до N). За нестачі речей спершу виконуються групи, потім кількість різних образів. Діє в усіх
# етапах: вибір основ, жадібне додавання, локальні заміни, вилучення, точний перебір.
# False - ціль одним числом f = |X| + G(X), лише для порівняння в експериментах і тестах.
GROUPS_FIRST = True
# Повторне доповнення: якщо після локального покращення вимоги виконано не всі й до ліміту є місце, жадібне
# доповнення продовжується від поточного набору (далі знову локальне покращення). Лише за строгого покращення
# ключа мети; зберігається найкращий набір; не більше REFILL_PASSES проходів (захист від циклу).
REFILL_PASSES = 3


@dataclass(frozen=True)
class Occasion:
    """Ситуація капсули: код події та, за потреби, місце й рівень формальності."""
    event: str
    venue: str | None = None
    formality: int | None = None


@dataclass(frozen=True)
class UniversalSpec:
    """Постановка капсули: N різних основних образів, погодні умови, ситуації, особливі виходи, аксесуари."""
    outfits: int                                     # N - бажана кількість різних основних образів загалом
    conditions: tuple                                # requirements.Condition: 1+ погодних умов
    occasions: tuple                                 # основний характер: 1-3 ситуації; перша - головна
    dressy: Occasion | None = None                   # особливі виходи (необов'язково)
    dressy_outfits: int = 0                          # K: щонайменше K із N мають підходити для особливих виходів
    accessories: tuple = ()                          # обов'язкові групи аксесуарів

    def validate(self):
        """Перевірка постановки; порушення - ValueError із текстом для користувача."""
        if not 1 <= self.outfits <= MAX_OUTFITS:
            raise ValueError(f"Кількість різних образів має бути від 1 до {MAX_OUTFITS}.")
        if not self.conditions:
            raise ValueError("Потрібна щонайменше одна погодна умова.")
        if not 1 <= len(self.occasions) <= MAX_OCCASIONS:
            raise ValueError(f"Основний характер: від 1 до {MAX_OCCASIONS} ситуацій.")
        if self.dressy_outfits < 0 or self.dressy_outfits > self.outfits:
            raise ValueError("Образів для особливих виходів не може бути більше, ніж різних образів загалом.")
        if self.dressy_outfits and self.dressy is None:
            raise ValueError("Для особливих виходів потрібно вибрати ситуацію.")


@dataclass(frozen=True)
class Group:
    """Група вимог: пари умов, допустимість у яких зараховує основу до покриття групи, і мінімум основ m_g."""
    label: str
    contexts: frozenset                              # індекси пар умов (потреб problem.needs)
    minimum: int
    kind: str                                        # weather | occasion | dressy


class UniversalProblem(CapsuleProblem):
    """Капсульна задача з вимогою «N різних основ + групи вимог».

    Пари умов (ситуація × погодна умова) - потреби базового класу CapsuleProblem, звідки беруться гардероб, правила
    за умовами використання одягу, модель C і м'які ключі; оцінка набору - evaluate. Особливі виходи додаються
    окремою ситуацією, лише якщо K > 0. Групи вимог: головна ситуація в кожній погодній умові (m = 1), кожна
    додаткова ситуація в будь-якій умові (m = 1), особливі виходи в будь-якій умові (m = K).
    """

    def __init__(self, profile, spec: UniversalSpec, *, candidate_ids=None, use_universality=True):
        spec.validate()
        self.spec = spec
        self.use_universality = use_universality
        occs = list(spec.occasions) + ([spec.dressy] if spec.dressy is not None and spec.dressy_outfits else [])
        needs, self.ctx_index = [], {}
        for oi, occ in enumerate(occs):
            for wi, cond in enumerate(spec.conditions):
                self.ctx_index[(oi, wi)] = len(needs)
                needs.append(Need(None, occ.event, cond.t_min, cond.t_max, occ.venue, occ.formality, False,
                                  tuple(spec.accessories), context_day=cond.rule_day,
                                  season=cond.season if cond.kind != "forecast" else None,
                                  group=None, condition=cond.label, t_min_max=cond.t_min_max))
        super().__init__(profile, needs, candidate_ids=candidate_ids)
        from outfits.services.recommendation import event_options
        labels = {e["code"]: e["label"] for e in event_options()}
        W = range(len(spec.conditions))
        groups = []
        for wi, cond in enumerate(spec.conditions):
            groups.append(Group(f"{labels.get(occs[0].event, occs[0].event)} · {cond.label}",
                                frozenset([self.ctx_index[(0, wi)]]), 1, "weather"))
        for oi in range(1, len(spec.occasions)):
            groups.append(Group(labels.get(occs[oi].event, occs[oi].event),
                                frozenset(self.ctx_index[(oi, wi)] for wi in W), 1, "occasion"))
        if spec.dressy is not None and spec.dressy_outfits:
            di = len(spec.occasions)
            groups.append(Group(f"Особливі виходи: {labels.get(spec.dressy.event, spec.dressy.event)}",
                                frozenset(self.ctx_index[(di, wi)] for wi in W), spec.dressy_outfits, "dressy"))
        self.groups = groups
        self.target = spec.outfits + sum(g.minimum for g in groups)
        self._soft_cache = {}
        self._ctx_cache = {}

    def soft_cached(self, idx, cand):
        """М'які ключі образу для потреби idx (кеш за складом із ролями)."""
        key = (idx, cand.structure, tuple(sorted(zip((i.id for i in cand.items), cand.roles))))
        hit = self._soft_cache.get(key)
        if hit is None:
            hit = self._soft_cache[key] = self.soft(idx, cand)
        return hit

    def contexts_of(self, cand):
        """Пари умов, у яких повний комплект допустимий (з урахуванням обов'язкових аксесуарів), з м'якими ключами.

        Кешується за складом образу: перевірка виконується один раз на образ, а не на кожну оцінку.
        """
        key = (cand.structure, tuple(sorted(zip((i.id for i in cand.items), cand.roles))))
        hit = self._ctx_cache.get(key)
        if hit is None:
            hit = self._ctx_cache[key] = tuple(
                (k, self.soft_cached(k, cand)) for k in range(len(self.needs))
                if self.admissible(k, cand) and self.accessory_feasible(k, cand))
        return hit

    # ---------------------------------------------------------------- оцінка набору
    def bases_of(self, outfits):
        """{основа: {пара умов: (м'які ключі, образ)}} - найкращий допустимий образ основи в кожній парі умов,
        і множина різних допустимих повних комплектів.
        """
        bases, full = {}, set()
        for o in outfits:
            c = o.candidate
            ctxs = self.contexts_of(c)
            if not ctxs:
                continue
            b = self.base_of(c)
            full.add((c.structure, frozenset(i.id for i in c.items)))
            for k, s in ctxs:
                rec = bases.setdefault(b, {})
                cur = rec.get(k)
                if cur is None or (s, -o.logit) < (cur[0], -cur[1].logit):
                    rec[k] = (s, o)
        return bases, full

    def evaluate(self, ids, outfits=None, exact=True):
        """Оцінка набору речей ids: допустимі основи, точний вибір X (select_bases), покриття й ключ порівняння.

        Для кожної основи береться найкращий образ серед пар умов, у яких вона допустима (м'які ключі, потім
        логіт); сигнатура основи - множина груп вимог, у покриття яких вона входить. outfits - готові образи
        набору (інакше генеруються); exact - чи їх перебрано повністю.
        """
        self.evaluations += 1
        ids = frozenset(ids)
        if outfits is None:
            outfits, exact = self.outfits_of(ids)
        bases, full = self.bases_of(outfits)
        entries = []
        for b, rec in bases.items():
            sig = frozenset(gi for gi, g in enumerate(self.groups) if g.contexts & rec.keys())
            k, (s, o) = min(rec.items(), key=lambda kv: (kv[1][0], -kv[1][1].logit))
            entries.append({"base": b, "sig": sig, "soft": s, "p": _sigmoid(o.logit), "ctx": k, "outfit": o,
                            "contexts": {kk: oo for kk, (_, oo) in rec.items()}})
        cov, picks, soft, p = select_bases(entries, [g.minimum for g in self.groups], self.spec.outfits,
                                           groups_first=GROUPS_FIRST)
        universality = (len(bases), len(full)) if self.use_universality else ()
        ev = Evaluation(ids, cov, soft, p, {n: e["outfit"] for n, e in enumerate(picks)}, exact, len(outfits),
                        self.priority, universality=universality, selection=picks)
        ev.bases = frozenset(bases)
        ev.group_counts = tuple(min(sum(1 for e in picks if gi in e["sig"]), g.minimum)
                                for gi, g in enumerate(self.groups))
        if GROUPS_FIRST:
            ev.coverage_parts = (sum(ev.group_counts), len(picks))
        return ev


def select_bases(entries, minima, n_max, *, groups_first=False):
    """Точний вибір підмножини допустимих основ X, |X| ≤ n_max.

    G(X) = Σ_g min(|X ∩ B_g|, m_g), f(X) = |X| + G(X).
    За groups_first максимізується лексикографічна пара (G(X), |X|), інакше сума f(X).
    Далі мінімізується вектор сум м'яких ключів та максимізується сума p, де p = σ(логіт C).

    Динамічне програмування виконується за сигнатурами основ (множинами груп вимог).
    Стан містить кількість вибраних основ та лічильники груп, обмежені зверху значеннями m_g.
    Для кожного стану зберігається найкращий результат за м'якими ключами та сумою p.
    У межах сигнатури достатньо перебрати кількість x основ, вибираючи x найкращих.
    Порядок критеріїв покриття застосовується під час остаточного вибору стану.

    Повертає (f, вибрані основи, вектор сум м'яких ключів, сума p).
    """
    if not entries:
        return 0, [], (), 0.0
    width = len(entries[0]["soft"])
    zero = (0,) * width
    by_sig = defaultdict(list)
    for e in entries:
        by_sig[e["sig"]].append(e)
    G = len(minima)
    states = {(0, (0,) * G): (zero, 0.0, ())}
    for sig, lst in sorted(by_sig.items(), key=lambda kv: sorted(kv[0])):
        lst.sort(key=lambda e: (e["soft"], -e["p"], sorted(e["base"])))
        pref_s, pref_p = [zero], [0.0]
        for e in lst:
            pref_s.append(tuple(a + b for a, b in zip(pref_s[-1], e["soft"])))
            pref_p.append(pref_p[-1] + e["p"])
        new = {}
        for (taken, cnt), (vs, vp, vpicks) in states.items():
            for x in range(0, min(len(lst), n_max - taken) + 1):
                ncnt = tuple(min(c + (x if g in sig else 0), m) for g, (c, m) in enumerate(zip(cnt, minima)))
                state = (taken + x, ncnt)
                val = (tuple(a + b for a, b in zip(vs, pref_s[x])), vp + pref_p[x], vpicks + tuple(lst[:x]))
                cur = new.get(state)
                if cur is None or (val[0], -val[1]) < (cur[0], -cur[1]):
                    new[state] = val
        states = new
    if groups_first:
        def order(kv):
            return (sum(kv[0][1]), kv[0][0], tuple(-x for x in kv[1][0]), kv[1][1])
    else:
        def order(kv):
            return (kv[0][0] + sum(kv[0][1]), tuple(-x for x in kv[1][0]), kv[1][1])
    (taken, cnt), (vs, vp, vpicks) = max(states.items(), key=order)
    return taken + sum(cnt), list(vpicks), vs, vp


# ---------------------------------------------------------------- пошук
def _ids(outfit):
    """Множина id речей образу."""
    return frozenset(i.id for i in outfit.candidate.items)


def context_pools(problem):
    """Допустимі образи кожної пари умов з усього основного одягу; найкращі - першими. Повертає (пули, exact).

    Образи генеруються з обмеженнями обгортки умови; друга точка умови прогнозу й обов'язкові аксесуари
    перевіряються після генерації.
    """
    pools, exact = [], True
    for idx, nc in enumerate(problem.need_ctx):
        outs, ex = problem.outfits_of([i.id for i in problem.core], nc.constraints)
        exact = exact and ex
        if nc.extra:                                  # друга точка умови прогнозу: лише додаткова перевірка
            outs = [o for o in outs if problem.admissible(idx, o.candidate)]
        outs = [o for o in outs if problem.accessory_feasible(idx, o.candidate)]
        pools.append(sorted(outs, key=lambda o: (problem.soft_cached(idx, o.candidate), -o.logit)))
    return pools, exact


def _open_contexts(problem, ev):
    """Пари умов, у яких новий образ може збільшити покриття: пари умов груп із невиконаним мінімумом; якщо
    мінімуми всіх груп виконано, але різних основ менше за N, - усі пари умов.
    """
    open_ = set()
    for gi, g in enumerate(problem.groups):
        if ev.group_counts[gi] < g.minimum:
            open_ |= g.contexts
    if not open_ and len(ev.selection) < problem.spec.outfits:
        open_ = set(range(len(problem.needs)))
    return sorted(open_)


def _key(problem, e, base_ev, m):
    """Ключ вибору кроку жадібного додавання: найбільший приріст покриття (за пріоритету груп - спершу приріст
    одиниць груп, потім різних основ), далі найменше нових речей, далі ціль.
    """
    gain = tuple(-(a - b) for a, b in zip(e.cover_key(), base_ev.cover_key()))
    return (*gain, len(m), e.soft, tuple(-x for x in e.universality), -e.p, tuple(sorted(m)))


def universal_search(problem, pools, cap, *, local=True, move_pool=MOVE_POOL):
    """Пошук набору основного одягу не більше cap речей; повертає (набір, оцінка).

    Старт - найкращий образ пари умов із найменшим пулом допустимих образів (найобмеженішої). Далі жадібне
    додавання, локальне покращення, вилучення зайвих речей і, якщо вимоги виконано не всі, до REFILL_PASSES
    повторних доповнень (кожне приймається лише за строгого покращення ключа; зберігається найкращий набір).
    """
    from .local_search import improve
    n = len(problem.needs)
    usable = [i.id for i in problem.core if any(problem.item_usable(k, i) for k in range(n))]
    S, ev = frozenset(), problem.evaluate(frozenset())
    order = sorted((k for k in range(n) if pools[k]), key=lambda k: len(pools[k]))
    if order:                                         # старт: найкращий образ найобмеженішої пари умов
        seed = _ids(pools[order[0]][0])
        if len(seed) <= cap:
            S, ev = seed, problem.evaluate(seed)
    S, ev = _greedy(problem, pools, cap, S, ev, usable, move_pool)
    problem.refill_passes = 0
    if local and S:
        swap_ids = sorted({i for k in range(n) for o in pools[k][:move_pool] for i in _ids(o)})
        S, ev = improve(problem, S, ev, swap_ids)
        S, ev = prune(problem, S, ev)
        best_S, best_ev = S, ev
        for _ in range(REFILL_PASSES):
            if ev.coverage >= problem.target or len(S) >= cap:
                break
            S2, ev2 = _greedy(problem, pools, cap, S, ev, usable, move_pool)
            if not ev2.cover_key() > ev.cover_key():  # доповнити нічим - завершити
                break
            S2, ev2 = improve(problem, S2, ev2, swap_ids)
            S2, ev2 = prune(problem, S2, ev2)
            if not ev2.key() < best_ev.key():         # без строгого покращення - завершити (без циклу)
                break
            problem.refill_passes += 1
            best_S, best_ev = S, ev = S2, ev2
        S, ev = best_S, best_ev
    return S, ev


def _greedy(problem, pools, cap, S, ev, usable, move_pool):
    """Жадібне додавання від набору S, доки покриття не повне, крок покращує покриття й не перевищено cap.

    Кроки: окрема річ або відсутні речі одного з move_pool образів з новою основою у відкритих парах умов
    (першими - образи з найменшою кількістю нових речей). Серед кроків, що збільшують покриття, вибирається
    найкращий за _key. Якщо таких немає, переглядаються всі образи відкритих пар умов (від найменшої кількості
    нових речей).
    """
    while ev.coverage < problem.target:
        moves = {frozenset([i]) for i in usable if i not in S}
        for k in _open_contexts(problem, ev):
            fresh = [o for o in pools[k] if problem.base_of(o.candidate) not in ev.bases]
            fresh.sort(key=lambda o: (len(_ids(o) - S), problem.soft_cached(k, o.candidate), -o.logit))
            for o in fresh[:move_pool]:
                m = _ids(o) - S
                if m:
                    moves.add(frozenset(m))
        best = None
        for m in moves:
            if len(S) + len(m) > cap:
                continue
            e = problem.evaluate(S | m)
            if e.cover_key() > ev.cover_key():
                key = _key(problem, e, ev, m)
                if best is None or key < best[0]:
                    best = (key, m, e)
        if best is None:                              # розширене доповнення: усі образи відкритих пар умов
            for k in _open_contexts(problem, ev):
                fresh = [o for o in pools[k] if problem.base_of(o.candidate) not in ev.bases]
                for o in sorted(fresh, key=lambda o: (len(_ids(o) - S), problem.soft_cached(k, o.candidate), -o.logit)):
                    m = _ids(o) - S
                    if not m or len(S) + len(m) > cap or (best is not None and len(m) > len(best[1])):
                        continue
                    e = problem.evaluate(S | m)
                    if e.cover_key() > ev.cover_key():
                        key = _key(problem, e, ev, m)
                        if best is None or key < best[0]:
                            best = (key, m, e)
                        break
        if best is None:
            break
        S, ev = S | best[1], best[2]
    return S, ev


def prune(problem, S, ev):
    """Завершальне вилучення зайвих речей: поки існує річ, без якої покриття не зменшується, вилучити її
    (серед кількох - ту, після якої набір найкращий за ціллю). За типового пріоритету "compact" кількість речей
    стоїть у цілі одразу після покриття, тож вилучення покращує мету. Після завершення жодну окрему річ не можна
    вилучити без зменшення обчисленого покриття; це локальна властивість, а не гарантія найменшого можливого
    набору.
    """
    while True:
        best = None
        for i in sorted(S):
            e = problem.evaluate(S - {i})
            if e.cover_key() >= ev.cover_key() and (best is None or e.key() < best[1].key()):
                best = (i, e)
        if best is None:
            return S, ev
        S, ev = S - {best[0]}, best[1]


def choose_accessories(problem, ev, groups):
    """Жадібний добір аксесуарів кожної обов'язкової групи для покриття пар
    «основа, умови використання одягу». Мінімальна кількість аксесуарів не гарантується.

    На кожному кроці береться аксесуар, допустимий для найбільшої кількості ще не покритих пар (образ, умови);
    за рівності - з більшою середньою сумісністю за моделлю C. Повертає (вибрані, {основа: [аксесуари]},
    {основа: {групи без аксесуара}}, {(основа, пара умов): [аксесуари]}, {(основа, пара умов): {групи без
    аксесуара}}) - останні два потрібні, щоб показувати комплект саме для умови.
    """
    pairs = [(n, k, o.candidate) for n, e in enumerate(ev.selection) for k, o in e["contexts"].items()]
    chosen, per_pick, missing = [], defaultdict(list), defaultdict(set)
    per_pair, missing_pair = defaultdict(list), defaultdict(set)
    for g in groups:
        cands = [a for a in problem.accessories if a.accessory_group == g]
        remaining = set(range(len(pairs)))
        while remaining:
            best = None
            for a in cands:
                if a.id in chosen:
                    continue
                ok = [j for j in sorted(remaining)
                      if problem.admissible(pairs[j][1], problem.with_accessory(pairs[j][2], a))]
                if not ok:
                    continue
                mean_p = sum(_sigmoid(z) for z in problem.score_fn(
                    [problem.with_accessory(pairs[j][2], a) for j in ok])) / len(ok)
                key = (-len(ok), -mean_p, a.id)
                if best is None or key < best[0]:
                    best = (key, a, ok)
            if best is None:
                break
            chosen.append(best[1].id)
            for j in best[2]:
                n, k = pairs[j][0], pairs[j][1]
                if best[1].id not in per_pick[n]:
                    per_pick[n].append(best[1].id)
                per_pair[(n, k)].append(best[1].id)
            remaining -= set(best[2])
        for j in remaining:
            missing[pairs[j][0]].add(g)
            missing_pair[(pairs[j][0], pairs[j][1])].add(g)
    return chosen, dict(per_pick), dict(missing), dict(per_pair), dict(missing_pair)


# ---------------------------------------------------------------- результат
@dataclass
class Variant:
    """Повний комплект однієї основи для конкретних пар умов (погодна умова + ситуація): шари, взуття й аксесуари
    можуть відрізнятися між умовами. Пара умов входить у варіант, лише якщо цей комплект у ній допустимий.
    """
    contexts: tuple                                  # індекси пар умов (потреб problem.needs)
    outfit_roles: tuple                              # (річ, роль) основного одягу
    accessory_ids: tuple
    missing_accessories: tuple = ()                  # групи аксесуарів, яких бракує (тоді умови не зараховано)
    logit: float | None = None

    @property
    def complete(self):
        """Чи має комплект усі обов'язкові аксесуари."""
        return not self.missing_accessories


@dataclass
class OutfitResult:
    """Одна вибрана основа капсули з її комплектами за умовами."""
    base: tuple                                      # речі основи
    context: int                                     # головна пара умов образу (найкраща за м'якими ключами)
    outfit_roles: tuple                              # (річ, роль) образу в головній парі умов
    accessory_ids: tuple
    logit: float                                     # логіт моделі C повного образу (з аксесуарами)
    soft: tuple
    contexts: dict                                   # пара умов -> ((річ, роль), …): образ основи в цих умовах
    groups: tuple                                    # індекси груп вимог, у покриття яких входить основа
    missing_accessories: tuple = ()
    variants: tuple = ()                             # Variant: різні повні комплекти основи за умовами
    covered_contexts: tuple = ()                     # пари умов, де основа має повний комплект (з аксесуарами)


@dataclass
class RequirementStatus:
    """Стан однієї вимоги: потрібно й досягнуто."""
    label: str
    kind: str
    required: int
    achieved: int


@dataclass
class UniversalResult:
    """Результат формування капсули: речі, вибрані основи, стан вимог, примітки й діагностика (stats)."""
    items: list
    core_items: list
    accessory_items: list
    outfits: list                                    # OutfitResult - вибрані N різних основ
    requirements: list                               # RequirementStatus: загальна кількість і групи
    coverage: int
    target: int
    limit_reached: bool
    exact_evaluation: bool
    notes: list = field(default_factory=list)
    stats: dict = field(default_factory=dict)

    @property
    def fully_covered(self):
        """Повне покриття: виконано N, кожну погодну й ситуаційну вимогу, особливі виходи й (якщо задано)
        обов'язкові аксесуари в усіх комплектах.
        """
        return (self.coverage == self.target and all(r.achieved >= r.required for r in self.requirements)
                and not any(o.missing_accessories for o in self.outfits))


def _roles(o):
    """Склад образу як ((річ, роль), …)."""
    return tuple((i.id, r) for i, r in zip(o.candidate.items, o.candidate.roles))


def participation(problem, ids):
    """Участь кожної речі основного одягу: у скількох різних допустимих основах і повних комплектах вона є.

    Інформаційний показник (не входить у цільову функцію).
    """
    outs, _ = problem.outfits_of(ids)
    bases, full = problem.bases_of(outs)
    per = {i: {"bases": 0, "outfits": 0} for i in ids if i in problem.items and problem.items[i].roles != ("accessory",)}
    for b in bases:
        for i in b:
            if i in per:
                per[i]["bases"] += 1
    for _, items in full:
        for i in items:
            if i in per:
                per[i]["outfits"] += 1
    return per


def solve_universal(problem, *, max_items=None, tech_cap=TECH_CAP, local=True, move_pool=MOVE_POOL):
    """Формує капсулу: пошук основного одягу, добір аксесуарів, межа досяжного покриття й подання результату.

    Межа кількості речей визначається як min(max_items, tech_cap), якщо задано обмеження
    користувача, інакше використовується tech_cap. Під аксесуари резервується по одному місцю на обов'язкову
    групу; якщо їх знадобилось більше, пошук повторюється один раз із меншою місткістю, а за потреби зайві
    аксесуари відкидаються (межа не перевищується). Межа досяжного покриття - оцінка всього основного одягу на
    об'єднанні пулів образів. Вимоги в результаті рахуються лише за комплектами з усіма обов'язковими аксесуарами.
    """
    started = time.perf_counter()
    pools, pools_exact = context_pools(problem)
    timing = {"pools": time.perf_counter() - started}
    acc_groups = sorted(set(problem.spec.accessories))
    cap = min(max_items, tech_cap) if max_items else tech_cap
    core_cap = max(0, cap - len(acc_groups))
    notes = []
    for attempt in range(2):
        t = time.perf_counter()
        S, ev = universal_search(problem, pools, core_cap, local=local, move_pool=move_pool)
        timing["search"] = timing.get("search", 0.0) + time.perf_counter() - t
        t = time.perf_counter()
        acc, per_pick, missing, per_pair, missing_pair = choose_accessories(problem, ev, acc_groups)
        timing["accessories"] = timing.get("accessories", 0.0) + time.perf_counter() - t
        if len(S) + len(acc) <= cap or attempt == 1:
            break
        core_cap = max(0, cap - len(acc))
        notes.append("Аксесуарів знадобилось більше, ніж зарезервовано: основний одяг переглянуто з меншою місткістю.")
    if len(S) + len(acc) > cap:                       # межу не перевищуємо
        keep = acc[:max(0, cap - len(S))]
        for key in list(per_pair):
            for a in per_pair[key]:
                if a not in keep:
                    g = problem.items[a].accessory_group
                    missing.setdefault(key[0], set()).add(g)
                    missing_pair.setdefault(key, set()).add(g)
            per_pair[key] = [a for a in per_pair[key] if a in keep]
        per_pick = {n: [a for a in lst if a in keep] for n, lst in per_pick.items()}
        acc = keep
    limit_reached = len(S) + len(acc) >= cap
    union = {}
    for pool in pools:
        for o in pool:
            union[(o.candidate.structure, _ids(o))] = o
    t = time.perf_counter()
    if SKIP_BOUND_WHEN_COVERED and ev.coverage >= problem.target:
        # Межа в тому самому визначенні (основний одяг, допустимість обов'язкових аксесуарів у гардеробі) не може
        # бути меншою за ev.coverage = ціль і не може бути більшою за ціль: значення точне, обчислення не потрібне.
        bound, bound_source = problem.target, "target"
    else:
        bound = problem.evaluate([i.id for i in problem.core], outfits=list(union.values())).coverage if union else 0
        bound_source = "computed"
    timing["bound"] = time.perf_counter() - t

    t_result = time.perf_counter()
    outfits = []
    for n, e in enumerate(ev.selection):
        o = e["outfit"]
        full = o.candidate
        for a in per_pick.get(n, []):
            full = problem.with_accessory(full, problem.items[a])
        z = problem.score_fn([full])[0]
        variants = {}
        for k in sorted(e["contexts"]):
            oo = e["contexts"][k]
            accs = tuple(sorted(per_pair.get((n, k), ())))
            miss = tuple(sorted(missing_pair.get((n, k), ())))
            key = (_roles(oo), accs, miss)
            if key not in variants:
                cand = oo.candidate
                for a in accs:
                    cand = problem.with_accessory(cand, problem.items[a])
                variants[key] = {"contexts": [], "logit": problem.score_fn([cand])[0]}
            variants[key]["contexts"].append(k)
        vlist = tuple(Variant(tuple(v["contexts"]), roles, accs, miss, v["logit"])
                      for (roles, accs, miss), v in variants.items())
        covered = tuple(sorted(k for v in vlist if v.complete for k in v.contexts))
        sig = tuple(gi for gi, g in enumerate(problem.groups) if g.contexts & set(covered))
        outfits.append(OutfitResult(tuple(sorted(e["base"])), e["ctx"], _roles(o), tuple(per_pick.get(n, [])), z,
                                    problem.soft(e["ctx"], full), {k: _roles(oo) for k, oo in e["contexts"].items()},
                                    sig, tuple(sorted(missing.get(n, ()))), vlist, covered))
    # Вимоги рахуються лише за комплектами, що мають усі обов'язкові аксесуари: основа без аксесуара в умові
    # у покриття цієї умови не входить, а основа без жодного повного комплекту не входить і в N.
    timing["result"] = time.perf_counter() - t_result
    counted = [o for o in outfits if o.covered_contexts]
    reqs = [RequirementStatus("Різних основних образів", "total", problem.spec.outfits,
                              min(len(counted), problem.spec.outfits))]
    for gi, g in enumerate(problem.groups):
        reqs.append(RequirementStatus(g.label, g.kind, g.minimum,
                                      min(sum(1 for o in counted if gi in o.groups), g.minimum)))
    coverage = sum(r.achieved for r in reqs)
    if acc_groups:
        all_v = [v for o in outfits for v in o.variants]
        reqs.append(RequirementStatus("Обов'язкові аксесуари в комплектах", "accessories", len(all_v),
                                      sum(1 for v in all_v if v.complete)))
        if coverage < ev.coverage:
            notes.append("Частині комплектів бракує обов'язкових аксесуарів: такі умови не зараховано як покриті.")
    if not pools_exact:
        notes.append("Пул образів сформовано частково вибіркою (понад ліміт перебору генератора).")
    if not ev.exact:
        notes.append("Оцінка фінального набору використала вибірку образів: вона наближена, а не точна.")
    if acc_groups:
        notes.append("Аксесуари добрано евристикою після основного одягу: мінімальність їх кількості не гарантована.")
    if ev.coverage < bound:
        if max_items is not None:
            # межу пораховано за всім гардеробом без обмеження кількості речей: за ліміту її досяжність не доведено
            notes.append(f"Без обмеження кількості речей досяжно {bound} з {problem.target} одиниць вимог; чи досяжно "
                         f"більше за {ev.coverage} в межах ліміту, не перевірялося.")
        else:
            notes.append(f"Пошук виконав вимоги на {ev.coverage} з {bound} досяжних одиниць: повніше рішення існує, "
                         "але в межах пошуку його не знайдено.")
    elif bound < problem.target:
        notes.append(f"Досяжно {bound} з {problem.target} одиниць вимог: гардероб за чинними правилами не дає "
                     "потрібної кількості різних основ або образів для частини умов.")
    if limit_reached and ev.coverage < problem.target:
        notes.append(f"Досягнуто межі в {cap} речей ({'ліміт користувача' if max_items else 'технічна межа пошуку'}).")
        if GROUPS_FIRST:
            notes.append("За обмеження кількості речей спершу виконуються погодні умови, ситуації та особливі "
                         "виходи, потім - кількість різних образів.")
    notes.append("Найменший знайдений набір: жадібний пошук із локальним покращенням не гарантує глобального мінімуму.")
    core = sorted(S)
    part = participation(problem, core)
    return UniversalResult(core + list(acc), core, list(acc), outfits, reqs, coverage, problem.target,
                           limit_reached, ev.exact, notes,
                           {"coverage_bound": bound, "coverage_bound_source": bound_source, "universality": {"bases": ev.universality[0] if ev.universality else None,
                                                                      "full_outfits": ev.universality[1] if ev.universality else None},
                            "participation": part, "pools_exact": pools_exact, "model_calls": problem.model_calls,
                            "evaluations": problem.evaluations, "refill_passes": getattr(problem, "refill_passes", 0), "engine_coverage": ev.coverage, "seconds": round(time.perf_counter() - started, 2),
                            "timing": {k: round(v, 2) for k, v in timing.items()}})
