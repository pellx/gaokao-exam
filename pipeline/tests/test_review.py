"""Tests for `run.py review` (review.py) and the processing.runs timing record.

Driven by the fake model and fake media of test_pipeline.py:

  python -I -X utf8 -m unittest discover -s pipeline/tests -v
"""
import contextlib
import importlib.util
import io
import json
import shutil
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_pipeline import ACCEPT, DOCS, PIPELINE, FakeMedia, PipelineCase, sha  # noqa: E402

import llm_client as llm  # noqa: E402
import paper_io  # noqa: E402
import review  # noqa: E402
import validate_exam_paper as validator  # noqa: E402
from gateway import Gateway  # noqa: E402
from orchestrator import Settings  # noqa: E402

RUN_FIELDS = ['kind', 'pipeline', 'prompt_version', 'started_at', 'finished_at', 'wall_seconds', 'model_calls',
              'cache_hits', 'model_seconds', 'prompt_tokens', 'cached_tokens', 'completion_tokens', 'models']
FIX_STEM = {'verdict': 'reject', 'issues': [{'path': '', 'field': 'stem', 'problem': '题干少了句末说明'}],
            'ops': [{'op': 'set', 'path': '', 'field': 'stem', 'value': '根据材料回答下列问题。'}]}
NEVER = {'verdict': 'reject', 'issues': [{'path': 'p1', 'field': 'stem', 'problem': '仍不一致'}],
         'ops': [{'op': 'set', 'path': 'p1', 'field': 'stem', 'value': '说明甲的作用。'}]}


