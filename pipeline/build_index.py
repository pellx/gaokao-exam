"""Build or verify the root Index.json (format exam-library-index/v2).

  python -I pipeline/build_index.py                         # from the working tree, writes Index.json
  python -I pipeline/build_index.py --commit main           # from a commit (or any tree-ish)
  python -I pipeline/build_index.py --check [--commit X]    # compare with Index.json (of X), ignoring
                                                            # generated_at / generated_from
  python -I pipeline/build_index.py --output PATH           # write somewhere else

The index is a tree 学科 -> 年份 -> 考试类型 -> 区县/学校 -> 试卷 with a small summary
at every level; see pipeline/docs/INDEX_FORMAT.md. It depends only on repository
content: pipeline/manifests/ (catalog, entries, files, source pages) and parsed/
(read through paper_io.load). raw/ and pipeline/state/ are never read, so the
same commit gives the same index on every machine, with or without raw/. A
working tree and a commit with the same content give the same index, apart
from generated_at and generated_from.

Standard library only. Run with Python -I.
"""
import argparse
import collections
import contextlib
import csv
import hashlib
import importlib.util
import io
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
DESTINATION = ROOT / 'Index.json'
FORMAT = 'exam-library-index/v2'
DELTA_FORMAT = 'exam-library-index-delta/v2'
MANIFESTS = 'pipeline/manifests'
CATALOG = f'{MANIFESTS}/papers_catalog.json'
ENTRIES = f'{MANIFESTS}/entries.csv'
FILES = f'{MANIFESTS}/files.csv'
SOURCE_PAGES = f'{MANIFESTS}/source_pages.json'
IGNORED_FOR_CHECK = ('generated_at', 'generated_from')

SUBJECTS = ('语文', '数学', '英语', '物理', '化学', '生物', '政治', '历史', '地理')
KINDS = ('零模', '一模', '二模', '三模')
DISTRICTS = ('东城', '西城', '朝阳', '海淀', '丰台', '石景山', '通州', '顺义', '昌平', '大兴',
             '房山', '门头沟', '怀柔', '平谷', '密云', '延庆', '燕山')
RESULT_STATUSES = ('verified', 'needs_review', 'draft')
STATUSES = RESULT_STATUSES + ('invalid', 'unprocessed', 'no_original')
STATUS_LEGEND = {
    'verified': '已验收（完成）：逐题核对通过',
    'needs_review': '有结果，含需人工复核的内容',
    'draft': '有结果，只完成提取，未经复核',
    'invalid': '有结果目录，但无法读取或状态未知',
    'unprocessed': '有原卷附件，尚无结果',
    'no_original': '没有原卷附件（只保存了来源网页），尚无结果',
}
PIPELINE = {
    'version': 'pipeline-v2',
    'readme': 'README.md',
    'entrypoint': 'pipeline/run.py',
    'question_format': 'pipeline/docs/QUESTION_JSON_FORMAT.md',
    'question_schema': 'pipeline/docs/question-json-v2.schema.json',
    'index_format': 'pipeline/docs/INDEX_FORMAT.md',
    'manifests': [CATALOG, ENTRIES, FILES, SOURCE_PAGES],
    'rebuild_index': 'python -I pipeline/build_index.py',
}
RUN_KEYS = ('kind', 'pipeline', 'prompt_version', 'started_at', 'finished_at', 'wall_seconds',
            'model_calls', 'cache_hits', 'model_seconds', 'prompt_tokens', 'cached_tokens',
            'completion_tokens', 'models')
RUN_TOTALS = ('wall_seconds', 'model_seconds', 'model_calls', 'cache_hits',
              'prompt_tokens', 'cached_tokens', 'completion_tokens')
COPY = re.compile(r'-(copy-\d+)\.[^./]+$')
COPY_KEY = re.compile(r'^(.*)\|copy-\d+$')

_spec = importlib.util.spec_from_file_location('gaokao_paper_io', Path(__file__).resolve().parent / 'paper_io.py')
paper_io = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(paper_io)


class BuildError(RuntimeError):
    pass


# ---------------------------------------------------------------- workspaces

class Workspace:
    """Repository content to index.

    root    a directory holding (at least) every *.json file under parsed/ and pipeline/manifests/
    files   {repo path: (bytes, git blob id)} of every file under parsed/
    origin  where the content came from (written as generated_from)
    """

    def __init__(self, root, files, origin):
        self.root, self.files, self.origin = Path(root), dict(files), origin


