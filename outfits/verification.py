"""Перевірка відповідності результатів інтегрованої моделі C
результатам дослідницької реалізації.

Для тестування використовуються нормовані вектори,
згенеровані з фіксованим seed. Еталонні логіти
збережено в modelC_reference_logits.json..
"""
import json
from pathlib import Path

import numpy as np

REFERENCE_FILE = Path(__file__).resolve().parent / "tests_data" / "modelC_reference_logits.json"
# Порядок, у якому генерувалися еталонні входи; змінювати не можна, інакше входи не збігатимуться з еталоном.
TYPES_POOL = ["tops", "bottoms", "shoes", "outerwear", "all-body", "bags", "jewellery", "hats", "scarves",
              "sunglasses", "accessories"]
ATOL = 1e-4      # допуск обчислень з рухомою комою (логіти порядку одиниць; float32)


def reference_inputs(seed=20261105, count=40):
    """Відтворює еталонні образи: 3-7 предметів, вектори нормовані й округлені до float16, як у збережених векторах."""
    rng = np.random.default_rng(seed)
    outfits = []
    for _ in range(count):
        n = int(rng.integers(3, 8))
        v = rng.normal(size=(n, 512)).astype(np.float32)
        v /= np.linalg.norm(v, axis=1, keepdims=True)
        v = v.astype(np.float16).astype(np.float32)
        t = [TYPES_POOL[int(i)] for i in rng.integers(0, len(TYPES_POOL), n)]
        outfits.append((v, t))
    return outfits


def compare_with_reference(scorer):
    """Повертає (найбільша абсолютна різниця логітів, чи не перевищує вона ATOL)."""
    ref = json.loads(REFERENCE_FILE.read_text(encoding="utf-8"))
    ours = scorer.logit_many(reference_inputs(ref["seed"], len(ref["logits"])))
    diff = float(np.max(np.abs(np.asarray(ref["logits"]) - ours)))
    return diff, diff <= ATOL
