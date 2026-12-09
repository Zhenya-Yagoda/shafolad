"""Векторні представлення предметів FashionCLIP для моделі сумісності C.

Вектор предмета v_i = norm(ψ_v(g_P(a_i))) ∈ R^512, де a_i - зображення предмета, g_P - додаткова підготовка
зображення застосунком, ψ_v - візуальний кодувальник FashionCLIP разом зі стандартною підготовкою CLIP,
norm - ділення на евклідову норму. Цей вектор відрізняється від вектора для визначення підкатегорії під час
оцифрування.

Обчислення повторює дослідницьку реалізацію, якою отримано вектори для навчання моделі C:
- модель patrickjohncyh/fashion-clip, ревізія 7e3ba62c (та сама, що в checkpoint моделі C);
- ImagePreprocessor: RGB, зміна розміру за коротшою стороною (BICUBIC), центральне кадрування, нормалізація
  значеннями з preprocessor_config.json моделі;
- vision_model(...).pooler_output -> visual_projection -> L2-нормування; обчислення у float32, зберігання у float16.

Підготовка g_P : якщо користувач прийняв фото без фону, воно накладається на білий фон; потім
зображення доповнюється білим до квадрата, щоб центральне кадрування не обрізало предмет. Фото Polyvore - товарні
квадратні знімки на білому тлі, тому для них ці кроки нічого не змінюють.
"""
from __future__ import annotations

import json
import threading

import numpy as np
from PIL import Image

from wardrobe.digitization import config as digit_config
from wardrobe.digitization.errors import DigitizationFailed, DigitizationUnavailable

_lock = threading.Lock()
_encoder = None


def _edge(value) -> int:
    """Розмір із preprocessor_config.json: число або словник старого й нового формату."""
    if isinstance(value, dict):
        return int(value.get("shortest_edge") or value.get("height"))
    return int(value)


class ImagePreprocessor:
    """Підготовка зображення так само, як це робить CLIP: зміна розміру, центральне кадрування, нормалізація."""

    def __init__(self, config: dict) -> None:
        self.size = _edge(config["size"])
        self.crop = _edge(config.get("crop_size", config["size"]))
        self.mean = np.array(config["image_mean"], dtype=np.float32).reshape(3, 1, 1)
        self.std = np.array(config["image_std"], dtype=np.float32).reshape(3, 1, 1)

    def __call__(self, image: Image.Image) -> np.ndarray:
        image = image.convert("RGB")
        width, height = image.size
        if width <= height:
            new_size = (self.size, int(self.size * height / width))
        else:
            new_size = (int(self.size * width / height), self.size)
        image = image.resize(new_size, resample=Image.BICUBIC)
        left = (new_size[0] - self.crop) // 2
        top = (new_size[1] - self.crop) // 2
        image = image.crop((left, top, left + self.crop, top + self.crop))
        array = np.asarray(image, dtype=np.float32).transpose(2, 0, 1) / 255.0
        return (array - self.mean) / self.std


class FashionClipEncoder:
    """Візуальна частина FashionCLIP: нормований вектор із 512 чисел."""

    def __init__(self, model, preprocessor_config: dict, repo_id: str, revision: str) -> None:
        import torch
        self.torch = torch
        self.model = model.float().eval()
        self.preprocess = ImagePreprocessor(preprocessor_config)
        self.repo_id = repo_id
        self.revision = revision

    def encode(self, images: list[Image.Image]) -> np.ndarray:
        torch = self.torch
        pixels = np.stack([self.preprocess(image) for image in images])
        with torch.inference_mode():
            tensor = torch.from_numpy(pixels)
            pooled = self.model.vision_model(pixel_values=tensor).pooler_output
            features = self.model.visual_projection(pooled)
            return torch.nn.functional.normalize(features, dim=-1).cpu().numpy()


def get_encoder() -> FashionClipEncoder:
    """Спільний кодувальник; модель FashionCLIP та сама, що для визначення підкатегорії, і завантажується один раз.

    Конфігурація підготовки зображень береться лише з локального кешу Hugging Face.
    """
    global _encoder
    if _encoder is not None:
        return _encoder
    from wardrobe.digitization import subcategory
    model, _ = subcategory.load_model()
    repo, revision = digit_config.fashionclip_model(), digit_config.fashionclip_revision()
    try:
        from huggingface_hub import hf_hub_download
        path = hf_hub_download(repo, "preprocessor_config.json", revision=revision, local_files_only=True)
    except Exception as exc:  # noqa: BLE001
        raise DigitizationUnavailable("Обробка фото для підбору недоступна: на сервері не завантажено модель обробки фото.",
                                      f"не знайдено preprocessor_config.json FashionCLIP: {exc}")
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    with _lock:
        if _encoder is None:
            _encoder = FashionClipEncoder(model, cfg, repo, revision)
    return _encoder


def prepare_item_image(item) -> tuple[Image.Image, str]:
    """Підготовка g_P: зображення предмета для кодування та назва варіанта (зберігається разом із вектором)."""
    if item.processed_image:
        with item.processed_image.open("rb") as f:
            rgba = Image.open(f).convert("RGBA")
        canvas = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        canvas.alpha_composite(rgba)
        image, variant = canvas.convert("RGB"), "processed_on_white_square"
    else:
        with item.original_image.open("rb") as f:
            image = Image.open(f).convert("RGB")
        variant = "original_square"
    side = max(image.size)
    if image.size != (side, side):
        square = Image.new("RGB", (side, side), (255, 255, 255))
        square.paste(image, ((side - image.size[0]) // 2, (side - image.size[1]) // 2))
        image = square
    return image, variant


def compute_for_item(item):
    """Обчислює й зберігає вектор предмета користувача разом із типом Polyvore, моделлю та її ревізією.

    Для підкатегорій, які не беруть участі в підборі образів, вектор не зберігається (DigitizationUnavailable).
    Викликається після збереження предмета та після зміни його фото. Повертає ItemEmbedding.
    """
    from .models import SOURCE_DJANGO, ItemEmbedding
    from .services.items import polyvore_type_for
    encoder = get_encoder()
    image, variant = prepare_item_image(item)
    try:
        vector = encoder.encode([image])[0]
    except MemoryError as exc:
        raise DigitizationFailed("Недостатньо пам'яті для обчислення вектора FashionCLIP.", str(exc))
    ptype = polyvore_type_for(item)
    if ptype is None:
        raise DigitizationUnavailable("Підкатегорія предмета не бере участі в підборі образів.")
    embedding, _ = ItemEmbedding.objects.update_or_create(item=item, defaults={
        "repo_id": encoder.repo_id, "revision": encoder.revision, "vector": ItemEmbedding.pack(vector),
        "polyvore_type": ptype, "source": SOURCE_DJANGO, "image_variant": variant})
    return embedding
