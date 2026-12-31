"""Build or verify Index.json and metadata/ for raw and processed exam files.

Read-only with respect to raw/, parsed/ and pipeline/state/. Run with Python -I.
"""
import argparse
import collections
import csv
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DESTINATION = ROOT / 'Index.json'
METADATA = ROOT / 'metadata'
CATALOG = ROOT / 'pipeline/manifests/papers_catalog.json'
SOURCE_PAGES = ROOT / 'pipeline/manifests/source_pages.json'


def relative(path):
    return path.relative_to(ROOT).as_posix()


def sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def file_record(path, category):
    return {'path': relative(path), 'category': category,
            'bytes': path.stat().st_size, 'sha256': sha256(path)}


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


def build(raw_manifest=None):
    catalog = load_catalog()
    source_pages = load_source_pages()
    if raw_manifest is None:
        raw_files = sorted((p for p in (ROOT / 'raw').rglob('*') if p.is_file()), key=relative)
        files = [file_record(p, 'raw') for p in raw_files]
    else:
        files = [f for f in raw_manifest if f['category'] == 'raw']
    raw_index = {f['path']: f for f in files}
    if not files or len(raw_index) != len(files):
        raise ValueError('Empty or duplicate raw inventory')
    if any(not path.startswith('raw/') or '..' in path.split('/') for path in raw_index):
        raise ValueError('Invalid raw path')
    parsed_files = sorted((path for path in (ROOT / 'parsed').rglob('*') if path.is_file()),
                          key=lambda path: relative(path))
    files.extend(file_record(path, 'paper_json' if path.name == 'paper.json' else 'processed_asset')
                 for path in parsed_files)

    records = {f['path']: f for f in files}
    queue_status = {}
    state_path = ROOT / 'pipeline/state/status.json'
    if state_path.is_file():
        state = json.loads(state_path.read_text(encoding='utf-8-sig'))
        queue_status = {task['entry_key']: task.get('status', 'unknown')
                        for task in state.get('full_batch', {}).get('tasks', [])}

    papers, errors = [], []
    referenced_sources = set()
    ids = {}
    for paper_path in sorted((ROOT / 'parsed').rglob('paper.json'), key=lambda path: relative(path)):
        try:
            data = json.loads(paper_path.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError) as error:
            errors.append({'path': relative(paper_path), 'error': str(error)})
            papers.append({
                'id': None, 'title': None, 'subject': None, 'year': None, 'kind': None,
                'district': None, 'school': None, 'variant': None,
                'paper_json': relative(paper_path), 'paper_sha256': records[relative(paper_path)]['sha256'],
                'source_files': [], 'extraction_status': 'invalid_json',
                'queue_status': 'unknown', 'top_level_questions': None,
                'leaf_questions': None, 'assets': None,
            })
            continue
        metadata = data.get('paper', {})
        source = data.get('source', {})
        key = metadata.get('id')
        if not key or key in ids:
            errors.append({'path': relative(paper_path), 'error': f'Missing or duplicate id: {key}'})
        ids[key] = paper_path
        references = [source, *source.get('answer_files', [])]
        sources = []
        for attachment in references:
            reference = attachment.get('file', '')
            path = source_path(paper_path, reference)
            try:
                name = relative(path)
            except ValueError:
                errors.append({'path': relative(paper_path), 'error': f'Source outside project: {reference}'})
                continue
            sources.append(name)
            if name in raw_index:
                referenced_sources.add(name)
                if attachment.get('sha256') and attachment['sha256'] != raw_index[name]['sha256']:
                    errors.append({'path': relative(paper_path), 'error': f'Source hash mismatch: {name}'})
            else:
                errors.append({'path': relative(paper_path), 'error': f'Missing source: {reference}'})
        for asset_id, asset in data.get('assets', {}).items():
            asset_path = asset.get('path', '')
            record = records.get(relative(paper_path.parent) + '/' + asset_path)
            if not record or (asset.get('sha256') and record['sha256'] != asset['sha256']):
                errors.append({'path': relative(paper_path), 'error': f'Missing or mismatched asset {asset_id}: {asset.get("path", "")}'})
        papers.append({
            'id': metadata.get('id'), 'title': metadata.get('title'),
            'subject': metadata.get('subject'), 'year': metadata.get('year'),
            'kind': metadata.get('kind'), 'district': metadata.get('district'),
            'school': metadata.get('school'), 'variant': metadata.get('variant'),
            'paper_json': relative(paper_path), 'paper_sha256': records[relative(paper_path)]['sha256'],
            'source_files': sources, 'extraction_status': data.get('extraction', {}).get('status', 'unknown'),
            'queue_status': queue_status.get(metadata.get('id'), 'not_in_2026_queue'),
            'top_level_questions': len(data.get('questions', [])),
            'leaf_questions': leaf_count(data.get('questions', [])),
            'assets': len(data.get('assets', {})),
        })

    unprocessed = sorted(raw_index.keys() - referenced_sources)
    return {
        'format': 'exam-library-index/v1',
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'directories': {'raw': 'raw/', 'processed': 'parsed/', 'pipeline': 'pipeline/', 'archive': 'backup/'},
        'pipeline': {
            'version': 'local-hybrid-v1', 'readme': 'pipeline/README.md',
            'entrypoint': 'pipeline/native/run_2026_all.exe',
            'python_entrypoint': 'pipeline/run_2026_all.py',
            'schema': 'pipeline/docs/question-json-v1.schema.json',
            'catalog': 'pipeline/manifests/papers_catalog.json',
            'source_pages': 'pipeline/manifests/source_pages.json',
            'rebuild_index': 'python -I pipeline/build_index.py',
        },
        'summary': {
            'raw_files': len(raw_index), 'processed_papers': len(papers),
            'valid_processed_papers': sum(paper['extraction_status'] != 'invalid_json' for paper in papers),
            'processed_assets': sum(path.name != 'paper.json' for path in parsed_files),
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


def coverage(snapshot):
    """Count catalog entries, never attachments or duplicate result packages."""
    with (ROOT / 'pipeline/manifests/files.csv').open(encoding='utf-8-sig', newline='') as stream:
        attachments = [row for row in csv.DictReader(stream) if row['file_type'] == '原始附件']
    owners = {row['local_path'].replace(chr(92), '/'): row['entry_key'] for row in attachments}
    raw = {item['path'] for item in snapshot['files'] if item['category'] == 'raw'}
    downloaded = {owners[path] for path in raw if path in owners}
    pages = {page['entry_key'] for page in snapshot['source_pages']}
    with (ROOT / 'pipeline/manifests/entries.csv').open(encoding='utf-8-sig', newline='') as stream:
        districts = {row['entry_key']: row['district'] for row in csv.DictReader(stream)}
    entries = {}
    for item in snapshot['catalog']:
        key = '|'.join(str(item[k]) for k in ('year', 'kind', 'region_or_school', 'subject', 'variant'))
        if key in entries:
            raise ValueError(f'Duplicate catalog key: {key}')
        entries[key] = {
            'id': key, 'title': item['title'], 'year': item['year'], 'kind': item['kind'],
            'district': districts.get(key) or '待确认', 'region_or_school': item['region_or_school'],
            'subject': item['subject'], 'downloaded': key in downloaded,
            'source_page': key in pages, 'results': [],
        }
    for paper in snapshot['papers']:
        key = paper['id']
        if key not in entries:
            keys = {owners[path] for path in paper['source_files'] if path in owners}
            if len(keys) != 1 or not keys.issubset(entries):
                continue  # Preserved in progress.json, never guess a catalog match.
            key = keys.pop()
        if entries[key]['subject'] != paper['subject']:
            continue  # A mislabeled source must not count as another subject's result.
        entries[key]['results'].append(paper['paper_json'])
    accepted = {p['paper_json'] for p in snapshot['papers'] if p['extraction_status'] == 'verified'}
    for row in entries.values():
        row['verified'] = any(path in accepted for path in row['results'])
    return {'format': 'exam-library-index/v3', 'scope': '北京各区和学校 · 已知卷目',
            'papers': list(entries.values())}


def catalog_stats(index):
    """Calculate coverage from the current rows, with one vote per catalog entry."""
    def totals(rows):
        return {'total': len(rows), 'downloaded': sum(bool(r['downloaded']) for r in rows),
                'missing': sum(not r['downloaded'] for r in rows),
                'processed': sum(bool(r['results']) for r in rows),
                'verified': sum(bool(r['results'] and r['verified']) for r in rows)}

    batches = collections.defaultdict(list)
    for row in index['papers']:
        batches[f"{row['year']}年{row['kind']}"].append(row)
    return {'summary': totals(index['papers']),
            'batches': {key: totals(rows) for key, rows in batches.items()}}


def split_index(snapshot):
    index = coverage(snapshot)
    sources, details = {}, {}
    for paper in snapshot['papers']:
        path = paper['paper_json']
        if path in sources:
            raise ValueError(f'Duplicate paper path: {path}')
        sources[path] = paper['source_files']
        details[path] = {k: v for k, v in paper.items() if k != 'source_files'}
    matched = {path for row in index['papers'] for path in row['results']}
    return {
        METADATA / 'catalog.json': snapshot['catalog'],
        METADATA / 'sources.json': {'source_pages': snapshot['source_pages'],
                                    'by_paper': sources},
        METADATA / 'files.json': snapshot['files'],
        METADATA / 'progress.json': {'by_paper': details,
                                     'unmatched': sorted(set(details) - matched),
                                     'unprocessed_raw_files': snapshot['unprocessed_raw_files'],
                                     'errors': snapshot['errors']},
        METADATA / 'summary.json': {key: snapshot[key] for key in
                                    ('generated_at', 'directories', 'pipeline', 'summary')},
        DESTINATION: index,
    }


def dashboard(index):
    template = (ROOT / 'pipeline/coverage.html').read_text(encoding='utf-8')
    payload = json.dumps(index, ensure_ascii=False, separators=(',', ':')).replace('<', r'\u003c')
    return template.replace('<!--INDEX-->', payload)


def write_index(outputs):
    html = dashboard(outputs[DESTINATION])
    METADATA.mkdir(exist_ok=True)
    for path, data in outputs.items():
        temporary = path.with_suffix('.json.tmp')
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n',
                             encoding='utf-8')
        temporary.replace(path)
    page = ROOT / 'index.html.tmp'
    page.write_text(html, encoding='utf-8')
    page.replace(ROOT / 'index.html')


def check_index(outputs):
    if (ROOT / 'index.html').read_text(encoding='utf-8') != dashboard(outputs[DESTINATION]):
        raise SystemExit('index.html is stale')
    for path, expected in outputs.items():
        if not path.is_file():
            raise SystemExit(f'Missing {relative(path)}')
        actual = json.loads(path.read_text(encoding='utf-8'))
        if path == METADATA / 'summary.json' and isinstance(actual, dict):
            expected = {**expected, 'generated_at': actual.get('generated_at')}
        if actual != expected:
            raise SystemExit(f'{relative(path)} is stale or inconsistent')


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--stats', action='store_true', help='Calculate totals from Index.json without writing')
    mode.add_argument('--check', action='store_true', help='verify index, metadata and dashboard without writing')
    parser.add_argument('--from-manifest', action='store_true',
                        help='Reuse recorded raw inventory from metadata/files.json. Does not verify originals.')
    args = parser.parse_args()
    if args.stats:
        if args.from_manifest:
            parser.error('--stats reads Index.json directly. Omit --from-manifest.')
        index = json.loads(DESTINATION.read_text(encoding='utf-8'))
        print(json.dumps(catalog_stats(index), ensure_ascii=False, indent=2))
        return
    if args.from_manifest:
        inventory = json.loads((METADATA / 'files.json').read_text(encoding='utf-8'))
        print('Using recorded raw hashes only. Original attachments are not verified.')
    else:
        inventory = None
        previous = METADATA / 'files.json'
        if previous.exists():
            recorded = json.loads(previous.read_text(encoding='utf-8'))
            missing = [f['path'] for f in recorded if f['category'] == 'raw' and not (ROOT / f['path']).is_file()]
            if missing:
                raise SystemExit(f'Incomplete raw collection: {len(missing)} missing, including {missing[0]}')
    snapshot = build(inventory)
    if snapshot['errors']:
        raise SystemExit(f"Index errors ({len(snapshot['errors'])}): {snapshot['errors'][:3]}")
    outputs = split_index(snapshot)
    if args.check:
        check_index(outputs)
    else:
        write_index(outputs)
    print(json.dumps({'index': relative(DESTINATION), **snapshot['summary']}, ensure_ascii=False))


if __name__ == '__main__':
    main()
