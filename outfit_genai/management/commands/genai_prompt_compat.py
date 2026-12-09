"""Перевірка сумісності версій запитів генеративної візуалізації.

Визначає кількість готових зображень сумісних версій (COMPATIBLE_PROMPT_VERSIONS),
доступних для повторного використання без звернення до Gemini.

Ключ кешування відтворюється через services.prepare за поточними фотографіями та
характеристиками речей і порівнюється зі збереженим cache_key.
Записи без збереженого складу образу або з іншою моделлю не відтворюються.

Команда не змінює дані. Для PostgreSQL використовується транзакція лише для читання.

Приклади запуску:
    python manage.py genai_prompt_compat
    python manage.py genai_prompt_compat --email user@example.com --details
"""
from collections import Counter

from django.core.management.base import BaseCommand
from django.db import connection, transaction

from outfit_genai import conf, services
from outfit_genai.models import STATUS_DONE, GeneratedOutfitImage


class Command(BaseCommand):
    help = "Перевірка сумісності ключів кешування зображень v2 без зміни даних і звернень до Gemini."

    def add_arguments(self, parser):
        parser.add_argument("--email", help="лише профіль із цією поштою")
        parser.add_argument("--details", action="store_true", help="рядок для кожного зображення, що не збіглося")

    def handle(self, *args, email=None, details=False, **options):
        rows = GeneratedOutfitImage.objects.filter(status=STATUS_DONE).exclude(image="").select_related("profile")
        if email:
            rows = rows.filter(profile__user__email__iexact=email)
        versions = Counter(rows.values_list("prompt_version", flat=True))
        self.stdout.write(f"Поточна версія запиту: {conf.PROMPT_VERSION}; сумісні: "
                          f"{', '.join(conf.COMPATIBLE_PROMPT_VERSIONS) or 'немає'}; модель: {conf.model()}")
        self.stdout.write("Готових зображень за версіями: " +
                          (", ".join(f"{v}: {n}" for v, n in sorted(versions.items())) or "немає"))
        matched, reasons = 0, Counter()
        legacy = rows.filter(prompt_version__in=conf.COMPATIBLE_PROMPT_VERSIONS).order_by("pk")
        with transaction.atomic():
            if connection.vendor == "postgresql":
                with connection.cursor() as cur:
                    cur.execute("SET TRANSACTION READ ONLY")
            for row in legacy:
                reason = ""
                pairs = [[x.get("pk"), x.get("role")] for x in (row.items or [])]
                if not pairs:
                    reason = "немає знімка складу"
                elif row.model != conf.model():
                    reason = f"інша модель ({row.model})"
                else:
                    try:
                        prep = services.prepare(row.profile, {"items": pairs})
                    except services.GenaiError as exc:
                        reason = f"комплект не відтворюється: {exc}"
                    else:
                        if row.cache_key in prep.legacy_keys:
                            matched += 1
                            continue
                        reason = "ключ не збігся (змінено фото, назву чи колір речі або групу аксесуара)"
                reasons[reason.split(":")[0]] += 1
                if details:
                    self.stdout.write(f"  запис {row.pk} (профіль {row.profile_id}): {reason}")
        total = legacy.count()
        self.stdout.write(f"Зображень сумісних версій: {total}; знаходяться за відтвореним ключем: {matched}; "
                          f"не знаходяться: {total - matched}")
        for reason, n in reasons.most_common():
            self.stdout.write(f"  {reason}: {n}")
        if total and matched == total:
            self.stdout.write(self.style.SUCCESS("Усі готові зображення v2 буде показано без нових запитів."))
        self.stdout.write("Записи не змінювалися; до Gemini звернень не було.")
