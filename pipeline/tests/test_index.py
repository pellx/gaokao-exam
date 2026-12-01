"""Tests for the v2 Index.json (pipeline/build_index.py), on a small synthetic repository.

  python -I -X utf8 -m unittest discover -s pipeline/tests -v
"""
import contextlib
import csv
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PIPELINE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PIPELINE))

import build_index  # noqa: E402
import paper_io  # noqa: E402

SHA_A, SHA_B, SHA_C, SHA_D = (hashlib.sha256(x).hexdigest() for x in (b'a', b'b', b'c', b'd'))
HAIDIAN = '2026|一模|海淀|生物|'
SCHOOL = '2026|一模|北京二中|生物|'
NO_ORIGINAL = '2025|二模|西城|数学|'
VARIANT = '2026|一模|海淀|生物|查漏补缺'
ENTRY_FIELDS = ['sequence', 'entry_key', 'year', 'kind', 'district', 'region_or_school', 'subject', 'variant',
                'title', 'status', 'original_files', 'source_pages', 'failed_files', 'error', 'primary_url']
FILE_FIELDS = ['sequence', 'entry_key', 'year', 'kind', 'district', 'region_or_school', 'subject', 'variant',
               'title', 'file_type', 'url', 'local_path', 'status', 'bytes', 'sha256', 'error']
# key, district, title, attachments [(local path, url, sha256, status)], catalog question_count
ENTRIES = [
    (HAIDIAN, '海淀', '2026海淀一模生物', [
        (r'raw\生物\2026\一模\biology-2026-mock1-haidian-copy-01.pdf', 'https://cdn.one/a.pdf', SHA_A, '已下载'),
        (r'raw\生物\2026\一模\biology-2026-mock1-haidian-copy-02.pdf', 'https://cdn.two/b.pdf', SHA_B, '已下载'),
        (r'raw\生物\2026\一模\biology-2026-mock1-haidian-copy-03.pdf', 'https://cdn.two/b2.pdf', SHA_B, '已保存（复用缓存）'),
    ], 2),
    (SCHOOL, '东城', '2026北京二中一模生物', [
        (r'raw\生物\2026\一模\biology-2026-mock1-dongcheng.pdf', 'https://cdn.one/c.pdf', SHA_C, '已下载'),
    ], ''),
    (NO_ORIGINAL, '西城', '2025西城二模数学', [], ''),
    (VARIANT, '海淀', '2026海淀一模生物查漏补缺', [
        (r'raw\生物\2026\一模\biology-2026-mock1-haidian-variant-chaloubuque.pdf', 'https://cdn.one/d.pdf', SHA_D, '已下载'),
        (r'raw\生物\2026\一模\biology-2026-mock1-haidian-variant-chaloubuque-answer.pdf', 'https://cdn.one/e.pdf',
         SHA_C, '已下载'),
    ], 5),
]
RUNS = [
    {'kind': 'extract', 'pipeline': 'pipeline-v2', 'prompt_version': 'p1', 'started_at': '2026-12-01T08:00:00+00:00',
     'finished_at': '2026-12-01T08:01:40+00:00', 'wall_seconds': 100.5, 'model_calls': 7, 'cache_hits': 1,
     'model_seconds': 300.25, 'prompt_tokens': 1000, 'cached_tokens': 200, 'completion_tokens': 300, 'models': ['fast']},
    {'kind': 'review', 'pipeline': 'pipeline-v2', 'prompt_version': 'p1', 'started_at': '2026-12-01T08:01:40+00:00',
     'finished_at': '2026-12-01T08:02:00+00:00', 'wall_seconds': 20, 'model_calls': 2, 'cache_hits': 0,
     'model_seconds': 30.0, 'prompt_tokens': 500, 'cached_tokens': 0, 'completion_tokens': 50, 'models': ['strong', 'fast']},
]


def split_key(key):
    year, kind, region, subject, variant = key.split('|')
    return year, kind, region, subject, variant


