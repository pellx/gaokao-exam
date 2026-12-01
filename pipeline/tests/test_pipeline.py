"""Standard-library tests for the pipeline, driven by a fake model and fake media.

  python -I -X utf8 -m unittest discover -s pipeline/tests -v
"""
import collections
import copy
import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

PIPELINE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PIPELINE))

import checks  # noqa: E402
import layout  # noqa: E402
import llm_client as llm  # noqa: E402
import paper_io  # noqa: E402
import validate_exam_paper as validator  # noqa: E402
from evaluate import compare  # noqa: E402
from gateway import Gateway  # noqa: E402
from orchestrator import Pipeline, Settings, read_review  # noqa: E402
from risk import Policy  # noqa: E402
from store import Cache, Store  # noqa: E402

DOCS = PIPELINE / 'docs'
REPO = PIPELINE.parent
ACCEPT = {'verdict': 'accept', 'issues': [], 'ops': []}
HAS_JSONSCHEMA = importlib.util.find_spec('jsonschema') is not None


def sha(data):
    return hashlib.sha256(data).hexdigest()


def line(text, x0, y0, x1):
    return {'text': text, 'bbox': [x0, y0, x1, y0 + 30]}


class FakeMedia:
    """Stands in for local_parse.LocalMedia: canned bundle, byte-string crops."""

    def __init__(self, bundle):
        self.bundle, self.parses = bundle, 0

    def parse(self, task):
        self.parses += 1
        return copy.deepcopy(self.bundle)

    def crop(self, image, box, destination):
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(f'{Path(image).name}|{box}'.encode())
        return sha(destination.read_bytes())

    def encode(self, path, side):
        return 'data:image/jpeg;base64,AAAA'


class Script:
    """Fake model: answers by stage and unit; reviews are consumed in order per unit."""

    def __init__(self, outline, extract, reviews=None, fail_at=None, delay=0):
        self.outlines = outline if isinstance(outline, list) else [outline]
        self.extract, self.reviews = extract, {k: list(v) for k, v in (reviews or {}).items()}
        self.calls, self.lock, self.fail_at, self.delay = [], threading.Lock(), fail_at, delay
        self.active = self.peak = 0

    def __call__(self, config, messages, response_format, limiter, stop, estimate, meta):
        with self.lock:
            self.calls.append({**meta, 'model': config.model})
            if self.fail_at and len(self.calls) >= self.fail_at:
                raise RuntimeError('simulated crash')
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            time.sleep(self.delay)
            stage, unit = meta['stage'], meta['unit']
            with self.lock:
                if stage == 'outline':
                    value = self.outlines.pop(0) if len(self.outlines) > 1 else self.outlines[0]
                elif stage.startswith('extract'):
                    value = self.extract[unit]
                else:
                    queue = self.reviews.get(unit) or []
                    value = queue.pop(0) if len(queue) > 1 else (queue[0] if queue else ACCEPT)
            for part in messages[1]['content']:
                assert part['type'] in ('text', 'image_url')
            return {'text': json.dumps(value, ensure_ascii=False), 'usage': {'prompt_tokens': 1000, 'completion_tokens': 50}}
        finally:
            with self.lock:
                self.active -= 1

    def count(self, **match):
        return sum(all(call.get(k) == v for k, v in match.items()) for call in self.calls)


def build_world(root):
    """A 3-page paper: text-layer page, OCR page with a figure, two-column landscape page."""
    root = Path(root)
    source = root / 'raw/生物/2026/一模/biology-2026-mock1-demo.pdf'
    source.parent.mkdir(parents=True)
    source.write_bytes(b'%PDF fake source')
    cache = root / 'cache'
    cache.mkdir()
    pages = []
    specs = [
        (1, 'text_layer', [1000, 1400], [line('2026北京示例中学高三生物', 100, 50, 700),
                                         line('一、选择题（每题3分）', 100, 110, 500),
                                         line('1．下列关于细胞的叙述，正确的是', 100, 170, 800),
                                         line('A．细胞是生命活动的基本单位', 120, 220, 700),
                                         line('B．病毒具有细胞结构', 120, 270, 600)], []),
        (2, 'ocr', [1000, 1400], [line('2．如图所示，图中阴影部分表示', 100, 100, 800),
                                  line('A．甲区域', 120, 520, 400),
                                  line('B．乙区域', 120, 570, 400)], [[150, 150, 650, 500]]),
        (3, 'text_layer', [2000, 1400], [
            line('阅读下面的材料，完成第3题。', 100, 100, 900),
            line('材料：甲和乙是两种常见的结构，甲起固定作用。', 100, 150, 900),
            line('乙会随环境变化而改变形态。', 100, 200, 900),
            line('3．根据材料回答问题。', 100, 1200, 700),
            line('（1）说明甲的作用。', 120, 1260, 700),
            line('（2）说明乙的特点。', 1100, 100, 1700),
            line('参考答案', 1100, 300, 1400),
            line('1．A　2．A', 1100, 350, 1500),
            line('3．（1）甲起固定作用。', 1100, 400, 1800),
            line('（2）乙随环境变化而改变形态。', 1100, 450, 1800),
            line('北京高考在线', 1100, 1300, 1400)], []),
    ]
    for number, route, size, lines, figures in specs:
        image = cache / f's01_p{number:03d}.png'
        image.write_bytes(f'page {number}'.encode())
        records = []
        for position, box in enumerate(figures, 1):
            crop = cache / f's01_p{number:03d}_f{position:02d}.png'
            crop.write_bytes(f'figure {number}.{position}'.encode())
            records.append({'bbox': box, 'crop': str(crop), 'sha256': sha(crop.read_bytes()), 'detector': 'fake'})
        pages.append({'source': 1, 'page': number, 'route': route, 'size_px': size,
                      'size_pt': [size[0] / 2, size[1] / 2], 'image': str(image),
                      'image_sha256': sha(image.read_bytes()), 'lines': lines, 'figures': records, 'tables': []})
    task = {'entry_key': '2026|一模|示例中学|生物|', 'sequence': 1,
            'source_files': ['raw/生物/2026/一模/biology-2026-mock1-demo.pdf'],
            'source_hashes': {'raw/生物/2026/一模/biology-2026-mock1-demo.pdf': sha(source.read_bytes())},
            'output_dir': 'parsed/生物/2026/一模/biology-2026-mock1-demo.pdf',
            'paper_metadata': {'id': '2026|一模|示例中学|生物|', 'title': '2026示例中学一模生物', 'year': 2026,
                               'kind': '一模', 'subject': '生物', 'district': '东城', 'school': '示例中学'}}
    return task, {'version': 'fake-parse', 'pages': pages}


