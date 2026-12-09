"""Визначення підкатегорії предмета моделлю FashionCLIP 2.0 без донавчання (zero-shot).

FashionCLIP має візуальний ψ_v і текстовий ψ_t кодувальники, які переводять зображення й текст у спільний векторний
простір: чим ближчі напрямки векторів, тим краще текст описує зображення. Тому підкатегорію можна визначити,
порівнявши фото з англомовними описами підкатегорій (поле clip_prompts), без навчання окремого класифікатора.

- Кандидати S_CLIP - лише підкатегорії з непорожніми описами.
- Підкатегорія s може мати кілька описів D_s (через «|»). Їхні нормовані вектори усереднюються й знову нормуються:
      v_s^text = norm(mean_{b ∈ D_s} norm(ψ_t(b))),
  де norm - ділення вектора на його евклідову норму. Це стандартний прийом ансамблю описів CLIP: результат менше
  залежить від формулювання окремого опису.
- Вектор фото v^dig = norm(ψ_v(a)) обчислюється за робочою копією початкового фото, без видалення фону.
  ψ_v охоплює стандартну підготовку CLIP: масштабування, центральне кадрування й нормалізацію колірних каналів.
- Оцінки відповідності: π(s) = softmax_s(κ · (v^dig)ᵀ v_s^text), де κ - масштабний коефіцієнт моделі
  (logit_scale), а скалярний добуток нормованих векторів - косинусна подібність. Це відносні оцінки серед
  кандидатів, а не калібровані ймовірності правильності, тому в інтерфейсі вони не показуються.
- Порогове рішення: якщо max π(s) ≥ η (типово 0,6), найкраща підкатегорія підставляється у форму; інакше вона
  лишається невизначеною. В обох випадках користувачу показуються три варіанти з найвищими оцінками.
"""
import hashlib
import logging
import threading
from dataclasses import dataclass, field

import numpy as np

from . import config
from .errors import DigitizationFailed, DigitizationUnavailable

logger = logging.getLogger(__name__)
_lock = threading.Lock()
_model = None
_processor = None
_text_cache = {"key": None, "ids": None, "matrix": None}

NOT_INSTALLED = ("Визначення підкатегорії недоступне: не встановлено бібліотеки torch і transformers. "
                 "Оберіть підкатегорію вручну.")
NOT_DOWNLOADED = ("Автоматичне визначення підкатегорії зараз недоступне: на сервері не завантажено модель "
                  "розпізнавання. Оберіть підкатегорію вручну.")


def split_prompts(text):
    """Розбиває рядок clip_prompts на окремі описи (роздільник «|»), відкидаючи порожні."""
    return [p.strip() for p in (text or "").split("|") if p.strip()]


def candidates(queryset):
    """Кандидати для класифікації: пари (id підкатегорії, [описи]) лише для підкатегорій з описами."""
    result = []
    for sub in queryset:
        prompts = split_prompts(sub.clip_prompts)
        if prompts:
            result.append((sub.pk, prompts))
    return result


def _normalize(m):
    """Нормує вектори (останній вимір) до одиничної довжини; нульовий вектор лишається нульовим."""
    m = np.asarray(m, dtype=np.float64)
    norms = np.linalg.norm(m, axis=-1, keepdims=True)
    return m / np.where(norms == 0, 1, norms)


def subcategory_matrix(prompt_embeddings_per_subcategory):
    """Будує матрицю векторів v_s^text розміру (кількість підкатегорій, d).

    Вхід - список масивів текстових векторів форми (k_s, d), по одному масиву на підкатегорію (k_s - кількість
    її описів). Кожен рядок результату - нормоване середнє нормованих векторів описів.
    """
    rows = [_normalize(_normalize(e).mean(axis=0)) for e in prompt_embeddings_per_subcategory]
    return np.vstack(rows)


def scores(image_embedding, sub_matrix, logit_scale):
    """Оцінки π(s) для всіх кандидатів: softmax від косинусної подібності фото й підкатегорії, помноженої на κ."""
    e_a = _normalize(image_embedding).reshape(-1)                   # v^dig
    logits = logit_scale * (sub_matrix @ e_a)
    logits -= logits.max()          # зсув не змінює softmax, але запобігає переповненню exp
    p = np.exp(logits)
    return p / p.sum()


@dataclass
class SubcategoryResult:
    """Результат класифікації: пропозиція для форми (лише за досягнення порога) і найкращі варіанти."""

    suggested_id: int = None              # заповнено, якщо max π(s) ≥ η
    ranked_ids: list = field(default_factory=list)  # три найкращі варіанти
    reliable: bool = False
    message: str = ""


def decide(ids, probabilities, threshold, top_n=3):
    """Порогове правило: до top_n кандидатів з найвищими оцінками і пропозиція, якщо найкраща оцінка ≥ threshold."""
    order = np.argsort(-np.asarray(probabilities))
    ranked = [int(ids[i]) for i in order[:top_n]]
    best = float(probabilities[order[0]])
    if best >= threshold:
        return SubcategoryResult(ranked[0], ranked, True, "")
    return SubcategoryResult(None, ranked, False,
                             "Модель не впевнена в результаті. Оберіть підкатегорію з варіантів або вручну.")