def write_manifests(root):
    target = root / 'pipeline/manifests'
    target.mkdir(parents=True)
    catalog, entries, files, pages = [], [], [], []
    for sequence, (key, district, title, attachments, count) in enumerate(ENTRIES, 1):
        year, kind, region, subject, variant = split_key(key)
        primary = f'https://example.invalid/detail/{sequence}.html'
        catalog.append({'year': int(year), 'kind': kind, 'region_or_school': region, 'variant': variant,
                        'subject': subject, 'title': title, 'question_count': count,
                        'count_status': '自动识别待抽检' if count else '待核', 'count_basis': '测试',
                        'primary_url': primary,
                        'source_urls': [primary, 'https://mirror.invalid/x.html'] + [a[1] for a in attachments],
                        'catalog_urls': ['https://example.invalid/list.html'], 'access': '公开目录',
                        'section_count': '', 'verification_note': ''})
        base = {'sequence': sequence, 'entry_key': key, 'year': year, 'kind': kind, 'district': district,
                'region_or_school': region, 'subject': subject, 'variant': variant, 'title': title}
        entries.append({**base, 'status': '已获得原始附件' if attachments else '仅保存来源网页',
                        'original_files': len(attachments), 'source_pages': 0 if attachments else 1,
                        'failed_files': 0, 'error': '', 'primary_url': primary})
        for path, url, sha, status in attachments:
            files.append({**base, 'file_type': '原始附件', 'url': url, 'local_path': path, 'status': status,
                          'bytes': 1000 + sequence, 'sha256': sha, 'error': ''})
        if not attachments:
            files.append({**base, 'file_type': '来源网页', 'url': primary, 'local_path': 'Index.json',
                          'status': '仅保存网页', 'bytes': 80, 'sha256': SHA_D, 'error': ''})
            pages.append({'entry_key': key, 'url': primary, 'file': 'page-01.html', 'bytes': 80,
                          'sha256': SHA_D, 'status': '仅保存网页'})
    (target / 'papers_catalog.json').write_text(json.dumps(catalog, ensure_ascii=False, indent=1), encoding='utf-8')
    (target / 'source_pages.json').write_text(json.dumps(pages, ensure_ascii=False, indent=1), encoding='utf-8')
    for name, fields, rows in (('entries.csv', ENTRY_FIELDS, entries), ('files.csv', FILE_FIELDS, files)):
        out = io.StringIO()
        writer = csv.DictWriter(out, fields, lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)
        (target / name).write_text('﻿' + out.getvalue(), encoding='utf-8')


def write_result(root, key, name, source, status, answers=(), processing=None, units=None):
    year, kind, region, subject, variant = split_key(key)
    directory = root / 'parsed' / subject / year / kind / name
    up = '../../../../../'
    data = {
        'format': paper_io.V1,
        'paper': {'id': key, 'title': f'{key} 试卷', 'year': int(year), 'kind': kind, 'subject': subject,
                  'district': '海淀', 'academic_year': '2025-2026'},
        'source': {'file': up + source[0], 'sha256': source[1], 'page_count': 4},
        'extraction': {'status': status, 'tool': 'test-tool', 'created_at': '2026-11-30T10:00:00+00:00',
                       'notes': ['卷面说明']},
        'assets': {'a001': {'path': 'assets/a001.png', 'kind': 'image', 'page': 1}},
        'questions': [
            {'id': 'q001', 'label': '1', 'type': 'single_choice', 'stem': '题干',
             'options': [{'key': 'A', 'content': '甲'}, {'key': 'B', 'content': '乙'}],
             'answer': {'source': 'question_document', 'choices': ['A']}, 'score': 3, 'pages': [1]},
            {'id': 'q002', 'label': '2', 'type': 'composite', 'stem': '大题', 'pages': [2],
             'answer': {'source': 'answer_document', 'content': '总答案'},
             'parts': [
                 {'id': 'p1', 'label': '（1）', 'type': 'short_answer', 'stem': '一', 'score': 2, 'analysis': '解析',
                  'needs_review': True, 'notes': ['看不清']},
                 {'id': 'p2', 'label': '（2）', 'type': 'fill_blank', 'stem': '二', 'score': 5},
             ]},
        ],
    }
    if answers:
        data['source']['answer_files'] = [{'file': up + path, 'sha256': sha} for path, sha in answers]
    index, questions, log = paper_io.split(data)
    if processing is not None:
        log['processing'] = processing
    if units is not None:
        log['units'] = units
    paper_io.write_dir(directory, index, questions, log)
    (directory / 'assets').mkdir()
    (directory / 'assets/a001.png').write_bytes(b'png' * 100)
    (directory / 'assets/orphan.png').write_bytes(b'x')
    return directory