def ids_by_text(bundle):
    lines, _, _ = layout.number_lines(bundle)
    return {l['text']: l['id'] for l in lines}


def good_outline(bundle):
    i = ids_by_text(bundle)
    return {
        'units': [{'label': '1', 'start': i['1．下列关于细胞的叙述，正确的是'], 'end': i['B．病毒具有细胞结构']},
                  {'label': '2', 'start': i['2．如图所示，图中阴影部分表示'], 'end': i['B．乙区域']},
                  {'label': '3', 'start': i['3．根据材料回答问题。'], 'end': i['（2）说明乙的特点。'], 'materials': ['m1']}],
        'materials': [{'id': 'm1', 'kind': 'passage', 'start': i['阅读下面的材料，完成第3题。'],
                       'end': i['乙会随环境变化而改变形态。']}],
        'answers': [{'labels': ['1', '2'], 'start': i['1．A　2．A'], 'end': i['1．A　2．A']},
                    {'labels': ['3'], 'start': i['3．（1）甲起固定作用。'], 'end': i['（2）乙随环境变化而改变形态。']}],
        'headers': [{'start': i['2026北京示例中学高三生物'], 'end': i['一、选择题（每题3分）']},
                    {'start': i['参考答案'], 'end': i['参考答案']}],
        'non_content': [{'start': i['北京高考在线'], 'end': i['北京高考在线'], 'reason': '水印'}],
    }


HALLUCINATION = '根据材料回答问题。' + '这是模型自己编造出来的一大段说明文字，原卷上完全没有。' * 6
EXTRACT = {
    'q001': {'question': {'id': 'bogus', 'pages': [9], 'label': '1', 'type': 'single_choice',
                          'stem': '下列关于细胞的叙述，正确的是',
                          'options': [{'key': 'A', 'content': '细胞是生命活动的基本单位'},
                                      {'key': 'B', 'content': '病毒具有细胞结构'}],
                          'answer': {'source': 'answer_document', 'choices': ['A']}}},
    'q002': {'question': {'label': '2', 'type': 'single_choice',
                          'stem': ['如图所示，图中阴影部分表示', {'asset': 'af001'}],
                          'options': [{'key': 'A', 'content': '甲区域'}, {'key': 'B', 'content': '乙区域'}],
                          'answer': {'source': 'question_document', 'choices': ['A']}}},
    'q003': {'question': {'label': '3', 'type': 'composite', 'stem': HALLUCINATION,
                          'needs_review': True, 'notes': ['第二小问跨栏，请核对'],
                          'parts': [{'id': 'p1', 'label': '（1）', 'type': 'short_answer', 'stem': '说明甲的作用。',
                                     'answer': {'source': 'question_document', 'content': '甲起固定作用。'}},
                                    {'id': 'p2', 'label': '（2）', 'type': 'short_answer', 'stem': '说明乙的特点。',
                                     'answer': {'source': 'question_document', 'content': '乙随环境变化而改变形态。'}}]}},
    'm001': {'material': {'kind': 'passage', 'content': ['阅读下面的材料，完成第3题。',
                                                         '材料：甲和乙是两种常见的结构，甲起固定作用。',
                                                         '乙会随环境变化而改变形态。']}},
}
FIX_Q3 = {'verdict': 'reject', 'issues': [{'path': '', 'field': 'stem', 'problem': '题干多出原卷没有的文字'}],
          'ops': [{'op': 'set', 'path': '', 'field': 'stem', 'value': '根据材料回答问题。'},
                  {'op': 'unset', 'path': '', 'field': 'needs_review'},
                  {'op': 'unset', 'path': '', 'field': 'notes'}]}


class PipelineCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.task, self.bundle = build_world(self.root)
        self.out = self.root / self.task['output_dir']
        self.cache = Cache(self.root / 'state/cache.db')
        self.store = Store(self.root / 'state/pipeline.db')

    def tearDown(self):
        self.cache.close()
        self.store.close()
        self.directory.cleanup()

    def script(self, **changes):
        options = {'outline': good_outline(self.bundle), 'extract': copy.deepcopy(EXTRACT), 'reviews': {'q003': [FIX_Q3, ACCEPT]}}
        options.update(changes)
        return Script(**options)

    def pipeline(self, script, media=None, transport=None, **settings):
        policy = Policy(min_review=settings.pop('min_review', 'none'), sample_rate=settings.pop('sample_rate', 0))
        settings.setdefault('schema', False)
        fast = llm.Config(base='http://fake', key='secret', model='fast-model')
        strong = llm.Config(base='http://fake', key='secret', model='strong-model')
        self.media = media or FakeMedia(self.bundle)
        gateway = Gateway(fast, strong, self.cache, self.store, self.media, transport=transport or script)
        return Pipeline(self.root, DOCS, self.media, gateway, self.store, Settings(policy=policy, **settings),
                        self.root / 'queue', log=lambda message: None)

    def run_once(self, script, **settings):
        return self.pipeline(script, **settings).run([self.task])[self.task['entry_key']]