def git(root, *args, data=None):
    result = subprocess.run(['git', '-C', str(root), *args], input=data, capture_output=True)
    if result.returncode:
        raise BuildError(f'git {" ".join(args)}: {result.stderr.decode("utf-8", "replace").strip()}')
    return result.stdout


def blob_id(data):
    return hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest()


def git_toplevel(root):
    if not shutil.which('git'):
        return None
    result = subprocess.run(['git', '-C', str(root), 'rev-parse', '--show-toplevel'], capture_output=True)
    return Path(result.stdout.decode('utf-8').strip()).resolve() if result.returncode == 0 else None


def blob_sizes(root, blobs, options=()):
    """Object sizes for an ordered sequence of blobs already in the object database."""
    out = git(root, *options, 'cat-file', '--batch-check=%(objectsize)',
              data=('\n'.join(blobs) + '\n').encode()).decode().split()
    return [int(size) for size in out]


def path_listing(root, names, git_dir=None):
    """{path: (bytes, blob)} exactly as Git stores these working-tree files."""
    options = [f'--git-dir={git_dir}', f'--work-tree={root}'] if git_dir else []
    blobs = git(root, *options, 'hash-object', '-w', '--stdin-paths',
                data=('\n'.join(names) + '\n').encode('utf-8')).decode().split()
    # hash-object applies text filters (for example CRLF -> LF), so the blob
    # size can differ from stat().st_size on disk.
    sizes = blob_sizes(root, blobs, options)
    return {n: (size, b) for n, b, size in zip(names, blobs, sizes)}


def disk_workspace(root=None):
    """The working tree. Inside a git repository, untracked files count and ignored files do not."""
    root = Path(root or ROOT)
    files, head = {}, None
    if git_toplevel(root) == root.resolve():
        out = git(root, 'ls-files', '-z', '--cached', '--others', '--exclude-standard', '--', 'parsed')
        names = sorted({n for n in out.decode('utf-8').split('\0') if n and (root / n).is_file()})
        if names:
            files = path_listing(root, names)
        head = subprocess.run(['git', '-C', str(root), 'rev-parse', '--verify', '--quiet', 'HEAD'],
                              capture_output=True).stdout.decode().strip() or None
    elif (root / 'parsed').is_dir():
        names = sorted((Path(directory) / name).relative_to(root).as_posix()
                       for directory, _, filenames in os.walk(root / 'parsed')
                       for name in filenames)
        if names and shutil.which('git'):
            # Use the same Git text conversion as a real working tree, without
            # requiring the plain directory itself to be a repository.
            with tempfile.TemporaryDirectory() as temporary:
                subprocess.run(['git', 'init', '-q', '--bare', temporary], check=True, capture_output=True)
                files = path_listing(root, names, temporary)
        else:
            for name in names:
                data = (root / name).read_bytes()
                files[name] = (len(data), blob_id(data))
    return Workspace(root, files, {'kind': 'working_tree', 'head': head})


def tree_listing(repo, treeish, *prefixes):
    """{path: (mode, blob, bytes)} of the files under prefixes in a tree-ish."""
    out = git(repo, 'ls-tree', '-r', '-l', '-z', treeish, '--', *prefixes)
    listing = {}
    for entry in filter(None, out.split(b'\0')):
        meta, path = entry.split(b'\t', 1)
        mode, kind, blob, size = meta.decode().split()
        if kind == 'blob':
            listing[path.decode('utf-8')] = (mode, blob, int(size))
    return listing


def blob_contents(repo, blobs):
    """{blob: bytes} via one git cat-file --batch call."""
    blobs = sorted(set(blobs))
    if not blobs:
        return {}
    out = git(repo, 'cat-file', '--batch', data=('\n'.join(blobs) + '\n').encode())
    result, position = {}, 0
    for blob in blobs:
        header_end = out.index(b'\n', position)
        _, kind, size = out[position:header_end].decode().split()
        start = header_end + 1
        result[blob] = out[start:start + int(size)]
        position = start + int(size) + 1
    return result