def make_repository(root):
    write_manifests(root)
    write_result(root, HAIDIAN, 'biology-2026-mock1-haidian-copy-02.pdf',
                 ('raw/生物/2026/一模/biology-2026-mock1-haidian-copy-02.pdf', SHA_B), 'verified')
    write_result(root, VARIANT, 'biology-2026-mock1-haidian-variant-chaloubuque.pdf',
                 ('raw/生物/2026/一模/biology-2026-mock1-haidian-variant-chaloubuque.pdf', SHA_D), 'needs_review',
                 answers=[('raw/生物/2026/一模/biology-2026-mock1-haidian-variant-chaloubuque-answer.pdf', SHA_C)],
                 processing={'runs': RUNS},
                 units={'q001': {'kind': 'question', 'label': '1', 'status': 'passed', 'tier': 'low', 'risk': 0.1,
                                 'rounds': 0, 'audit': 'miss'},
                        'q002': {'kind': 'question', 'label': '2', 'status': 'human_queue', 'tier': 'high',
                                 'risk': 0.9, 'rounds': 2, 'issues': ['p1 看不清']},
                        'm001': {'kind': 'material', 'status': 'passed', 'tier': 'medium', 'rounds': 1}})
    incomplete = root / 'parsed/生物/2026/一模/only-assets.pdf/assets'
    incomplete.mkdir(parents=True)
    (incomplete / 'a001.png').write_bytes(b'lonely')


