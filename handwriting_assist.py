"""Operator-reviewed handwriting suggestions for OCR Studio."""

import base64
import io
import json
import os
import re
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler

class _DirectOnly(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

_direct=build_opener(ProxyHandler({}),_DirectOnly())

from PIL import Image


DEFAULT_URL = os.environ.get('OCR_HANDWRITING_URL', '').strip()
PROMPTS = {
    'fio': ('Прочитай только ФИО собственника на этом фрагменте, печатное или рукописное. '
            'Не используй контекст и не угадывай буквы. Если запись неразборчива, верни status="unclear". '
            'Ответ строго JSON: {"status":"readable|unclear","value":"Фамилия Имя Отчество или пусто"}. Без пояснений.'),
    'room': ('Прочитай только номер помещения или квартиры на этом фрагменте, печатный или рукописный. '
             'Не угадывай цифры и не бери номер дома. Если запись неразборчива, верни status="unclear". '
             'Ответ строго JSON: {"status":"readable|unclear","value":"номер или пусто"}. Без пояснений.'),
}


def _image_data(image):
    sample = image.convert('RGB')
    if sample.width < 700:
        scale = min(2.5, 700 / max(1, sample.width))
        sample = sample.resize((int(sample.width * scale), int(sample.height * scale)), Image.Resampling.LANCZOS)
    sample.thumbnail((1800, 900), Image.Resampling.LANCZOS)
    output = io.BytesIO()
    sample.save(output, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(output.getvalue()).decode('ascii')


def parse_suggestion(content, field):
    """Never turn free-form model prose into a proposed field value."""
    raw = str(content or '').strip()
    if raw.startswith('```'):
        raw = re.sub(r'^```(?:json)?\s*|\s*```$', '', raw, flags=re.IGNORECASE).strip()
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {'status': 'unclear', 'value': '', 'raw': raw}
    if not isinstance(data, dict) or data.get('status') != 'readable':
        return {'status': 'unclear', 'value': '', 'raw': raw}
    value = ' '.join(str(data.get('value') or '').strip().split())
    if field == 'fio':
        valid = bool(re.fullmatch(r'[А-ЯЁа-яё-]{2,40}(?: [А-ЯЁа-яё-]{2,40}){1,4}', value))
    elif field == 'room':
        value = re.sub(r'(?i)^(?:кв(?:артира)?|пом(?:ещение)?)\.?\s*(?:№\s*)?', '', value)
        value = re.sub(r'^№\s*', '', value)
        value = value.replace(' ', '').upper()
        valid = bool(re.fullmatch(r'[А-ЯЁA-Z]{0,3}\d{1,6}(?:[./-](?:\d{1,6}|[А-ЯЁA-Z]))?[А-ЯЁA-Z]?', value) and value not in ('0', '00'))
    else:
        raise ValueError('Unknown handwriting field')
    return {'status': 'readable' if valid else 'unclear', 'value': value if valid else '', 'raw': raw}


def analyze_crop(image, field, url=None, timeout=90):
    if field not in PROMPTS:
        raise ValueError('Unknown handwriting field')
    payload = {
        'model': 'qwen2.5-vl',
        'messages': [{'role': 'user', 'content': [
            {'type': 'text', 'text': PROMPTS[field]},
            {'type': 'image_url', 'image_url': {'url': _image_data(image)}},
        ]}],
        'temperature': 0,
        'max_tokens': 180,
        'chat_template_kwargs': {'enable_thinking': False},
    }
    endpoint = url or DEFAULT_URL
    if not endpoint.startswith('https://'):
        raise ValueError('Укажите разрешённый HTTPS-адрес в OCR_HANDWRITING_URL')
    request = Request(endpoint,
                      data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                      headers={'Content-Type': 'application/json'}, method='POST')
    with _direct.open(request, timeout=timeout) as response:
        result = json.load(response)
    content = result['choices'][0]['message']['content']
    if isinstance(content, list):
        content = ''.join(part.get('text', '') for part in content if isinstance(part, dict))
    return parse_suggestion(content, field)


def analyze_fields(fio_image, room_image, url=None):
    results = {}
    for field, image in (('fio', fio_image), ('room', room_image)):
        try:
            results[field] = analyze_crop(image, field, url=url)
        except Exception as exc:
            results[field] = {'status': 'error', 'value': '', 'raw': str(exc)}
    return results


def valid_fields(image,boxes):
    if not all(boxes):return False
    for box,limit in zip(boxes,(.89,.32)):
        x,y,r,b=box
        if not (0<=x<r<=image.width and 0<=y<b<=image.height and 10<=r-x<=image.width*limit and 10<=b-y<=image.height*.077):
            return False
    a,b=boxes
    return min(a[2],b[2])<=max(a[0],b[0]) or min(a[3],b[3])<=max(a[1],b[1])


def field_crops(engine,image,boxes,path):
    if not any(boxes):
        with open(path,encoding='utf-8-sig') as stream:
            layout=json.load(stream)
        if abs(image.width/image.height-layout['aspect'])>.04:return None
        match=engine._align_template(image,layout,handwriting=True)
        if not match or match['inliers']<24 or match['ratio']<.62:return None
        image=match['image']
        if engine._signature_distance(engine._layout_signature(image),layout['signature'])>.055:return None
        boxes=tuple(engine._restore_roi(layout[k],*image.size) for k in ('fio_roi','kv_roi'))
    if valid_fields(image,boxes):
        return tuple(image.crop(b) for b in boxes)


def suggest_pair(crops,current):
    results={}
    for key,crop in zip(('fio','room'),crops):
        if not current():break
        try:
            result=analyze_crop(crop,key,url=DEFAULT_URL,timeout=18)
            results[key]={'status':result['status'],'value':result['value']}
        except Exception:
            results[key]={'status':'error','value':''}
    return results