class LayoutTests(PipelineCase):
    def test_line_numbering_follows_two_column_reading_order(self):
        lines, figures, pages = layout.number_lines(self.bundle)
        self.assertEqual([l['id'] for l in lines], [f'L{n}' for n in range(1, len(lines) + 1)])
        page3 = [l['text'] for l in lines if l['page'] == 3]
        # Left column top to bottom, then the right column, never interleaved by height.
        self.assertEqual(page3[3:6], ['3．根据材料回答问题。', '（1）说明甲的作用。', '（2）说明乙的特点。'])
        self.assertTrue(pages[(1, 3)]['two_column'])
        self.assertFalse(pages[(1, 1)]['two_column'])
        stem = next(l for l in lines if l['text'].startswith('2．'))
        self.assertEqual(figures[0]['anchor'], stem['n'])          # figure travels with question 2

    def test_outline_becomes_regions_that_follow_columns(self):
        lines, figures, pages = layout.number_lines(self.bundle)
        plan, problems = layout.make_plan(good_outline(self.bundle), lines)
        self.assertEqual(problems, [])
        units = {u['id']: u for u in layout.build_units(plan, lines, figures, pages)}
        self.assertEqual(sorted(units), ['m001', 'q001', 'q002', 'q003'])
        q3 = units['q003']
        self.assertEqual([(r['page'], len(r['lines'])) for r in q3['regions']], [(3, 2), (3, 1)])
        left, right = (r['box'] for r in q3['regions'])
        middle = pages[(1, 3)]['middle']
        self.assertLessEqual(left[2], middle + layout.PAD)       # left crop stays in the left column
        self.assertGreaterEqual(right[0], middle - layout.PAD)   # right crop stays in the right column
        self.assertLess(right[3], 300)                           # and stops before the answer key below
        self.assertEqual(q3['materials'], ['m001'])
        self.assertEqual(q3['answer_source'], 'question_document')
        self.assertEqual([c['id'] for c in units['q002']['candidates']], ['af001'])
        self.assertEqual(units['q002']['routes'], ['ocr', 'text_layer'])  # its answer is on page 3
        self.assertIn('乙随环境变化', q3['answer_text'])

    def test_coverage_problems_are_reported(self):
        lines, _, _ = layout.number_lines(self.bundle)
        outline = good_outline(self.bundle)
        broken = copy.deepcopy(outline)
        broken['non_content'] = []                                # a line left without an owner
        broken['units'][1]['label'] = '1'                         # duplicate label
        broken['units'][0]['end'] = broken['units'][1]['start']   # overlap with the next unit
        _, problems = layout.make_plan(broken, lines)
        text = '\n'.join(problems)
        self.assertIn('没有归属', text)
        self.assertIn('重复', text)
        self.assertIn('同时属于', text)
        merged = copy.deepcopy(outline)
        merged['units'][0]['end'] = merged['units'][1]['end']     # 1 swallows 2: gap 1 -> 3 with a "2．" line inside
        del merged['units'][1]
        merged['answers'][0]['labels'] = ['1']
        _, problems = layout.make_plan(merged, lines)
        self.assertTrue(any('可能把相邻题合并了' in p for p in problems))

    def test_whole_page_fallback_after_two_bad_outlines(self):
        bad = good_outline(self.bundle)
        bad['non_content'] = []
        script = self.script(outline=[bad, bad])
        status = self.run_once(script)
        self.assertEqual(script.count(stage='outline'), 2)
        self.assertEqual(self.store.get_paper(self.task['entry_key'])['mode'], 'whole_page')
        reviews = [c for c in script.calls if 'review' in c['stage']]
        self.assertTrue(reviews and all(c['model'] == 'strong-model' for c in reviews))
        log = paper_io.read_json(self.out / 'log.json')
        self.assertTrue(any('整页模式' in n for n in log['extraction']['notes']))
        self.assertIn(status, ('verified', 'needs_review'))