@contextlib.contextmanager
def git_workspace(repo, treeish, origin=None):
    """A commit (or tree) of repo: its parsed/**/*.json and manifests are unpacked to a
    temporary directory; sizes and blob ids of all parsed/ files come from git ls-tree."""
    repo = Path(repo)
    tree = git(repo, 'rev-parse', '--verify', f'{treeish}^{{tree}}').decode().strip()
    if origin is None:
        commit = subprocess.run(['git', '-C', str(repo), 'rev-parse', '--verify', '--quiet', f'{treeish}^{{commit}}'],
                                capture_output=True).stdout.decode().strip()
        origin = {'kind': 'commit', 'commit': commit or None, 'tree': tree}
    listing = tree_listing(repo, tree, 'parsed', MANIFESTS)
    wanted = {path: blob for path, (_, blob, _) in listing.items()
              if path.startswith(MANIFESTS + '/') or (path.startswith('parsed/') and path.endswith('.json'))}
    contents = blob_contents(repo, wanted.values())
    with tempfile.TemporaryDirectory(prefix='index-') as scratch:
        for path, blob in wanted.items():
            target = Path(scratch, *PurePosixPath(path).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(contents[blob])
        files = {p: (size, blob) for p, (_, blob, size) in listing.items() if p.startswith('parsed/')}
        yield Workspace(scratch, files, origin)


# ---------------------------------------------------------------- manifests

def catalog_key(item):
    return '|'.join('' if item.get(field) is None else str(item.get(field))
                    for field in ('year', 'kind', 'region_or_school', 'subject', 'variant'))


def read_manifest(ws, name):
    path = ws.root / name
    if not path.is_file():
        return None
    text = path.read_text(encoding='utf-8-sig')
    return json.loads(text) if name.endswith('.json') else list(csv.DictReader(io.StringIO(text)))


def number(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def text(value):
    value = '' if value is None else str(value).strip()
    return value or None


def load_manifests(ws):
    """{'entries': [merged entry in catalog order], 'by_key': {...}, 'problems': [...], 'duplicate_keys': {...}}"""
    catalog = read_manifest(ws, CATALOG) or []
    rows = {row['entry_key']: row for row in read_manifest(ws, ENTRIES) or []}
    files = collections.defaultdict(list)
    for row in read_manifest(ws, FILES) or []:
        files[row['entry_key']].append(row)
    pages = {row['entry_key']: row for row in read_manifest(ws, SOURCE_PAGES) or []}
    problems, entries, by_key, positions = [], [], {}, collections.defaultdict(list)
    for position, item in enumerate(catalog):
        key = catalog_key(item)
        positions[key].append(position)
        if key in by_key:
            continue
        row = rows.get(key)
        if row is None:
            problems.append(f'catalog entry missing from entries.csv: {key}')
        entry = {'key': key, 'item': item, 'row': row or {}, 'files': files.get(key, []), 'page': pages.get(key)}
        entries.append(entry)
        by_key[key] = entry
    problems += [f'entries.csv entry not in catalog: {k}' for k in sorted(set(rows) - set(by_key))]
    problems += [f'files.csv entry not in catalog: {k}' for k in sorted(set(files) - set(by_key))]
    problems += [f'source_pages.json entry not in catalog: {k}' for k in sorted(set(pages) - set(by_key))]
    shared = collections.defaultdict(set)      # attachment sha256 -> entry keys holding it
    for key, rows_of_key in files.items():
        for row in rows_of_key:
            if row.get('file_type') != '来源网页' and text(row.get('sha256')):
                shared[row['sha256'].strip()].add(key)
    for entry in entries:
        entry['shared'] = shared
    return {'entries': entries, 'by_key': by_key, 'problems': problems,
            'duplicate_keys': {k: v for k, v in sorted(positions.items()) if len(v) > 1}}


def attachments(entry):
    return [row for row in entry['files'] if row.get('file_type') != '来源网页'] if entry else []


# ---------------------------------------------------------------- results

def paper_dir(name):
    """parsed/<学科>/<年份>/<类型>/<原卷文件名>/... -> that directory, or None."""
    parts = PurePosixPath(name).parts
    return '/'.join(parts[:5]) if len(parts) >= 6 and parts[0] == 'parsed' else None


def result_dirs(ws):
    """({paper directory: {relative name: (bytes, blob)}}, [stray parsed/ files])."""
    dirs, stray = collections.defaultdict(dict), []
    for name, value in ws.files.items():
        directory = paper_dir(name)
        if directory is None:
            stray.append(name)
        else:
            dirs[directory][name[len(directory) + 1:]] = value
    return dict(sorted(dirs.items())), sorted(stray)


def content_digest(listing):
    """sha256 over '<relative path>\\t<bytes>\\t<git blob id>\\n' for every file, sorted by path."""
    total = hashlib.sha256()
    for name in sorted(listing):
        size, blob = listing[name]
        total.update(f'{name}\t{size}\t{blob}\n'.encode('utf-8'))
    return total.hexdigest()


def counter(values):
    return dict(sorted(collections.Counter(values).items(), key=lambda kv: (-kv[1], str(kv[0]))))


def node_score(node):
    if isinstance(node.get('score'), (int, float)) and not isinstance(node.get('score'), bool):
        return node['score']
    if node.get('parts'):
        scores = [node_score(part) for part in node['parts']]
        return None if None in scores else sum(scores)
    return None


def leaves(nodes, answer=False, analysis=False):
    """(leaf, has answer here or above, has analysis here or above)."""
    for node in nodes:
        here_answer, here_analysis = answer or 'answer' in node, analysis or 'analysis' in node
        if node.get('parts'):
            yield from leaves(node['parts'], here_answer, here_analysis)
        else:
            yield node, here_answer, here_analysis


def flagged(data):
    """(nodes with needs_review, node notes) over materials and all question nodes."""
    review = notes = 0
    stack = list((data.get('materials') or {}).values()) + list(data.get('questions') or [])
    while stack:
        node = stack.pop()
        if not isinstance(node, dict):
            continue
        review += node.get('needs_review') is True
        notes += len(node.get('notes') or [])
        stack.extend(node.get('parts') or [])
    return review, notes


def units_summary(units):
    rows = [unit for unit in (units or {}).values() if isinstance(unit, dict)] if isinstance(units, dict) else []
    if not rows:
        return None
    return {
        'total': len(rows),
        'by_kind': counter(unit.get('kind') or 'unknown' for unit in rows),
        'by_status': counter(unit.get('status') or 'unknown' for unit in rows),
        'by_tier': counter(unit.get('tier') or 'none' for unit in rows),
        'repaired': sum((number(unit.get('rounds')) or 0) > 0 for unit in rows),
        'audited': sum(unit.get('audit') in ('pass', 'miss') for unit in rows),
        'audit_miss': sum(unit.get('audit') == 'miss' for unit in rows),
    }


def processing_block(extraction, log):
    """Tool, creation time and per-run timing from log.json processing; null when not recorded."""
    block = {'tool': extraction.get('tool'), 'created_at': extraction.get('created_at'),
             'timing_known': False, 'started_at': None, 'finished_at': None,
             **{name: None for name in RUN_TOTALS}, 'models': None, 'runs': []}
    runs = (log.get('processing') or {}).get('runs') if isinstance(log.get('processing'), dict) else None
    runs = [{key: run.get(key) for key in RUN_KEYS} for run in runs or [] if isinstance(run, dict)]
    if not runs:
        return block
    block['runs'] = runs
    for name in RUN_TOTALS:
        values = [number(run[name]) for run in runs]
        if None not in values:
            block[name] = round(sum(values), 3) if any(isinstance(v, float) for v in values) else sum(values)
    starts = [run['started_at'] for run in runs if isinstance(run['started_at'], str)]
    ends = [run['finished_at'] for run in runs if isinstance(run['finished_at'], str)]
    block['started_at'] = min(starts) if starts else None
    block['finished_at'] = max(ends) if ends else None
    block['models'] = sorted({m for run in runs for m in (run['models'] or []) if isinstance(m, str)})
    block['timing_known'] = block['wall_seconds'] is not None
    return block


def read_result(ws, directory, listing):
    """Everything the index needs from one result directory (no manifests involved)."""
    info = {'path': directory, 'id': None, 'paper': {}, 'status': 'invalid', 'error': None,
            'format': None, 'source': None, 'answers': [],
            'digest': content_digest(listing), 'files': len(listing),
            'bytes': sum(size for size, _ in listing.values())}
    try:
        data = paper_io.load(ws.root / directory)
        raw = paper_io.read_json(ws.root / directory / 'paper.json')
        log = paper_io.read_json(ws.root / directory / 'log.json') if raw.get('format') == paper_io.V2 else {}
    except (OSError, ValueError) as error:
        info['error'] = str(error)
        return info
    paper = data.get('paper') or {}
    extraction = data.get('extraction') or {}
    source = data.get('source') or {}
    status = extraction.get('status')
    resolve = lambda ref: posixpath.normpath(posixpath.join(directory, ref)) if ref else None
    questions = [q for q in data.get('questions') or [] if isinstance(q, dict)]
    leaf_rows = list(leaves(questions))
    scores = [node_score(q) for q in questions]
    referenced = {asset.get('path') for asset in (data.get('assets') or {}).values() if isinstance(asset, dict)}
    present = {name for name in listing if name.startswith('assets/')}
    review_nodes, node_notes = flagged(data)
    units = log.get('units') if isinstance(log.get('units'), dict) else None
    info.update({
        'id': paper.get('id'), 'paper': paper, 'format': raw.get('format'),
        'status': status if status in RESULT_STATUSES else 'invalid',
        'source': (resolve(source.get('file')), source.get('sha256')),
        'answers': [(resolve(a.get('file')), a.get('sha256')) for a in source.get('answer_files') or []
                    if isinstance(a, dict)],
        'result': {
            'path': directory, 'format': raw.get('format'), 'content_digest': info['digest'],
            'files': info['files'], 'bytes': info['bytes'],
            'source_file': resolve(source.get('file')),
            'answer_files': [resolve(a.get('file')) for a in source.get('answer_files') or [] if isinstance(a, dict)],
            'page_count': source.get('page_count'),
            'questions': {
                'top_level': len(questions), 'leaf': len(leaf_rows),
                'by_type': dict(sorted(collections.Counter(leaf.get('type') or 'unknown'
                                                           for leaf, _, _ in leaf_rows).items())),
                'with_answer': sum(a for _, a, _ in leaf_rows),
                'with_analysis': sum(b for _, _, b in leaf_rows),
                'total_score': None if None in scores or not scores else sum(scores),
            },
            'materials': len(data.get('materials') or {}),
            'option_sets': len(data.get('option_sets') or {}),
            'assets': {'count': len(referenced),
                       'bytes': sum(listing[p][0] for p in referenced if p in listing),
                       'missing': sum(p not in listing for p in referenced),
                       'unreferenced': len(present - referenced)},
        },
        'review': {
            'needs_review_nodes': review_nodes,
            'human_queue': None if units is None else sum(
                isinstance(u, dict) and u.get('kind', 'question') == 'question' and u.get('status') == 'human_queue'
                for u in units.values()),
            'units': units_summary(units),
            'notes': {'paper': len(extraction.get('notes') or []), 'nodes': node_notes},
        },
        'processing': processing_block(extraction, log),
    })
    if status not in RESULT_STATUSES:
        info['error'] = f'unknown extraction.status {status!r}'
    return info


def describe_result(ws, directory):
    """read_result for one directory of ws, or None when it has no paper.json."""
    listing = {name[len(directory) + 1:]: value for name, value in ws.files.items()
               if name.startswith(directory + '/')}
    return read_result(ws, directory, listing) if 'paper.json' in listing else None


# ---------------------------------------------------------------- paper nodes

def sources_of(entry, info):
    """Every known origin of a paper: source web pages, then each downloaded attachment."""
    if entry is None:
        return []
    item, items, seen = entry['item'], [], set()
    files = attachments(entry)
    file_urls = {row.get('url') for row in files}
    saved_page = entry.get('page')
    saved = None
    if saved_page:
        saved = {'file': saved_page.get('file'), 'bytes': number(saved_page.get('bytes')),
                 'sha256': text(saved_page.get('sha256')), 'status': text(saved_page.get('status'))}

    def page(url, role):
        if not url or url in seen:
            return
        seen.add(url)
        record = {'type': 'page', 'role': role, 'url': url}
        if saved and saved_page.get('url') == url:
            record['saved'] = saved
        items.append(record)

    page(item.get('primary_url') or entry['row'].get('primary_url'), 'primary')
    for url in item.get('source_urls') or []:
        if url not in file_urls:
            page(url, 'alternate')
    for url in item.get('catalog_urls') or []:
        page(url, 'catalog')
    if saved_page:
        page(saved_page.get('url'), 'saved')

    used = {}
    if info and info.get('source'):
        for role, refs in (('source', [info['source']]), ('answer', info.get('answers') or [])):
            for path, sha in refs:
                paths = [row for row in files if row.get('local_path', '').replace('\\', '/') == path]
                hits = paths or [row for row in files if sha and row.get('sha256') == sha][:1]
                for row in hits:
                    used.setdefault(id(row), role)
    first = {}
    for row in files:
        path = row.get('local_path', '').replace('\\', '/') or None
        sha = text(row.get('sha256'))
        copy = COPY.search(path or '')
        items.append({
            'type': 'attachment', 'url': text(row.get('url')), 'local_path': path,
            'file_type': PurePosixPath(path).suffix.lstrip('.').lower() if path else None,
            'bytes': number(row.get('bytes')), 'sha256': sha,
            'download_status': text(row.get('status')),
            'copy': copy.group(1) if copy else None,
            'duplicate_of': first.get(sha) if sha else None,
            'same_file_in': sorted(entry['shared'].get(sha, set()) - {entry['key']}) if sha else [],
            'used_by_result': used.get(id(row)),
        })
        if sha:
            first.setdefault(sha, path)
    return items


def status_of(entry, info):
    if info is not None:
        return info['status']
    return 'unprocessed' if attachments(entry) else 'no_original'


def paper_node(entry, info):
    """One paper: catalog entry (may be None for results outside the catalog) plus its result (may be None)."""
    item = entry['item'] if entry else {}
    row = entry['row'] if entry else {}
    paper = (info or {}).get('paper') or {}
    result = info.get('result') if info else None
    count = number(item.get('question_count'))
    catalog = None
    if entry:
        catalog = {'sequence': number(row.get('sequence')), 'question_count': count,
                   'count_status': text(item.get('count_status')), 'count_basis': text(item.get('count_basis')),
                   'access': text(item.get('access')), 'verification_note': text(item.get('verification_note'))}
    if result is not None:
        result = dict(result)
        result['matches_catalog_count'] = None if count is None else count == result['questions']['top_level']
        names = {row.get('local_path', '').replace('\\', '/') for row in attachments(entry)}
        result['source_in_manifest'] = result['source_file'] in names
        if info['error']:                                  # readable, but with an unknown status
            result['error'] = info['error']
    elif info is not None:          # unreadable result directory
        result = {'path': info['path'], 'format': info['format'], 'content_digest': info['digest'],
                  'files': info['files'], 'bytes': info['bytes'], 'error': info['error']}
    key = entry['key'] if entry else info.get('id')
    return {
        'entry_key': key,
        'title': text(item.get('title')) or paper.get('title'),
        'district': text(row.get('district')) or paper.get('district'),
        'region_or_school': text(item.get('region_or_school')) if entry else None,
        'school': paper.get('school'),
        'variant': text(item.get('variant')) if entry else paper.get('variant'),
        'academic_year': paper.get('academic_year'),
        'exam_date': paper.get('exam_date'),
        'status': status_of(entry, info),
        'catalog': catalog,
        'sources': sources_of(entry, info),
        'result': result,
        'review': info.get('review') if info else None,
        'processing': info.get('processing') if info else None,
    }


# ---------------------------------------------------------------- tree and summaries

def pct(part, whole):
    return round(100 * part / whole, 1) if whole else None


def tally(nodes):
    counts = {status: 0 for status in STATUSES}
    questions = 0
    for node in nodes:
        counts[node['status']] += 1
        questions += ((node.get('result') or {}).get('questions') or {}).get('leaf') or 0
    processed = sum(counts[s] for s in RESULT_STATUSES + ('invalid',))
    return {'total': len(nodes), **counts, 'processed': processed,
            'verified_pct': pct(counts['verified'], len(nodes)),
            'processed_pct': pct(processed, len(nodes)), 'questions': questions}


def ordered(keys, order=(), reverse=False):
    keys = set(keys)
    rank = {k: i for i, k in enumerate(order)}
    known = sorted((k for k in keys if k in rank), key=rank.get)
    rest = sorted((k for k in keys if k not in rank), reverse=reverse)
    return known + rest


def region_order(name, district):
    rank = DISTRICTS.index(district) if district in DISTRICTS else len(DISTRICTS)
    return (rank, district or '', name != district, name)


def build_tree(placed):
    """placed: [(entry, node)] -> {学科: {summary, years: {年份: {summary, kinds: {类型: {summary, regions: ...}}}}}}"""
    nested = collections.defaultdict(lambda: collections.defaultdict(lambda: collections.defaultdict(
        lambda: collections.defaultdict(list))))
    for entry, node in placed:
        item = entry['item']
        nested[item.get('subject')][str(item.get('year'))][item.get('kind')][item.get('region_or_school')].append(node)
    tree = {}
    for subject in ordered(nested, SUBJECTS):
        years, subject_nodes = {}, []
        for year in ordered(nested[subject], reverse=True):
            kinds, year_nodes = {}, []
            for kind in ordered(nested[subject][year], KINDS):
                regions = nested[subject][year][kind]
                district_of = {name: next((p['district'] for p in papers if p['district']), None)
                               for name, papers in regions.items()}
                block, kind_nodes = {}, []
                for name in sorted(regions, key=lambda n: region_order(n, district_of[n])):
                    papers = sorted(regions[name], key=lambda p: (p['variant'] or '', p['entry_key'] or ''))
                    block[name] = {'district': district_of[name], 'summary': tally(papers), 'papers': papers}
                    kind_nodes += papers
                kinds[kind] = {'summary': tally(kind_nodes), 'regions': block}
                year_nodes += kind_nodes
            years[year] = {'summary': tally(year_nodes), 'kinds': kinds}
            subject_nodes += year_nodes
        tree[subject] = {'summary': tally(subject_nodes), 'years': years}
    return tree


def iter_papers(index):
    """Every paper node of a full index's tree, in tree order."""
    for subject in index.get('subjects', {}).values():
        for year in subject['years'].values():
            for kind in year['kinds'].values():
                for region in kind['regions'].values():
                    yield from region['papers']


def processing_summary(nodes):
    known = [n['processing'] for n in nodes if n.get('processing') and n['processing']['timing_known']]
    summary = {'papers_with_results': sum(n.get('processing') is not None for n in nodes),
               'papers_with_timing': len(known)}
    for name in RUN_TOTALS:
        values = [p[name] for p in known if p[name] is not None]
        summary[name] = (round(sum(values), 3) if any(isinstance(v, float) for v in values) else sum(values)) \
            if values else None
    return summary


def consistency(info):
    """Disagreements between paper.id, the paper's own fields and its directory."""
    paper, problems = info['paper'], []
    parts = (info['id'] or '').split('|')
    if len(parts) != 5:
        return [f'paper.id is not year|kind|region|subject|variant: {info["id"]!r}']
    year, kind, _, subject, _ = parts
    if str(paper.get('year')) != year:
        problems.append(f'paper.year={paper.get("year")} but id year={year}')
    if paper.get('kind') != kind:
        problems.append(f'paper.kind={paper.get("kind")} but id kind={kind}')
    if paper.get('subject') != subject:
        problems.append(f'paper.subject={paper.get("subject")} but id subject={subject}')
    dirs = info['path'].split('/')
    if (dirs[1], dirs[2], dirs[3]) != (subject, year, kind):
        problems.append(f'directory {dirs[1]}/{dirs[2]}/{dirs[3]} but id says {subject}/{year}/{kind}')
    return problems


def build(ws):
    """The full v2 index of a workspace."""
    manifests = load_manifests(ws)
    by_key = manifests['by_key']
    dirs, stray = result_dirs(ws)
    infos, incomplete = [], []
    for directory, listing in dirs.items():
        if 'paper.json' in listing:
            infos.append(read_result(ws, directory, listing))
        else:
            incomplete.append({'path': directory, 'files': len(listing),
                               'bytes': sum(size for size, _ in listing.values())})
    unreadable = [{'path': i['path'], 'error': i['error']} for i in infos if i['id'] is None]
    matched, unmatched = collections.defaultdict(list), []
    for info in infos:
        if info['id'] in by_key:
            matched[info['id']].append(info)
        elif info['id'] is not None:
            copy = COPY_KEY.match(info['id'])
            hint = copy.group(1) + '|' if copy and copy.group(1) + '|' in by_key else None
            unmatched.append({'path': info['path'], 'id': info['id'], 'status': info['status'],
                              'content_digest': info['digest'], 'copy_of_catalog_key': hint})
    rank = {s: i for i, s in enumerate(STATUSES)}
    chosen = {key: min(hits, key=lambda i: (rank[i['status']], i['path'])) for key, hits in matched.items()}

    placed = [(entry, paper_node(entry, chosen.get(entry['key']))) for entry in manifests['entries']]
    nodes = [node for _, node in placed]
    overall = tally(nodes)
    overall['percent'] = {status: pct(overall[status], overall['total']) for status in STATUSES}

    def group(field, order=(), reverse=False):
        groups = collections.defaultdict(list)
        for entry, node in placed:
            groups[str(entry['item'].get(field))].append(node)
        return {key: tally(groups[key]) for key in ordered(groups, order, reverse)}

    return {
        'format': FORMAT,
        'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'generated_from': ws.origin,
        'pipeline': PIPELINE,
        'status_legend': STATUS_LEGEND,
        'summary': {
            'overall': overall,
            'by_subject': group('subject', SUBJECTS),
            'by_year': group('year', reverse=True),
            'by_kind': group('kind', KINDS),
            'results': {
                'directories': len(dirs), 'with_paper_json': len(infos), 'in_tree': len(chosen),
                'formats': counter(i['format'] or 'unreadable' for i in infos),
                'statuses': counter(i['status'] for i in infos),
            },
            'processing': processing_summary(nodes),
        },
        'subjects': build_tree(placed),
        'anomalies': {
            'incomplete_results': incomplete,
            'unreadable_results': unreadable,
            'unmatched_results': unmatched,
            'duplicate_results': {key: [i['path'] for i in sorted(hits, key=lambda i: i['path'])]
                                  for key, hits in sorted(matched.items()) if len(hits) > 1},
            'inconsistent_metadata': [{'path': i['path'], 'id': i['id'], 'problems': consistency(i)}
                                      for i in infos if i['id'] is not None and consistency(i)],
            'stray_files': stray,
            'duplicate_catalog_keys': manifests['duplicate_keys'],
            'manifest_problems': manifests['problems'],
        },
    }


def node_for_dir(ws, manifests, directory):
    """The paper node for one result directory (the delta row), or None without paper.json."""
    info = describe_result(ws, directory)
    if info is None:
        return None
    return paper_node(manifests['by_key'].get(info['id']), info)


# ---------------------------------------------------------------- command line

def dumps(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + '\n'


def comparable(index):
    return {k: v for k, v in index.items() if k not in IGNORED_FOR_CHECK}


def differences(actual, expected, limit=10):
    """Readable list of what differs between two full indexes."""
    if actual.get('format') != expected.get('format'):
        return [f'format {actual.get("format")!r} != {expected.get("format")!r}']
    out = [f'{k} differs' for k in sorted(set(comparable(actual)) | set(comparable(expected)))
           if k != 'subjects' and actual.get(k) != expected.get(k)]
    have = {n['entry_key']: n for n in iter_papers(actual)}
    want = {n['entry_key']: n for n in iter_papers(expected)}
    out += [f'paper {k}' for k in sorted(set(have) | set(want)) if have.get(k) != want.get(k)]
    if not out and actual.get('subjects') != expected.get('subjects'):
        out.append('subjects tree differs')
    return out[:limit]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--commit', help='build from this commit (or tree-ish) instead of the working tree')
    parser.add_argument('--check', action='store_true',
                        help='verify Index.json (the working-tree file, or COMMIT:Index.json) without writing')
    parser.add_argument('--output', type=Path, help=f'where to write (default {DESTINATION.name} in the project root)')
    parser.add_argument('--root', type=Path, default=ROOT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    root = args.root
    try:
        if args.commit:
            with git_workspace(root, args.commit) as ws:
                expected = build(ws)
            actual_text = lambda: git(root, 'show', f'{args.commit}:Index.json').decode('utf-8')
        else:
            expected = build(disk_workspace(root))
            actual_text = lambda: (args.output or root / 'Index.json').read_text(encoding='utf-8')
    except BuildError as error:
        sys.exit(f'build_index: {error}')
    overall = expected['summary']['overall']
    report = {k: overall[k] for k in ('total',) + STATUSES}
    if args.check:
        try:
            actual = json.loads(actual_text())
        except (OSError, ValueError, BuildError) as error:
            sys.exit(f'build_index: cannot read the existing Index.json: {error}')
        if comparable(actual) != comparable(expected):
            sys.exit('Index.json is stale or inconsistent:\n  ' + '\n  '.join(differences(actual, expected))
                     + '\nrun python -I pipeline/build_index.py')
        print(json.dumps({'index': 'Index.json', 'current': True, **report}, ensure_ascii=False))
        return
    destination = args.output or root / 'Index.json'
    temporary = destination.with_name(destination.name + '.tmp')
    temporary.write_text(dumps(expected), encoding='utf-8')
    temporary.replace(destination)
    print(json.dumps({'index': str(destination), **report}, ensure_ascii=False))


if __name__ == '__main__':
    main()
