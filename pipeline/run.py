"""Single entry point of the exam pipeline. Run from the project root:

  python -I -X utf8 pipeline/run.py run    [--keys K ...] [--year 2026] [--parallel 8] [--min-review light] [--limit N]
  python -I -X utf8 pipeline/run.py review [--keys K ...] [--subject 生物] [--year 2025] [--status draft needs_review]
                                           [--limit N] [--parallel 8] [--dry-run]
  python -I -X utf8 pipeline/run.py parse  [--keys K ...] [--year 2026] [--limit N]
  python -I -X utf8 pipeline/run.py status [--papers]
  python -I -X utf8 pipeline/run.py eval   (--keys K ... | --limit N) [--out DIR]

review re-checks results already in parsed/ (never verified ones) with the strong
model, page by page against the source, without re-extracting; see review.py.

run --publish / review --publish commit the changed parsed/ directories to a new results/<time>
branch (see publish.py) instead of touching the base branch.
"""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # -I keeps the script directory off sys.path

import argparse  # noqa: E402
import collections  # noqa: E402
import csv  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
from datetime import datetime  # noqa: E402

import evaluate  # noqa: E402
import llm_client as llm  # noqa: E402
import local_parse  # noqa: E402
import paper_io  # noqa: E402
import prompts  # noqa: E402
import publish  # noqa: E402
import review  # noqa: E402
from gateway import Gateway  # noqa: E402
from orchestrator import Pipeline, Settings  # noqa: E402
from risk import Policy  # noqa: E402
from store import Cache, Store, exclusive  # noqa: E402

ROOT = HERE.parent
STATE = HERE / 'state'
DOCS = HERE / 'docs'


def csv_rows(path):
    with Path(path).open(encoding='utf-8-sig', newline='') as handle:
        return list(csv.DictReader(handle))


def inventory(year=None, root=ROOT, manifests=HERE / 'manifests'):
    """Tasks from the CSV manifests, with source hashes verified. Returns (tasks, skipped)."""
    grouped = collections.defaultdict(list)
    for record in csv_rows(Path(manifests) / 'files.csv'):
        if record['file_type'] == '原始附件' and record['status'] != '下载失败':
            grouped[record['entry_key']].append(record)
    tasks, skipped = [], []
    for entry in sorted(csv_rows(Path(manifests) / 'entries.csv'), key=lambda e: int(e['sequence'])):
        if year and entry['year'] != str(year):
            continue
        key = entry['entry_key']
        if entry['status'] != '已获得原始附件' or not grouped[key]:
            skipped.append({'entry_key': key, 'reason': 'no_original'})
            continue
        sources, hashes, problem = [], {}, None
        for record in grouped[key]:
            relative = record['local_path'].replace('\\', '/')
            path = Path(root) / relative
            if not path.is_file() or path.stat().st_size == 0:
                problem = f'missing_source: {relative}'
                break
            actual = local_parse.digest(path)
            if record.get('sha256') and actual != record['sha256']:
                problem = f'hash_mismatch: {relative}'
                break
            sources.append(relative)
            hashes[relative] = actual
        if problem:
            skipped.append({'entry_key': key, 'reason': problem})
            continue
        metadata = {'id': key, 'title': entry['title'], 'year': int(entry['year']), 'kind': entry['kind'],
                    'subject': entry['subject'], 'district': entry['district']}
        if entry['region_or_school'] != entry['district']:
            metadata['school'] = entry['region_or_school']
        if entry['variant']:
            metadata['variant'] = entry['variant']
        output_dir = (Path('parsed') / entry['subject'] / entry['year'] / entry['kind'] / Path(sources[0]).name).as_posix()
        tasks.append({'entry_key': key, 'sequence': int(entry['sequence']), 'source_files': sources,
                      'source_hashes': hashes, 'output_dir': output_dir, 'paper_metadata': metadata})
    if len({task['output_dir'] for task in tasks}) != len(tasks):
        raise SystemExit('Output path collision in the manifests')
    return tasks, skipped


def select(tasks, args):
    if args.keys:
        tasks = [task for task in tasks if task['entry_key'] in set(args.keys)]
    return tasks[:args.limit] if args.limit else tasks


