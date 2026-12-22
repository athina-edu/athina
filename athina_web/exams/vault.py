"""Encrypted files for photos and clips (AES-256-GCM).

The key comes from ATHINA_EXAM_MEDIA_KEY, or is derived from Django's
SECRET_KEY. Changing either makes existing files unreadable.
"""
import hashlib
import os
import re
import uuid

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings

_NAME = re.compile(r'[0-9a-f]{32}')


def _root():
    return getattr(settings, 'EXAM_MEDIA_ROOT', None) or os.path.join(
        settings.BASE_DIR, settings.MEDIA_ROOT, 'exam_media')


def _path(name):
    if not _NAME.fullmatch(name):
        raise ValueError('Not a stored file name')
    return os.path.join(_root(), name[:2], name)


def _cipher():
    secret = os.environ.get('ATHINA_EXAM_MEDIA_KEY') or settings.SECRET_KEY
    return AESGCM(hashlib.sha256(b'athina-exam-media:' + secret.encode()).digest())


def store(data):
    name = uuid.uuid4().hex
    path = _path(name)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    nonce = os.urandom(12)
    # The name is authenticated too, so files cannot be swapped on disk.
    sealed = nonce + _cipher().encrypt(nonce, data, name.encode())
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'wb') as handle:
        handle.write(sealed)
    return name


def load(name):
    with open(_path(name), 'rb') as handle:
        sealed = handle.read()
    return _cipher().decrypt(sealed[:12], sealed[12:], name.encode())


def remove(name):
    try:
        os.remove(_path(name))
    except FileNotFoundError:
        pass