class FlowTests(PipelineCase):
    def test_end_to_end_writes_verified_v2_with_program_owned_fields(self):
        script = self.script()
        self.assertEqual(self.run_once(script), 'verified')
        index, questions, log = paper_io.read_dir(self.out)
        self.assertEqual(index['format'], 'exam-questions/v2')
        self.assertEqual(index['questions'], ['q001', 'q002', 'q003'])
        self.assertEqual(log['extraction']['status'], 'verified')
        self.assertEqual(index['source']['file'], '../../../../../raw/生物/2026/一模/biology-2026-mock1-demo.pdf')
        self.assertEqual(index['source']['page_count'], 3)
        self.assertEqual(questions['q001']['id'], 'q001')          # model's 'bogus' id replaced
        self.assertEqual(questions['q001']['pages'], [1])          # model's pages replaced
        self.assertEqual(questions['q001']['answer']['source'], 'question_document')
        self.assertEqual(questions['q002']['stem'][1], {'asset': 'a001'})
        asset = index['assets']['a001']
        self.assertEqual(asset['path'], 'assets/a001.png')
        self.assertEqual(asset['sha256'], sha((self.out / 'assets/a001.png').read_bytes()))
        self.assertEqual(asset['bbox'], [75.0, 75.0, 325.0, 250.0])  # pixels -> PDF points
        self.assertEqual(questions['q003']['materials'], ['m001'])
        self.assertEqual(index['materials']['m001']['pages'], [3])
        for question in questions.values():
            self.assertEqual(validator.flagged_keys(question, question['id']), [])
        self.assertEqual(log['units']['q003']['rounds'], 1)
        self.assertEqual(log['units']['q001']['tier'], 'low')
        data = paper_io.load(self.out)
        errors, _ = validator.check_semantics(data, self.out)
        self.assertEqual(errors, [])
        self.assertEqual(validator.check_v2(index, questions, log, schema=None,
                                            files={p.name for p in (self.out / 'questions').glob('*.json')}), [])

    def test_risk_tiers_choose_no_call_fast_or_strong(self):
        script = self.script()
        self.run_once(script)
        self.assertEqual(script.count(unit='q001', stage='review'), 0)
        self.assertEqual(script.count(unit='m001', stage='review'), 0)
        self.assertEqual(script.count(unit='q002', stage='review', model='fast-model'), 1)
        self.assertEqual(script.count(unit='q003', stage='review', model='strong-model'), 1)
        units = {row['unit_id']: row for row in self.store.units(self.task['entry_key'])}
        self.assertEqual((units['q001']['tier'], units['q002']['tier'], units['q003']['tier']), ('low', 'medium', 'high'))

    def test_min_review_light_reviews_every_unit(self):
        script = self.script()
        self.run_once(script, min_review='light')
        for unit in ('q001', 'm001', 'q002'):
            self.assertEqual(script.count(unit=unit, stage='review', model='fast-model'), 1)

    def test_sampling_audit_uses_strong_model_and_records_misses(self):
        reviews = {'q003': [FIX_Q3, ACCEPT],
                   'm001': [{'verdict': 'reject', 'issues': [{'path': '', 'field': 'title', 'problem': '缺标题'}],
                             'ops': [{'op': 'set', 'path': '', 'field': 'title', 'value': '材料'}]}, ACCEPT]}
        script = self.script(reviews=reviews)
        self.run_once(script, sample_rate=1.0)
        self.assertEqual(script.count(unit='q001', stage='review', model='strong-model'), 1)
        audit = self.store.summary()['audit']
        self.assertEqual((audit['sampled'], audit['missed'], audit['miss_rate']), (2, 1, .5))
        self.assertEqual(paper_io.read_json(self.out / 'log.json')['units']['m001']['audit'], 'miss')

    def test_targeted_repair_rereviews_only_that_unit(self):
        script = self.script()
        self.run_once(script)
        self.assertEqual(script.count(stage='re_review'), 1)
        self.assertEqual(script.count(stage='re_review', unit='q003'), 1)
        self.assertEqual(script.count(stage='extract'), 4)        # no re-extraction anywhere
        stem = paper_io.read_json(self.out / 'questions/q003.json')['stem']
        self.assertEqual(stem, '根据材料回答问题。')

    def test_unfixable_unit_goes_to_human_queue_and_blocks_verified(self):
        never = dict(FIX_Q3, ops=[{'op': 'set', 'path': 'p1', 'field': 'stem', 'value': '说明甲的作用。'}])
        script = self.script(reviews={'q003': [never]})
        self.assertEqual(self.run_once(script), 'needs_review')
        self.assertEqual(script.count(unit='q003'), 1 + 3)        # extract + review + 2 re-reviews
        log = paper_io.read_json(self.out / 'log.json')
        self.assertEqual(log['extraction']['status'], 'needs_review')
        self.assertEqual(log['units']['q003']['status'], 'human_queue')
        self.assertTrue(log['nodes']['q003']['needs_review'])
        question = paper_io.read_json(self.out / 'questions/q003.json')
        self.assertNotIn('needs_review', question)
        self.assertNotIn('notes', question)
        page = next((self.root / 'queue').glob('*.html')).read_text(encoding='utf-8')
        self.assertIn('q003', page)
        self.assertIn('<img src=', page)
        self.assertNotIn('q001 ', page)

    def test_validation_failure_is_never_verified(self):
        script = self.script()
        (self.root / self.task['source_files'][0]).write_bytes(b'changed after inventory')
        self.assertEqual(self.run_once(script), 'needs_review')
        notes = paper_io.read_json(self.out / 'log.json')['extraction']['notes']
        self.assertTrue(any('原卷已改变' in n for n in notes))

    def test_schema_required_for_verified(self):
        if HAS_JSONSCHEMA:
            self.skipTest('jsonschema is installed here')
        self.assertEqual(self.run_once(self.script(), schema=True), 'needs_review')

    def test_extraction_is_parallel_within_a_paper(self):
        script = self.script()
        script.delay = .15
        self.run_once(script, parallel=4)
        self.assertGreaterEqual(script.peak, 2)
        self.assertLessEqual(script.peak, 4)

    def test_rerun_hits_the_cache_with_zero_model_calls(self):
        self.run_once(self.script(reviews={'q003': [dict(FIX_Q3, ops=[])]}))   # ends needs_review
        again = self.script()
        self.assertEqual(self.run_once(again), 'needs_review')
        self.assertEqual(again.calls, [])
        stages = self.store.summary()['stages']
        self.assertGreater(stages['extract']['cache_hits'], 0)

    def test_resume_after_crash_only_makes_missing_calls(self):
        full = self.script()
        self.run_once(full)
        total = len(full.calls)
        shutil.rmtree(self.root / 'parsed')
        self.cache.execute('DELETE FROM cache')
        crashing = self.script(fail_at=5)
        self.assertEqual(self.run_once(crashing), 'failed')
        made = len(crashing.calls) - 1                           # the crashing call produced nothing
        resumed = self.script()
        self.assertEqual(self.run_once(resumed), 'verified')
        self.assertEqual(len(resumed.calls), total - made)

    def test_quota_error_pauses_dispatch(self):
        def transport(*args):
            raise llm.QuotaError('HTTP 402: insufficient balance')
        pipeline = self.pipeline(None, transport=transport)
        self.assertEqual(pipeline.run([self.task])[self.task['entry_key']], 'paused')
        self.assertTrue(pipeline.gw.stop.is_set())
        self.assertFalse((self.out / 'paper.json').exists())

    def test_existing_verified_paper_is_never_rewritten(self):
        for layout_kind in ('v1', 'v2'):
            shutil.rmtree(self.root / 'parsed', ignore_errors=True)
            self.out.mkdir(parents=True)
            v1 = {'format': 'exam-questions/v1', 'paper': self.task['paper_metadata'],
                  'source': {'file': 'x.pdf', 'sha256': '0' * 64},
                  'extraction': {'status': 'verified'}, 'questions': [{'id': 'q001', 'label': '1', 'type': 'other'}]}
            if layout_kind == 'v1':
                paper_io.atomic_write(self.out / 'paper.json', paper_io.dumps(v1))
            else:
                paper_io.write_dir(self.out, *paper_io.split(v1))
            before = paper_io.digest(self.out)
            script = self.script()
            pipeline = self.pipeline(script)
            self.assertEqual(pipeline.run([self.task])[self.task['entry_key']], 'skipped_verified')
            self.assertEqual(paper_io.digest(self.out), before)
            self.assertEqual((script.calls, self.media.parses), ([], 0))

    def test_foreign_draft_is_kept_unless_replace_is_requested(self):
        self.out.mkdir(parents=True)
        paper_io.atomic_write(self.out / 'paper.json', paper_io.dumps({'format': 'exam-questions/v1',
                                                                       'extraction': {'status': 'draft'}}))
        self.assertEqual(self.run_once(self.script()), 'kept_existing')
        self.assertEqual(self.run_once(self.script(), replace_drafts=True), 'verified')
        self.assertEqual(self.run_once(self.script()), 'skipped_verified')

    def test_docx_primary_is_unsupported(self):
        self.task['source_files'] = ['raw/x.docx']
        self.assertEqual(self.run_once(self.script()), 'unsupported')


