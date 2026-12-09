"""Архітектура моделі C - нейронної моделі візуальної сумісності образу, яку використовує застосунок.

OutfitTokenTransformer: трансформерний кодувальник із токеном образу.

Модель приймає вектори предметів образу (B, N, D), номери типів (B, N) і маску справжніх предметів (B, N)
та повертає логіт сумісності z_C (B). Модель оцінює лише візуальну сумісність предметів: сезон, погода,
формальність, уподобання користувача й ранжування реалізовані окремими правилами та алгоритмами.
Реалізацію написано за описами в статтях, код авторів не використовується. Інші архітектури, з якими модель C
порівнювалася під час дослідження, до застосунку не перенесено.
"""
from __future__ import annotations

import torch
from torch import nn

from .types import TYPES

N_TYPES = len(TYPES)


class OutfitTokenTransformer(nn.Module):
    """Трансформерний кодувальник над множиною предметів із додатковим токеном образу.

    Предмет описується конкатенацією лінійної проєкції його вектора FashionCLIP (visual_dim) і навчуваного
    вектора типу (type_dim): h_i = [W_v·v_i + b_v ∥ E(ξ_i)], разом d_model = visual_dim + type_dim.
    Позиційного кодування немає, бо образ - невпорядкована множина. Перед предметами додається навчуваний токен
    образу; його стан на виході кодувальника подається в мережу d_model-64-1, що дає логіт сумісності.
    Значення параметрів за замовчуванням тут лише запасні: фактичні беруться з навченої моделі (checkpoint).
    """

    def __init__(self, input_dim: int = 512, visual_dim: int = 64, type_dim: int = 64, layers: int = 3,
                 heads: int = 16, feedforward: int = 512, dropout: float = 0.1) -> None:
        super().__init__()
        d_model = visual_dim + type_dim
        self.visual = nn.Linear(input_dim, visual_dim)
        self.type_embedding = nn.Embedding(N_TYPES, type_dim)
        self.outfit_token = nn.Parameter(torch.randn(1, 1, d_model) * 0.02)
        layer = nn.TransformerEncoderLayer(d_model=d_model, nhead=heads, dim_feedforward=feedforward,
                                           dropout=dropout, batch_first=True)
        self.encoder = nn.TransformerEncoder(layer, num_layers=layers, enable_nested_tensor=False)
        self.head = nn.Sequential(nn.Linear(d_model, 64), nn.ReLU(), nn.Dropout(dropout), nn.Linear(64, 1))

    def forward(self, vectors: torch.Tensor, types: torch.Tensor, mask: torch.Tensor) -> torch.Tensor:
        """Логіти z_C для пакета образів; mask=True - справжні предмети, False - доповнення до спільної довжини."""
        items = torch.cat([self.visual(vectors), self.type_embedding(types)], dim=-1)
        sequence = torch.cat([self.outfit_token.expand(items.shape[0], -1, -1), items], dim=1)
        # Маска для уваги: токен образу завжди дійсний, доповнені позиції (True) не враховуються.
        padding = torch.cat([torch.zeros_like(mask[:, :1]), ~mask], dim=1)   # True означає доповнення
        encoded = self.encoder(sequence, src_key_padding_mask=padding)
        return self.head(encoded[:, 0]).squeeze(-1)          # вихід токена образу -> логіт