def load_run():
    spec = importlib.util.spec_from_file_location('gaokao_run_review', PIPELINE / 'run.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ReviewCase(PipelineCase):
    """An existing 'foreign' draft: extracted once, then marked draft with its own tool/notes."""

    def setUp(self):
        super().setUp()
        self.assertEqual(self.run_once(self.script()), 'verified')
        self.key = self.task['entry_key']
        self.mark(self.out, 'draft')
        self.assets_before = self.asset_digests(self.out)

    def mark(self, directory, status, paper_id=None):
        log = paper_io.read_json(directory / 'log.json')
        log['extraction'] = {'status': status, 'tool': '人工 + 旧脚本', 'created_at': '2025-05-01T00:00:00+00:00',
                             'notes': ['原有备注：第 3 页双栏。']}
        log.pop('units', None)
        if paper_id:
            index, questions, _ = paper_io.read_dir(directory)
            index['paper']['id'] = log['paper'] = paper_id
            for question in questions.values():
                question['paper'] = paper_id
            paper_io.write_dir(directory, index, questions, log)
        else:
            paper_io.atomic_write(directory / 'log.json', paper_io.dumps(log))

    def copy_paper(self, name, status, paper_id):
        target = self.out.parent / name
        shutil.copytree(self.out, target)
        self.mark(target, status, paper_id)
        return target

    @staticmethod
    def asset_digests(directory):
        return {p.name: sha(p.read_bytes()) for p in sorted((directory / 'assets').glob('*'))}

    def reviewer(self, script, **settings):
        settings.setdefault('schema', False)
        fast = llm.Config(base='http://fake', key='secret', model='fast-model')
        strong = llm.Config(base='http://fake', key='secret', model='strong-model')
        self.media = FakeMedia(self.bundle)
        gateway = Gateway(fast, strong, self.cache, self.store, self.media, transport=script)
        return review.ReviewPipeline(self.root, DOCS, self.media, gateway, self.store, Settings(**settings),
                                     self.root / 'queue', log=lambda message: None)

    def review_once(self, script, statuses=('draft',), **settings):
        tasks, _ = review.select(self.root, statuses=statuses)
        return self.reviewer(script, **settings).run(tasks)

    def log(self, directory=None):
        return paper_io.read_json((directory or self.out) / 'log.json')


class SelectionTests(ReviewCase):
    def test_only_selected_statuses_and_never_verified(self):
        verified = self.copy_paper('verified.pdf', 'verified', '2026|一模|示例中学|生物|甲')
        pending = self.copy_paper('pending.pdf', 'needs_review', '2026|一模|示例中学|生物|乙')
        frozen = paper_io.digest(verified)
        tasks, skipped = review.select(self.root)
        self.assertEqual([t['entry_key'] for t in tasks], [self.key])
        self.assertEqual(skipped, [])
        self.assertEqual(tasks[0]['units'], 4)
        tasks, _ = review.select(self.root, statuses=['draft', 'needs_review', 'verified'])
        self.assertEqual(sorted(t['output_dir'] for t in tasks),
                         sorted([self.task['output_dir'], pending.relative_to(self.root).as_posix()]))
        self.assertEqual(review.select(self.root, statuses=['verified'])[0], [])
        self.assertEqual(review.select(self.root, subject='数学')[0], [])
        self.assertEqual(review.select(self.root, year=2025)[0], [])
        self.assertEqual(len(review.select(self.root, keys=[self.key], statuses=['draft', 'needs_review'])[0]), 1)
        script = self.script()
        results = self.review_once(script, statuses=['draft', 'needs_review'])
        self.assertEqual(sorted(results), sorted([self.key, '2026|一模|示例中学|生物|乙']))
        self.assertEqual(paper_io.digest(verified), frozen)
        self.assertEqual(self.media.parses, 2)

    def test_missing_or_changed_source_is_skipped(self):
        source = self.root / self.task['source_files'][0]
        source.write_bytes(b'another file')
        tasks, skipped = review.select(self.root)
        self.assertEqual(tasks, [])
        self.assertTrue(skipped[0]['reason'].startswith('hash_mismatch: raw/生物/2026/一模/'))
        source.unlink()
        tasks, skipped = review.select(self.root)
        self.assertEqual(tasks, [])
        self.assertTrue(skipped[0]['reason'].startswith('missing_source: raw/生物/2026/一模/'))

    def test_dry_run_lists_without_parse_or_model(self):
        run = load_run()
        run.ROOT, run.STATE = self.root, self.root / 'state'

        def forbidden(*args, **kwargs):
            raise AssertionError('dry run must not build the pipeline')
        run.build = forbidden
        before = paper_io.digest(self.out)
        args = types.SimpleNamespace(keys=None, subject='生物', year=None, status=['draft'], limit=None, dry_run=True)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            run.command_review(args)
        lines = output.getvalue().splitlines()
        self.assertTrue(lines[0].startswith('REVIEW 1 ready (4 units)'))
        listed = json.loads(lines[1])
        self.assertEqual((listed['paper'], listed['units'], listed['sources']), (self.key, 4, 'ready'))
        self.assertEqual(paper_io.digest(self.out), before)


class ReviewFlowTests(ReviewCase):
    def test_units_use_whole_pages_plus_answer_pages(self):
        tasks, _ = review.select(self.root)
        pipeline = self.reviewer(self.script())
        units, plan = pipeline.review_units(tasks[0], self.bundle, paper_io.load(self.out))
        by_id = {u['id']: u for u in units}
        self.assertEqual([u['id'] for u in units], ['m001', 'q001', 'q002', 'q003'])

        def pages(regions):
            return [(r['source'], r['page']) for r in regions]
        self.assertEqual(pages(by_id['q001']['regions']), [(1, 1)])
        self.assertEqual(pages(by_id['q001']['answer_regions']), [(1, 3)])        # “1．A　2．A” on page 3
        self.assertEqual(pages(by_id['q002']['answer_regions']), [(1, 3)])
        self.assertEqual(pages(by_id['q003']['regions']), [(1, 3)])
        self.assertEqual(by_id['q003']['answer_regions'], [])                    # its answer page is already shown
        self.assertEqual(pages(by_id['m001']['regions']), [(1, 3)])
        self.assertEqual(by_id['m001']['answer_regions'], [])
        region = by_id['q001']['regions'][0]
        page = self.bundle['pages'][0]
        self.assertEqual((region['crop'], region['sha256']), (page['image'], page['image_sha256']))   # whole page
        self.assertEqual([c['id'] for c in by_id['q002']['candidates']], ['a001'])
        self.assertEqual(Path(by_id['q002']['candidates'][0]['crop']), self.out / 'assets/a001.png')
        self.assertEqual(by_id['q001']['answer_source'], 'question_document')
        self.assertEqual(plan['mode'], 'review')

    def test_answer_page_location_heuristics(self):
        texts = {(1, 9): ['参考答案', '题号 1 2 3 4 5', '答案 A B C D A', '16．（12分）（1）略'],
                 (1, 10): ['（2）续答', '17．（10分）答案'], (1, 11): ['18．（8分）', '19．']}
        pool = [(1, 9), (1, 10), (1, 11)]
        self.assertEqual(review.answer_pages('3', '4', pool, texts), [(1, 9)])           # 4 starts on the same page
        self.assertEqual(review.answer_pages('16', '17', pool, texts), [(1, 9), (1, 10)])   # runs onto page 10
        self.assertEqual(review.answer_pages('17', '18', pool, texts), [(1, 10), (1, 11)])
        self.assertEqual(review.answer_pages('19', None, pool, texts), [(1, 11)])
        self.assertEqual(review.answer_pages('21', None, pool, texts), [])
        pages = {'pages': [{'source': 1, 'page': n} for n in range(1, 6)]}
        lines = [{'source': 1, 'page': 1, 'text': '1．题目'}, {'source': 1, 'page': 3, 'text': '17．题目'},
                 {'source': 1, 'page': 4, 'text': '东城区2023—2024学年度第二学期高三综合练习（一）生物参考答案'},
                 {'source': 1, 'page': 5, 'text': '北京高考在线'}]
        self.assertEqual(review.answer_pool(pages, lines, {1, 2, 3})[0], [(1, 4), (1, 5)])   # heading to the end
        lines[2]['text'] = '【答案】A'                                    # no heading: pages outside the questions
        self.assertEqual(review.answer_pool(pages, lines, {1, 2, 3})[0], [(1, 4)])
        self.assertFalse(review.label_on('1.5 mol', '1'))
        self.assertFalse(review.label_on('（1）甲起固定作用。', '1'))

    def test_all_units_pass_becomes_verified(self):
        script = self.script(reviews={})
        self.assertEqual(self.review_once(script), {self.key: 'verified'})
        self.assertEqual(len(script.calls), 4)
        self.assertTrue(all(c['model'] == 'strong-model' and c['stage'] == 'verify' for c in script.calls))
        log = self.log()
        extraction = log['extraction']
        self.assertEqual(extraction['status'], 'verified')
        self.assertEqual((extraction['tool'], extraction['created_at']), ('人工 + 旧脚本', '2025-05-01T00:00:00+00:00'))
        self.assertEqual(extraction['notes'][0], '原有备注：第 3 页双栏。')
        self.assertIn('review', extraction['notes'][1])
        self.assertIn('strong-model', extraction['notes'][1])
        self.assertEqual({u['status'] for u in log['units'].values()}, {'passed'})
        self.assertEqual(log['units']['q001']['review_model'], 'strong-model')
        self.assertEqual(self.asset_digests(self.out), self.assets_before)
        index, questions, log = paper_io.read_dir(self.out)
        self.assertEqual(validator.check_v2(index, questions, log, schema=None,
                                            files={p.name for p in (self.out / 'questions').glob('*.json')}), [])
        self.assertEqual(list((self.root / 'queue').glob('*.html')), [])
        # verified now: never selected again
        self.assertEqual(review.select(self.root, statuses=['draft', 'needs_review'])[0], [])

    def test_reject_then_repair_then_accept(self):
        script = self.script(reviews={'q003': [FIX_STEM, ACCEPT]})
        self.assertEqual(self.review_once(script), {self.key: 'verified'})
        self.assertEqual(script.count(unit='q003', stage='verify'), 1)
        self.assertEqual(script.count(unit='q003', stage='verify_repair'), 1)
        self.assertEqual(script.count(stage='verify_repair'), 1)
        question = paper_io.read_json(self.out / 'questions/q003.json')
        self.assertEqual(question['stem'], '根据材料回答下列问题。')
        self.assertEqual((question['id'], question['pages'], question['materials']), ('q003', [3], ['m001']))
        self.assertEqual(self.log()['units']['q003']['rounds'], 1)
        self.assertEqual(self.asset_digests(self.out), self.assets_before)

    def test_two_failed_repairs_go_to_human_queue(self):
        script = self.script(reviews={'q003': [NEVER]})
        self.assertEqual(self.review_once(script), {self.key: 'needs_review'})
        self.assertEqual(script.count(unit='q003'), 3)                      # review + 2 re-reviews
        log = self.log()
        self.assertEqual(log['extraction']['status'], 'needs_review')
        self.assertEqual(log['units']['q003']['status'], 'human_queue')
        self.assertEqual(log['units']['q001']['status'], 'passed')
        self.assertTrue(log['nodes']['q003']['needs_review'])
        self.assertIn('仍不一致', ' '.join(log['nodes']['q003']['notes']))
        self.assertTrue(any(n.startswith('待人工处理：q003') for n in log['extraction']['notes']))
        question = paper_io.read_json(self.out / 'questions/q003.json')
        self.assertNotIn('needs_review', question)
        page = next((self.root / 'queue').glob('*.html')).read_text(encoding='utf-8')
        self.assertIn('q003', page)
        self.assertIn('<img src=', page)
        self.assertNotIn('<h2>q001', page)
        self.assertEqual(self.store.get_paper(self.key)['status'], 'needs_review')

    def test_review_asking_for_new_figures_goes_to_human_queue(self):
        wants_crop = {'verdict': 'reject', 'issues': [{'path': '', 'field': 'stem', 'problem': '配图裁剪不完整'}],
                      'ops': [{'op': 'set', 'path': '', 'field': 'stem', 'value': ['x', {'asset': 'ax1'}]}],
                      'new_assets': [{'id': 'ax1', 'region': 1, 'box': [0, 0, 500, 500]}]}
        script = self.script(reviews={'q002': [wants_crop]})
        self.assertEqual(self.review_once(script), {self.key: 'needs_review'})
        self.assertEqual(script.count(unit='q002'), 1)
        self.assertEqual(self.log()['units']['q002']['status'], 'human_queue')
        self.assertEqual(self.asset_digests(self.out), self.assets_before)
        self.assertEqual(paper_io.read_json(self.out / 'questions/q002.json')['stem'][1], {'asset': 'a001'})

    def test_needs_review_flag_must_be_cleared_by_the_review(self):
        log = self.log()
        log['nodes'] = {'q001': {'needs_review': True, 'notes': ['选项 B 看不清']}}
        paper_io.atomic_write(self.out / 'log.json', paper_io.dumps(log))
        clear = {'verdict': 'reject', 'issues': [{'path': '', 'field': 'needs_review', 'problem': '已核对，无问题'}],
                 'ops': [{'op': 'unset', 'path': '', 'field': 'needs_review'},
                         {'op': 'unset', 'path': '', 'field': 'notes'}]}
        script = self.script(reviews={'q001': [clear, ACCEPT]})
        self.assertEqual(self.review_once(script), {self.key: 'verified'})
        self.assertNotIn('nodes', self.log())


class ProcessingTests(ReviewCase):
    def test_extract_run_writes_one_processing_record(self):
        shutil.rmtree(self.root / 'parsed')
        script = self.script()
        self.assertEqual(self.run_once(script), 'verified')
        runs = self.log()['processing']['runs']
        self.assertEqual(len(runs), 1)
        self.assertEqual(list(runs[0]), RUN_FIELDS)
        self.assertEqual((runs[0]['kind'], runs[0]['pipeline']), ('extract', 'pipeline-v2'))
        self.assertEqual(runs[0]['model_calls'], len(script.calls))
        self.assertEqual(runs[0]['prompt_tokens'], 1000 * len(script.calls))
        self.assertEqual(runs[0]['models'], ['fast-model', 'strong-model'])
        row = self.store.get_paper(self.key)
        self.assertEqual((row['run_kind'], row['finished_at'] is not None), ('extract', True))
        self.assertGreaterEqual(row['wall_seconds'], 0)

    def test_review_appends_and_counts_only_its_own_calls(self):
        first = self.script(reviews={'q003': [NEVER]})
        self.assertEqual(self.review_once(first), {self.key: 'needs_review'})
        runs = self.log()['processing']['runs']
        self.assertEqual([r['kind'] for r in runs], ['extract', 'review'])
        self.assertEqual(list(runs[1]), RUN_FIELDS)
        self.assertEqual((runs[1]['model_calls'], runs[1]['cache_hits']), (6, 0))     # 3 units + q003 x3
        self.assertEqual(runs[1]['prompt_tokens'], 6000)
        self.assertEqual(runs[1]['models'], ['strong-model'])
        self.assertLessEqual(runs[1]['started_at'], runs[1]['finished_at'])
        # Second review of the now needs_review paper: unchanged units replay from the cache.
        second = self.script(reviews={'q003': [FIX_STEM]})
        second.reviews['q003'] = [{'verdict': 'reject', 'issues': [{'path': '', 'problem': '已核对'}],
                                   'ops': [{'op': 'unset', 'path': '', 'field': 'needs_review'},
                                           {'op': 'unset', 'path': '', 'field': 'notes'}]}, ACCEPT]
        self.assertEqual(self.review_once(second, statuses=['needs_review']), {self.key: 'verified'})
        runs = self.log()['processing']['runs']
        self.assertEqual([r['kind'] for r in runs], ['extract', 'review', 'review'])
        self.assertEqual((runs[2]['cache_hits'], runs[2]['model_calls']), (3, len(second.calls)))
        self.assertEqual(len(second.calls), 2)
        self.assertEqual(runs[2]['prompt_tokens'], 2000)
        row = self.store.get_paper(self.key)
        self.assertEqual(row['run_kind'], 'review')
        self.assertIsNotNone(row['wall_seconds'])

    def test_resume_after_crash_replays_the_cache(self):
        before = paper_io.digest(self.out)
        crashing = self.script(reviews={}, fail_at=3)
        self.assertEqual(self.review_once(crashing, parallel=1), {self.key: 'failed'})
        self.assertEqual(paper_io.digest(self.out), before)                  # nothing written
        made = 2                                                              # calls 1 and 2 succeeded
        resumed = self.script(reviews={})
        self.assertEqual(self.review_once(resumed), {self.key: 'verified'})
        self.assertEqual(len(resumed.calls), 4 - made)
        run = self.log()['processing']['runs'][-1]
        self.assertEqual((run['cache_hits'], run['model_calls']), (made, 4 - made))

    def test_quota_pauses_and_writes_nothing(self):
        before = paper_io.digest(self.out)

        def transport(*args):
            raise llm.QuotaError('HTTP 402: insufficient balance')
        pipeline = self.reviewer(transport)
        tasks, _ = review.select(self.root)
        self.assertEqual(pipeline.run(tasks), {self.key: 'paused'})
        self.assertEqual(paper_io.digest(self.out), before)
        self.assertEqual(self.store.get_paper(self.key)['status'], 'paused')


if __name__ == '__main__':
    unittest.main()
