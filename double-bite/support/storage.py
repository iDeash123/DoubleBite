import os
import tempfile
from pathlib import Path

from django.conf import settings
from django.core.files.storage import FileSystemStorage, Storage, storages
from django.utils.deconstruct import deconstructible


def resolve_private_media_root() -> str:
    configured = getattr(settings, 'PRIVATE_MEDIA_ROOT', None)
    if configured:
        return os.fspath(configured)
    if getattr(settings, 'IS_TESTING', False):
        return str(Path(tempfile.gettempdir()) / 'double_bite_test_private_media')
    return str(Path(settings.BASE_DIR) / 'private_media')


@deconstructible
class PrivateAttachmentStorage(FileSystemStorage):
    def __init__(self) -> None:
        super().__init__(location=resolve_private_media_root(), base_url=None)

    @property
    def base_location(self) -> str:
        return resolve_private_media_root()

    @property
    def location(self) -> str:
        return os.path.abspath(self.base_location)

    @property
    def base_url(self) -> str | None:
        return None


def get_private_attachment_storage() -> Storage:
    return storages['private_attachments']
