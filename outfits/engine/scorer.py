"""Завантаження навченої моделі C та обчислення логітів сумісності образів.

Перед подачею в модель вектори предметів стандартизуються покоординатно: v̂ = (v - μ) / σ, де μ і σ - статистики
навчальної вибірки, збережені в checkpoint разом із вагами. Стандартизація, підготовка пакетів і обчислення
логітів повторюють дослідницьку реалізацію без змін; тотожність перевіряє тест на еталонних логітах.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np
import torch

from .architectures import OutfitTokenTransformer
from .types import TYPE_ID

# SHA-256 затвердженого файлу навченої моделі C (model_seed42.pt); файл з іншим вмістом застосунок не завантажує.
APPROVED_CHECKPOINT_SHA256 = "251a02789688b7946cdb78f7b24d7a3c88f787d9edf1f8c05687815f5411ce46"


def file_sha256(path: Path) -> str:
    """SHA-256 файлу, обчислений частинами по 1 МБ."""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_model(key: str, input_dim: int, params: dict) -> torch.nn.Module:
    """Створює модель C з параметрами, збереженими в checkpoint; моделі інших архітектур не підтримуються."""
    if key != "c":
        raise ValueError(f"У застосунку використовується лише модель C, а checkpoint містить модель «{key}»")
    return OutfitTokenTransformer(input_dim, **params)


class OutfitScorer:
    """Обгортка навченої моделі C: приймає предмети образів і повертає логіти z_C або оцінки q_vis = σ(z_C).

    Модель працює лише в режимі застосування (eval), без оновлення параметрів. q_vis лежить в (0, 1), але не є
    каліброваною ймовірністю того, що образ сподобається користувачу.
    """

    def __init__(self, checkpoint_path: Path, device: str = "cpu") -> None:
        ckpt = torch.load(checkpoint_path, map_location="cpu", weights_only=True)
        self.revision = ckpt["embedding"]["revision"]
        self.repo_id = ckpt["embedding"].get("repo_id")
        self.dim = int(ckpt["embedding"]["dim"])
        # Варіант дослідження, у якому всім предметам призначали однаковий тип; у затвердженій моделі - False.
        self.ablate_types = bool(ckpt.get("ablate_types"))
        normalization = ckpt.get("standardize")
        self.mean = normalization["mean"].numpy() if normalization else None
        self.std = normalization["std"].numpy() if normalization else None
        self.device = device
        self.model = build_model(ckpt["model"], self.dim, ckpt["params"])
        self.model.load_state_dict(ckpt["state_dict"])
        self.model.to(device).eval()

    def _prepare(self, vectors: np.ndarray) -> np.ndarray:
        """Стандартизація векторів статистиками навчальної вибірки (якщо їх збережено в checkpoint)."""
        vectors = np.asarray(vectors, dtype=np.float32)
        if self.mean is not None:
            vectors = (vectors - self.mean) / self.std
        return vectors.astype(np.float32)

    def logit_many(self, outfits: list[tuple[np.ndarray, list[str]]], batch_size: int = 256) -> np.ndarray:
        """Логіти z_C для списку образів; кожен образ - пара (вектори предметів n x 512, типи предметів).

        Образи обробляються пакетами: у межах пакета вони доповнюються нулями до найбільшої кількості предметів,
        а маска виключає доповнення з обчислень.
        """
        logits = []
        for start in range(0, len(outfits), batch_size):
            chunk = outfits[start:start + batch_size]
            width = max(len(types) for _, types in chunk)
            x = np.zeros((len(chunk), width, self.dim), dtype=np.float32)
            t = np.zeros((len(chunk), width), dtype=np.int64)
            m = np.zeros((len(chunk), width), dtype=bool)
            for k, (vectors, types) in enumerate(chunk):
                n = len(types)
                if len(vectors) != n:
                    raise ValueError("Кількість векторів не збігається з кількістю типів")
                x[k, :n] = self._prepare(vectors)
                t[k, :n] = 0 if self.ablate_types else [TYPE_ID[name] for name in types]
                m[k, :n] = True
            with torch.inference_mode():
                output = self.model(torch.from_numpy(x).to(self.device), torch.from_numpy(t).to(self.device),
                                    torch.from_numpy(m).to(self.device))
            logits.append(output.cpu().numpy())
        return np.concatenate(logits)

    def score_many(self, outfits: list[tuple[np.ndarray, list[str]]], batch_size: int = 256) -> np.ndarray:
        """Оцінки q_vis = σ(z_C) = 1 / (1 + e^(-z_C)) для списку образів."""
        return 1.0 / (1.0 + np.exp(-self.logit_many(outfits, batch_size)))
