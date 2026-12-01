"""Read and write exam papers; the one place that knows the v2 directory layout.

Standard library only. Every consumer (validator, converter, pipeline, eval,
build_index) works on the single in-memory v1-shaped dict returned by load():

  paper.json         exam-questions/v2: paper, source, assets, materials,
                     option_sets and the ordered list of question ids
  questions/<id>.json exam-question/v2: one top-level question with its parts
  log.json           exam-log/v2: extraction status/tool/notes, per-node
                     needs_review/notes keyed by node path, per-unit review records
"""
import copy
import hashlib
import json
import os
import re
from pathlib import Path

V1 = 'exam-questions/v1'
V2 = 'exam-questions/v2'
QUESTION = 'exam-question/v2'
LOG = 'exam-log/v2'
FLAGS = ('needs_review', 'notes')
V1_KEYS = ('format', 'paper', 'source', 'extraction', 'assets', 'materials', 'option_sets', 'questions')
INDEX_KEYS = ('paper', 'source', 'assets', 'materials', 'option_sets')
ID = re.compile(r'^[A-Za-z0-9_-]+$')


class LayoutError(ValueError):
    """The paper cannot be split or joined without losing information."""


def dumps(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + '\n'


def atomic_write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(text, encoding='utf-8')
    temporary.replace(path)


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def split(data):
    """v1 dict -> (index, {question id: question file}, log). Never mutates data."""
    if data.get('format') != V1:
        raise LayoutError(f'not an {V1} paper: {data.get("format")!r}')
    unknown = sorted(set(data) - set(V1_KEYS))
    if unknown:
        raise LayoutError(f'unknown top-level keys: {unknown}')
    paper_id = (data.get('paper') or {}).get('id')
    if not isinstance(paper_id, str) or not paper_id:
        raise LayoutError('paper.id is missing')
    data = copy.deepcopy(data)
    nodes = {}

    def take(node, path):
        if not isinstance(node, dict):
            raise LayoutError(f'{path}: node is not an object')
        flags = {key: node.pop(key) for key in FLAGS if key in node}
        if flags:
            if path in nodes:
                raise LayoutError(f'{path}: node path is not unique')
            nodes[path] = flags
        parts = node.get('parts')
        if isinstance(parts, list):
            seen = set()
            for part in parts:
                part_id = part.get('id') if isinstance(part, dict) else None
                if not isinstance(part_id, str) or not ID.match(part_id) or part_id in seen:
                    raise LayoutError(f'{path}: part id missing, invalid or duplicated: {part_id!r}')
                seen.add(part_id)
                take(part, f'{path}/{part_id}')

    for material_id, material in (data.get('materials') or {}).items():
        take(material, material_id)
    questions = {}
    for node in data['questions']:
        question_id = node.get('id') if isinstance(node, dict) else None
        if not isinstance(question_id, str) or not ID.match(question_id) or question_id in questions:
            raise LayoutError(f'question id missing, invalid or duplicated: {question_id!r}')
        if question_id in (data.get('materials') or {}):
            raise LayoutError(f'question id collides with a material id: {question_id}')
        if 'format' in node or 'paper' in node:
            raise LayoutError(f'{question_id}: node uses a reserved key (format/paper)')
        take(node, question_id)
        questions[question_id] = {'format': QUESTION, 'paper': paper_id, **node}
    index = {'format': V2}
    index.update((key, data[key]) for key in INDEX_KEYS if key in data)
    index['questions'] = list(questions)
    log = {'format': LOG, 'paper': paper_id, 'extraction': data['extraction']}
    if nodes:
        log['nodes'] = nodes
    return index, questions, log


def find_node(data, path):
    """Locate 'm001' (material) or 'q016/p2' (question path) in a v1 dict."""
    first, *rest = path.split('/')
    if not rest and first in (data.get('materials') or {}):
        return data['materials'][first]
    siblings = data.get('questions', [])
    node = None
    for part in [first] + rest:
        node = next((item for item in siblings if isinstance(item, dict) and item.get('id') == part), None)
        if node is None:
            raise LayoutError(f'log.json refers to a missing node: {path}')
        siblings = node.get('parts') or []
    return node


def join(index, questions, log):
    """(index, question files, log) -> the v1-shaped dict they were split from."""
    data = {'format': V1}
    data.update((key, copy.deepcopy(index[key])) for key in INDEX_KEYS if key in index)
    data['extraction'] = copy.deepcopy(log.get('extraction', {}))
    data['questions'] = []
    for question_id in index.get('questions', []):
        if question_id not in questions:
            raise LayoutError(f'missing question file: {question_id}')
        node = {key: value for key, value in copy.deepcopy(questions[question_id]).items()
                if key not in ('format', 'paper')}
        data['questions'].append(node)
    for path, flags in (log.get('nodes') or {}).items():
        find_node(data, path).update(copy.deepcopy(flags))
    return data


def paper_path(path):
    path = Path(path)
    return path / 'paper.json' if path.is_dir() or path.suffix != '.json' else path


def read_dir(path):
    """Raw v2 files of one paper directory: (index, {id: question file}, log)."""
    directory = paper_path(path).parent
    index = read_json(directory / 'paper.json')
    if index.get('format') != V2:
        raise LayoutError(f'not an {V2} paper: {directory}')
    questions = {}
    for question_id in index.get('questions', []):
        if not isinstance(question_id, str) or not ID.match(question_id):
            raise LayoutError(f'invalid question id in paper.json: {question_id!r}')
        file = directory / 'questions' / f'{question_id}.json'
        if not file.is_file():
            raise LayoutError(f'missing question file: questions/{question_id}.json')
        questions[question_id] = read_json(file)
    log_file = directory / 'log.json'
    if not log_file.is_file():
        raise LayoutError('missing log.json')
    return index, questions, read_json(log_file)


def load(path):
    """A v1 paper.json or a v2 directory -> one v1-shaped dict."""
    file = paper_path(path)
    data = read_json(file)
    if data.get('format') == V2:
        return join(*read_dir(file))
    return data


def status(path):
    """extraction.status of a v1 or v2 paper, or None when there is no readable paper."""
    file = paper_path(path)
    try:
        data = read_json(file)
        if data.get('format') == V2:
            return read_json(file.parent / 'log.json').get('extraction', {}).get('status')
        return data.get('extraction', {}).get('status')
    except (OSError, ValueError):
        return None


def write_dir(directory, index, questions, log):
    """Questions first, paper.json next, log.json (which carries the status) last."""
    directory = Path(directory)
    for question_id, value in questions.items():
        atomic_write(directory / 'questions' / f'{question_id}.json', dumps(value))
    atomic_write(directory / 'paper.json', dumps(index))
    atomic_write(directory / 'log.json', dumps(log))
    wanted = {f'{question_id}.json' for question_id in index['questions']}
    for stale in (directory / 'questions').glob('*.json'):
        if stale.name not in wanted:
            stale.unlink()


def digest(path):
    """Hash of everything a human might edit in one paper directory (not assets)."""
    directory = paper_path(path).parent
    if not (directory / 'paper.json').is_file():
        return None
    files = [directory / 'paper.json', directory / 'log.json'] + sorted((directory / 'questions').glob('*.json'))
    total = hashlib.sha256()
    for file in files:
        if file.is_file():
            total.update(os.path.relpath(file, directory).replace('\\', '/').encode() + b'\0')
            total.update(file.read_bytes() + b'\0')
    return total.hexdigest()
