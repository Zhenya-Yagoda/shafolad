"""Винятки оцифрування.

user_message - зрозумілий користувачеві текст для форми, технічні подробиці - у тексті самого винятку (для журналу).
В обох випадках ручне додавання предмета лишається доступним.
"""


class DigitizationUnavailable(Exception):
    """Модель або бібліотека недоступна (не встановлено, не завантажено ваги)."""

    def __init__(self, user_message, technical=""):
        super().__init__(technical or user_message)
        self.user_message = user_message


class DigitizationFailed(Exception):
    """Модель запущено, але обробка цього зображення не вдалася."""

    def __init__(self, user_message, technical=""):
        super().__init__(technical or user_message)
        self.user_message = user_message
