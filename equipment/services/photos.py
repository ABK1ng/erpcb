import logging
from contextlib import contextmanager
from functools import wraps
from io import BytesIO
from uuid import uuid4

from django.core.files.base import ContentFile
from django.db import transaction
from PIL import Image, ImageOps, UnidentifiedImageError

from .exceptions import EquipmentServiceError


MAX_BYTES = 10 * 1024 * 1024
MAX_PIXELS = 24_000_000
PHOTO_FIELDS = ('photo', 'photo_thumbnail')
logger = logging.getLogger(__name__)


def _encoded_images(upload):
    if upload.size > MAX_BYTES:
        raise EquipmentServiceError({'photo': 'Размер исходной фотографии не должен превышать 10 МБ.'})
    try:
        upload.seek(0)
        formats = ('JPEG', 'PNG', 'WEBP')
        with Image.open(upload, formats=formats) as source:
            if source.width * source.height > MAX_PIXELS:
                raise EquipmentServiceError({'photo': 'Допустимо не более 24 миллионов пикселей.'})
            if getattr(source, 'is_animated', False):
                raise EquipmentServiceError({'photo': 'Выберите статичную фотографию.'})
            source.verify()
        upload.seek(0)
        with Image.open(upload, formats=formats) as source:
            image = ImageOps.exif_transpose(source)
            image = image.convert('RGBA' if 'A' in image.getbands() or 'transparency' in image.info else 'RGB')
            image.info.clear()
            for size, quality in ((1600, 85), (256, 80)):
                image.thumbnail((size, size), Image.Resampling.LANCZOS)
                buffer = BytesIO()
                image.save(buffer, 'WEBP', quality=quality, method=4)
                yield ContentFile(buffer.getvalue())
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise EquipmentServiceError({'photo': 'Загрузите корректное изображение JPEG, PNG или WebP.'}) from exc


@contextmanager
def photo_transaction(*, writes_files):
    """Владеть фиксацией файловой операции и очистить новые файлы при откате."""
    created = []
    try:
        with transaction.atomic(durable=writes_files):
            yield created
    except BaseException:
        for storage, name in created:
            try:
                storage.delete(name)
            except Exception:
                logger.exception('Не удалось удалить файл фотографии после отката.')
        raise


def with_photo_transaction(*, copying=False):
    def decorate(service):
        @wraps(service)
        def save(**kwargs):
            try:
                with photo_transaction(writes_files=copying or kwargs.get('photo') is not None) as created:
                    return service(**kwargs, _created_files=created)
            except OSError as exc:
                raise EquipmentServiceError({'photo': 'Не удалось сохранить фотографию в файловом хранилище.'}) from exc

        return save

    return decorate


def _save_images(equipment, images, created):
    for field_name, image in zip(PHOTO_FIELDS, images, strict=True):
        field = getattr(equipment, field_name)
        field.save(f'{uuid4().hex}.webp', image, save=False)
        created.append((field.storage, field.name))


def set_photo(equipment, upload, created):
    old_files = [(field.storage, field.name) for name in PHOTO_FIELDS if (field := getattr(equipment, name))]
    if upload is None:
        for name in PHOTO_FIELDS:
            setattr(equipment, name, '')
    else:
        _save_images(equipment, tuple(_encoded_images(upload)), created)
    equipment.save(update_fields=[*PHOTO_FIELDS, 'updated_at'])
    for storage, name in old_files:
        transaction.on_commit(lambda storage=storage, name=name: storage.delete(name), robust=True)
    return 'remove' if upload is None else 'replace' if old_files else 'upload'


def copy_photo(source, target, created):
    if source.photo:
        with source.photo.open('rb') as photo, source.photo_thumbnail.open('rb') as thumbnail:
            _save_images(target, (photo, thumbnail), created)
        target.save(update_fields=[*PHOTO_FIELDS, 'updated_at'])