class UnitTests(unittest.TestCase):
    def test_apply_ops_addresses_parts_and_rejects_bad_batches(self):
        node = copy.deepcopy(EXTRACT['q003']['question'])
        changed = checks.apply_ops(node, [{'op': 'set', 'path': 'p2', 'field': 'score', 'value': 2},
                                          {'op': 'replace', 'path': 'p1', 'value': {'id': 'p1', 'label': '（1）',
                                                                                     'type': 'short_answer'}}])
        self.assertEqual(changed['parts'][1]['score'], 2)
        self.assertNotIn('stem', changed['parts'][0])
        self.assertNotIn('score', node['parts'][1])               # original untouched
        with self.assertRaises(ValueError):
            checks.apply_ops(node, [{'op': 'set', 'path': 'p9', 'field': 'stem', 'value': 'x'}])

    def test_review_verdicts_never_accept_by_accident(self):
        self.assertEqual(read_review({'verdict': 'accept', 'issues': [{'problem': 'x'}], 'ops': []})[0], 'unknown')
        self.assertEqual(read_review({'verdict': 'ACCEPT', 'issues': [], 'ops': []})[0], 'accept')
        self.assertEqual(read_review({'verdict': 'accept', 'ops': [{'op': 'set'}]})[0], 'reject')
        self.assertEqual(read_review({'verdict': 'fine'})[0], 'unknown')

    def test_local_node_check_matches_schema_rules(self):
        context = {'shape': checks.shape(DOCS), 'assets': set(), 'materials': set(), 'option_sets': set()}
        unit = {'kind': 'question', 'id': 'q001'}
        bad = {'id': 'q001', 'label': '1', 'type': 'composite', 'stem': '', 'answer': {'source': 'inferred'},
               'needs_review': True, 'extra': 1}
        text = '\n'.join(checks.unit_errors(unit, bad, context))
        for expected in ('不允许的字段 extra', 'composite', '空字符串', 'inferred', 'needs_review 必须附 notes'):
            self.assertIn(expected, text)

    def test_rate_limiter_backs_off_on_429_and_recovers(self):
        limiter = llm.RateLimiter()
        attempts = []

        def poster(config, body):
            attempts.append(time.monotonic())
            if len(attempts) == 1:
                error = llm.TransientError('HTTP 429')
                error.status, error.retry_after = 429, .2
                raise error
            return {'choices': [{'message': {'content': '{}'}, 'finish_reason': 'stop'}], 'usage': {}}

        config = llm.Config(base='http://fake', key='secret', model='m')
        llm.chat(config, [{'role': 'user', 'content': 'x'}], poster=poster, limiter=limiter)
        self.assertEqual(limiter.throttles, 1)
        self.assertGreaterEqual(attempts[1] - attempts[0], .19)
        self.assertAlmostEqual(limiter.factor, .55)                # halved, then +10% on success
        paced = llm.RateLimiter(rpm=60)
        paced.requests = 0
        started = time.monotonic()
        paced.acquire()
        self.assertGreaterEqual(time.monotonic() - started, .9)   # one request per second at 60 rpm

    def test_structured_output_is_sent_only_on_the_first_request(self):
        bodies = []

        def poster(config, body):
            bodies.append(body)
            return {'choices': [{'message': {'content': '{"a"'}, 'finish_reason': 'length' if len(bodies) == 1 else 'stop'}]}

        config = llm.Config(base='http://fake', key='secret', model='m')
        result = llm.chat(config, [{'role': 'user', 'content': 'x'}], poster=poster, response_format={'type': 'json_object'})
        self.assertEqual(result['text'], '{"a"{"a"')
        self.assertIn('response_format', bodies[0])
        self.assertNotIn('response_format', bodies[1])

    def test_eval_compare(self):
        reference = {'questions': [{'label': '1', 'stem': '甲乙丙', 'answer': {'source': 'question_document', 'choices': ['A']},
                                    'pages': [1], 'id': 'q001', 'type': 'single_choice'},
                                   {'label': '2', 'stem': '丁', 'id': 'q002', 'type': 'other'}],
                     'assets': {}}
        candidate = {'questions': [dict(reference['questions'][0], stem='甲乙'), {'label': '9', 'stem': 'x'}]}
        report = compare(reference, candidate)
        self.assertEqual(report['summary']['missing'], ['2'])
        self.assertEqual(report['summary']['extra'], ['9'])
        self.assertEqual(report['questions'][0]['answer'], 1.0)
        self.assertLess(report['questions'][0]['stem'], 1.0)

    def test_inventory_filters_year_and_verifies_sources(self):
        spec = importlib.util.spec_from_file_location('gaokao_run', PIPELINE / 'run.py')
        run = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(run)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'raw/数学/2026/一模').mkdir(parents=True)
            (root / 'raw/数学/2026/一模/math-2026-mock1-a.pdf').write_bytes(b'pdf')
            manifests = root / 'manifests'
            manifests.mkdir()
            header = 'sequence,entry_key,year,kind,district,region_or_school,subject,variant,title,status\n'
            (manifests / 'entries.csv').write_text(header + '1,k1,2026,一模,东城,东城,数学,,t1,已获得原始附件\n'
                                                   '2,k2,2026,一模,西城,西城,数学,,t2,已获得原始附件\n'
                                                   '3,k3,2025,一模,东城,东城,数学,,t3,已获得原始附件\n', encoding='utf-8')
            (manifests / 'files.csv').write_text(
                'entry_key,file_type,local_path,status,sha256\n'
                f'k1,原始附件,raw\\数学\\2026\\一模\\math-2026-mock1-a.pdf,已下载,{sha(b"pdf")}\n'
                'k2,原始附件,raw\\数学\\2026\\一模\\missing.pdf,已下载,\n'
                'k3,原始附件,raw\\数学\\2025\\一模\\x.pdf,已下载,\n', encoding='utf-8')
            tasks, skipped = run.inventory('2026', root, manifests)
        self.assertEqual([t['entry_key'] for t in tasks], ['k1'])
        self.assertEqual(tasks[0]['output_dir'], 'parsed/数学/2026/一模/math-2026-mock1-a.pdf')
        self.assertEqual(tasks[0]['paper_metadata']['year'], 2026)
        self.assertEqual(skipped, [{'entry_key': 'k2', 'reason': 'missing_source: raw/数学/2026/一模/missing.pdf'}])


