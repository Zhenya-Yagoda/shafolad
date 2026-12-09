"""Структури капсульної задачі: потреба (Need) і ролі, що визначають основу образу."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

# Основа образу: поєднання основного верху й низу або суцільний одяг.
# Середній шар не створює нової основи: сорочка з джинсами та сорочка зі светром
# і джинсами мають однакову основу.
BASE_ROLES = ("top", "bottom", "full_body")


@dataclass(frozen=True)
class Need:
    """Пара умов використання одягу: ситуація та погодна умова.

    day - реальна календарна дата (календарні сценарії) або None (капсула без розкладу по днях).
    context_day - внутрішня технічна дата лише для визначення сезону правилами, коли реальної дати немає;
    не показується й не зберігається як дата користувача. group - номер рядка вимог «ситуація + погодна умова»:
    різні основи вимагаються в межах рядка, а речі між рядками використовуються спільно.
    """
    day: date | None
    event: str
    t_min: float | None = None
    t_max: float | None = None
    venue: str | None = None
    formality: int | None = None
    allow_repeat: bool = False                       # дозволити той самий образ (основу) для цієї ситуації
    accessories: tuple[str, ...] = ()                # необхідні групи аксесуарів (з шаблону чи від користувача)
    context_day: date | None = None                  # технічна дата сезону (лише для правил, не для користувача)
    season: str | None = None                        # сезон умови (режими «вручну» і «за сезоном»)
    group: int | None = None                         # рядок вимог «ситуація + погодна умова»
    condition: str = ""                              # підпис погодної умови для пояснення
    t_min_max: float | None = None                   # найвища мінімальна температура днів умови (лише прогноз):
                                                     # друга точка перевірки допустимості (capsules.engine.problem)

    @property
    def rule_day(self) -> date | None:
        """Дата для правил за умовами використання одягу: реальна дата, інакше технічна дата сезону (або None)."""
        return self.day if self.day is not None else self.context_day

    @property
    def label(self) -> str:
        """Короткий підпис потреби: дата або погодна умова, подія, температури."""
        t = "" if self.t_min is None else f", {self.t_min:g}…{self.t_max:g} °C"
        when = f"{self.day:%d.%m}" if self.day is not None else (self.condition or "без дати")
        return f"{when} · {self.event}{t}"
