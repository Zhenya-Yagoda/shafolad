"""Тести блоку «Погодні налаштування» на сторінці «Параметри».

Перевіряються згорнутий показ, одне поле на параметр, серверна обробка форми, збереження лише відмінностей від
запропонованих значень, неактивні раніше збережені значення, відновлення запропонованих значень і незалежність
від основної форми параметрів.
"""
import re

from django.urls import reverse

from outfits.services import weather_settings as ws
from wardrobe.models import Color, ProfileColor
from wardrobe.tests import WardrobeTestBase

URL = reverse("wardrobe:profile_parameters")


# Адреси, на які сторінка переспрямовує після збереження й відновлення погодних налаштувань.
SAVED = URL + "?weather=saved"
RESTORED = URL + "?weather=restored"


def post_data(action="save", filled=True, **values):
    """Як надсилає браузер: усі поля заповнені чинними (запропонованими) значеннями, змінено лише передані."""
    data = {"weather_action": action}
    for p in ws.PARAMS:
        data[f"w_{p.key}"] = ws.format_value(ws.system_values()[p.key]) if filled else ""
    data.update({f"w_{k}": v for k, v in values.items()})
    return data


class WeatherBlockTests(WardrobeTestBase):
    """Погодні налаштування власного профілю; користувач увійшов у систему перед кожним тестом."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def settings(self, user=None):
        """Збережене в БД значення weather_settings профілю."""
        profile = (user or self.owner).profile
        profile.refresh_from_db()
        return profile.weather_settings

    def test_anonymous_redirected(self):
        self.client.logout()
        response = self.client.post(URL, post_data(shoes_cold="12"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("accounts:login"), response["Location"])
        self.assertEqual(self.settings(), {})

    def test_page_shows_collapsed_block_before_colors(self):
        html = self.client.get(URL).content.decode()
        self.assertLess(html.index("Погодні налаштування"), html.index(">Кольори<"))
        self.assertIn('<details class="sl-weather-block">', html)              # згорнуто для незміненого профілю
        self.assertIn("Використовуються запропоновані значення", html)
        self.assertIn("Змініть лише ті значення, які не відповідають вашим потребам. Решту параметрів система "
                      "застосує автоматично.", html)
        self.assertEqual(html.count('class="sl-weather-group"'), 4)
        self.assertEqual(len(re.findall(r'name="w_[a-z_]+"', html)), 23)
        self.assertNotIn('name="mode"', html)                                   # перемикача режимів немає
        for text in ("Найнижча температура за вибраний період", "Найвища температура за вибраний період",
                     "Кількість опадів за вибраний період", "утепленням «середній»", 'value="15"'):
            self.assertIn(text, html)
        self.assertEqual(html.count('data-weather-suggested hidden'), 23)       # без змін рядки «Запропоновано» сховані
        self.assertNotIn("Повернути всі запропоновані значення", html)
        self.assertEqual(len(re.findall(r'<button[^>]*type="button"[^>]*data-weather-reset', html)), 23)
        # Перевірка відсутності внутрішніх назв параметрів у HTML-коді сторінки.
        low = html.lower()
        for word in ("cold_limit", "class_cuts", "t_low", "t_high", "hot_limit"):
            self.assertNotIn(word, low)

        # Перевірка наявності форми погодних налаштувань.
        self.assertIn('id="sl-weather-form"', html)
        self.assertIn('form="sl-weather-form"', html)

    def test_save_only_differences_and_reopen(self):
        response = self.client.post(URL, post_data(shoes_cold="12,5", class_cold=" 8 "))
        self.assertRedirects(response, SAVED, fetch_redirect_response=False)
        self.assertEqual(self.settings(), {"version": 1, "mode": "custom", "values": {"shoes_cold": 12.5, "class_cold": 8.0}})
        html = self.client.get(SAVED).content.decode()
        self.assertIn('<details class="sl-weather-block" open>', html)
        self.assertIn('role="status" data-weather-notice', html)                 # повідомлення в самому блоці
        self.assertIn("Погодні налаштування збережено.", html)
        self.assertLess(html.index("Погодні налаштування збережено."), html.index('value="save"'))
        self.assertEqual(html.count("Погодні налаштування збережено."), 1)       # без дубля вгорі сторінки
        self.assertIn("Змінено 2 параметри", html)
        self.assertIn('value="12,5"', html)                      # повторний показ у тому самому форматі
        self.assertIn("Запропоновано: 15 °C", html)
        self.assertEqual(html.count('data-weather-suggested hidden'), 21)
        self.assertIn("Повернути всі запропоновані значення", html)
        self.assertIn('<details class="sl-weather-block">', self.client.get(URL).content.decode())

    def test_empty_fields_and_suggested_equal_values_are_not_stored(self):
        self.client.post(URL, post_data(shoes_cold="12"))
        self.client.post(URL, post_data(filled=False))                    # порожні поля - запропоновані значення
        self.assertEqual(self.settings(), {"version": 1, "mode": "system", "values": {}})
        self.client.post(URL, post_data(shoes_cold="12"))
        self.client.post(URL, post_data(shoes_cold="15,0"))               # повернуто до запропонованого
        self.assertEqual(self.settings(), {"version": 1, "mode": "system", "values": {}})

    def test_invalid_values_keep_input_and_change_nothing(self):
        self.client.post(URL, post_data(shoes_cold="12"))
        before = self.settings()
        response = self.client.post(URL, post_data(class_cold="30", rain_mm="abc", shoes_cold="13,25"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Налаштування не збережено", html)
        self.assertIn('<details class="sl-weather-block" open>', html)         # помилки видно одразу
        for value in ('value="30"', 'value="abc"', 'value="13,25"'):
            self.assertIn(value, html)                           # введене не втрачається
        self.assertIn("Введіть число", html)
        self.assertIn("не більше одного знака після коми", html)
        self.assertEqual(self.settings(), before)               # атомарно: нічого не записано
        response = self.client.post(URL, post_data(class_warm="9"))     # узгодженість меж
        self.assertContains(response, "Межа холоду має бути нижчою за межу тепла.")
        self.assertEqual(self.settings(), before)

    def test_inactive_values_warning_and_restore(self):
        profile = self.owner.profile
        # Збережено власні значення, але режим «запропоновані»: вони не діють, і сторінка про це попереджає.
        profile.weather_settings = {"version": 1, "mode": "system", "values": {"shoes_cold": 12.0, "warmer_outer": 9}}
        profile.save(update_fields=["weather_settings"])
        html = self.client.get(URL).content.decode()
        self.assertIn("Раніше збережені власні значення зараз не застосовуються.", html)
        self.assertIn('name="w_shoes_cold" value="15"', html)                  # поле показує те, що діє
        self.assertIs(ws.rules_for(self.owner.profile), ws.rules_for(None))
        response = self.client.post(URL, {"weather_action": "restore"})
        self.assertRedirects(response, RESTORED, fetch_redirect_response=False)
        self.assertEqual(self.settings(), {"version": 1, "mode": "system", "values": {}})
        self.assertNotIn("Раніше збережені", self.client.get(URL).content.decode())

    def test_legacy_custom_values_with_retired_keys(self):
        profile = self.owner.profile
        # Збережені раніше значення містять ключі параметрів, які тепер лише системні: вони ігноруються,
        # а під час наступного збереження лишається тільки справжня відмінність.
        profile.weather_settings = {"version": 1, "mode": "custom",
                                    "values": {**ws.system_values(), "class_cold": 8, "warmer_outer": 9,
                                               "umbrella_probability": 40}}
        profile.save(update_fields=["weather_settings"])
        html = self.client.get(URL).content.decode()
        self.assertIn("Змінено 1 параметр", html)
        self.assertIn('name="w_class_cold" value="8"', html)
        self.client.post(URL, post_data(class_cold="8"))
        self.assertEqual(self.settings(), {"version": 1, "mode": "custom", "values": {"class_cold": 8.0}})

    def test_shoe_limits_table_and_notes(self):
        html = self.client.get(URL).content.decode()
        self.assertEqual(html.count('class="sl-weather-limits"'), 1)                    # лише в «Одяг і взуття»
        self.assertIn("Температурні межі взуття за утепленням", html)
        self.assertIn("Лише температурна придатність надворі й у дорозі", html)
        self.assertIn("інші правила підбору (сезон, формальність, опади) діють окремо", html)
        self.assertIn("Таблиця оновлюється після збереження налаштувань.", html)
        self.assertIn("немає допустимого температурного діапазону", html)
        self.assertNotIn("не пропонуються</", html)
        self.assertIn("мін.: від 0 °C до 10 °C", html)
        self.assertIn("«Холодно, потрібен верхній одяг» (10 °C)", html)
        low = html.index(">Найнижча температура за вибраний період<", html.index("Одяг і взуття"))
        self.assertLess(html.index('name="w_jacket_hot"'), html.index('name="w_shorts_cold"'))   # куртка перша
        self.assertLess(low, html.index('name="w_jacket_hot"'))
        self.assertNotIn("куртку не пропонують", html)
        self.assertEqual(html.count(">Найнижча температура за вибраний період<"), 3)   # загальні, одяг, аксесуари
        for gone in ("У ролі верху", "Верхнім одягом", "евристич", "стандартн", "нормативн"):
            self.assertNotIn(gone, html)
        self.assertIn("верх, низ, суцільний одяг і взуття з утепленням «теплий»", html)
        for word in ("T_low", "T_high", "w_min", "w_max"):
            self.assertNotIn(word, html)

    def test_shoe_limits_follow_saved_values_only(self):
        self.client.post(URL, post_data(sneakers_cold="-20"))
        html = self.client.get(URL).content.decode()
        self.assertIn("мін.: від -20 °C до 10 °C", html)
        response = self.client.post(URL, post_data(sneakers_cold="-30", class_cold="40"))      # помилка: не збережено
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('value="-30"', html)                                                  # введене не втрачається
        self.assertIn("мін.: від -20 °C до 10 °C", html)                                    # таблиця - за збереженим
        self.assertNotIn("мін.: від -30 °C", html)

    def test_only_own_profile_and_allowed_keys(self):
        # Спроба передати чужий профіль, невідомі поля й режим: сервер їх ігнорує, змінюється лише власний профіль.
        response = self.client.post(URL, {**post_data(shoes_cold="12"), "profile": self.other.pk,
                                          "user": self.other.pk, "w_unknown": "5", "values": "x"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.settings(), {"version": 1, "mode": "custom", "values": {"shoes_cold": 12.0}})
        self.assertEqual(self.settings(self.other), {})
        self.assertEqual(self.client.post(URL, {"weather_action": "other"}).status_code, 400)
        self.client.post(URL, {**post_data(class_cold="8"), "mode": "system"})          # поле режиму ігнорується
        self.assertEqual(self.settings()["values"], {"class_cold": 8.0})
        self.assertEqual(self.settings(self.other), {})

    def test_forms_are_independent(self):
        # Збереження основної форми не змінює погодних налаштувань, і навпаки.
        red = Color.objects.get(name="Червоний")
        self.client.post(URL, {"base_location_name": "", "preferred_colors": [red.pk]})
        self.client.post(URL, post_data(shoes_cold="12"))
        self.assertEqual(ProfileColor.objects.filter(profile=self.owner.profile).count(), 1)
        self.client.post(URL, {"base_location_name": "", "preferred_colors": []})
        self.assertEqual(self.settings()["values"], {"shoes_cold": 12.0})

    def test_invalid_stored_json_page_still_opens(self):
        profile = self.owner.profile
        # Пошкоджені збережені дані (невідома версія, нечислове значення) не застосовуються й не ламають сторінку.
        profile.weather_settings = {"version": 7, "mode": "custom", "values": {"shoes_cold": "x"}}
        profile.save(update_fields=["weather_settings"])
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('name="w_shoes_cold" value="15"', html)                  # некоректне не застосовано
        self.assertNotIn('value="x"', html)
        profile.weather_settings = {"version": 1, "mode": "custom", "values": {"class_cold": 10 ** 400}}
        profile.save(update_fields=["weather_settings"])
        html = self.client.get(URL).content.decode()                           # велике число не ламає сторінку
        self.assertIn('name="w_class_cold" value="10"', html)
        self.assertNotIn("0000000000", html)
