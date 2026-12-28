"""Batch quality checks shared by the OCR worker and the desktop UI."""

import hashlib
import json
import re
from collections import defaultdict
from statistics import median


_OWNER_LABEL = re.compile(
    r'(?i)\b(?:ф\s*\.?\s*и\s*\.?\s*о\b|фамилия\s*,?\s*имя)\.?'
    r'[^\n]{0,80}(?:собственник|гражданин|наименовани)'
    r'|\bданные\s+(?:о\s+)?собственник'
    r'|\bсведения\s+о\s+лиц[^\n]{0,55}голосован'
    r'|\bсобственник\s+жилого[^\n]{0,85}помещени'
)
_ROOM_LABEL = re.compile(
    r'(?i)(?:№|номер)\s*(?:помещени|квартир)'
    r'|(?:помещени\w*|квартир\w*)\s*(?:\([^\n)]{1,35}\)\s*)?(?:№|#)'
)


def has_owner_header(text):
    """Require two field labels rather than an agenda reference to an owner."""
    return bool(_OWNER_LABEL.search(text) and _ROOM_LABEL.search(text))


def explicit_room_on_row(text, token_pattern):
    """Require a room label; bare apartment values are allowed only on its address row."""
    pattern = rf'(?i)\b(?:помещени\w*|квартир\w*|кв\.?)\s*(?:\([^)]{{1,35}}\)\s*)?:?\s*(?:№|#|N[oо°])\s*[:._=]*\s*({token_pattern})(?![\w/.-])'
    rooms = set()
    for line in text.splitlines():
        matches = list(re.finditer(pattern,line))
        if re.search(r'(?i)^\s*адрес\s+помещения\s*:',line):
            matches.extend(re.finditer(rf'(?i)\bкв\.?\s*(?:№\s*)?({token_pattern})(?![\w/.-])',line))
        rooms.update(match.group(1).upper().replace('H','Н') for match in matches)
    return rooms.pop() if len(rooms)==1 else ''


def remember_room(streaks, oss, document, room, owners):
    """Identify a run of the same room on three PDFs with different owners."""
    room = str(room or '').strip().upper().replace('⁄', '/')
    if not room or room in ('0', '00') or not owners:
        streaks.pop(oss, None)
        return False
    owner = '|'.join(sorted(' '.join(name.casefold().split()) for name in owners))
    run = streaks.get(oss, [])
    if not run or run[-1][1] != room:
        run = []
    if not run or run[-1][0] != document:
        run = (run + [[document, room, owner]])[-8:]
    streaks[oss] = run
    return len({entry[0] for entry in run}) >= 3 and len({entry[2] for entry in run}) >= 3


def oss_metrics(timings, statuses):
    """One row per OSS. A retried PDF contributes once, with its total cost."""
    grouped = defaultdict(list)
    for key, stages in timings.items():
        oss, separator, _ = key.partition('\n')
        if separator and oss.isdigit() and isinstance(stages, list) and len(stages) == 3:
            grouped[oss].append((key, stages))
    rows = {}
    stage_names = ('Подготовка страниц', 'Tesseract', 'Остальная обработка')
    for oss, documents in sorted(grouped.items()):
        totals = [sum(stages) for _, stages in documents]
        stage_cost = [sum(stages[index] for _, stages in documents) for index in range(3)]
        finished = [statuses.get(key) for key, _ in documents if statuses.get(key) in ('done', 'review', 'duplicate')]
        review_count = finished.count('review')
        rows[oss] = {
            'measured': len(documents), 'finished': len(finished), 'review': review_count,
            'review_pct': round(100 * review_count / len(finished), 1) if finished else None,
            'median_seconds': round(median(totals), 2),
            'slowest_stage': stage_names[max(range(3), key=stage_cost.__getitem__)],
        }
    return rows


def template_digest(template):
    payload = json.dumps(template, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def retry_field(reason, timed_out, fio_conf, room_conf, has_names, has_room, short_name, threshold):
    """Choose one field only if its counterpart is already dependable."""
    reason = str(reason or '').casefold()
    timed_out = timed_out or 'тайм-аут' in reason or 'долго отвечал' in reason
    if any(tag in reason for tag in ('обученное исправление', 'ручные правки', 'несколько собственников',
                                      'в имени исходного файла', 'служебн', 'см. приложен')):
        return ''
    owner_issue = 'фио' in reason or short_name
    room_issue = any(tag in reason for tag in ('номер', 'помещен'))
    if has_room and room_conf >= 90 and (short_name or not has_names or fio_conf < threshold):
        if timed_out or owner_issue:
            return 'fio'
    if has_names and not short_name and fio_conf >= 90 and (not has_room or room_conf < threshold or room_issue):
        if timed_out or room_issue:
            return 'room'
    return ''
