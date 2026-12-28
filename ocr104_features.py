"""Small, testable helpers for OCR Studio 104."""

import re


def expand_fio_roi(roi, image_width, image_height, pad_ratio=0.3):
    """Widen a learned owner row, with small vertical padding for shifted text."""
    x1, y1, x2, y2 = roi
    pad_x = max(12, round((x2 - x1) * float(pad_ratio)))
    pad_y = max(2, round((y2 - y1) * 0.08))
    return (max(0, x1 - pad_x), max(0, y1 - pad_y),
            min(image_width, x2 + pad_x), min(image_height, y2 + pad_y))


def review_priority(item):
    """Put missing fields and weaker readings first without losing queue order."""
    fio = float(item.get('fio_confidence') or 0)
    room = float(item.get('room_confidence') or 0)
    missing = int(not item.get('fios')) + int(not item.get('room'))
    return (-missing, min(fio, room), -max(fio, room))


def focused_field(context, threshold=82.0):
    """Choose one weak field only when the other field was independently strong."""
    if not isinstance(context, dict) or not context.get('fingerprint'):
        return None
    if not context.get('template') or str(context['template']).startswith('OwnerBallot') or float(context.get('template_score') or 0) < 0.94:
        return None
    fio = float(context.get('fio_confidence') or 0)
    room = float(context.get('room_confidence') or 0)
    if fio < threshold and room >= 90 and context.get('room') and context.get('fio_roi'):
        return 'fio'
    if room < threshold and fio >= 90 and context.get('fios') and context.get('room_roi'):
        return 'room'
    return None


def batch_partition(batch_keys, statuses, first_keys, recheck_keys, review_keys):
    """Count each PDF once, including reports resumed from older sessions."""
    keys = set(batch_keys)
    done = {key for key in keys if statuses.get(key) == 'done'}
    duplicate = {key for key in keys if statuses.get(key) == 'duplicate'}
    review = (set(review_keys) & keys) | {key for key in keys if statuses.get(key) == 'review'}
    review -= done | duplicate
    first = done & set(first_keys)
    recheck = (done & set(recheck_keys)) - first
    return {
        'documents': len(keys), 'saved_documents': len(done),
        'first_pass_saved': len(first), 'recheck_saved': len(recheck),
        'other_saved': len(done - first - recheck),
        'review': len(review), 'duplicates': len(duplicate),
        'unprocessed': len(keys - done - review - duplicate),
    }


def normalize_fio_for_vote(value):
    return ' '.join(re.sub(r'[^а-яё-]+', ' ', str(value or '').casefold().replace('ё', 'е')).split())


def paddle_fio_vote(text, expected=None):
    """Extract a single three-word Cyrillic name from a second OCR result."""
    if expected:
        wanted = normalize_fio_for_vote(expected)
        if wanted in {normalize_fio_for_vote(line) for line in (text or '').splitlines()}:
            return expected
    candidates = re.findall(r'[А-ЯЁ][а-яё-]{1,39}(?:\s+[А-ЯЁ][а-яё-]{1,39}){2}', text or '')
    if len(candidates) != 1:
        return None
    candidate = ' '.join(candidates[0].split())
    if expected and normalize_fio_for_vote(candidate) != normalize_fio_for_vote(expected):
        return None
    return candidate


_paddle_pipeline = None
_easy_reader = None


def paddle_ocr_text(image):
    """Run optional PP-OCRv5 on one crop; never send document data to a service."""
    global _paddle_pipeline
    if _paddle_pipeline is None:
        from paddleocr import PaddleOCR
        _paddle_pipeline = PaddleOCR(
            lang='ru', ocr_version='PP-OCRv5',
            use_doc_orientation_classify=False, use_doc_unwarping=False,
            use_textline_orientation=False,
        )
    import numpy as np
    result = _paddle_pipeline.predict(np.asarray(image.convert('RGB')))
    lines = []
    for page in result:
        data = getattr(page, 'json', page)
        if isinstance(data, dict):
            data = data.get('res', data)
            lines.extend(data.get('rec_texts') or [])
    return '\n'.join(lines)


def secondary_ocr_text(image):
    """Prefer local PaddleOCR; use the installed offline EasyOCR Russian model."""
    import importlib.util
    if importlib.util.find_spec('paddleocr') is not None:
        try:
            return paddle_ocr_text(image), 'PaddleOCR'
        except Exception:
            pass
    if importlib.util.find_spec('easyocr') is None:
        raise ImportError('PaddleOCR и EasyOCR не установлены')
    global _easy_reader
    if _easy_reader is None:
        import os
        import sys
        import easyocr
        import torch
        torch.set_num_threads(1)
        model_dirs = [
            os.environ.get('OCR_STUDIO_EASYOCR_MODEL_DIR', ''),
            os.path.join(getattr(sys, '_MEIPASS', ''), 'easyocr_models'),
            os.path.join(os.path.expanduser('~'), '.EasyOCR', 'model'),
            os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Programs', 'OCR Studio EasyOCR v43.17.104', '_internal', 'easyocr_models'),
        ]
        model_dir = next((path for path in model_dirs if path and os.path.isfile(os.path.join(path, 'cyrillic_g2.pth'))), None)
        options = {'model_storage_directory': model_dir} if model_dir else {}
        _easy_reader = easyocr.Reader(['ru', 'en'], gpu=False, download_enabled=False, detector=False, **options)
    import numpy as np
    from PIL import ImageOps
    gray = ImageOps.autocontrast(image.convert('L'))
    pixels = np.asarray(gray)
    ink_rows = (pixels < 175).sum(axis=1)
    active = [index for index, count in enumerate(ink_rows) if count > max(3, gray.width // 100)]
    bands = []
    for row in active:
        if bands and row - bands[-1][1] <= 2:
            bands[-1][1] = row
        else:
            bands.append([row, row])
    bands = [band for band in bands if band[1] - band[0] >= 4]
    if not bands:
        bands = [[0, gray.height - 1]]
    lines = []
    for start, end in bands[:6]:
        line = gray.crop((0, max(0, start - 2), gray.width, min(gray.height, end + 3)))
        if line.height < 40:
            scale = min(4.0, 56.0 / max(1, line.height))
            line = line.resize((int(line.width * scale), int(line.height * scale)))
        lines.extend(_easy_reader.recognize(np.asarray(line), detail=0, paragraph=False))
    return '\n'.join(lines), 'EasyOCR'
