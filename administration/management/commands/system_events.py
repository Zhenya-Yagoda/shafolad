"""Керування журналом системних подій.

    python manage.py system_events start
    python manage.py system_events start --restart
    python manage.py system_events status
    python manage.py system_events purge --days 365 [--dry-run]

start - запуск журналу за наявності SYSTEM_EVENT_HMAC_KEY. За незмінного ключа стан журналу
не змінюється, за нового ключа потрібен параметр --restart.

start --restart - початок нового періоду спостереження зі збереженням нового відбитка ключа.
Попередні події залишаються в БД, але не враховуються в поточному періоді спостереження.

status - стан журналу та кількість подій актуального періоду спостереження.

purge - ручне видалення подій SystemEvent, старших за N днів (N >= 1), з оновленням retained_from
за потреби. Окремого підтвердження немає. Параметр --dry-run виконує лише підрахунок подій.

Команди не виводять ключ HMAC, user_ref та дані облікових записів.
"""
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Count, Max, Min
from django.utils import timezone

from administration import journal
from administration.models import SystemEvent, SystemEventJournal


class Command(BaseCommand):
    help = "Журнал системних подій: start | status | purge."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)
        start = sub.add_parser("start", help="Почати спостереження з поточного моменту.")
        start.add_argument("--restart", action="store_true",
                           help="Новий початок спостереження з новим ключем (попередні події не порівнюються з новими).")
        sub.add_parser("status", help="Стан журналу і кількість подій.")
        purge = sub.add_parser("purge", help="Видалити події, старші за N днів.")
        purge.add_argument("--days", type=int, default=365)
        purge.add_argument("--dry-run", action="store_true", help="Лише показати кількість, нічого не видаляти.")

    def handle(self, *args, **opts):
        getattr(self, f"do_{opts['action']}")(opts)
        journal.reset_state()

    # ------------------------------------------------------------ start
    def do_start(self, opts):
        key = journal.hmac_key()
        if key is None:
            raise CommandError("SYSTEM_EVENT_HMAC_KEY не задано або коротший за 32 символи. Додайте ключ у .env.")
        fp = journal.key_fingerprint(key)
        with transaction.atomic():
            meta = SystemEventJournal.objects.select_for_update().filter(pk=1).first()
            if meta is not None and meta.key_fingerprint == fp:
                self.stdout.write(f"Журнал уже запущено: {timezone.localtime(meta.started_at):%d.%m.%Y %H:%M:%S}. "
                                  "Нічого не змінено.")
                return
            if meta is not None and not opts["restart"]:
                raise CommandError("Журнал запущено з іншим ключем. Поверніть попередній ключ SYSTEM_EVENT_HMAC_KEY "
                                   "або свідомо почніть нове спостереження: system_events start --restart.")
            now = timezone.now()
            if meta is None:
                SystemEventJournal.objects.create(pk=1, started_at=now, key_fingerprint=fp)
            else:
                meta.started_at, meta.key_fingerprint = now, fp
                meta.save(update_fields=["started_at", "key_fingerprint"])
        self.stdout.write(self.style.SUCCESS(
            f"Журнал запущено: {timezone.localtime(now):%d.%m.%Y %H:%M:%S}. Події записуються з цього моменту."))
        if meta is not None:
            self.stdout.write("Увага: події до цього моменту записано з іншим ключем; для метрик беріть лише події "
                              "після нового початку спостереження.")

    # ------------------------------------------------------------ status
    def do_status(self, opts):
        meta = SystemEventJournal.objects.filter(pk=1).first()
        key = journal.hmac_key()
        if meta is None:
            self.stdout.write("Журнал не запущено.")
        else:
            self.stdout.write(f"Початок спостереження: {timezone.localtime(meta.started_at):%d.%m.%Y %H:%M:%S}")
            if meta.retained_from:
                self.stdout.write(f"Події зберігаються з: {timezone.localtime(meta.retained_from):%d.%m.%Y %H:%M:%S}")
        if key is None:
            self.stdout.write("Ключ SYSTEM_EVENT_HMAC_KEY: не задано або закороткий - події не записуються.")
        elif meta is not None:
            same = meta.key_fingerprint == journal.key_fingerprint(key)
            self.stdout.write("Ключ SYSTEM_EVENT_HMAC_KEY: " + ("збігається з ключем запуску." if same else
                              "НЕ збігається з ключем запуску - події не записуються."))
        else:
            self.stdout.write("Ключ SYSTEM_EVENT_HMAC_KEY: задано.")
        total = SystemEvent.objects.count()
        observed, _ = journal.observed_events()
        span = observed.aggregate(n=Count("pk"), first=Min("occurred_at"), last=Max("occurred_at"))
        self.stdout.write(f"Подій у таблиці: {total}")
        self.stdout.write(f"Подій актуального періоду спостереження (поточний ключ, після початку): {span['n']}")
        if total != span["n"]:
            self.stdout.write(f"Поза періодом спостереження (інший ключ або раніше початку): {total - span['n']} - "
                              "у метрики не входять.")
        if span["n"]:
            self.stdout.write(f"Перша: {timezone.localtime(span['first']):%d.%m.%Y %H:%M}, "
                              f"остання: {timezone.localtime(span['last']):%d.%m.%Y %H:%M}")
            rows = (observed.values("action_type", "outcome", "requirements_met").annotate(n=Count("pk"))
                    .order_by("action_type", "outcome", "requirements_met"))
            for r in rows:
                full = {True: " вимоги: усі", False: " вимоги: не всі", None: ""}[r["requirements_met"]]
                self.stdout.write(f"  {r['action_type']:<22} {r['outcome'] or '-':<9} {r['n']}{full}")

    # ------------------------------------------------------------ purge
    def do_purge(self, opts):
        days = opts["days"]
        if days < 1:
            raise CommandError("--days має бути не менше 1.")
        cutoff = timezone.now() - timedelta(days=days)
        old = SystemEvent.objects.filter(occurred_at__lt=cutoff)
        count = old.count()
        if opts["dry_run"]:
            self.stdout.write(f"Буде видалено подій, старших за {days} дн.: {count}. Нічого не змінено (--dry-run).")
            return
        with transaction.atomic():
            deleted, _ = old.delete()
            meta = SystemEventJournal.objects.select_for_update().filter(pk=1).first()
            if meta is not None and meta.started_at < cutoff and (meta.retained_from is None or meta.retained_from < cutoff):
                meta.retained_from = cutoff
                meta.save(update_fields=["retained_from"])
        self.stdout.write(self.style.SUCCESS(f"Видалено подій, старших за {days} дн.: {deleted}. "
                                             "Інші таблиці не змінювалися."))
