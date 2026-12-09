"""Визначення основного кольору предмета за пікселями маски.

1. Із зображення без фону (RGBA) відбираються пікселі предмета ω, непрозорість яких M(ω) ≥ τ_α = 200/255.
   Фон і напівпрозорі краї не аналізуються.
2. Якщо пікселів предмета менше 400 або вони займають менше 1 % зображення, маска вважається непридатною:
   автоматичний результат не пропонується, колір обирає користувач.
3. Для великих фото аналізується випадкова вибірка не більше 20 000 пікселів. Генератор випадкових чисел має
   фіксоване початкове значення, тому для того самого фото результат завжди однаковий.
4. Кольори переводяться з sRGB у CIELAB (освітлювач D65, стандартний спостерігач 2°). У CIELAB евклідова
   відстань між кольорами приблизно відповідає різниці, яку сприймає людина.
5. Пікселі групуються методом k-середніх (типово 3 кластери). Основним вважається центр найбільшого кластера
   l_dom: дрібні деталі й тіні потрапляють до інших кластерів.
6. Центр зіставляється з еталонними кольорами палітри C_Lab (кольори довідника з координатами CIELAB):
       ĉ = argmin_{c ∈ C_Lab} ‖l_dom − l_c‖₂,
   де l_c - еталонні координати кольору c. Повертається весь перелік кольорів палітри від найближчого.

Реалізація використовує лише numpy, без навчених моделей.
"""
from dataclasses import dataclass

import numpy as np

ALPHA_MIN = 200            # поріг τ_α зі шкали 0-255: пікселі з меншою непрозорістю не аналізуються
MIN_OBJECT_PIXELS = 400    # менше - маска не дозволяє достовірно виділити предмет
MIN_OBJECT_SHARE = 0.01    # частка зображення, яку має займати предмет
MAX_SAMPLES = 20000        # обмеження обчислень для великих фото
KMEANS_ITERATIONS = 25     # найбільша кількість ітерацій; зазвичай центри стабілізуються раніше

# Опорна біла точка D65 (CIE 1931, 2°)
_WHITE_D65 = np.array([0.95047, 1.0, 1.08883])
# Матриця переходу від лінійних значень sRGB до XYZ (стандарт sRGB, освітлювач D65)
_SRGB_TO_XYZ = np.array([
    [0.4124564, 0.3575761, 0.1804375],
    [0.2126729, 0.7151522, 0.0721750],
    [0.0193339, 0.1191920, 0.9503041],
])


def srgb_to_lab(rgb):
    """Перетворює масив кольорів sRGB (0..255) форми (..., 3) на координати CIELAB (L*, a*, b*).

    Послідовність: зняття гамма-корекції sRGB -> лінійні значення -> XYZ -> нормування на білу точку D65 ->
    нелінійна функція f(t) -> L* (світлота), a* (зелений - червоний), b* (синій - жовтий).
    """
    c = np.asarray(rgb, dtype=np.float64) / 255.0
    # Гамма-корекція sRGB: для темних значень лінійна ділянка, для решти - степенева функція.
    linear = np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)
    xyz = linear @ _SRGB_TO_XYZ.T
    t = xyz / _WHITE_D65
    # Функція f(t) CIELAB: кубічний корінь, а поблизу нуля - лінійна ділянка, щоб уникнути нескінченної похідної.
    delta = 6 / 29
    f = np.where(t > delta ** 3, np.cbrt(t), t / (3 * delta ** 2) + 4 / 29)
    L = 116 * f[..., 1] - 16
    a = 500 * (f[..., 0] - f[..., 1])
    b = 200 * (f[..., 1] - f[..., 2])
    return np.stack([L, a, b], axis=-1)


def hex_to_lab(hex_color):
    """Перетворює колір у записі #rrggbb на координати CIELAB."""
    h = hex_color.lstrip("#")
    rgb = [int(h[i:i + 2], 16) for i in (0, 2, 4)]
    return tuple(float(v) for v in srgb_to_lab(np.array(rgb)))