def git(root, *args):
    return subprocess.run(['git', *args], cwd=root, check=True, capture_output=True).stdout.decode()


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        make_repository(self.root)
        self.index = build_index.build(build_index.disk_workspace(self.root))
        self.papers = {node['entry_key']: node for node in build_index.iter_papers(self.index)}

    def tearDown(self):
        self.directory.cleanup()

    def test_tree_is_subject_year_kind_region_paper_with_summaries(self):
        self.assertEqual(self.index['format'], 'exam-library-index/v2')
        self.assertEqual(list(self.index['subjects']), ['数学', '生物'])          # fixed subject order
        biology = self.index['subjects']['生物']
        kinds = biology['years']['2026']['kinds']
        self.assertEqual(list(kinds), ['一模'])
        regions = kinds['一模']['regions']
        self.assertEqual(list(regions), ['北京二中', '海淀'])                    # by district: 东城 before 海淀
        self.assertEqual(regions['北京二中']['district'], '东城')
        haidian = regions['海淀']
        self.assertEqual([p['entry_key'] for p in haidian['papers']], [HAIDIAN, VARIANT])
        self.assertEqual({k: haidian['summary'][k] for k in ('total', 'verified', 'needs_review', 'processed')},
                         {'total': 2, 'verified': 1, 'needs_review': 1, 'processed': 2})
        self.assertEqual(haidian['summary']['verified_pct'], 50.0)
        self.assertEqual(kinds['一模']['summary']['unprocessed'], 1)
        self.assertEqual(biology['summary']['total'], 3)
        overall = self.index['summary']['overall']
        self.assertEqual({s: overall[s] for s in build_index.STATUSES},
                         {'verified': 1, 'needs_review': 1, 'draft': 0, 'invalid': 0,
                          'unprocessed': 1, 'no_original': 1})
        self.assertEqual((overall['total'], overall['percent']['verified'], overall['questions']), (4, 25.0, 6))
        self.assertEqual(list(self.index['summary']['by_year']), ['2026', '2025'])
        self.assertEqual(self.index['summary']['by_subject']['生物']['total'], 3)
        self.assertEqual([i['path'] for i in self.index['anomalies']['incomplete_results']],
                         ['parsed/生物/2026/一模/only-assets.pdf'])

    def test_sources_list_pages_and_attachments_and_mark_copies(self):
        sources = self.papers[HAIDIAN]['sources']
        pages = [(s['role'], s['url']) for s in sources if s['type'] == 'page']
        self.assertEqual(pages, [('primary', 'https://example.invalid/detail/1.html'),
                                 ('alternate', 'https://mirror.invalid/x.html'),
                                 ('catalog', 'https://example.invalid/list.html')])
        files = [s for s in sources if s['type'] == 'attachment']
        self.assertEqual([f['copy'] for f in files], ['copy-01', 'copy-02', 'copy-03'])
        self.assertEqual(files[0]['local_path'], 'raw/生物/2026/一模/biology-2026-mock1-haidian-copy-01.pdf')
        self.assertEqual([f['duplicate_of'] for f in files], [None, None, files[1]['local_path']])
        self.assertEqual([f['used_by_result'] for f in files], [None, 'source', None])  # by path, not just sha
        self.assertEqual((files[1]['bytes'], files[1]['sha256'], files[1]['file_type']), (1001, SHA_B, 'pdf'))
        variant = [s for s in self.papers[VARIANT]['sources'] if s['type'] == 'attachment']
        self.assertEqual([f['used_by_result'] for f in variant], ['source', 'answer'])
        self.assertEqual(variant[1]['same_file_in'], [SCHOOL])                     # same bytes under another entry
        saved = self.papers[NO_ORIGINAL]['sources'][0]
        self.assertEqual((saved['role'], saved['saved']['file']), ('primary', 'page-01.html'))
        self.assertTrue(self.papers[HAIDIAN]['result']['source_in_manifest'])

    def test_unprocessed_entries_appear_with_null_result(self):
        for key, status in ((SCHOOL, 'unprocessed'), (NO_ORIGINAL, 'no_original')):
            node = self.papers[key]
            self.assertEqual(node['status'], status)
            self.assertIsNone(node['result'])
            self.assertIsNone(node['review'])
            self.assertIsNone(node['processing'])
            self.assertEqual(node['catalog']['sequence'], ENTRIES.index(next(e for e in ENTRIES if e[0] == key)) + 1)
        self.assertEqual(self.index['subjects']['数学']['years']['2025']['kinds']['二模']['summary']['no_original'], 1)

    def test_result_details(self):
        result = self.papers[HAIDIAN]['result']
        self.assertEqual(result['path'], 'parsed/生物/2026/一模/biology-2026-mock1-haidian-copy-02.pdf')
        self.assertEqual(result['questions'], {'top_level': 2, 'leaf': 3,
                                               'by_type': {'fill_blank': 1, 'short_answer': 1, 'single_choice': 1},
                                               'with_answer': 3, 'with_analysis': 1, 'total_score': 10})
        self.assertEqual(result['assets'], {'count': 1, 'bytes': 300, 'missing': 0, 'unreferenced': 1})
        self.assertTrue(result['matches_catalog_count'])
        self.assertFalse(self.papers[VARIANT]['result']['matches_catalog_count'])
        self.assertEqual(result['page_count'], 4)
        self.assertEqual(len(result['content_digest']), 64)
        review = self.papers[HAIDIAN]['review']
        self.assertEqual(review, {'needs_review_nodes': 1, 'human_queue': None, 'units': None,
                                  'notes': {'paper': 1, 'nodes': 1}})
        self.assertEqual(self.papers[HAIDIAN]['academic_year'], '2025-2026')

    def test_processing_is_null_when_not_recorded(self):
        processing = self.papers[HAIDIAN]['processing']
        self.assertFalse(processing['timing_known'])
        self.assertEqual(processing['created_at'], '2026-11-30T10:00:00+00:00')
        self.assertEqual(processing['tool'], 'test-tool')
        self.assertEqual(processing['runs'], [])
        for name in build_index.RUN_TOTALS + ('started_at', 'finished_at', 'models'):
            self.assertIsNone(processing[name], name)

    def test_processing_runs_and_units_are_summed(self):
        node = self.papers[VARIANT]
        processing = node['processing']
        self.assertTrue(processing['timing_known'])
        self.assertEqual(len(processing['runs']), 2)
        self.assertEqual((processing['wall_seconds'], processing['model_calls'], processing['prompt_tokens']),
                         (120.5, 9, 1500))
        self.assertEqual((processing['started_at'], processing['finished_at']),
                         ('2026-12-01T08:00:00+00:00', '2026-12-01T08:02:00+00:00'))
        self.assertEqual(processing['models'], ['fast', 'strong'])
        review = node['review']
        self.assertEqual(review['human_queue'], 1)
        self.assertEqual(review['units']['by_status'], {'passed': 2, 'human_queue': 1})
        self.assertEqual(review['units']['by_tier'], {'high': 1, 'low': 1, 'medium': 1})
        self.assertEqual((review['units']['repaired'], review['units']['audited'], review['units']['audit_miss']), (2, 1, 1))
        total = self.index['summary']['processing']
        self.assertEqual((total['papers_with_results'], total['papers_with_timing'], total['wall_seconds']), (2, 1, 120.5))

    def test_partial_run_fields_give_null_totals(self):
        runs = [dict(RUNS[0]), {**RUNS[1], 'wall_seconds': None}]
        block = build_index.processing_block({}, {'processing': {'runs': runs}})
        self.assertIsNone(block['wall_seconds'])
        self.assertFalse(block['timing_known'])
        self.assertEqual(block['model_calls'], 9)

    def test_raw_is_never_read(self):
        (self.root / 'raw/生物/2026/一模').mkdir(parents=True)
        (self.root / 'raw/生物/2026/一模/biology-2026-mock1-haidian-copy-02.pdf').write_bytes(b'different')
        again = build_index.build(build_index.disk_workspace(self.root))
        self.assertEqual(build_index.comparable(again), build_index.comparable(self.index))


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class IndexGitTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        git(self.root, 'init', '-q', '-b', 'main')
        git(self.root, 'config', 'user.name', 'test')
        git(self.root, 'config', 'user.email', 'test@example.invalid')
        make_repository(self.root)
        (self.root / '.gitignore').write_text('/raw/\n*.tmp\n', encoding='utf-8')
        git(self.root, 'add', '-A')
        git(self.root, 'commit', '-q', '-m', 'base')

    def tearDown(self):
        self.directory.cleanup()

    def run_main(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            build_index.main(['--root', str(self.root), *args])
        return out.getvalue()

    def test_disk_and_commit_builds_agree(self):
        (self.root / 'raw').mkdir()                                         # local-only files change nothing
        (self.root / 'raw/x.pdf').write_bytes(b'x')
        (self.root / 'parsed/生物/2026/一模/junk.tmp').write_bytes(b'ignored')
        disk = build_index.build(build_index.disk_workspace(self.root))
        with build_index.git_workspace(self.root, 'HEAD') as workspace:
            committed = build_index.build(workspace)
        self.assertEqual(disk['generated_from']['kind'], 'working_tree')
        self.assertEqual(committed['generated_from']['commit'], git(self.root, 'rev-parse', 'HEAD').strip())
        self.assertEqual(build_index.comparable(disk), build_index.comparable(committed))
        self.assertEqual(build_index.differences(disk, committed), [])
        # same content without git at all (plain copy of the working tree)
        with tempfile.TemporaryDirectory() as copy:
            shutil.copytree(self.root / 'parsed', Path(copy) / 'parsed')
            shutil.copytree(self.root / 'pipeline', Path(copy) / 'pipeline')
            (Path(copy) / 'parsed/生物/2026/一模/junk.tmp').unlink()
            plain = build_index.build(build_index.disk_workspace(copy))
        self.assertEqual(build_index.comparable(plain), build_index.comparable(disk))
        # an uncommitted edit shows up on disk only
        log = self.root / 'parsed/生物/2026/一模/biology-2026-mock1-haidian-copy-02.pdf/log.json'
        data = paper_io.read_json(log)
        data['extraction']['status'] = 'draft'
        log.write_text(paper_io.dumps(data), encoding='utf-8')
        edited = build_index.build(build_index.disk_workspace(self.root))
        self.assertEqual(build_index.differences(committed, edited), ['summary differs', f'paper {HAIDIAN}'])

    def test_check(self):
        printed = json.loads(self.run_main())
        self.assertEqual((printed['total'], printed['verified']), (4, 1))
        self.assertEqual(json.loads(self.run_main('--check'))['current'], True)
        written = json.loads((self.root / 'Index.json').read_text(encoding='utf-8'))
        self.assertEqual(written['format'], 'exam-library-index/v2')
        git(self.root, 'add', 'Index.json')
        git(self.root, 'commit', '-q', '-m', 'index')
        self.assertEqual(json.loads(self.run_main('--commit', 'HEAD', '--check'))['current'], True)
        asset = self.root / 'parsed/生物/2026/一模/biology-2026-mock1-haidian-copy-02.pdf/assets/a001.png'
        asset.write_bytes(b'changed')                                        # content digest changes
        with self.assertRaises(SystemExit) as stale:
            self.run_main('--check')
        self.assertIn(HAIDIAN, str(stale.exception.code))
        self.assertEqual(json.loads(self.run_main('--commit', 'HEAD', '--check'))['current'], True)
        output = self.root / 'elsewhere.json'
        self.run_main('--output', str(output))
        self.assertEqual(json.loads(output.read_text(encoding='utf-8'))['format'], 'exam-library-index/v2')
        self.assertEqual(json.loads(self.run_main('--check', '--output', str(output)))['current'], True)


if __name__ == '__main__':
    unittest.main()
