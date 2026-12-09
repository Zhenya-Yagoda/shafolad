"""Фото без фону для показу речей демонстраційного профілю (U²-Net через rembg).

- Обробляються лише імпортовані речі (origin = polyvore_import) явно вказаного профілю.
- Початкове фото не змінюється; результат зберігається окремим PNG (processed_image).
- Речі, які вже мають фото без фону, пропускаються (сегментація повторно не запускається).
- Вектори FashionCLIP не змінюються: для імпортованих речей вони обчислені з початкового фото Polyvore,
  на яких навчено модель C, і початкове фото лишається тим самим.
Змінює базу й медіафайли (новий PNG і поле processed_image), якщо не задано --dry-run. --limit обмежує кількість
речей. Якщо засіб видалення фону недоступний, обробка зупиняється; окремі невдачі наприкінці дають CommandError.
"""
import io
import uuid

from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from PIL import Image

from outfits.management.demo import demo_profile
from wardrobe.digitization import background
from wardrobe.digitization.errors import DigitizationFailed, DigitizationUnavailable
from wardrobe.models import ORIGIN_POLYVORE, Item


class Command(BaseCommand):
    help = "Створює фото без фону для імпортованих речей демонстраційного профілю."

    def add_arguments(self, parser):
        parser.add_argument("--email", required=True)
        parser.add_argument("--limit", type=int, default=None)
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, email, limit, dry_run, **options):
        profile = demo_profile(email)
        qs = (Item.objects.filter(profile=profile, origin=ORIGIN_POLYVORE)
              .filter(Q(processed_image__isnull=True) | Q(processed_image="")).order_by("pk"))
        items = list(qs[:limit] if limit else qs)
        self.stdout.write(f"Без фото без фону: {qs.count()}; буде оброблено зараз: {len(items)}.")
        if dry_run:
            self.stdout.write(self.style.SUCCESS("--dry-run: нічого не змінено."))
            return
        ok, failed = 0, []
        for item in items:
            try:
                with item.original_image.open("rb") as f:
                    image = Image.open(f)
                    image.load()
                result = background.remove_background(image)
                buf = io.BytesIO()
                result.save(buf, format="PNG", optimize=True)
                item.processed_image.save(f"{uuid.uuid4().hex}.png", ContentFile(buf.getvalue()), save=False)
                item.save(update_fields=["processed_image", "updated_at"])
                ok += 1
            except DigitizationUnavailable as exc:
                raise CommandError(exc.user_message)
            except (DigitizationFailed, OSError) as exc:
                failed.append(f"{item.pk}: {getattr(exc, 'user_message', exc)}")
        self.stdout.write(f"Оброблено: {ok}; не вдалося: {len(failed)}.")
        for line in failed[:20]:
            self.stdout.write("  " + line)
        if failed:
            raise CommandError(f"Не вдалося обробити {len(failed)} фото (див. вище).")