def build(args, root_state, queue_dir, pipeline_class=Pipeline):
    """Wire the production pipeline: real client, local parse, shared cache."""
    try:
        fast = llm.load_config(timeout=args.timeout)
        strong = llm.load_config(timeout=args.timeout, model_variable='GAOKAO_MODEL_STRONG')
    except RuntimeError as error:
        raise SystemExit(f'{error}. See README.md for the GAOKAO_* settings.')
    limiter = llm.RateLimiter(rpm=int(os.environ.get('GAOKAO_RPM') or 0), tpm=int(os.environ.get('GAOKAO_TPM') or 0))
    media = local_parse.LocalMedia(ROOT, HERE / 'local_cache', HERE / 'models/question_ocr',
                                   slot_dir=HERE / 'ocr_slots')
    store = Store(Path(root_state) / 'pipeline.db')
    gateway = Gateway(fast, strong, Cache(STATE / 'cache.db'), store, media, limiter=limiter,
                      structured=os.environ.get('GAOKAO_STRUCTURED') == '1', schemas=prompts.response_schemas(DOCS))
    policy = Policy(low=getattr(args, 'risk_low', .3), high=getattr(args, 'risk_high', .7),
                    min_review=getattr(args, 'min_review', 'none'), sample_rate=getattr(args, 'sample_rate', .05))
    settings = Settings(parallel=args.parallel, ocr_slots=args.ocr_slots or local_parse.slot_count(4),
                        replace_drafts=getattr(args, 'replace_drafts', False), policy=policy)
    return pipeline_class(ROOT, DOCS, media, gateway, store, settings, queue_dir), store


def publish_if_asked(args):
    if args.publish:
        try:
            publish.publish(ROOT, base=args.base, push=not args.no_push)
        except publish.PublishError as error:
            raise SystemExit(f'publish: {error}')


def command_run(args):
    tasks, skipped = inventory(args.year)
    tasks = select(tasks, args)
    print(f'INVENTORY {len(tasks)} selected; {len(skipped)} skipped', flush=True)
    with exclusive(STATE / 'controller.lock'):
        pipeline, store = build(args, STATE, HERE / 'review_queue')
        results = pipeline.run(tasks)
    print(json.dumps({'results': dict(collections.Counter(results.values())), **store.summary()},
                     ensure_ascii=False, indent=2))
    publish_if_asked(args)


def command_review(args):
    """Review existing draft / needs_review results; verified ones are never selected."""
    tasks, skipped = review.select(ROOT, keys=args.keys, subject=args.subject, year=args.year,
                                   statuses=args.status, limit=args.limit)
    print(f'REVIEW {len(tasks)} ready ({sum(t["units"] for t in tasks)} units); {len(skipped)} skipped', flush=True)
    for item in skipped:
        print(json.dumps({'paper': item.get('entry_key'), 'dir': item.get('output_dir'), 'skipped': item['reason']},
                         ensure_ascii=False), flush=True)
    if args.dry_run:
        for task in tasks:
            print(json.dumps({'paper': task['entry_key'], 'dir': task['output_dir'], 'status': task['status'],
                              'units': task['units'], 'sources': 'ready', 'files': task['source_files']},
                             ensure_ascii=False))
        return
    with exclusive(STATE / 'controller.lock'):
        pipeline, store = build(args, STATE, HERE / 'review_queue', review.ReviewPipeline)
        results = pipeline.run(tasks)
    counts = collections.Counter(results.values())
    counts.update(item['reason'].split(':')[0] for item in skipped)
    print(json.dumps({'results': dict(counts), **store.summary()}, ensure_ascii=False, indent=2))
    publish_if_asked(args)


def command_parse(args):
    tasks, _ = inventory(args.year)
    media = local_parse.LocalMedia(ROOT, HERE / 'local_cache', HERE / 'models/question_ocr',
                                   slot_dir=HERE / 'ocr_slots')
    settings = Settings(ocr_slots=args.ocr_slots or local_parse.slot_count(4))
    with exclusive(STATE / 'controller.lock'):
        store = Store(STATE / 'pipeline.db')
        Pipeline(ROOT, DOCS, media, None, store, settings, HERE / 'review_queue').parse_only(select(tasks, args))


def command_status(args):
    store = Store(STATE / 'pipeline.db')
    print(json.dumps(store.summary(), ensure_ascii=False, indent=2))
    if args.papers:
        for row in store.execute('SELECT entry_key, status, mode, run_kind, started_at, finished_at, wall_seconds, '
                                 'detail FROM papers ORDER BY status, entry_key'):
            print(json.dumps(row, ensure_ascii=False))


