"""Місце звернення до Gemini API (бібліотека google-genai).

Повтори на рівні SDK вимкнено (HttpRetryOptions(attempts=1)). Помилки розділено на два види:
- GenaiFailed: результат відомий - сервіс повернув помилку API (повідомлення за кодом), відповів без зображення
  чи тексту або бібліотеку google-genai не встановлено (тоді запит не надсилався). Відповідь без зображення
  може бути оплачена;
- GenaiUnknown: будь-який інший виняток під час запиту (тайм-аут, обрив зв'язку тощо) - невідомо, чи запит
  виконано й оплачено.
"""
from __future__ import annotations

from dataclasses import dataclass


class GenaiFailed(Exception):
    """Відомий результат без зображення чи тексту: помилка API, відповідь без очікуваного вмісту або відсутня
    бібліотека google-genai."""


class GenaiUnknown(Exception):
    """Результат невідомий: виняток під час запиту (тайм-аут, обрив зв'язку тощо)."""


@dataclass
class GenResult:
    image: bytes
    mime_type: str
    input_tokens: int | None = None
    output_tokens: int | None = None


def generate(*, api_key: str, model: str, collage_png: bytes, prompt: str, aspect_ratio: str,
             timeout_s: int) -> GenResult:
    """Один запит: колаж + текст -> перше зображення з відповіді."""
    try:
        from google import genai
        from google.genai import errors, types
    except ImportError as exc:                        # бібліотеку не встановлено - запит не надсилався
        raise GenaiFailed("Не встановлено бібліотеку google-genai (див. requirements-genai.txt).") from exc

    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(
        timeout=timeout_s * 1000, retry_options=types.HttpRetryOptions(attempts=1)))
    try:
        response = client.models.generate_content(
            model=model,
            contents=[types.Part.from_bytes(data=collage_png, mime_type="image/png"), prompt],
            config=types.GenerateContentConfig(response_modalities=["IMAGE"],
                                               image_config=types.ImageConfig(aspect_ratio=aspect_ratio)),
        )
    except errors.APIError as exc:
        code = getattr(exc, "code", None)
        message = {400: "Запит відхилено сервісом (некоректні дані або модель не підтримує параметри).",
                   401: "Ключ API недійсний.",
                   402: "На рахунку Gemini API (prepay) закінчилися кошти: поповніть баланс у Google AI Studio.", 403: "Немає доступу: перевірте ключ і оплату (billing) у Google AI Studio.",
                   404: "Модель не знайдено: перевірте GENAI_MODEL у .env.",
                   429: "Вичерпано ліміт або кошти на рахунку Gemini API."}.get(code)
        raise GenaiFailed(message or f"Сервіс Gemini повернув помилку {code}.") from exc
    except Exception as exc:                          # noqa: BLE001 - тайм-аут, обрив зв'язку тощо
        raise GenaiUnknown("Немає відповіді від сервісу (тайм-аут або обрив зв'язку): невідомо, чи запит "
                           "виконано.") from exc
    for candidate in response.candidates or []:
        for part in (candidate.content.parts if candidate.content else None) or []:
            data = getattr(part, "inline_data", None)
            if data is not None and data.data:
                usage = response.usage_metadata
                return GenResult(data.data, data.mime_type or "image/png",
                                 getattr(usage, "prompt_token_count", None) if usage else None,
                                 getattr(usage, "candidates_token_count", None) if usage else None)
    raise GenaiFailed("Сервіс відповів без зображення (можливо, запит заблоковано правилами безпеки).")


@dataclass
class EvalResult:
    text: str                       # JSON-відповідь моделі (рядок)
    input_tokens: int | None = None
    output_tokens: int | None = None    # відповідь + роздуми (обидва оплачуються як вихідні)


def evaluate(*, api_key: str, model: str, collage_png: bytes, system: str, prompt: str, schema: dict,
             thinking_level: str, media_resolution: str, timeout_s: int) -> EvalResult:
    """Один запит: колаж + текст -> JSON за схемою. Без автоматичних повторів; класифікація помилок - як у generate."""
    try:
        from google import genai
        from google.genai import errors, types
    except ImportError as exc:
        raise GenaiFailed("Не встановлено бібліотеку google-genai (див. requirements-genai.txt).") from exc

    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(
        timeout=timeout_s * 1000, retry_options=types.HttpRetryOptions(attempts=1)))
    resolution = {"low": types.MediaResolution.MEDIA_RESOLUTION_LOW,
                  "medium": types.MediaResolution.MEDIA_RESOLUTION_MEDIUM,
                  "high": types.MediaResolution.MEDIA_RESOLUTION_HIGH}[media_resolution]
    try:
        response = client.models.generate_content(
            model=model,
            contents=[types.Part.from_bytes(data=collage_png, mime_type="image/png"), prompt],
            config=types.GenerateContentConfig(
                system_instruction=system, response_mime_type="application/json", response_json_schema=schema,
                thinking_config=types.ThinkingConfig(thinking_level=thinking_level), media_resolution=resolution),
        )
    except errors.APIError as exc:
        code = getattr(exc, "code", None)
        message = {400: "Запит відхилено сервісом (некоректні дані або модель не підтримує параметри).",
                   401: "Ключ API недійсний.",
                   402: "На рахунку Gemini API (prepay) закінчилися кошти.",
                   403: "Немає доступу: перевірте ключ і оплату (billing) у Google AI Studio.",
                   404: "Модель не знайдено: перевірте GENAI_EVAL_MODEL у .env.",
                   429: "Вичерпано ліміт або кошти на рахунку Gemini API."}.get(code)
        raise GenaiFailed(message or f"Сервіс Gemini повернув помилку {code}.") from exc
    except Exception as exc:                          # noqa: BLE001
        raise GenaiUnknown("Немає відповіді від сервісу (тайм-аут або обрив зв'язку): невідомо, чи запит "
                           "виконано.") from exc
    text = getattr(response, "text", None)
    if not text:
        raise GenaiFailed("Сервіс відповів без тексту (можливо, запит заблоковано правилами безпеки).")
    usage = response.usage_metadata
    out = None
    if usage is not None:
        parts = [getattr(usage, "candidates_token_count", None), getattr(usage, "thoughts_token_count", None)]
        out = sum(p for p in parts if p) if any(parts) else None
    return EvalResult(text, getattr(usage, "prompt_token_count", None) if usage else None, out)
