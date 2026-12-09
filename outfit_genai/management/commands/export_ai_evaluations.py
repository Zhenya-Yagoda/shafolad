"""Експорт пар оцінок користувача та Gemini у CSV без звернень до API.

Експортуються всі пари, включно з непорівнянними версіями оцінювання.
Параметр --email обмежує вибірку зазначеним користувачем.
Бали користувача відповідають моменту запиту до ШІ, model_c_logit є окремим показником для аналізу.
Перелік полів визначено в evaluation.EXPORT_FIELDS.

Приклад запуску:
    python manage.py export_ai_evaluations --email user@example.com --output ai_evaluations.csv
"""
import csv
import sys

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from outfit_genai.evaluation import EXPORT_FIELDS, export_rows


class Command(BaseCommand):
    help = "CSV пар оцінок користувача й Gemini (UTF-8 з BOM, роздільник ;) для аналізу."

    def add_arguments(self, parser):
        parser.add_argument("--email", help="лише цей користувач (без параметра - усі)")
        parser.add_argument("--output", help="файл CSV (без параметра - у консоль)")

    def handle(self, *args, **opts):
        profile = None
        if opts.get("email"):
            user = get_user_model().objects.filter(email__iexact=opts["email"]).first()
            if user is None:
                raise CommandError(f"Користувача {opts['email']} не знайдено.")
            profile = user.profile
        rows = list(export_rows(profile))
        out = open(opts["output"], "w", encoding="utf-8-sig", newline="") if opts.get("output") else sys.stdout
        try:
            writer = csv.DictWriter(out, fieldnames=EXPORT_FIELDS, delimiter=";")
            writer.writeheader()
            writer.writerows(rows)
        finally:
            if out is not sys.stdout:
                out.close()
        if opts.get("output"):
            self.stdout.write(f"Записано пар: {len(rows)} -> {opts['output']}")
