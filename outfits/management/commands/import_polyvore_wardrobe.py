"""Імпорт імітаційного гардероба Polyvore у профіль окремого облікового запису.

Джерело - дані, підготовлені скриптом tools/export_polyvore_wardrobe.py:
images/, vectors.npz, manifest.csv, model_state.json.

Особливості імпорту:
- фотографії копіюються без перекодування для збереження відповідності обчисленим векторам;
- використовуються готові вектори (research_export) за збігу ревізій FashionCLIP;
- відсутні в Polyvore характеристики (колір, сезони, формальність, утеплення) не заповнюються.
  Предмети позначаються origin = polyvore_import, а під час підбору використовуються типові
  значення характеристик підкатегорій;
- повторний імпорт предметів з однаковим item_id Polyvore не здійснюється;
- дані інших користувачів не змінюються.

Команда створює предмети гардероба, вектори, зовнішні ідентифікатори та копії фотографій.
За наявності --create-user також створюється обліковий запис.

Перед імпортом перевіряються всі рядки маніфесту. Параметр --dry-run виконує лише перевірку
без імпорту даних. Записи створюються в одній транзакції, у разі її переривання збережені
файли фотографій видаляються.
"""
from __future__ import annotations

import csv
import getpass
import io
import json
from pathlib import Path

import numpy as np
from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email
from django.db import transaction
from PIL import Image

from accounts.models import ROLE_USER, Profile, User
from outfits.models import SOURCE_RESEARCH, ExternalItemRef, ItemEmbedding
from outfits.services.engine import get_rules
from wardrobe.digitization import config as digit_config
from wardrobe.models import ORIGIN_POLYVORE, STATUS_AVAILABLE, Item, Subcategory

DEFAULT_SOURCE = Path(settings.BASE_DIR) / "data_import" / "polyvore_wardrobe"
DEFAULT_EMAIL = "polyvore@shafolad.local"
SOURCE = "polyvore"
MAX_IMAGE_BYTES = 10 * 1024 * 1024


