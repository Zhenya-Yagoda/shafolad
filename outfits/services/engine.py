"""Одноразове завантаження ядра рекомендацій (конфігурації, таблиця ролей, довідник, модель C).

Правила й модель C завантажуються під час першого звернення і далі спільні для всіх запитів процесу.
Персональні погодні параметри не змінюють спільний об'єкт правил: для них створюється копія
(weather_settings.rules_for).
"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from pathlib import Path

from django.conf import settings

from wardrobe.digitization import config as digit_config

ENGINE_DIR = Path(__file__).resolve().parents[1] / "engine"
CONFIG_DIR = ENGINE_DIR / "configs"
_lock = threading.RLock()  # повторний вхід: get_engine викликає get_rules під тим самим блокуванням
_engine = None
_rules = None


class EngineUnavailable(Exception):
    """Підбір недоступний; user_message - текст для користувача, технічні подробиці - у тексті винятку."""

    def __init__(self, user_message, technical=""):
        super().__init__(technical or user_message)
        self.user_message = user_message


def checkpoint_path() -> Path:
    """Шлях до ваг моделі C: з налаштувань або змінної середовища OUTFITS_CHECKPOINT, інакше стандартний."""
    custom = getattr(settings, "OUTFITS_CHECKPOINT", None) or os.environ.get("OUTFITS_CHECKPOINT")
    return Path(custom) if custom else ENGINE_DIR / "model" / "model_seed42.pt"


@dataclass
class Rules:
    """Частина ядра без PyTorch: правила, структура, ролі, каталог подій."""
    structure: object
    roles: dict
    reference: dict
    cfg: dict
    events: dict
    # Погодні параметри користувача (weather_settings.rules_for); None - запропоновані системою.
    weather: dict | None = None


@dataclass
class Engine:
    """Ядро рекомендацій: спільні правила, модель C і шлях до її ваг."""
    rules: Rules
    scorer: object
    checkpoint: Path


def get_rules() -> Rules:
    """Спільні правила без PyTorch; завантажуються один раз (повторна перевірка під блокуванням)."""
    global _rules
    if _rules is None:
        from ..engine import context_rules as cr
        from ..engine import outfit_generator as og
        with _lock:
            if _rules is None:
                cfg = cr.load_config(CONFIG_DIR / "context_rules.json")
                _rules = Rules(
                    structure=og.load_config(CONFIG_DIR / "outfit_structure.json"),
                    roles=og.load_role_table(CONFIG_DIR / "subcategory_roles.csv"),
                    reference=cr.load_reference(CONFIG_DIR / "subcategory_context.csv"),
                    cfg=cfg,
                    events=cr.load_event_catalog(cfg),
                )
    return _rules


def get_engine() -> Engine:
    """Правила й модель C; завантажуються один раз.

    EngineUnavailable, якщо файл ваг відсутній, його контрольна сума не збігається з затвердженою, бракує
    бібліотеки або ваги несумісні з ревізією FashionCLIP, якою оброблено фото.
    """
    global _engine
    if _engine is not None:
        return _engine
    path = checkpoint_path()
    if not path.is_file():
        raise EngineUnavailable("Підбір образів недоступний: модуль оцінювання сумісності не встановлено на сервері.", str(path))
    try:
        from ..engine.scorer import APPROVED_CHECKPOINT_SHA256, OutfitScorer, file_sha256
    except ImportError as exc:
        raise EngineUnavailable("Підбір образів недоступний: на сервері не встановлено потрібну бібліотеку.", str(exc))
    if file_sha256(path) != APPROVED_CHECKPOINT_SHA256:
        raise EngineUnavailable("Підбір образів недоступний: файл модуля оцінювання сумісності змінено або пошкоджено.",
                                f"контрольна сума не збігається: {path}")
    with _lock:
        if _engine is None:
            scorer = OutfitScorer(path)
            if scorer.revision != digit_config.fashionclip_revision():
                raise EngineUnavailable("Підбір образів недоступний: модуль оцінювання сумісності несумісний із модулем обробки фото.",
                                        f"{scorer.revision} != {digit_config.fashionclip_revision()}")
            _engine = Engine(get_rules(), scorer, path)
    return _engine