def command_eval(args):
    """Rerun already-verified papers into a scratch directory and compare field by field."""
    tasks, _ = inventory(args.year)
    tasks = [t for t in select(tasks, args) if paper_io.status(ROOT / t['output_dir']) == 'verified']
    if not tasks:
        raise SystemExit('No verified papers selected')
    out = Path(args.out or STATE / 'eval' / datetime.now().strftime('%Y%m%d_%H%M%S')).resolve()
    if out == (ROOT / 'parsed').resolve() or (ROOT / 'parsed').resolve() in out.parents:
        raise SystemExit('eval output must be outside parsed/')
    scratch = [{**task, 'output_dir': str(out / task['output_dir'])} for task in tasks]
    pipeline, store = build(args, out, out / 'review_queue')
    pipeline.run(scratch)
    reports = {}
    for task, copy in zip(tasks, scratch):
        candidate = Path(copy['output_dir'])
        if not (candidate / 'paper.json').is_file():
            reports[task['entry_key']] = {'error': store.get_paper(task['entry_key']).get('status')}
            continue
        reports[task['entry_key']] = evaluate.compare(paper_io.load(ROOT / task['output_dir']), paper_io.load(candidate))
    paper_io.atomic_write(out / 'eval.json', paper_io.dumps({'reports': reports, 'run': store.summary()}))
    for key, report in reports.items():
        print(json.dumps({'paper': key, **report.get('summary', report)}, ensure_ascii=False))
    print(f'Full report: {out / "eval.json"}')


def main():
    llm.load_dotenv(ROOT / '.env')  # shell variables take precedence over the file
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--keys', nargs='*', help='entry_key values to process')
    common.add_argument('--year', help='only papers of this year (default: all years)')
    common.add_argument('--limit', type=int, help='at most N papers')
    common.add_argument('--ocr-slots', type=int, default=0, help='papers in local OCR at once; 0 = CPUs // 4')
    models = argparse.ArgumentParser(add_help=False)
    models.add_argument('--parallel', type=int, default=8, help='concurrent model calls (not papers)')
    models.add_argument('--min-review', choices=('none', 'light', 'strong'), default='none',
                        help='lowest review tier for every unit; light restores "everything is reviewed"')
    models.add_argument('--risk-low', type=float, default=.3)
    models.add_argument('--risk-high', type=float, default=.7)
    models.add_argument('--sample-rate', type=float, default=.05, help='low-risk passes audited by the strong model')
    models.add_argument('--timeout', type=int, default=900, help='seconds per API request')
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    publishing = argparse.ArgumentParser(add_help=False)
    publishing.add_argument('--publish', action='store_true',
                            help='afterwards commit changed parsed/ directories to a new results/<time> branch')
    publishing.add_argument('--base', default='main', help='branch the result branch starts from (default main)')
    publishing.add_argument('--no-push', action='store_true', help='with --publish: create the branch locally only')
    run = commands.add_parser('run', parents=[common, models, publishing])
    run.add_argument('--replace-drafts', action='store_true',
                     help='overwrite existing non-verified results not written by this pipeline')
    run.set_defaults(handler=command_run)
    checking = commands.add_parser('review', parents=[publishing],
                                   help='review existing draft/needs_review results (never verified) without re-extracting')
    checking.add_argument('--keys', nargs='*', help='paper.id (entry_key) values to review')
    checking.add_argument('--subject', help='only this subject, e.g. 生物')
    checking.add_argument('--year', help='only papers of this year')
    checking.add_argument('--status', nargs='+', choices=review.STATUSES, default=['draft'],
                          help='which results to review (default draft); verified is never touched')
    checking.add_argument('--limit', type=int, help='at most N papers')
    checking.add_argument('--parallel', type=int, default=8, help='concurrent model calls (not papers)')
    checking.add_argument('--timeout', type=int, default=900, help='seconds per API request')
    checking.add_argument('--ocr-slots', type=int, default=0, help='papers in local OCR at once; 0 = CPUs // 4')
    checking.add_argument('--dry-run', action='store_true',
                          help='only list the papers, unit counts and source readiness; no parse, no model calls')
    checking.set_defaults(handler=command_review)
    commands.add_parser('parse', parents=[common]).set_defaults(handler=command_parse)
    status = commands.add_parser('status')
    status.add_argument('--papers', action='store_true', help='also list every paper')
    status.set_defaults(handler=command_status)
    evaluation = commands.add_parser('eval', parents=[common, models])
    evaluation.add_argument('--out', help='scratch output directory (default pipeline/state/eval/<time>)')
    evaluation.set_defaults(handler=command_eval)
    args = parser.parse_args()
    if getattr(args, 'parallel', 1) < 1:
        parser.error('--parallel must be at least 1')
    args.handler(args)


if __name__ == '__main__':
    main()
