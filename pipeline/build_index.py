"""Build or verify the root Index.json for raw and processed exam files.

Read-only with respect to raw/, parsed/ and pipeline/state/. Run with Python -I.
Papers may be v1 (one paper.json) or v2 directories; both are read through paper_io.load.
"""
import argparse
import collections
import hashlib
import importlib.util
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
DESTINATION = ROOT / 'Index.json'
CATALOG = ROOT / 'pipeline/manifests/papers_catalog.json'
SOURCE_PAGES = ROOT / 'pipeline/manifests/source_pages.json'
STATE_DB = ROOT / 'pipeline/state/pipeline.db'
_spec = importlib.util.spec_from_file_location('gaokao_paper_io', ROOT / 'pipeline/paper_io.py')
paper_io = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(paper_io)


def relative(path, root=None):
    return Path(path).resolve().relative_to(Path(root or ROOT).resolve()).as_posix()


def sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def file_record(path, category):
    return {'path': relative(path), 'category': category,
            'bytes': path.stat().st_size, 'sha256': sha256(path)}


def category_of(name, exists):
    """Category of a parsed/ file given its repo-relative posix name and an exists(name) test.

    paper.json, v2 question files and log.json are results; everything else is an asset.
    """
    path = PurePosixPath(name)
    if path.name == 'paper.json':
        return 'paper_json'
    if path.name == 'log.json' and exists(str(path.parent / 'paper.json')):
        return 'log_json'
    if path.suffix == '.json' and path.parent.name == 'questions' and exists(str(path.parent.parent / 'paper.json')):
        return 'question_json'
    return 'processed_asset'


def category(path):
    return category_of(relative(path), lambda name: (ROOT / name).is_file())


def leaf_count(nodes):
    return sum(leaf_count(node.get('parts', [])) if node.get('parts') else 1 for node in nodes)


def source_path(paper_path, reference):
    return (paper_path.parent / reference).resolve()


def load_catalog():
    if not CATALOG.is_file():
        return []
    return json.loads(CATALOG.read_text(encoding='utf-8-sig'))


def load_source_pages():
    if not SOURCE_PAGES.is_file():
        return []
    return json.loads(SOURCE_PAGES.read_text(encoding='utf-8-sig'))


def paper_row(paper_path, queue_status=None, root=None):
    """(Index.json row, errors, existing source paths) for one paper.json or v2 directory."""
    root = Path(root or ROOT)
    queue_status = queue_status or {}
    paper_path = Path(paper_path)
    errors, existing = [], set()
    name = relative(paper_path, root)
    try:
        data = paper_io.load(paper_path)
    except (OSError, ValueError) as error:
        return ({'id': None, 'title': None, 'subject': None, 'year': None, 'kind': None,
                 'district': None, 'school': None, 'variant': None,
                 'paper_json': name, 'paper_sha256': sha256(paper_path),
                 'source_files': [], 'extraction_status': 'invalid_json',
                 'queue_status': 'unknown', 'top_level_questions': None,
                 'leaf_questions': None, 'assets': None},
                [{'path': name, 'error': str(error)}], existing)
    metadata = data.get('paper', {})
    source = data.get('source', {})
    references = [source.get('file', '')]
    references.extend(answer.get('file', '') for answer in source.get('answer_files', []))
    sources = []
    for reference in filter(None, references):
        path = source_path(paper_path, reference)
        try:
            source_name = relative(path, root)
        except ValueError:
            errors.append({'path': name, 'error': f'Source outside project: {reference}'})
            continue
        sources.append(source_name)
        if path.is_file():
            existing.add(path)
        else:
            errors.append({'path': name, 'error': f'Missing source: {reference}'})
    for asset_id, asset in data.get('assets', {}).items():
        path = source_path(paper_path, asset.get('path', ''))
        if not path.is_file():
            errors.append({'path': name, 'error': f'Missing asset {asset_id}: {asset.get("path", "")}'})
    row = {
        'id': metadata.get('id'), 'title': metadata.get('title'),
        'subject': metadata.get('subject'), 'year': metadata.get('year'),
        'kind': metadata.get('kind'), 'district': metadata.get('district'),
        'school': metadata.get('school'), 'variant': metadata.get('variant'),
        'paper_json': name, 'paper_sha256': sha256(paper_path),
        'source_files': sources, 'extraction_status': data.get('extraction', {}).get('status', 'unknown'),
        'queue_status': queue_status.get(metadata.get('id'), 'not_in_queue'),
        'top_level_questions': len(data.get('questions', [])),
        'leaf_questions': leaf_count(data.get('questions', [])),
        'assets': len(data.get('assets', {})),
    }
    return row, errors, existing