# ---------- Робота з моделлю ----------

def _import_backend():
    """Перевіряє, що встановлено torch і transformers."""
    try:
        import torch  # noqa: F401
        from transformers import CLIPModel, CLIPProcessor  # noqa: F401
    except ImportError as exc:
        raise DigitizationUnavailable(NOT_INSTALLED, str(exc))


def load_model(allow_download=False):
    """Завантажує FashionCLIP фіксованої ревізії один раз на процес; повертає (модель, процесор).

    Під час обробки запиту модель береться лише з локального кешу Hugging Face. Завантаження з інтернету
    (allow_download=True) використовує тільки команда download_digitization_models.
    """
    global _model, _processor
    if _model is not None:
        return _model, _processor
    _import_backend()
    from transformers import CLIPModel, CLIPProcessor
    with _lock:
        if _model is None:
            name = config.fashionclip_model()
            revision = config.fashionclip_revision()
            try:
                processor = CLIPProcessor.from_pretrained(name, revision=revision, local_files_only=not allow_download)
                model = CLIPModel.from_pretrained(name, revision=revision, local_files_only=not allow_download)
            except OSError as exc:
                raise DigitizationUnavailable(NOT_DOWNLOADED, str(exc))
            except MemoryError as exc:
                raise DigitizationFailed("Недостатньо пам'яті для завантаження FashionCLIP.", str(exc))
            model.eval()                # режим застосування моделі (без навчання)
            _model, _processor = model, processor
    return _model, _processor


def _as_array(output, kind):
    """Сумісність із різними версіями transformers: тензор або об'єкт виходу."""
    import torch
    if isinstance(output, torch.Tensor):
        tensor = output
    else:
        tensor = None
        for attr in (f"{kind}_embeds", "pooler_output"):
            tensor = getattr(output, attr, None)
            if tensor is not None:
                break
        if tensor is None:
            raise DigitizationFailed("Модель FashionCLIP повернула результат невідомого формату.")
    return tensor.detach().cpu().float().numpy()


def _text_matrix(model, processor, cands):
    """Повертає (id підкатегорій, матрицю v_s^text) для кандидатів.

    Текстові вектори не залежать від фото, тому матриця кешується в пам'яті процесу. Ключ кешу - хеш складу
    кандидатів і описів: після зміни довідника матриця обчислюється заново.
    """
    import torch
    key = hashlib.sha256(repr(cands).encode("utf-8")).hexdigest()
    if _text_cache["key"] == key:
        return _text_cache["ids"], _text_cache["matrix"]
    all_prompts = [p for _, prompts in cands for p in prompts]
    with torch.inference_mode():
        inputs = processor(text=all_prompts, return_tensors="pt", padding=True, truncation=True)
        emb = _as_array(model.get_text_features(**inputs), "text")
    per_sub, start = [], 0
    for _, prompts in cands:
        per_sub.append(emb[start:start + len(prompts)])
        start += len(prompts)
    ids = [cid for cid, _ in cands]
    matrix = subcategory_matrix(per_sub)
    _text_cache.update(key=key, ids=ids, matrix=matrix)
    return ids, matrix


def classify(image, cands):
    """Визначає підкатегорію за робочою копією фото; cands - результат candidates().

    Потрібно щонайменше два кандидати: з одним softmax завжди дає оцінку 1. Блокування допускає лише одну
    класифікацію одночасно (обмеження пам'яті) і захищає кеш текстової матриці.
    """
    if len(cands) < 2:
        raise DigitizationUnavailable("Для автоматичного визначення потрібно щонайменше дві підкатегорії "
                                      "з описами clip_prompts у довіднику.")
    model, processor = load_model()
    import torch
    try:
        with _lock, torch.inference_mode():
            ids, matrix = _text_matrix(model, processor, cands)
            inputs = processor(images=image.convert("RGB"), return_tensors="pt")
            image_emb = _as_array(model.get_image_features(**inputs), "image")[0]
            kappa = float(model.logit_scale.exp().item())
    except MemoryError as exc:
        raise DigitizationFailed("Недостатньо пам'яті для визначення підкатегорії.", str(exc))
    except DigitizationFailed:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("Помилка FashionCLIP")
        raise DigitizationFailed("Не вдалося визначити підкатегорію.", str(exc))
    return decide(ids, scores(image_emb, matrix, kappa), config.fashionclip_threshold())


def is_ready():
    """Чи встановлено бібліотеки й чи є модель у локальному кеші (без завантаження моделі)."""
    try:
        _import_backend()
    except DigitizationUnavailable:
        return False
    try:
        from huggingface_hub import try_to_load_from_cache
        return isinstance(try_to_load_from_cache(config.fashionclip_model(), "config.json",
                                                 revision=config.fashionclip_revision()), str)
    except Exception:  # noqa: BLE001
        return False