class Command(BaseCommand):
    help = "Імпортує імітаційний гардероб Polyvore (фото й готові вектори) в окремий профіль."

    def add_arguments(self, parser):
        parser.add_argument("--source", default=str(DEFAULT_SOURCE), help="папка експорту")
        parser.add_argument("--email", default=DEFAULT_EMAIL, help="обліковий запис для гардероба")
        parser.add_argument("--create-user", action="store_true",
                            help="створити обліковий запис, якщо його немає (пароль запитується)")
        parser.add_argument("--dry-run", action="store_true", help="лише перевірити, нічого не записувати")

    def handle(self, *args, source, email, create_user, dry_run, **options):
        folder = Path(source)
        for name in ("manifest.csv", "vectors.npz", "model_state.json", "images"):
            if not (folder / name).exists():
                raise CommandError(f"У папці {folder} немає {name}. Спочатку виконайте експорт і копіювання.")
        email = User.objects.normalize_email(email.strip())
        try:
            validate_email(email)
        except ValidationError:
            raise CommandError(f"Адреса «{email}» не відповідає правилам облікових записів.")

        state = json.loads((folder / "model_state.json").read_text(encoding="utf-8"))
        revision = digit_config.fashionclip_revision()
        if state.get("revision") != revision or state.get("repo_id") != digit_config.fashionclip_model():
            raise CommandError(f"Вектори обчислено для {state.get('repo_id')}@{state.get('revision')}, "
                               f"а застосунок використовує {digit_config.fashionclip_model()}@{revision}.")

        with np.load(folder / "vectors.npz", allow_pickle=False) as data:
            vectors = {i: np.asarray(v, dtype=np.float32) for i, v in zip(data["ids"].tolist(), data["vec"])}
        with open(folder / "manifest.csv", encoding="utf-8-sig", newline="") as f:
            rows = [{k.strip(): (v or "").strip() for k, v in r.items()} for r in csv.DictReader(f, delimiter=";")]

        rules = get_rules()
        subcategories = {s.name: s for s in Subcategory.objects.all()}
        problems, plan = [], []
        for r in rows:
            spec = rules.roles.get(r["code"])
            if spec is None:
                problems.append(f"{r['item_id']}: код «{r['code']}» відсутній у таблиці ролей модуля")
                continue
            sub = subcategories.get(spec.name)
            if sub is None:
                problems.append(f"{r['item_id']}: у Django немає підкатегорії «{spec.name}»")
                continue
            vec = vectors.get(r["item_id"])
            if vec is None or vec.shape != (512,) or not np.all(np.isfinite(vec)):
                problems.append(f"{r['item_id']}: немає коректного вектора")
                continue
            norm = float(np.linalg.norm(vec))
            if not 0.98 <= norm <= 1.02:
                problems.append(f"{r['item_id']}: вектор не нормований (довжина {norm:.3f})")
                continue
            image = folder / "images" / r["image_file"] if r["image_file"] else None
            if image is None or not image.is_file():
                problems.append(f"{r['item_id']}: немає фото")
                continue
            if not r["polyvore_type"]:
                problems.append(f"{r['item_id']}: немає типу Polyvore")
                continue
            plan.append((r, sub, vec, image))

        user = User.objects.filter(email__iexact=email).first()
        if user is not None and user.role != ROLE_USER:
            raise CommandError(f"Обліковий запис {email} має роль «{user.role}»: гардероб можливий лише для ролі «користувач».")
        existing = set()
        profile = Profile.objects.filter(user=user).first() if user is not None else None
        if user is not None and profile is None:
            raise CommandError(f"Обліковий запис {email} не має профілю.")
        if profile is not None:
            # Повторний імпорт визначається за профілем (а не за обліковим записом).
            existing = set(ExternalItemRef.objects.filter(profile_id=profile.pk, source=SOURCE)
                           .values_list("external_id", flat=True))
        todo = [p for p in plan if p[0]["item_id"] not in existing]

        self.stdout.write(f"Рядків у маніфесті: {len(rows)}; готові до імпорту: {len(plan)}; "
                          f"уже імпортовано раніше: {len(plan) - len(todo)}; буде додано: {len(todo)}.")
        if problems:
            self.stdout.write(self.style.WARNING(f"Проблемних рядків: {len(problems)}"))
            for line in problems[:20]:
                self.stdout.write("  " + line)
        counts = {}
        for _, sub, _, _ in todo:
            counts[sub.name] = counts.get(sub.name, 0) + 1
        if counts:
            self.stdout.write("За підкатегоріями: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
        if user is None:
            self.stdout.write(f"Обліковий запис {email} ще не існує" + ("; буде створено." if create_user else "."))
        if dry_run:
            if problems:
                raise CommandError(f"Перевірку завершено (--dry-run) з проблемами: {len(problems)}. У базі нічого не змінено.")
            self.stdout.write(self.style.SUCCESS("Перевірку завершено (--dry-run): у базі нічого не змінено."))
            return
        if problems:
            raise CommandError(f"Імпорт не виконано: проблемних рядків {len(problems)}. Виправте експорт і повторіть.")
        if user is None:
            if not create_user:
                raise CommandError(f"Облікового запису {email} немає. Додайте --create-user.")
            user = self._create_user(email)
            profile = Profile.objects.get(user=user)

        saved_files = []
        try:
            with transaction.atomic():
                for r, sub, vec, image_path in todo:
                    data = image_path.read_bytes()
                    if len(data) > MAX_IMAGE_BYTES:
                        raise CommandError(f"{r['item_id']}: фото завелике")
                    with Image.open(io.BytesIO(data)) as im:
                        im.verify()
                    item = Item(profile=profile, subcategory=sub, color=None, formality_min=None, formality_max=None,
                                warmth=None, cost=None, status=STATUS_AVAILABLE, origin=ORIGIN_POLYVORE)
                    item.original_image.save(f"polyvore_{r['item_id']}{image_path.suffix.lower()}", ContentFile(data), save=False)
                    saved_files.append(item.original_image.name)
                    item.save()
                    ItemEmbedding.objects.create(item=item, repo_id=state["repo_id"], revision=state["revision"],
                                                 vector=ItemEmbedding.pack(vec), polyvore_type=r["polyvore_type"],
                                                 source=SOURCE_RESEARCH, image_variant="polyvore_original")
                    ExternalItemRef.objects.create(item=item, profile_id=profile.pk, source=SOURCE, external_id=r["item_id"])
        except Exception:
            storage = Item._meta.get_field("original_image").storage
            for name in saved_files:
                storage.delete(name)
            raise
        self.stdout.write(self.style.SUCCESS(f"Імпортовано {len(todo)} предметів у профіль {email}."))

    def _create_user(self, email):
        """Створює обліковий запис із роллю «користувач»; пароль вводиться двічі в консолі й проходить валідацію."""
        password = getpass.getpass(f"Пароль для {email}: ")
        if password != getpass.getpass("Пароль ще раз: "):
            raise CommandError("Паролі не збігаються.")
        try:
            validate_password(password)
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages))
        user = User.objects.create_user(email=email, password=password, role=ROLE_USER)
        self.stdout.write(f"Створено обліковий запис {email}.")
        return user