def read_queue_status(state_db=None):
    state_db = Path(state_db or STATE_DB)
    if not state_db.is_file():
        return {}
    with sqlite3.connect(f'file:{state_db.as_posix()}?mode=ro', uri=True) as connection:
        return dict(connection.execute('SELECT entry_key, status FROM papers').fetchall())


def build():
    catalog = load_catalog()
    source_pages = load_source_pages()
    raw_files = sorted((path for path in (ROOT / 'raw').rglob('*') if path.is_file()),
                       key=lambda path: relative(path))
    parsed_files = sorted((path for path in (ROOT / 'parsed').rglob('*') if path.is_file()),
                          key=lambda path: relative(path))
    files = [file_record(path, 'raw') for path in raw_files]
    files.extend(file_record(path, category(path)) for path in parsed_files)

    queue_status = read_queue_status()

    papers, errors = [], []
    referenced_sources = set()
    for paper_path in sorted((ROOT / 'parsed').rglob('paper.json'), key=lambda path: relative(path)):
        row, row_errors, sources = paper_row(paper_path, queue_status)
        papers.append(row)
        errors.extend(row_errors)
        referenced_sources.update(sources)

    unprocessed = [relative(path) for path in raw_files if path.resolve() not in referenced_sources]
    return {
        'format': 'exam-library-index/v1',
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'directories': {'raw': 'raw/', 'processed': 'parsed/', 'pipeline': 'pipeline/'},
        'pipeline': {
            'version': 'pipeline-v2', 'readme': 'README.md',
            'entrypoint': 'pipeline/run.py',
            'schema': 'pipeline/docs/question-json-v2.schema.json',
            'catalog': 'pipeline/manifests/papers_catalog.json',
            'source_pages': 'pipeline/manifests/source_pages.json',
            'rebuild_index': 'python -I pipeline/build_index.py',
        },
        'summary': {
            'raw_files': len(raw_files), 'processed_papers': len(papers),
            'valid_processed_papers': sum(paper['extraction_status'] != 'invalid_json' for paper in papers),
            'processed_assets': sum(category(path) == 'processed_asset' for path in parsed_files),
            'indexed_files': len(files), 'unprocessed_raw_files': len(unprocessed),
            'extraction_status': dict(collections.Counter(paper['extraction_status'] for paper in papers)),
            'queue_status': dict(collections.Counter(queue_status.values())),
            'catalog_papers': len(catalog),
            'catalog_by_year': dict(sorted(collections.Counter(str(item.get('year')) for item in catalog).items())),
            'catalog_by_kind': dict(collections.Counter(item.get('kind') for item in catalog)),
            'catalog_count_status': dict(collections.Counter(item.get('count_status') for item in catalog)),
            'source_pages': len(source_pages),
            'index_errors': len(errors),
        },
        'catalog': catalog,
        'source_pages': source_pages,
        'papers': papers,
        'unprocessed_raw_files': unprocessed,
        'files': files,
        'errors': errors,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--check', action='store_true', help='verify Index.json without rewriting it')
    args = parser.parse_args()
    expected = build()
    if args.check:
        actual = json.loads(DESTINATION.read_text(encoding='utf-8'))
        expected['generated_at'] = actual.get('generated_at')
        if actual != expected:
            raise SystemExit('Index.json is stale or inconsistent; run python -I pipeline/build_index.py')
        print(json.dumps({'index': 'Index.json', 'current': True, **expected['summary']}, ensure_ascii=False))
        return
    temporary = DESTINATION.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(expected, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temporary.replace(DESTINATION)
    print(json.dumps({'index': relative(DESTINATION), **expected['summary']}, ensure_ascii=False))


if __name__ == '__main__':
    main()
