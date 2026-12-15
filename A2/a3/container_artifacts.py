"""Fixed AIO entry point, with no model-controlled paths or executable input."""

from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import stat


BASE = Path('/mnt/user-data')
REQUEST = '/mnt/user-data/workspace/.dataagent-a3.json'
RUNNER = '/opt/dataagent-a3/artifacts.py'
MAX_FILE = 256 * 1024
WIDTH, HEIGHT = 1000, 540
PNG_EVIDENCE = 'DataAgent evidence'


def read_regular(path, limit):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('Expected a regular file.')
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError('Input exceeds size limit.')
        return data


def chart_font(size):
    from PIL import ImageFont

    for name in ('NotoSansCJK-Regular.ttc', 'wqy-zenhei.ttc', 'msyh.ttc', 'DejaVuSans.ttf'):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def compact_label(paint, value, font, width, fallback):
    text = ' '.join(value.split())[:100]
    missing = bytes(font.getmask('\U0010ffff'))
    if not text or any(bytes(font.getmask(char)) == missing for char in text if not char.isspace()):
        return fallback
    if paint.textlength(text, font=font) <= width:
        return text
    while text and paint.textlength(text + '...', font=font) > width:
        text = text[:-1]
    return text + '...'


def chart(name, evidence):
    from PIL import Image, ImageDraw, PngImagePlugin

    values = evidence['points']
    if not 1 <= len(values) <= 32:
        raise ValueError('Invalid series length.')
    points = [None if value is None else Decimal(str(value)) for _, value in values]
    finite = [value for value in points if value is not None]
    if not finite or not all(value.is_finite() for value in finite):
        raise ValueError('Invalid series values.')
    bar = name == 'groups.png'
    low, high = min(finite), max(finite)
    if bar:
        low, high = min(low, Decimal(0)), max(high, Decimal(0))
    if low == high:
        padding = abs(low) * Decimal('0.05') or Decimal(1)
        low, high = low - padding, high + padding

    img = Image.new('RGB', (WIDTH, HEIGHT), '#ffffff')
    paint = ImageDraw.Draw(img)
    normal, title = chart_font(15), chart_font(26)
    left, right, top, bottom = 120, WIDTH - 42, 108, HEIGHT - 115
    ink, blue = '#142642', '#245db4'
    paint.text((left, 22), 'Group comparison' if bar else 'Time trend', font=title, fill=ink)
    y_axis = compact_label(paint, evidence['y_axis'], normal, right - left, 'Value (details in report.md)')
    paint.text((left, 63), y_axis, font=normal, fill=ink)

    def y(value):
        return bottom - round(float((value - low) / (high - low)) * (bottom - top))

    for step in range(5):
        value = low + (high - low) * step / 4
        tick = y(value)
        paint.line((left, tick, right, tick), fill='#d6e1ee', width=1)
        paint.text((left - 9, tick), format(value, '.5g'), font=normal, fill=ink, anchor='rm')

    slot = (right - left) / len(points)
    baseline = y(Decimal(0)) if bar else bottom
    paint.line((left, top, left, bottom), fill=ink, width=2)
    paint.line((left, baseline, right, baseline), fill=ink, width=2)
    labels = min(len(points), 8)
    labelled = {round(index * (len(points) - 1) / max(1, labels - 1)) for index in range(labels)}
    label_width = min(106, (right - left) / labels - 8)
    previous = None
    for index, ((label, raw), value) in enumerate(zip(values, points)):
        x = round(left + (index + 0.5) * slot)
        if value is not None:
            point = y(value)
            if bar:
                half = max(2, round(slot * 0.30))
                paint.rectangle((x - half, min(point, baseline), x + half, max(point, baseline)), fill=blue)
            else:
                if previous is not None:
                    paint.line((*previous, x, point), fill=blue, width=3)
                paint.ellipse((x - 4, point - 4, x + 4, point + 4), fill=blue)
                previous = (x, point)
            if len(points) <= 12:
                display = str(raw) if len(str(raw)) <= 11 else format(value, '.5g')
                paint.text((x, point - 8), display, font=normal, fill=ink, anchor='mb')
        else:
            previous = None
        if index in labelled:
            display = compact_label(paint, label, normal, label_width, f'[{index + 1}]')
            paint.text((x, bottom + 13), display, font=normal, fill=ink, anchor='mt')
    axis_label = compact_label(paint, evidence['x_axis'], normal, right - left,
                               'Category (details in report.md)' if bar else 'Period (details in report.md)')
    paint.text(((left + right) / 2, bottom + 49), axis_label, font=normal, fill=ink, anchor='mt')
    paint.text((left, HEIGHT - 29), 'Exact labels and values in report.md and result.json', font=normal, fill=ink)
    metadata = PngImagePlugin.PngInfo()
    metadata.add_itxt(PNG_EVIDENCE, json.dumps(evidence, ensure_ascii=False, allow_nan=False), zip=True)
    output = BytesIO()
    img.save(output, format='PNG', pnginfo=metadata, optimize=False)
    return output.getvalue()


def main():
    import resource

    resource.setrlimit(resource.RLIMIT_CPU, (5, 6))
    resource.setrlimit(resource.RLIMIT_AS, (384 * 1024 * 1024, 384 * 1024 * 1024))
    request = json.loads(read_regular(REQUEST, MAX_FILE * 2))
    os.unlink(REQUEST)
    source = read_regular(BASE / 'uploads' / 'dataset.csv', 2 * 1024 * 1024)
    files = {'result.json': request['result'].encode(), 'report.md': request['report'].encode()}
    if sha256(source).hexdigest() != json.loads(files['result.json'])['input_sha256']:
        raise ValueError('The pinned input hash does not match.')
    for name, evidence in request['charts'].items():
        if name not in ('groups.png', 'trend.png'):
            raise ValueError('Unknown chart type.')
        files[name] = chart(name, evidence)

    receipts, created = [], []
    directory = os.open(BASE / 'outputs', os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for name, data in files.items():
            if not 0 < len(data) <= MAX_FILE:
                raise ValueError('Artifact exceeds size limit.')
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            created.append(name)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
            receipts.append({'name': name, 'size': len(data), 'sha256': sha256(data).hexdigest()})
    except Exception:
        for name in created:
            os.unlink(name, dir_fd=directory)
        raise
    finally:
        os.close(directory)
    print('A3_RECEIPT=' + json.dumps(receipts, allow_nan=False))


if __name__ == '__main__':
    main()