def real_papers(count_per_subject=1):
    """A few real papers of different subjects, preferring ones with node notes.

    parsed/ is stored as v2; paper_io.load() gives back the exact v1 dict each
    directory was converted from, so the converter is still tested on real data.
    Returns [(relative paper.json path, v1 dict)].
    """
    chosen = {}
    for path in sorted((REPO / 'parsed').rglob('paper.json')):
        relative = path.relative_to(REPO)
        subject = relative.parts[1]
        if len(chosen.get(subject, [])) >= count_per_subject:
            continue
        data = paper_io.load(path.parent)
        if '"notes"' in json.dumps(data, ensure_ascii=False):
            chosen.setdefault(subject, []).append((relative, data))
    return [item for items in chosen.values() for item in items]


class ConverterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location('gaokao_convert', PIPELINE / 'convert_v1_to_v2.py')
        cls.convert = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.convert)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.papers = []
        for relative, data in real_papers():
            target = self.root / relative
            target.parent.mkdir(parents=True)
            target.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
            self.papers.append(target)

    def tearDown(self):
        self.directory.cleanup()

    def test_real_papers_round_trip_and_are_idempotent(self):
        self.assertGreaterEqual(len({p.relative_to(self.root).parts[1] for p in self.papers}), 4)
        for paper in self.papers:
            original = paper_io.read_json(paper)
            self.assertEqual(self.convert.convert(paper, write=False)['action'], 'would_convert')
            self.assertEqual(paper_io.read_json(paper), original)                  # check/dry-run write nothing
            self.assertEqual(self.convert.convert(paper)['action'], 'converted')
            self.assertEqual(paper_io.load(paper.parent), original)
            before = paper_io.digest(paper.parent)
            self.assertEqual(self.convert.convert(paper)['action'], 'already_v2')
            self.assertEqual(paper_io.digest(paper.parent), before)
            self.assertFalse((paper.parent / 'assets').exists())                  # assets/ never created

    def test_notes_and_status_all_move_to_log(self):
        for paper in self.papers:
            original = paper_io.read_json(paper)
            moved = self.convert.moved_flags(original)
            self.convert.convert(paper)
            index, questions, log = paper_io.read_dir(paper.parent)
            self.assertEqual(log['extraction'], original['extraction'])
            self.assertEqual(log.get('nodes', {}), moved)
            self.assertNotIn('extraction', index)
            for question in questions.values():
                self.assertEqual(validator.flagged_keys(question, question['id']), [])
            for material in index.get('materials', {}).values():
                self.assertEqual(validator.flagged_keys(material, 'm'), [])
            self.assertEqual(validator.check_v2(index, questions, log, schema=None,
                                                files={p.name for p in (paper.parent / 'questions').glob('*.json')}), [])

    def test_v2_check_catches_processing_fields_in_question_files(self):
        paper = self.papers[0]
        self.convert.convert(paper)
        index, questions, log = paper_io.read_dir(paper.parent)
        first = questions[index['questions'][0]]
        first.setdefault('parts', [{}])
        target = first['parts'][0] if first.get('parts') else first
        target['notes'] = ['残留的处理备注']
        (paper.parent / 'questions' / 'stray.json').write_text('{}', encoding='utf-8')
        files = {p.name for p in (paper.parent / 'questions').glob('*.json')}
        errors = validator.check_v2(index, questions, log, schema=None, files=files)
        self.assertTrue(any('belongs in log.json' in e for e in errors))
        self.assertTrue(any('stray.json' in e for e in errors))

    def test_build_index_reads_v1_and_v2_alike(self):
        spec = importlib.util.spec_from_file_location('gaokao_build_index', PIPELINE / 'build_index.py')
        index = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(index)
        v1 = self.papers[0]
        copy_dir = 'parsed/副本/2099/一模/copy.pdf'
        v2 = self.root / copy_dir / 'paper.json'
        v2.parent.mkdir(parents=True)
        shutil.copyfile(v1, v2)
        self.convert.convert(v2)
        workspace = index.disk_workspace(self.root)
        first = index.describe_result(workspace, v1.parent.relative_to(self.root).as_posix())
        second = index.describe_result(workspace, copy_dir)
        self.assertEqual((first['result']['format'], second['result']['format']), (paper_io.V1, paper_io.V2))
        for key in ('id', 'status', 'paper', 'review', 'processing'):
            self.assertEqual(first[key], second[key], key)
        for key in ('questions', 'materials', 'option_sets', 'page_count', 'assets'):
            self.assertEqual(first['result'][key], second['result'][key], key)
        self.assertGreater(first['review']['notes']['nodes'] + first['review']['notes']['paper'], 0)
        built = index.build(workspace)                     # no manifests here: every result is unmatched
        self.assertIn(copy_dir, {u['path'] for u in built['anomalies']['unmatched_results']})
        self.assertEqual(built['summary']['results']['formats'],
                         dict(collections.Counter(paper_io.V1 if p != v2 else paper_io.V2 for p in self.papers + [v2])))

    def test_conversion_refuses_lossy_input(self):
        data = {'format': 'exam-questions/v1', 'paper': {'id': 'x'}, 'source': {}, 'extraction': {'status': 'draft'},
                'questions': [{'id': 'q1', 'label': '1', 'type': 'other'}, {'id': 'q1', 'label': '2', 'type': 'other'}]}
        with self.assertRaises(paper_io.LayoutError):
            paper_io.split(data)

    @unittest.skipUnless(HAS_JSONSCHEMA, 'jsonschema is not installed')
    def test_converted_real_papers_pass_v2_schema_like_v1(self):
        for paper in self.papers:
            v1_errors = validator.schema_errors(validator.schema_validator(validator.V1_SCHEMA),
                                                paper_io.read_json(paper), '')
            self.convert.convert(paper)
            index, questions, log = paper_io.read_dir(paper.parent)
            v2_errors = [e for e in validator.check_v2(index, questions, log) if e.startswith('schema')]
            self.assertEqual(bool(v1_errors), bool(v2_errors), (paper, v1_errors[:3], v2_errors[:3]))