def kmeans(points, k, seed=0, iterations=KMEANS_ITERATIONS):
    """Кластеризація k-середніх з ініціалізацією k-means++; повертає (центри, мітки кластерів точок).

    k-means++: перший центр - випадкова точка, кожен наступний обирається з імовірністю, пропорційною квадрату
    відстані до найближчого вже вибраного центра; так центри розходяться по різних кольорах. Далі почергово:
    кожна точка відноситься до найближчого центра, центр переміщується в середнє своїх точок - доки центри не
    перестануть змінюватися або не вичерпаються ітерації. Порожній кластер зберігає попередній центр. Якщо всі
    точки однакові, центрів буде менше за k. seed робить результат відтворюваним.
    """
    rng = np.random.default_rng(seed)
    n = len(points)
    k = max(1, min(k, n))
    centers = [points[rng.integers(n)]]
    for _ in range(1, k):
        d2 = np.min(((points[:, None, :] - np.array(centers)[None]) ** 2).sum(-1), axis=1)
        total = d2.sum()
        if total == 0:
            break
        centers.append(points[rng.choice(n, p=d2 / total)])
    centers = np.array(centers)
    labels = np.zeros(n, dtype=int)
    for _ in range(iterations):
        dist = ((points[:, None, :] - centers[None]) ** 2).sum(-1)
        labels = dist.argmin(1)
        new = np.array([points[labels == j].mean(0) if np.any(labels == j) else centers[j]
                        for j in range(len(centers))])
        if np.allclose(new, centers):
            break
        centers = new
    return centers, labels


@dataclass
class ColorResult:
    """Результат визначення кольору; reliable=False - автоматичний результат не пропонується, причина в message."""

    reliable: bool
    dominant_lab: tuple = None
    ranked_color_ids: list = None   # найближчі кольори палітри, від найближчого
    object_share: float = 0.0
    message: str = ""


def distances(refs, center, metric="cie76"):
    """Відстані від центра кластера до еталонних кольорів палітри.

    cie76 - евклідова відстань у CIELAB (типово); ciede2000 - альтернатива лише для експериментального порівняння.
    """
    if metric == "ciede2000":
        from skimage.color import deltaE_ciede2000
        return deltaE_ciede2000(np.tile(center, (len(refs), 1)), refs)
    return np.linalg.norm(refs - center, axis=1)


def dominant_color(rgba_image, palette, clusters=3, metric="cie76"):
    """Визначає основний колір предмета на зображенні без фону.

    palette - список (color_id, (L, a, b)) кольорів з еталонними координатами; clusters - кількість кластерів
    k-середніх; metric - метрика відстані. Повертає ColorResult, у якому ranked_color_ids - усі кольори палітри
    від найближчого (форма пропонує перший і показує ще два як варіанти).
    """
    arr = np.asarray(rgba_image.convert("RGBA"))
    alpha = arr[..., 3]
    mask = alpha >= ALPHA_MIN
    count = int(mask.sum())
    share = count / mask.size
    if count < MIN_OBJECT_PIXELS or share < MIN_OBJECT_SHARE:
        return ColorResult(False, object_share=share,
                           message="Маска не дозволяє достовірно виділити предмет. Оберіть колір вручну.")
    if not palette:
        return ColorResult(False, object_share=share,
                           message="Для кольорів палітри не задано координати CIELAB. Оберіть колір вручну.")
    pixels = arr[..., :3][mask].astype(np.float64)
    if len(pixels) > MAX_SAMPLES:                       # вибірка з фіксованим seed - результат відтворюваний
        idx = np.random.default_rng(0).choice(len(pixels), MAX_SAMPLES, replace=False)
        pixels = pixels[idx]
    lab = srgb_to_lab(pixels)
    centers, labels = kmeans(lab, clusters)
    largest = np.bincount(labels, minlength=len(centers)).argmax()      # найбільший кластер - основний колір
    center = centers[largest]
    ids = np.array([cid for cid, _ in palette])
    refs = np.array([ref for _, ref in palette], dtype=np.float64)
    order = np.argsort(distances(refs, center, metric))
    return ColorResult(True, tuple(float(v) for v in center), [int(i) for i in ids[order]], share)
