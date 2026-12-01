"""Resume the 2026 queue: local OCR, then extraction and review by direct API calls.

Run from the project root with Python -I. Source documents are never executed.
The model has no tools and no agent harness: this controller builds every
message, writes every file and is the only writer of status.json.
"""
import argparse
import collections
import concurrent.futures
import csv
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / 'pipeline'
STATE = WORK / 'state'
STATUS = STATE / 'status.json'
DOCS = WORK / 'docs'
CONFIG = None
RUN_ID = datetime.now().strftime('%Y%m%d_%H%M%S')
LOCK = threading.RLock()
STOP = threading.Event()
LAUNCH_LOCK = threading.Lock()
NEXT_LAUNCH = 0.0
TOOL_FAILURES = 0
MAX_RETRY = 2
TOOL_FAILURE_LIMIT = 8
LOCAL_TIMEOUT = 5400
REQUEST_TIMEOUT = 900
VALIDATION_FIXES = 2
STAGGER_SECONDS = 0.5


def load(name):
    """Sibling modules are loaded by path because the controller runs with -I."""
    spec = importlib.util.spec_from_file_location('gaokao_' + name, Path(__file__).with_name(name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


llm = load('llm_client')
stages = load('ai_stages')


class ExecutionFailure(RuntimeError):
    """A retryable CLI/service failure, not a content rejection."""


class ContentFailure(RuntimeError):
    """The model answered, but its output cannot be used."""


class BatchPaused(RuntimeError):
    """No new invocation may start until the operator resumes the batch."""


def now():
    return datetime.now(timezone.utc).isoformat()


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    for attempt in range(10):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.1)


def rel(path):
    return path.relative_to(ROOT).as_posix()


def digest(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def existing_output_by_source():
    """Keep regenerated tasks pointed at an existing bundle's actual source file."""
    outputs = {}
    parsed = ROOT / 'parsed'
    if not parsed.is_dir():
        return outputs
    source_file_re = re.compile(r'"source"\s*:\s*\{\s*"file"\s*:\s*"((?:\\\\.|[^"\\\\])*)"', re.DOTALL)
    for paper_path in parsed.rglob('paper.json'):
        text = paper_path.read_text(encoding='utf-8')
        match = source_file_re.search(text)
        if not match:
            continue
        source_ref = json.loads('"' + match.group(1) + '"')
        source_path = (paper_path.parent / source_ref.replace('\\\\', '/')).resolve()
        source_key = str(source_path).casefold()
        output_dir = rel(paper_path.parent)
        previous = outputs.get(source_key)
        if previous is not None and previous != output_dir:
            raise RuntimeError(f'Duplicate processed outputs for source: {source_path}')
        outputs[source_key] = output_dir
    return outputs


def local_dir(task):
    """Run-independent home of one paper's OCR bundle, so restarts reuse the cache."""
    return WORK / 'local_cache' / f"{task['sequence']:03d}"


def csv_rows(path):
    with path.open(encoding='utf-8-sig', newline='') as handle:
        return list(csv.DictReader(handle))


def inventory():
    entries = csv_rows(WORK / 'manifests/entries.csv')
    records = csv_rows(WORK / 'manifests/files.csv')
    grouped = collections.defaultdict(list)
    for record in records:
        if record['year'] == '2026' and record['file_type'] == '原始附件' and record['status'] != '下载失败':
            grouped[record['entry_key']].append(record)
    diagnostics_path = WORK / 'source_diagnostics_2026.json'
    diagnostics = {r['entry_key']: r['sources'] for r in read_json(diagnostics_path)} if diagnostics_path.is_file() else {}
    tasks, skipped = [], []
    existing_outputs = existing_output_by_source()
    for entry in sorted((e for e in entries if e['year'] == '2026'), key=lambda e: int(e['sequence'])):
        if entry['status'] != '已获得原始附件':
            skipped.append(entry['entry_key'])
            continue
        sources, hashes = [], {}
        for record in grouped[entry['entry_key']]:
            path = ROOT / record['local_path'].replace('\\', '/')
            path.resolve().relative_to(ROOT.resolve())
            if not path.is_file() or path.stat().st_size == 0:
                raise RuntimeError('Missing original: ' + str(path))
            actual = digest(path)
            if record.get('sha256') and actual != record['sha256']:
                raise RuntimeError('Source hash mismatch: ' + str(path))
            sources.append(rel(path))
            hashes[rel(path)] = actual
        if not sources:
            raise RuntimeError('No original: ' + entry['entry_key'])
        output_dir = next((existing_outputs[str((ROOT / source).resolve()).casefold()]
                           for source in sources
                           if str((ROOT / source).resolve()).casefold() in existing_outputs), None)
        if output_dir is None:
            output_dir = (Path('parsed') / entry['subject'] / str(entry['year'])
                          / entry['kind'] / Path(sources[0]).name).as_posix()
        metadata = {'id': entry['entry_key'], 'title': entry['title'], 'year': 2026,
                    'kind': entry['kind'], 'subject': entry['subject'], 'district': entry['district']}
        if entry['region_or_school'] != entry['district']:
            metadata['school'] = entry['region_or_school']
        if entry['variant']:
            metadata['variant'] = entry['variant']
        tasks.append({'entry_key': entry['entry_key'], 'sequence': int(entry['sequence']),
                      'source_files': sources, 'source_hashes': hashes,
                      'answer_files': [], 'auxiliary_files': [],
                      'output_dir': output_dir, 'paper_metadata': metadata,
                      'source_diagnostics': diagnostics.get(entry['entry_key'], []),
                      'complexity': 'complex' if any(r.get('scanned_or_low_text') for r in diagnostics.get(entry['entry_key'], []))
                      or entry['subject'] not in ['语文', '英语', '政治', '历史'] else 'normal'})
    if len({t['output_dir'] for t in tasks}) != len(tasks):
        raise RuntimeError('Output path collision')
    return tasks, skipped


@contextmanager
def state_lock():
    """Share the status write lock with checkpoint finalization processes."""
    import msvcrt
    with LOCK:
        WORK.mkdir(exist_ok=True)
        with (WORK / 'status.write.lock').open('a+b') as handle:
            if handle.seek(0, os.SEEK_END) == 0:
                handle.write(b'0')
                handle.flush()
            deadline = time.monotonic() + 300
            while True:
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise RuntimeError('Timed out waiting for status write lock')
                    time.sleep(0.1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


@contextmanager
def task_lock(task):
    """Serialize a paper writer with external checkpoint finalization."""
    import msvcrt
    directory = WORK / 'paper_locks'
    directory.mkdir(exist_ok=True)
    with (directory / f"{task['sequence']:03d}.lock").open('a+b') as handle:
        if handle.seek(0, os.SEEK_END) == 0:
            handle.write(b'0')
            handle.flush()
        deadline = time.monotonic() + 300
        while True:
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError('Another writer holds this paper: ' + task['entry_key'])
                time.sleep(0.1)
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def update(key=None, **fields):
    with state_lock():
        status = read_json(STATUS)
        batch = status['full_batch']
        if key is None:
            batch.update(fields)
        else:
            batch['tasks'][batch['index'][key]].update(fields, updated_at=now())
        batch['status_counts'] = dict(collections.Counter(t['status'] for t in batch['tasks']))
        batch['updated_at'] = now()
        atomic_json(STATUS, status)


def saved_task(key):
    with LOCK:
        status = read_json(STATUS)['full_batch']
        return status['tasks'][status['index'][key]]


def validate(task, report_path, local_validator=None):
    paper_path = ROOT / task['output_dir'] / 'paper.json'
    if local_validator is None:
        process = subprocess.run([sys.executable, '-I', str(ROOT / 'pipeline/validate_exam_paper.py'),
                                  str(paper_path), '--schema', str(ROOT / 'pipeline/docs/question-json-v1.schema.json')],
                                 cwd=WORK, capture_output=True, encoding='utf-8', errors='replace', timeout=300)
        try:
            report = json.loads(process.stdout)
        except ValueError:
            raise RuntimeError('Validator failed: ' + (process.stdout + process.stderr)[-2000:])
        validator_ok = process.returncode == 0
    else:
        report = local_validator(paper_path)
        validator_ok = report['valid']
    data = read_json(paper_path)
    errors = report.setdefault('errors', [])
    for name, expected in task['paper_metadata'].items():
        if data.get('paper', {}).get(name) != expected:
            errors.append('Metadata mismatch: ' + name)
    source = data.get('source', {})
    allowed = {(ROOT / p).resolve() for p in task['source_files']}
    paths = [source.get('file', '')] + [a.get('file', '') for a in source.get('answer_files', [])]
    for value in paths:
        if (paper_path.parent / value).resolve() not in allowed:
            errors.append('Source not in assigned task: ' + value)
    primary = (paper_path.parent / source.get('file', '')).resolve()
    if primary.is_file() and primary.suffix.lower() == '.pdf':
        import fitz
        with fitz.open(primary) as pdf:
            if source.get('page_count') != len(pdf):
                errors.append(f'Source page_count mismatch: {source.get("page_count")} != {len(pdf)}')
    for path, expected in task['source_hashes'].items():
        if digest(ROOT / path) != expected:
            errors.append('Original changed: ' + path)
    base = (paper_path.parent / 'assets').resolve()
    for aid, asset in data.get('assets', {}).items():
        p = (paper_path.parent / asset.get('path', '')).resolve()
        if not p.is_relative_to(base):
            errors.append('Asset outside assets/: ' + aid)
        if not asset.get('sha256'):
            errors.append('Missing asset SHA-256: ' + aid)
    # The legacy validator does not traverse shared option sets for asset references.
    def referenced_assets(value):
        if isinstance(value, dict):
            if isinstance(value.get('asset'), str):
                yield value['asset']
            for nested in value.values():
                yield from referenced_assets(nested)
        elif isinstance(value, list):
            for nested in value:
                yield from referenced_assets(nested)
    for aid in set(referenced_assets(data)) - set(data.get('assets', {})):
        errors.append('Undefined asset anywhere in paper: ' + aid)
    report['valid'] = validator_ok and not errors
    atomic_json(report_path, report)
    if not report['valid']:
        raise RuntimeError('Validation failed: ' + json.dumps(errors, ensure_ascii=False)[:4000])
    return report


def verdict(text):
    """Parse explicit decisions; ambiguous/negated decisions can never accept."""
    candidates = []
    fenced = False
    for line in text.lower().splitlines():
        line = line.strip()
        if line.startswith('```'):
            fenced = not fenced
            continue
        if fenced or line.startswith('>'):
            continue
        clean = re.sub(r'[*`]', '', line)
        clean = re.sub(r'^#{1,6}\s*', '', clean)
        tagged = re.match(r'^(?:最终结论|最终意见|复核结论|结论)\s*[:：]\s*(.*)$', clean)
        value = tagged.group(1) if tagged else clean
        tokens = re.findall(r'\b(accept|reject|blocked)\b', value)
        direct = re.match(r'^(accept|reject|blocked)(?:\s*$|\s*[:：（(—–-])', value)
        if tagged:
            candidates.append(direct.group(1) if direct and len(tokens) == 1 else 'unknown')
        elif direct and len(tokens) == 1:
            candidates.append(direct.group(1))
    return candidates[-1] if candidates else 'unknown'


def prepare_review_pages(task, directory):
    """Render the assigned PDFs here so visual evidence has known provenance."""
    import fitz
    pages = []
    for source_index, source in enumerate(task['source_files'], 1):
        path = ROOT / source
        if path.suffix.lower() != '.pdf':
            continue
        image_dir = directory / 'review_pages' / str(source_index)
        image_dir.mkdir(parents=True, exist_ok=True)
        with fitz.open(path) as pdf:
            for number, page in enumerate(pdf, 1):
                image = image_dir / f'page_{number:03d}.png'
                page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False).save(image)
                pages.append({'source': source, 'source_sha256': task['source_hashes'][source],
                              'page': number, 'image': rel(image), 'image_sha256': digest(image)})
    manifest = directory / 'review_pages.json'
    atomic_json(manifest, pages)
    return manifest


def launch_gate():
    """Space out the first requests of a wide batch instead of bursting them."""
    global NEXT_LAUNCH
    with LAUNCH_LOCK:
        current = time.monotonic()
        wait = max(0.0, NEXT_LAUNCH - current)
        NEXT_LAUNCH = max(current, NEXT_LAUNCH) + STAGGER_SECONDS
    if wait:
        STOP.wait(wait)


def invoke(task, stage, messages, directory):
    """One model call. Returns the parsed JSON object and the saved result path.

    Transient errors are retried inside the client; what reaches here is a
    failure that outlived the retries, an exhausted quota, or unusable output.
    """
    global TOOL_FAILURES
    launch_gate()
    if STOP.is_set():
        raise BatchPaused('Batch paused after repeated API failures')
    log_path = directory / (stage + '.jsonl')
    result_path = directory / (stage + '_result.json')
    update(task['entry_key'], active_stage=stage, active_log=rel(log_path), model=CONFIG.model)
    print(f"START {task['sequence']:03d} {stage} {task['entry_key']}", flush=True)
    value = None
    for parse_attempt in range(2):
        try:
            result = llm.chat(CONFIG, messages, log_path, STOP)
        except llm.QuotaError as error:
            # An exhausted quota fails every worker: stop dispatching at once.
            STOP.set()
            raise ExecutionFailure(str(error)) from error
        except (llm.ApiError, OSError) as error:
            with LOCK:
                TOOL_FAILURES += 1
                if TOOL_FAILURES >= TOOL_FAILURE_LIMIT:
                    STOP.set()
            raise ExecutionFailure(str(error)) from error
        with LOCK:
            TOOL_FAILURES = 0
        try:
            value = llm.parse_json(result['text'])
            break
        except ValueError as error:
            if parse_attempt:
                raise ContentFailure(f'{stage}: model output is not usable JSON: {error}') from error
    saved = {'session_id': result['id'], 'text': result['text'], 'errors': [], 'usage': result['usage'],
             'requests': result['requests'], 'command_model': CONFIG.model}
    atomic_json(result_path, saved)
    return value, saved, rel(result_path)


def local_bundle(task):
    path = local_dir(task) / 'source_bundle.json'
    return read_json(path) if path.is_file() else None


def extract(task, attempt, directory, bundle):
    messages, evidence = stages.extraction_messages(ROOT, DOCS, task, bundle)
    body, saved, _ = invoke(task, f'extract_{attempt}', messages, directory)
    try:
        data = stages.assemble(ROOT, task, bundle, body, CONFIG.model)
    except ValueError as error:
        raise ContentFailure(f'extract_{attempt}: {error}') from error
    stages.write_paper(ROOT, task, data)
    atomic_json(directory / f'extract_{attempt}_inputs.json', evidence)
    return saved


def edit(task, stage, messages, directory, bundle):
    """Apply the model's edit operations to the existing paper."""
    body, saved, _ = invoke(task, stage, messages, directory)
    paper = ROOT / task['output_dir'] / 'paper.json'
    try:
        data = stages.apply_ops(read_json(paper), body.get('ops', []))
        data = stages.rebuild_assets(ROOT, task, bundle, data, body.get('new_assets'))
    except ValueError as error:
        raise ContentFailure(f'{stage}: {error}') from error
    stages.write_paper(ROOT, task, data)
    return saved


def repair(task, attempt, directory, bundle, previous):
    paper = ROOT / task['output_dir'] / 'paper.json'
    messages, evidence = stages.repair_messages(ROOT, DOCS, task, bundle, read_json(paper),
                                                read_json(ROOT / previous), attempt)
    saved = edit(task, f'extract_{attempt}', messages, directory, bundle)
    atomic_json(directory / f'extract_{attempt}_inputs.json', evidence)
    return saved


def review(task, attempt, directory, manifest, previous):
    """Independent review, one page range per call; every range must accept."""
    paper = ROOT / task['output_dir'] / 'paper.json'
    data = read_json(paper)
    pages = read_json(manifest)
    history = read_json(ROOT / previous) if previous and (ROOT / previous).is_file() else None
    chunks = stages.review_chunks(pages)
    outcomes, sent, sessions, usage = [], [], [], {}
    for position, chunk in enumerate(chunks, 1):
        messages, evidence = stages.review_messages(ROOT, DOCS, task, data, chunk, position, len(chunks), history)
        value, saved, _ = invoke(task, f'review_{attempt}_{position}', messages, directory)
        outcomes.append(stages.review_result(value))
        sent += evidence
        sessions.append(saved['session_id'])
        llm.add_usage(usage, saved['usage'])
    if read_json(paper) != data:
        raise RuntimeError('paper.json changed during review')
    choice, issues = stages.merge_reviews(outcomes)
    # Keep the report shape that proven_verified() and repairs read.
    report = {'session_id': next((s for s in sessions if s), None), 'sessions': sessions, 'verdict': choice,
              'issues': issues, 'text': f'核对 {len(pages)} 页，分 {len(chunks)} 段，问题 {len(issues)} 条\n{choice}',
              'errors': [], 'usage': usage, 'command_model': CONFIG.model}
    path = directory / f'review_{attempt}_result.json'
    atomic_json(path, report)
    return report, rel(path), sent


def visual_evidence(task, manifest, sent):
    """Proof by construction: the controller attached every page and asset itself."""
    paper_path = ROOT / task['output_dir'] / 'paper.json'
    data = read_json(paper_path)
    pages = {(item['source'], item['page']): item['sha256'] for item in sent if item['kind'] == 'page'}
    assets = {item['id']: item['sha256'] for item in sent if item['kind'] == 'asset'}
    for page in read_json(manifest):
        if pages.get((page['source'], page['page'])) != page['image_sha256'] \
                or digest(ROOT / page['image']) != page['image_sha256']:
            raise RuntimeError('Review did not receive an unchanged assigned page image: ' + page['image'])
    for asset_id, asset in data.get('assets', {}).items():
        if asset.get('kind', 'image') == 'image' and assets.get(asset_id) != digest(paper_path.parent / asset['path']):
            raise RuntimeError('Review did not receive the current image for asset: ' + asset_id)
    if not pages:
        raise RuntimeError('Review contained no page images')
    return {'asset_reads': len(assets), 'rendered_page_reads': len(pages), 'inputs': sent}


def prepare_local_extraction(task, directory):
    """Run deterministic OCR/layout outside the model session; never hide failure."""
    local = local_dir(task)
    local.mkdir(parents=True, exist_ok=True)
    task_path = local / 'task.json'
    atomic_json(task_path, task)
    script = ROOT / 'pipeline/local_extraction.py'
    command = [sys.executable, '-I', str(script), '--task', str(task_path),
               '--output', str(local), '--assets-root', str(ROOT / task['output_dir']),
               '--weights', str(ROOT / 'pipeline/models/question_ocr'), '--threads', '4',
               '--slot-dir', str(WORK / 'ocr_slots')]
    update(task['entry_key'], active_stage='local_prepare', extraction_engine='local_hybrid_v1')
    # prepare.log stays with this run; the cache directory outlives it.
    with (directory / 'prepare.log').open('w', encoding='utf-8') as log:
        try:
            process = subprocess.run(command, cwd=WORK, stdout=log, stderr=subprocess.STDOUT,
                                     timeout=LOCAL_TIMEOUT, check=False)
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(f'Local OCR exceeded {LOCAL_TIMEOUT}s; see {rel(directory / "prepare.log")}') from error
    if process.returncode:
        raise RuntimeError(f'Local OCR failed with exit={process.returncode}; see {rel(directory / "prepare.log")}')
    bundle_path = local / 'source_bundle.json'
    if not bundle_path.is_file():
        raise RuntimeError('Local OCR did not produce source_bundle.json')
    bundle = read_json(bundle_path)
    update(task['entry_key'], extraction_engine=bundle['mode'], local_stats=bundle['stats'])
    return {'mode': bundle['mode'], 'stats': bundle['stats']}


def prune_local_assets(task, directory):
    """Remove only unreferenced files created by this local stage, if unchanged."""
    bundle = read_json(local_dir(task) / 'source_bundle.json')
    removed, preserved = [], []
    if bundle.get('mode') == 'pdf_local':
        paper_path = ROOT / task['output_dir'] / 'paper.json'
        data = read_json(paper_path)
        referenced = {asset.get('path') for asset in data.get('assets', {}).values()}
        base = (ROOT / task['output_dir']).resolve()
        assets_base = (base / 'assets').resolve()
        for record in bundle.get('assets', []):
            if not record.get('created_by_pipeline') or record['path'] in referenced:
                continue
            path = (base / record['path']).resolve()
            path.relative_to(assets_base)
            if path.is_file() and digest(path) == record['sha256']:
                path.unlink()
                removed.append(record['path'])
            elif path.exists():
                preserved.append(record['path'])
    report = {'removed_unreferenced': removed, 'preserved_modified': preserved}
    atomic_json(directory / 'prune_report.json', report)
    return report


def process(task):
    with task_lock(task):
        return process_locked(task)


def draft(paper):
    """The current draft, or None when there is nothing usable to edit."""
    try:
        return read_json(paper) if paper.is_file() else None
    except ValueError:
        return None


def fix_validation(task, attempt, directory, error):
    """Validation errors are deterministic: fix the JSON with a short call
    instead of spending a repair attempt on the whole paper."""
    paper = ROOT / task['output_dir'] / 'paper.json'
    bundle = local_bundle(task)
    for number in range(1, VALIDATION_FIXES + 1):
        data = draft(paper)
        if data is None:
            break
        try:
            saved = edit(task, f'fix_{attempt}_{number}', stages.fix_messages(DOCS, task, bundle, data, error),
                         directory, bundle)
        except ContentFailure as failure:
            error += '\n上一次修复输出无效：' + str(failure)
            continue
        update(task['entry_key'], extraction_session=saved['session_id'])
        try:
            return validate(task, directory / f'validate_{attempt}_fix{number}.json'), error
        except RuntimeError as failure:
            error = str(failure)
    return None, error


def process_locked(task):
    key = task['entry_key']
    item = saved_task(key)
    if item['status'] in ['verified', 'blocked']:
        return
    if STOP.is_set():
        return
    if Path(task['source_files'][0]).suffix.lower() != '.pdf':
        # Without tools the model cannot open a DOCX; there is no page render to check against.
        update(key, status='blocked', error_kind='content',
               blocked_reason='Primary source is not a PDF; the direct-API pipeline needs page images')
        print(f'BLOCKED {key} primary source is not a PDF', flush=True)
        return
    directory = WORK / 'runs' / RUN_ID / f"{task['sequence']:03d}"
    directory.mkdir(parents=True, exist_ok=True)
    paper = ROOT / task['output_dir'] / 'paper.json'
    previous = item.get('review_report')
    attempt = item.get('retry_count', 0)
    if attempt > MAX_RETRY:
        update(key, status='blocked', blocked_reason='Prior repair limit reached; explicit targeted repair required')
        print(f'BLOCKED {key} prior repair limit reached', flush=True)
        return
    # Existing drafts are reviewed first; never discard work on restart. A draft
    # whose rejection report is gone is reviewed again rather than redone blind.
    has_report = bool(previous) and (ROOT / previous).is_file()
    review_first = draft(paper) is not None and (item.get('resume_stage') != 'needs_review' or not has_report)
    update(key, status='assigned', started_at=now())
    try:
        while attempt <= MAX_RETRY:
            if STOP.is_set():
                update(key, status='paused', resume_stage='in_review' if paper.is_file() else 'assigned')
                return
            if not review_first:
                prepare_local_extraction(task, directory)
                bundle = local_bundle(task)
                existing = draft(paper)
                saved = None
                try:
                    if existing is not None and previous and (ROOT / previous).is_file():
                        # Targeted repair: edit the draft per the report, never redo it.
                        saved = repair(task, attempt, directory, bundle, previous)
                    else:
                        saved = extract(task, attempt, directory, bundle)
                except ContentFailure as error:
                    update(key, output_error=str(error)[:2000])
                    if draft(paper) is None:
                        if attempt == MAX_RETRY:
                            raise
                        attempt += 1
                        update(key, status='needs_review', retry_count=attempt, resume_stage='needs_review')
                        continue
                    # An unusable repair leaves the draft untouched; the review decides.
                prune_local_assets(task, directory)
                if saved:
                    update(key, extraction_session=saved['session_id'], error_kind=None)
            review_first = False
            try:
                report = validate(task, directory / f'validate_{attempt}.json')
            except RuntimeError as error:
                report, message = fix_validation(task, attempt, directory, str(error))
                if report is None:
                    previous = rel(directory / f'validation_feedback_{attempt}.json')
                    atomic_json(ROOT / previous, {'verdict': 'reject', 'errors': [message]})
                    if attempt == MAX_RETRY:
                        raise RuntimeError(message)
                    attempt += 1
                    update(key, status='needs_review', retry_count=attempt, review_report=previous,
                           resume_stage='needs_review')
                    continue
            update(key, status='in_review', stats=report, retry_count=attempt, resume_stage='in_review')
            page_manifest = prepare_review_pages(task, directory)
            outcome, previous, sent = review(task, attempt, directory, page_manifest, previous)
            choice = outcome['verdict']
            update(key, review_session=outcome['session_id'], review_result=choice, review_report=previous,
                   review_usage=outcome['usage'])
            if choice == 'accept':
                proof = visual_evidence(task, page_manifest, sent)
                atomic_json(directory / f'visual_evidence_{attempt}.json', proof)
                data = read_json(paper)
                original_state = data['extraction']['status']
                data['extraction']['status'] = 'verified'
                atomic_json(paper, data)
                try:
                    report = validate(task, directory / 'validate_verified.json')
                except Exception:
                    data['extraction']['status'] = original_state
                    atomic_json(paper, data)
                    raise
                update(key, status='verified', extraction_status='verified', stats=report,
                       accepted_paper_sha256=digest(paper), completed_at=now())
                print(f'VERIFIED {task["sequence"]:03d} {key}', flush=True)
                return
            if choice == 'blocked':
                raise RuntimeError('Independent review blocked: ' + json.dumps(outcome['issues'], ensure_ascii=False)[:2500])
            if choice == 'unknown':
                raise RuntimeError('Independent review returned no explicit verdict: ' + previous)
            if attempt == MAX_RETRY:
                update(key, status='blocked', blocked_reason='Review rejected after maximum repairs', error_kind='content', retry_count=attempt)
                print(f'BLOCKED {key} review rejected; {previous}', flush=True)
                return
            attempt += 1
            update(key, status='needs_review', retry_count=attempt, resume_stage='needs_review')
    except (ExecutionFailure, BatchPaused) as error:
        stage = saved_task(key).get('active_stage', '')
        update(key, status='paused', execution_error=str(error), error_kind='execution',
               resume_stage='in_review' if stage.startswith('review_') else 'assigned', retry_count=attempt)
        print(f'PAUSED {key} {str(error)[:500]}', flush=True)
    except Exception as error:
        update(key, status='blocked', blocked_reason=str(error), error_kind='content', retry_count=attempt)
        print(f'BLOCKED {key} {str(error)[:500]}', flush=True)


def proven_verified(task, candidates):
    paper = ROOT / task['output_dir'] / 'paper.json'
    current_hash = digest(paper)
    baseline_path = WORK / 'verified_baseline_manifest.json'
    baseline = read_json(baseline_path) if baseline_path.is_file() else {}
    if baseline.get(task['entry_key'], {}).get('paper_sha256') == current_hash:
        return True
    for candidate in candidates:
        if candidate.get('accepted_paper_sha256') != current_hash:
            continue
        path = candidate.get('review_report')
        if not path or not (ROOT / path).is_file():
            continue
        review = read_json(ROOT / path)
        if verdict(review.get('text', '')) == 'accept' and review.get('session_id'):
            if review['session_id'] != candidate.get('extraction_session'):
                return True
    return False


def check_paper(task, candidates):
    """Validate each existing paper, including its source and assets."""
    paper = ROOT / task['output_dir'] / 'paper.json'
    if not paper.is_file():
        return {'state': 'missing'}
    try:
        report_path = WORK / 'runs' / RUN_ID / f"{task['sequence']:03d}" / 'validate_existing.json'
        return {'state': 'valid', 'data': read_json(paper), 'report': validate(task, report_path)}
    except Exception as error:
        return {'state': 'failed', 'error': str(error)}


def initialize(tasks, skipped, parallel):
    status = read_json(STATUS)
    old = {t['entry_key']: t for t in status.get('full_batch', {}).get('tasks', [])}
    chinese = {t['entry_key']: t for t in status.get('chinese_batch', {}).get('tasks', [])}
    pilot = {t['entry_key']: t for t in status.get('tasks', [])}
    batch_tasks = []
    prepared = {}
    for task in tasks:
        prepared[task['entry_key']] = [group[task['entry_key']] for group in [old, chinese, pilot]
                                       if task['entry_key'] in group]
    # Validation spawns a subprocess per paper; run them together instead of serially.
    checked = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        futures = {pool.submit(check_paper, task, prepared[task['entry_key']]): task['entry_key'] for task in tasks}
        for future in concurrent.futures.as_completed(futures):
            checked[futures[future]] = future.result()
    for task in tasks:
        key = task['entry_key']
        candidates = prepared[key]
        previous = candidates[0] if candidates else {}
        # A completed checkpoint can be newer than a stale all-subject record.
        accepted = [c for c in candidates if c.get('status') == 'verified' and c.get('accepted_paper_sha256')]
        if accepted:
            previous = accepted[-1]
        item = {'entry_key': key, 'sequence': task['sequence'], 'subject': task['paper_metadata']['subject'],
                'output_dir': task['output_dir'], 'status': 'pending', 'retry_count': previous.get('retry_count', 0)}
        for name in ['review_report', 'review_result', 'blocked_reason', 'resume_stage',
                     'accepted_paper_sha256', 'extraction_session', 'review_session', 'error_kind']:
            if name in previous:
                item[name] = previous[name]
        check = checked[key]
        validation_failed = False
        if check['state'] == 'valid':
            if check['data']['extraction']['status'] == 'verified' and proven_verified(task, candidates):
                item.update(status='verified', extraction_status='verified', stats=check['report'], review_result='resume_skip')
                item.pop('blocked_reason', None)
            else:
                item.update(resume_stage='in_review')
        elif check['state'] == 'failed':
            validation_failed = True
            item.update(resume_stage='needs_review', resume_error=check['error'])
        if (previous.get('status') == 'blocked' and item['status'] != 'verified'
                and not (previous.get('error_kind') == 'reviewer_mutation'
                         and previous.get('blocked_reason', '').startswith('Read-only reviewer modified output'))):
            item.update(status='blocked', blocked_reason=previous.get('blocked_reason', 'Preserved prior block'))
        if previous.get('status') == 'verified' and validation_failed:
            item.update(status='blocked', blocked_reason='Previously verified output failed local validation')
        batch_tasks.append(item)
    status['full_batch'] = {'model': CONFIG.model if CONFIG else None, 'engine': 'direct_api', 'max_parallel': parallel,
                            'max_retry': MAX_RETRY, 'run_id': RUN_ID, 'total': len(tasks),
                            'started_at': now(), 'updated_at': now(), 'paused': False,
                            'skipped_no_original': skipped, 'index': {t['entry_key']: i for i, t in enumerate(tasks)},
                            'tasks': batch_tasks,
                            'status_counts': dict(collections.Counter(t['status'] for t in batch_tasks))}
    # Keep the original pilot/chinese history intact. full_batch is the current all-subject state.
    atomic_json(STATUS, status)


def guard_existing_writers():
    command = "Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^(opencode|python|pythonw)\\.exe$' } | Select-Object ProcessId,CommandLine | ConvertTo-Json -Depth 2"
    result = subprocess.run(['powershell.exe', '-NoProfile', '-Command', command],
                            capture_output=True, encoding='utf-8', errors='replace', timeout=30)
    if result.returncode:
        raise RuntimeError('Cannot check existing paper writers: ' + result.stderr[-1000:])
    rows = json.loads(result.stdout) if result.stdout.strip() else []
    rows = [rows] if isinstance(rows, dict) else rows
    blocked = []
    for row in rows:
        text = (row.get('CommandLine') or '').lower().replace('\\', '/')
        if 'opencode' in text and ' run ' in text and any(
                marker in text for marker in ('pipeline/runs/', '_orchestration/runs/', 'backup/orchestration/runs/')):
            if str(ROOT).lower().replace('\\', '/') in text:
                blocked.append(row['ProcessId'])
        if 'run_2026_chinese_batch.py' in text:
            blocked.append(row['ProcessId'])
    if blocked:
        raise RuntimeError('Existing paper writers must finish before resuming: ' + str(blocked))


def main():
    global CONFIG, TOOL_FAILURE_LIMIT
    while (WORK / 'launch_hold').exists():
        print('QUEUE_WAIT controller fixes are being verified', flush=True)
        time.sleep(5)
    parser = argparse.ArgumentParser()
    parser.add_argument('--parallel', type=int, default=3)
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--timeout', type=int, default=REQUEST_TIMEOUT,
                        help='Seconds allowed per API request before it is retried.')
    parser.add_argument('--ocr-slots', type=int, default=0,
                        help='Papers allowed in local OCR at once; 0 = logical CPUs // 4.')
    parser.add_argument('--keys', nargs='*')
    parser.add_argument('--exclude-keys', nargs='*')
    parser.add_argument('--allow-unverified-pilot', action='store_true',
                        help='Start despite a pilot paper still awaiting targeted repair; that paper is reviewed in the queue.')
    args = parser.parse_args()
    if not 1 <= args.parallel <= 96:
        parser.error('--parallel must be 1..96')
    if not 1 <= args.timeout <= 86400:
        parser.error('--timeout must be 1..86400')
    # One outage fails every in-flight request at once; a fixed limit of 8 would
    # pause a wide batch on a single blip.
    TOOL_FAILURE_LIMIT = max(TOOL_FAILURE_LIMIT, 2 * args.parallel)
    if args.ocr_slots:
        os.environ['GAOKAO_OCR_SLOTS'] = str(args.ocr_slots)
    WORK.mkdir(exist_ok=True)
    lock_file = WORK / 'controller.lock'
    # Windows releases the OS lock if the controller crashes; stale files are harmless.
    import msvcrt
    with lock_file.open('a+b') as controller_lock:
        controller_lock.seek(0)
        if lock_file.stat().st_size == 0:
            controller_lock.write(b'0')
            controller_lock.flush()
        controller_lock.seek(0)
        try:
            msvcrt.locking(controller_lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise SystemExit('Another all-subject controller is already running')
        tasks, skipped = inventory()
        atomic_json(WORK / 'tasks_2026.json', tasks)
        counts = dict(collections.Counter(t['paper_metadata']['subject'] for t in tasks))
        print(f'INVENTORY {len(tasks)} eligible; {len(skipped)} skipped; {counts}', flush=True)
        if args.prepare_only:
            return
        try:
            CONFIG = llm.load_config(timeout=args.timeout)
        except RuntimeError as error:
            raise SystemExit(f'{error}. See pipeline/CONTROLLER.md for the GAOKAO_API_* settings.')
        # Check real processes, rather than refusing forever on stale saved states.
        guard_existing_writers()
        # The structural pilot must be complete before broad processing.
        pilots = read_json(STATE / 'pilot_tasks.json')
        for pilot in pilots:
            p = ROOT / pilot['output_dir'] / 'paper.json'
            if not p.is_file() or read_json(p).get('extraction', {}).get('status') != 'verified':
                if args.allow_unverified_pilot:
                    print('PILOT_DEFERRED_TO_QUEUE ' + pilot['entry_key'], flush=True)
                    continue
                raise SystemExit('Pilot not verified: ' + pilot['entry_key'])
        backup = WORK / f'status_before_full_{RUN_ID}.json'
        shutil.copy2(STATUS, backup)
        with state_lock():
            initialize(tasks, skipped, args.parallel)
        excluded = set(args.exclude_keys or [])
        selected = [t for t in tasks if (not args.keys or t['entry_key'] in args.keys)
                    and t['entry_key'] not in excluded]
        print(f'QUEUE parallel={args.parallel} model={CONFIG.model} engine=direct_api', flush=True)
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=args.parallel) as pool:
                futures = [pool.submit(process, task) for task in selected]
                for future in concurrent.futures.as_completed(futures):
                    future.result()
        except KeyboardInterrupt:
            STOP.set()
            raise
        finally:
            update(paused=STOP.is_set(), finished_at=now())
        current = read_json(STATUS)['full_batch']
        atomic_json(STATE / 'latest_summary.json', {'run_id': RUN_ID, 'model': CONFIG.model,
                    'max_parallel': args.parallel, 'total': len(tasks), 'counts': current['status_counts'],
                    'blocked': [t for t in current['tasks'] if t['status'] == 'blocked']})
        print('BATCH_ENDED ' + json.dumps(current['status_counts']), flush=True)


if __name__ == '__main__':
    main()