def sample_manifests(root, keys, extra=()):
    """pipeline/manifests/ under root holding only the real manifest rows of keys (plus extra keys)."""
    source = REPO / 'pipeline/manifests'
    wanted = set(keys) | set(extra)
    target = root / 'pipeline/manifests'
    target.mkdir(parents=True, exist_ok=True)
    catalog = json.loads((source / 'papers_catalog.json').read_text(encoding='utf-8-sig'))
    key = lambda item: '|'.join(str(item[f]) for f in ('year', 'kind', 'region_or_school', 'subject', 'variant'))
    (target / 'papers_catalog.json').write_text(
        json.dumps([item for item in catalog if key(item) in wanted], ensure_ascii=False, indent=1), encoding='utf-8')
    for name in ('entries.csv', 'files.csv'):
        lines = (source / name).read_text(encoding='utf-8-sig').splitlines(keepends=True)
        kept = [lines[0]] + [line for line in lines[1:] if line.split(',')[1] in wanted]
        (target / name).write_text(''.join(kept), encoding='utf-8')
    pages = json.loads((source / 'source_pages.json').read_text(encoding='utf-8-sig'))
    (target / 'source_pages.json').write_text(
        json.dumps([p for p in pages if p['entry_key'] in wanted], ensure_ascii=False, indent=1), encoding='utf-8')


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class PublishTests(unittest.TestCase):
    """Result branches carry only parsed/ and a delta Index.json; merge rebuilds the full index."""

    UNPROCESSED = '2026|零模|北京二中|数学|'

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location('gaokao_publish', PIPELINE / 'publish.py')
        cls.publish = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.publish)
        cls.index = cls.publish.index_builder
        cls.samples = [data for _, data in real_papers()][:3]

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.name', 'test')
        self.git('config', 'user.email', 'test@example.invalid')
        (self.root / 'pipeline').mkdir()
        (self.root / 'pipeline/code.py').write_text('v1\n', encoding='utf-8')
        sample_manifests(self.root, [s['paper']['id'] for s in self.samples], [self.UNPROCESSED])
        self.write_paper('a', self.samples[0])
        old = {'format': 'exam-library-index/v1', 'papers': [], 'files': []}      # main still has an old index
        (self.root / 'Index.json').write_text(json.dumps(old), encoding='utf-8')
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'base')
        self.git('checkout', '-q', '-b', 'work')

    def tearDown(self):
        self.directory.cleanup()

    def git(self, *args):
        return subprocess.run(['git', *args], cwd=self.root, check=True, capture_output=True).stdout.decode()

    def paper(self, name):
        return self.root / f'parsed/生物/2025/一模/{name}.pdf/paper.json'

    def write_paper(self, name, data, status=None):
        data = copy.deepcopy(data)
        data['source'] = {**data['source'], 'file': '../../../../../raw/b.pdf' if name == 'b' else '../../../../../raw/x.pdf'}
        if status:
            data['extraction']['status'] = status
        index, questions, log = paper_io.split(data)
        paper_io.write_dir(self.paper(name).parent, index, questions, log)
        (self.paper(name).parent / 'assets').mkdir(exist_ok=True)
        (self.paper(name).parent / 'assets/fig.png').write_bytes(name.encode() * 10)

    def changed(self, old, new):
        return sorted(filter(None, self.git('diff', '--name-only', '-z', old, new).split('\0')))

    def quiet(self, function, *args, **kwargs):
        return function(*args, log=lambda *_: None, **kwargs)

    def test_publish_then_merge(self):
        self.write_paper('a', self.samples[0], status='verified')          # updated
        self.write_paper('b', self.samples[1])                             # added
        (self.root / 'pipeline/code.py').write_text('v2\n', encoding='utf-8')
        status_before, main_before = self.git('status', '--porcelain'), self.git('rev-parse', 'main')

        made = self.quiet(self.publish.publish, self.root, branch='results/t', push=False)
        self.assertEqual(self.git('status', '--porcelain'), status_before)     # working tree untouched
        self.assertEqual(self.git('rev-parse', 'main'), main_before)            # base never moves
        names = self.changed('main', 'results/t')
        self.assertIn('Index.json', names)
        self.assertTrue(all(n == 'Index.json' or n.startswith('parsed/') for n in names), names)
        self.assertNotIn('pipeline/code.py', names)
        delta = json.loads(self.git('show', 'results/t:Index.json'))
        self.assertEqual(delta['format'], 'exam-library-index-delta/v2')
        self.assertEqual((delta['summary']['added'], delta['summary']['updated'], delta['summary']['removed']), (1, 1, 0))
        self.assertEqual(delta['summary']['status']['verified'], 1)
        self.assertNotIn('files', delta)
        self.assertEqual(made['delta']['summary'], delta['summary'])
        added = delta['papers']['added'][0]
        self.assertEqual(added['entry_key'], self.samples[1]['paper']['id'])
        self.assertEqual(added['result']['path'], 'parsed/生物/2025/一模/b.pdf')
        self.assertTrue(added['sources'])                                      # node built from the manifests

        # main moves on elsewhere meanwhile; merge still applies
        self.git('checkout', '-q', 'main')
        (self.root / 'pipeline/code.py').write_text('main\n', encoding='utf-8')
        self.git('commit', '-q', '-m', 'other work', '--', 'pipeline/code.py')   # leave the dirty parsed/ alone
        self.git('checkout', '-q', 'work')
        commit = self.quiet(self.publish.merge, 'results/t', self.root, into='main')
        self.assertEqual(self.git('rev-parse', 'main').strip(), commit)
        self.assertEqual(len(self.git('rev-list', '--parents', '-n1', 'main').split()), 3)
        self.assertEqual(self.git('show', 'main:pipeline/code.py'), 'main\n')
        merged = json.loads(self.git('show', 'main:Index.json'))
        self.assertEqual(merged['format'], 'exam-library-index/v2')
        self.assertEqual(merged['generated_from']['kind'], 'merge')
        nodes = {n['entry_key']: n for n in self.index.iter_papers(merged)}
        self.assertEqual(len(nodes), 4)                                        # 3 samples + 1 unprocessed
        self.assertEqual(nodes[self.samples[0]['paper']['id']]['status'], 'verified')
        self.assertEqual(nodes[self.samples[1]['paper']['id']]['result']['content_digest'], added['result']['content_digest'])
        self.assertIsNone(nodes[self.UNPROCESSED]['result'])
        self.assertEqual(merged['summary']['results']['in_tree'], 2)
        with self.index.git_workspace(self.root, 'main') as workspace:        # == a fresh full rebuild of main
            self.assertEqual(self.index.comparable(merged), self.index.comparable(self.index.build(workspace)))
        with self.assertRaises(self.publish.PublishError):
            self.quiet(self.publish.merge, 'results/t', self.root, into='main')

    def test_nothing_to_publish_and_conflicts(self):
        self.assertIsNone(self.quiet(self.publish.publish, self.root, push=False))
        self.write_paper('a', self.samples[0], status='verified')
        self.quiet(self.publish.publish, self.root, branch='results/one', push=False)
        with self.assertRaises(self.publish.PublishError):                     # same name twice
            self.quiet(self.publish.publish, self.root, branch='results/one', push=False)
        self.git('checkout', '-q', 'main')
        self.write_paper('a', self.samples[0], status='needs_review')
        self.git('commit', '-q', '-am', 'edited a on main')
        self.git('checkout', '-q', 'work')
        with self.assertRaisesRegex(self.publish.PublishError, 'also changed'):
            self.quiet(self.publish.merge, 'results/one', self.root, into='main')

    def test_merge_refuses_branches_touching_other_files(self):
        self.git('checkout', '-q', '-b', 'results/bad', 'main')
        (self.root / 'pipeline/code.py').write_text('bad\n', encoding='utf-8')
        self.git('commit', '-q', '-am', 'bad')
        self.git('checkout', '-q', 'work')
        with self.assertRaisesRegex(self.publish.PublishError, 'outside parsed/'):
            self.quiet(self.publish.merge, 'results/bad', self.root, into='main')

    def replace_delta(self, branch, delta):
        """Commit a different Index.json on top of branch, without touching the working tree."""
        blob = self.publish.write_blob(self.root, json.dumps(delta, ensure_ascii=False))
        tree = self.publish.make_tree(self.root, f'{branch}^{{tree}}', {'Index.json': ('100644', blob)})
        commit = self.publish.commit_tree(self.root, tree, [self.git('rev-parse', branch).strip()], 'edit delta')
        self.git('update-ref', f'refs/heads/{branch}', commit)

    def test_merge_refuses_a_delta_that_does_not_match_the_branch(self):
        self.write_paper('a', self.samples[0], status='verified')
        self.write_paper('b', self.samples[1])
        delta = self.quiet(self.publish.publish, self.root, branch='results/t', push=False)['delta']
        main_before = self.git('rev-parse', 'main')
        dropped = copy.deepcopy(delta)
        dropped['papers']['added'] = []
        self.replace_delta('results/t', dropped)
        with self.assertRaisesRegex(self.publish.PublishError, 'changed but not in the delta'):
            self.quiet(self.publish.merge, 'results/t', self.root, into='main')
        stale = copy.deepcopy(delta)                                          # right paper, wrong content
        stale['papers']['added'][0]['result']['content_digest'] = '0' * 64
        self.replace_delta('results/t', stale)
        with self.assertRaisesRegex(self.publish.PublishError, 'content_digest'):
            self.quiet(self.publish.merge, 'results/t', self.root, into='main')
        self.replace_delta('results/t', {'format': 'exam-library-index-delta/v1'})
        with self.assertRaisesRegex(self.publish.PublishError, 'publish it again'):
            self.quiet(self.publish.merge, 'results/t', self.root, into='main')
        self.assertEqual(self.git('rev-parse', 'main'), main_before)
        self.replace_delta('results/t', delta)                                # the genuine delta merges
        self.quiet(self.publish.merge, 'results/t', self.root, into='main')


if __name__ == '__main__':
    unittest.main()
