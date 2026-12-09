"""Автоматичне визначення основного кольору речей явно вказаного профілю.

Наявний метод застосунку: маска предмета (альфа-канал фото без фону) -> CIELAB -> k-середніх -> найближчий колір
палітри (довідник COLOR). Якщо фото без фону вже є, U²-Net повторно не запускається; інакше маска отримується
в пам'яті без збереження файлу.
- Обробляються лише речі з невизначеним кольором; з --refresh-auto також раніше автоматично визначені.
- Кольори, підтверджені користувачем (color_source = user), не змінюються: їх виключає і вибірка, і саме оновлення.
- Результат записується з color_source = auto; невдалі визначення лишаються невідомими з причиною у звіті.
Змінює базу (колір речі), якщо не задано --dry-run; файли не створюються. --limit обмежує кількість речей.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from PIL import Image

from outfits.management.demo import demo_profile
from wardrobe.digitization import background, color, config
from wardrobe.digitization.errors import DigitizationFailed, DigitizationUnavailable
from wardrobe.digitization.service import color_palette
from wardrobe.models import COLOR_SOURCE_AUTO, COLOR_SOURCE_USER, Color, Item


class Command(BaseCommand):
    help = "Визначає основний колір речей профілю наявним методом застосунку."

    def add_arguments(self, parser):
        parser.add_argument("--email", required=True)
        parser.add_argument("--limit", type=int, default=None)
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--refresh-auto", action="store_true", help="перевизначити й автоматично визначені кольори")

    def handle(self, *args, email, limit, dry_run, refresh_auto, **options):
        profile = demo_profile(email)
        palette = color_palette()
        if not palette:
            raise CommandError("Для кольорів палітри не задано CIELAB. Виконайте load_color_lab_reference.")
        cond = Q(color__isnull=True)
        if refresh_auto:
            cond |= Q(color_source=COLOR_SOURCE_AUTO)
        qs = Item.objects.filter(profile=profile).filter(cond).exclude(
            Q(color__isnull=False) & Q(color_source=COLOR_SOURCE_USER)).order_by("pk")
        items = list(qs[:limit] if limit else qs)
        self.stdout.write(f"Без визначеного кольору: {qs.count()}; буде оброблено зараз: {len(items)}.")
        names = dict(Color.objects.values_list("pk", "name"))
        done, unknown, counts = 0, [], {}
        for item in items:
            try:
                if item.processed_image:
                    with item.processed_image.open("rb") as f:
                        rgba = Image.open(f).convert("RGBA")
                        rgba.load()
                else:
                    with item.original_image.open("rb") as f:
                        image = Image.open(f)
                        image.load()
                    rgba = background.remove_background(image)
            except DigitizationUnavailable as exc:
                raise CommandError(exc.user_message)
            except (DigitizationFailed, OSError) as exc:
                unknown.append(f"{item.pk}: фон не вдалося видалити ({getattr(exc, 'user_message', exc)})")
                continue
            res = color.dominant_color(rgba, palette, config.color_clusters(), config.color_metric())
            if not res.reliable:
                unknown.append(f"{item.pk}: {res.message}")
                continue
            color_id = res.ranked_color_ids[0]
            counts[names[color_id]] = counts.get(names[color_id], 0) + 1
            if not dry_run:
                Item.objects.filter(pk=item.pk).exclude(color_source=COLOR_SOURCE_USER, color__isnull=False).update(
                    color_id=color_id, color_source=COLOR_SOURCE_AUTO)
            done += 1
        self.stdout.write(("Було б визначено" if dry_run else "Визначено") + f": {done}; лишилось невідомими: {len(unknown)}.")
        if counts:
            self.stdout.write("Кольори: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
        for line in unknown[:20]:
            self.stdout.write("  " + line)
        if dry_run:
            self.stdout.write(self.style.SUCCESS("--dry-run: у базі нічого не змінено."))
