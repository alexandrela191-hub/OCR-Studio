"""Read an OCR Studio release manifest from a public Yandex Disk folder."""

import hashlib
import json
import os
import re
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


BUILD_ID = 2026112302
MANIFEST_NAME = 'ocr_studio_manifest.json'
API_URL = 'https://cloud-api.yandex.net/v1/disk/public/resources'
MAX_MANIFEST_SIZE = 65536
MAX_EXE_SIZE = 100 * 1024 * 1024


def public_folder_url(value):
    url = str(value or '').strip()
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.hostname not in ('disk.yandex.ru', 'disk.yandex.com') or not parsed.path.startswith('/d/'):
        raise ValueError('Нужна публичная ссылка на папку вида https://disk.yandex.ru/d/...')
    return url


def load_source(path):
    path = Path(path)
    if not path.is_file():
        return None
    with path.open('r', encoding='utf-8') as stream:
        data = json.load(stream)
    if not isinstance(data, dict) or not data.get('public_folder_url'):
        return None
    return public_folder_url(data['public_folder_url'])


def _download_href(folder_url, name, timeout=15):
    folder_url = public_folder_url(folder_url)
    if not isinstance(name, str) or name != os.path.basename(name) or not re.fullmatch(r'[A-Za-z0-9А-Яа-яЁё_. -]{1,120}', name):
        raise ValueError('Некорректное имя файла обновления')
    query = urlencode({'public_key': folder_url, 'path': '/' + name})
    request = Request(API_URL + '?' + query, headers={'User-Agent': 'OCR-Studio-Updater/1.0'})
    with urlopen(request, timeout=timeout) as response:
        data = json.load(response)
    if not isinstance(data, dict) or data.get('type') != 'file' or data.get('name') != name:
        raise ValueError('Яндекс Диск не нашёл файл обновления')
    href = data.get('file')
    parsed = urlsplit(str(href or ''))
    if parsed.scheme != 'https' or not parsed.hostname:
        raise ValueError('Яндекс Диск не вернул безопасную ссылку для скачивания')
    return href


def validate_manifest(data):
    if not isinstance(data, dict) or data.get('schema') != 1:
        raise ValueError('Неподдерживаемый формат JSON обновления')
    build = data.get('build')
    name = data.get('file')
    digest = data.get('sha256')
    size = data.get('size')
    if not isinstance(build, int) or isinstance(build, bool) or build <= 0:
        raise ValueError('Некорректный номер сборки')
    if not isinstance(name, str) or not name.lower().endswith('.exe') or name != os.path.basename(name) or not re.fullmatch(r'[A-Za-z0-9А-Яа-яЁё_. -]{1,120}', name):
        raise ValueError('Некорректное имя EXE')
    if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', digest):
        raise ValueError('Некорректный SHA-256')
    if not isinstance(size, int) or isinstance(size, bool) or not 1024 <= size <= MAX_EXE_SIZE:
        raise ValueError('Некорректный размер EXE')
    version = str(data.get('version', '')).strip()
    notes = str(data.get('notes', '')).strip()
    if len(version) > 40 or len(notes) > 2000:
        raise ValueError('Слишком длинное описание обновления')
    return {'schema': 1, 'build': build, 'file': name, 'sha256': digest.lower(),
            'size': size, 'version': version or str(build), 'notes': notes}


def fetch_manifest(folder_url, timeout=15):
    href = _download_href(folder_url, MANIFEST_NAME, timeout)
    with urlopen(Request(href, headers={'User-Agent': 'OCR-Studio-Updater/1.0'}), timeout=timeout) as response:
        raw = response.read(MAX_MANIFEST_SIZE + 1)
    if len(raw) > MAX_MANIFEST_SIZE:
        raise ValueError('JSON обновления слишком большой')
    return validate_manifest(json.loads(raw.decode('utf-8-sig')))


def download_exe(folder_url, manifest, destination, timeout=30):
    manifest = validate_manifest(manifest)
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    part = destination.with_name(destination.name + '.part')
    href = _download_href(folder_url, manifest['file'], timeout)
    digest = hashlib.sha256()
    count = 0
    try:
        with urlopen(Request(href, headers={'User-Agent': 'OCR-Studio-Updater/1.0'}), timeout=timeout) as response, part.open('wb') as output:
            while True:
                block = response.read(1024 * 1024)
                if not block:
                    break
                count += len(block)
                if count > manifest['size'] or count > MAX_EXE_SIZE:
                    raise ValueError('EXE больше размера, указанного в JSON')
                digest.update(block)
                output.write(block)
        if count != manifest['size'] or digest.hexdigest() != manifest['sha256']:
            raise ValueError('Размер или SHA-256 EXE не совпадает с JSON')
        with part.open('rb') as stream:
            if stream.read(2) != b'MZ':
                raise ValueError('Загруженный файл не является EXE')
        os.replace(part, destination)
        return destination
    finally:
        if part.exists():
            part.unlink()
