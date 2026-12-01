"""Local parse of one paper's PDFs, plus the image operations the pipeline needs.

The only module that imports PyMuPDF / Pillow / ONNX (via local_ocr), and only
inside the functions that use them. Per page: 210-dpi render, text layer when
reliable else PP-OCRv5, line boxes, DocLayout-YOLO figure/table candidates
(native image boxes preferred on text-layer pages) and candidate crops.

Results are cached by content: the cache directory name is a hash of the parse
version and the source hashes, so a restart or another task with the same
files never parses again.
"""
import base64
import hashlib
import io
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

from store import try_lock

PARSE_VERSION = 'local-parse-v2'
DPI = 210


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def text_route(text):
    chars = sum(c.isalnum() for c in text)
    broken = sum(c in '�\x00' or '' <= c <= '' for c in text)
    return 'text_layer' if chars >= 80 and broken <= .02 * chars else 'ocr'


def slot_count(threads):
    """Papers allowed in local OCR at once: GAOKAO_OCR_SLOTS, else logical CPUs // threads."""
    try:
        configured = int(os.environ.get('GAOKAO_OCR_SLOTS', '0'))
    except ValueError:
        configured = 0
    return configured if configured >= 1 else max(1, (os.cpu_count() or threads) // threads)


@contextmanager
def ocr_slot(directory, slots):
    """Cap concurrent CPU inference across threads and processes (run and eval may overlap)."""
    directory.mkdir(parents=True, exist_ok=True)
    while True:
        for index in range(slots):
            handle = (directory / f'slot_{index:02d}.lock').open('a+b')
            if try_lock(handle):
                try:
                    yield index
                finally:
                    handle.close()
                return
            handle.close()
        time.sleep(1)


def pdf_lines(page, scale_x, scale_y):
    import pymupdf as fitz
    lines = []
    flags = fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES
    for block in page.get_text('dict', flags=flags)['blocks']:
        for line in block.get('lines', []):
            text = ''.join(span['text'] for span in line['spans'])
            if text.strip():
                x0, y0, x1, y1 = line['bbox']
                lines.append({'text': text, 'bbox': [x0 * scale_x, y0 * scale_y, x1 * scale_x, y1 * scale_y]})
    return lines


def native_boxes(page, scale_x, scale_y):
    import pymupdf as fitz
    rectangles = {}
    area = page.rect.get_area()
    for metadata in page.get_image_info():
        rect = fitz.Rect(metadata['bbox']) * page.rotation_matrix
        rect &= page.rect
        if rect.is_empty or not .001 <= rect.get_area() / area <= .50 or min(rect.width, rect.height) < 15:
            continue
        rectangles[tuple(round(value, 1) for value in rect)] = rect
    return [[r.x0 * scale_x, r.y0 * scale_y, r.x1 * scale_x, r.y1 * scale_y] for r in rectangles.values()]


class LocalMedia:
    def __init__(self, root, cache_dir, weights, threads=4, slot_dir=None):
        self.root, self.cache_dir, self.weights = Path(root), Path(cache_dir), Path(weights)
        self.threads = threads
        self.slot_dir = Path(slot_dir) if slot_dir else self.cache_dir.parent / 'ocr_slots'

    def engines(self, loaded):
        """OCR and layout engines of one parse call; parse threads never share them."""
        if not loaded:
            import importlib.util
            spec = importlib.util.spec_from_file_location('gaokao_local_ocr', Path(__file__).with_name('local_ocr.py'))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            loaded.update(ocr=module.OCREngine(self.weights, self.threads),
                          layout=module.LayoutEngine(self.weights, self.threads))
        return loaded['ocr'], loaded['layout']

    def parse(self, task):
        hashes = [task['source_hashes'][name] for name in task['source_files']]
        key = hashlib.sha256(json.dumps([PARSE_VERSION, DPI, hashes]).encode()).hexdigest()[:24]
        directory = self.cache_dir / key
        cached = self.load(directory)
        if cached:
            return cached | {'cached': True}
        for name in task['source_files']:
            if digest(self.root / name) != task['source_hashes'][name]:
                raise RuntimeError(f'Source missing or hash mismatch: {name}')
        with ocr_slot(self.slot_dir, slot_count(self.threads)):
            engines = {}
            bundle = {'version': PARSE_VERSION, 'source_hashes': hashes, 'pages': [], 'skipped_sources': []}
            for index, name in enumerate(task['source_files'], 1):
                if Path(name).suffix.lower() == '.pdf':
                    bundle['pages'] += self.pdf(self.root / name, index, directory, engines)
                else:
                    bundle['skipped_sources'].append(name)
        bundle_path = directory / 'bundle.json'
        temporary = bundle_path.with_name('bundle.json.tmp')
        temporary.write_text(json.dumps(bundle, ensure_ascii=False), encoding='utf-8')
        temporary.replace(bundle_path)
        return bundle

    def load(self, directory):
        """A cached bundle, only if every image it names is still intact."""
        try:
            bundle = json.loads((directory / 'bundle.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return None
        if bundle.get('version') != PARSE_VERSION:
            return None
        files = [(p['image'], p['image_sha256']) for p in bundle['pages']]
        files += [(f['crop'], f['sha256']) for p in bundle['pages'] for f in p['figures']]
        if not all(Path(path).is_file() and digest(path) == sha for path, sha in files):
            return None
        return bundle

    def pdf(self, source, index, directory, engines):
        import pymupdf as fitz
        from PIL import Image
        directory.mkdir(parents=True, exist_ok=True)
        pages = []
        with fitz.open(source) as document:
            for number, page in enumerate(document, 1):
                raw_text = page.get_text(sort=True)
                route = text_route(raw_text)
                pixmap = page.get_pixmap(dpi=DPI, colorspace=fitz.csRGB, alpha=False, annots=False)
                image = Image.frombytes('RGB', (pixmap.width, pixmap.height), pixmap.samples)
                image_path = directory / f's{index:02d}_p{number:03d}.png'
                image.save(image_path, compress_level=1)
                scale_x, scale_y = image.width / page.rect.width, image.height / page.rect.height
                ocr, layout = self.engines(engines)
                if route == 'ocr':
                    _, lines = ocr.read(image)
                else:
                    lines = pdf_lines(page, scale_x, scale_y)
                detected = layout.detect(image)
                native = native_boxes(page, scale_x, scale_y) if route == 'text_layer' else []
                boxes = native or [list(item['box']) for item in detected if item['cls'] == 3]
                figures = []
                for position, box in enumerate(boxes, 1):
                    crop = directory / f's{index:02d}_p{number:03d}_f{position:02d}.png'
                    image.crop(tuple(round(v) for v in box)).save(crop)
                    figures.append({'bbox': [round(v, 1) for v in box], 'crop': str(crop), 'sha256': digest(crop),
                                    'detector': 'pdf_native' if native else 'doclayout_yolo'})
                pages.append({
                    'source': index, 'page': number, 'route': route, 'rotation': page.rotation,
                    'size_pt': [page.rect.width, page.rect.height], 'size_px': [image.width, image.height],
                    'image': str(image_path), 'image_sha256': digest(image_path), 'lines': lines,
                    'figures': figures,
                    'tables': [{'bbox': list(item['box']), 'confidence': item['confidence']}
                               for item in detected if item['cls'] == 5]})
        return pages

    def crop(self, image_path, box, destination):
        destination = Path(destination)
        if not destination.is_file():
            from PIL import Image
            destination.parent.mkdir(parents=True, exist_ok=True)
            temporary = destination.with_name(destination.name + '.tmp.png')
            with Image.open(image_path) as image:
                image.crop(tuple(round(v) for v in box)).save(temporary)
            temporary.replace(destination)
        return digest(destination)

    def encode(self, path, side):
        """Downscaled JPEG data URL; the PNG on disk stays the audited source."""
        from PIL import Image
        with Image.open(path) as image:
            image = image.convert('RGB')
            image.thumbnail((side, side))
            buffer = io.BytesIO()
            image.save(buffer, 'JPEG', quality=85)
        return 'data:image/jpeg;base64,' + base64.b64encode(buffer.getvalue()).decode('ascii')
