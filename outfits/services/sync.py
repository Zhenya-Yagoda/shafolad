"""Узгодження збереженого типу Polyvore (ItemEmbedding.polyvore_type) з підкатегорією речі.

Тип визначає, як модель C і генератор трактують річ. Він записується разом із вектором, тож після зміни
підкатегорії може застаріти.
- Власні речі (source = django_encoder): тип оновлюється за таблицею ролей (polyvore_type_for). Вектор FashionCLIP не
  перераховується: фото не змінилося. Якщо нова підкатегорія не бере участі в підборі, тип очищується (""), і річ не
  потрапляє до генератора, доки підкатегорію не повернуть до підтримуваної.
- Імпортовані речі Polyvore (source = research_export): фактичний тип із набору Polyvore не змінюється; можлива
  невідповідність лише повідомляється.
"""
from __future__ import annotations

from ..models import SOURCE_DJANGO, SOURCE_RESEARCH, ItemEmbedding
from .items import polyvore_type_for

UPDATED = "updated"
UNCHANGED = "unchanged"
UNSUPPORTED = "unsupported"
NO_EMBEDDING = "no_embedding"
RESEARCH_MISMATCH = "research_mismatch"


def expected_type(item):
    """Тип Polyvore, який має бути в речі за поточною підкатегорією ("" - підкатегорія не бере участі в підборі)."""
    return polyvore_type_for(item) or ""


def sync_embedding_type(item) -> str:
    """Узгоджує збережений тип із підкатегорією; повертає код результату (UPDATED, UNCHANGED тощо)."""
    embedding = ItemEmbedding.objects.filter(item=item).first()
    if embedding is None:
        return NO_EMBEDDING
    expected = expected_type(item)
    if embedding.source == SOURCE_RESEARCH:
        return RESEARCH_MISMATCH if expected and expected != embedding.polyvore_type else UNCHANGED
    if embedding.source != SOURCE_DJANGO or embedding.polyvore_type == expected:
        return UNCHANGED
    ItemEmbedding.objects.filter(pk=embedding.pk).update(polyvore_type=expected)   # лише тип; вектор той самий
    return UPDATED if expected else UNSUPPORTED
