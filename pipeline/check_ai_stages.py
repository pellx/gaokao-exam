"""Exercise the direct-API stages and controller flow with a scripted model.

No network, no real papers and no image library: the model and the image
encoder are replaced, and every file lives in a temporary project root.
Run with: python -I -X utf8 pipeline/check_ai_stages.py
"""
import hashlib
import importlib.util
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('controller_under_test', ROOT / 'pipeline/run_2026_all.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
llm, stages = m.llm, m.stages
m.STAGGER_SECONDS = 0


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Project:
    """A two-page paper with one candidate figure, already 'OCRed'."""

    def __init__(self, directory):
        self.root = Path(directory)
        self.work = self.root / 'pipeline'
        (self.work / 'docs').mkdir(parents=True)
        (self.work / 'docs/QUESTION_JSON_FORMAT.md').write_text('规范', encoding='utf-8')
        (self.work / 'docs/question-json-v1.schema.json').write_text('{}', encoding='utf-8')
        source = self.root / 'raw/demo.pdf'
        source.parent.mkdir()
        source.write_bytes(b'pdf bytes')
        self.task = {'entry_key': 'k', 'sequence': 7, 'output_dir': 'parsed/demo.pdf',
                     'paper_metadata': {'id': 'k', 'title': '示例', 'year': 2026, 'kind': '一模', 'subject': '物理'},
                     'source_files': ['raw/demo.pdf'], 'source_hashes': {'raw/demo.pdf': sha(b'pdf bytes')}}
        local = self.work / 'local_cache/007'
        (local / 'pages').mkdir(parents=True)
        (local / 'candidates').mkdir()
        master = local / 'candidates/a_s01_p001_f01.png'
        master.write_bytes(b'figure')
        pages = []
        for number in (1, 2):
            image = local / f'pages/s01_p{number:03d}.png'
            image.write_bytes(f'page {number}'.encode())
            pages.append({'source': 'raw/demo.pdf', 'page': number, 'route': 'text_layer', 'text': f'第{number}页文字',
                          'image': image.relative_to(self.root).as_posix(), 'page_size_pt': [595, 842],
                          'figure_candidates': ['a_s01_p001_f01'] if number == 1 else [], 'table_candidates': []})
        self.bundle = {'mode': 'pdf_local', 'stats': {}, 'pages': pages, 'assets': [
            {'id': 'a_s01_p001_f01', 'path': 'assets/a_s01_p001_f01.png', 'page': 1, 'source': 'raw/demo.pdf',
             'bbox': [1, 2, 3, 4], 'q_hint': 1, 'master_path': str(master), 'crop_sha256': sha(b'figure'),
             'sha256': sha(b'figure'), 'created_by_pipeline': True}]}
        m.atomic_json(local / 'source_bundle.json', self.bundle)
        self.paper = self.root / 'parsed/demo.pdf/paper.json'

    def manifest(self, task, directory):
        pages = [{'source': page['source'], 'source_sha256': 'x', 'page': page['page'], 'image': page['image'],
                  'image_sha256': stages.digest(self.root / page['image'])} for page in self.bundle['pages']]
        m.atomic_json(directory / 'review_pages.json', pages)
        return directory / 'review_pages.json'


QUESTION = {'id': 'q001', 'label': '1', 'type': 'short_answer', 'stem': ['题干', {'asset': 'a_s01_p001_f01'}], 'pages': [1]}


def run(project, replies, item=None, validations=(), review_pages=1):
    """Drive process_locked with scripted model replies; returns (stages called, status updates)."""
    calls, updates = [], []
    replies = list(replies)
    outcomes = list(validations)

    def chat(config, messages, log_path=None, stop=None):
        calls.append((Path(log_path).stem, messages))
        reply = replies.pop(0)
        return {'id': f'resp{len(calls)}', 'ids': [], 'text': reply if isinstance(reply, str) else json.dumps(reply),
                'usage': {'prompt_tokens': 10, 'completion_tokens': 5}, 'requests': 1, 'model': 'fake'}

    def validate(task, path):
        outcome = outcomes.pop(0) if outcomes else True
        if outcome is not True:
            raise RuntimeError(outcome)
        return {'valid': True}

    with patch.object(m, 'ROOT', project.root), patch.object(m, 'WORK', project.work), \
         patch.object(m, 'DOCS', project.work / 'docs'), patch.object(m, 'RUN_ID', 'test'), \
         patch.object(m, 'CONFIG', llm.Config('http://x', 'secret', 'fake')), \
         patch.object(m, 'saved_task', return_value=item or {'status': 'pending', 'retry_count': 0}), \
         patch.object(m, 'update', side_effect=lambda key=None, **fields: updates.append(fields)), \
         patch.object(m, 'prepare_local_extraction'), patch.object(m, 'prepare_review_pages', side_effect=project.manifest), \
         patch.object(m, 'validate', side_effect=validate), patch.object(llm, 'chat', side_effect=chat), \
         patch.object(stages, 'image_part', side_effect=lambda path, side: {'type': 'image_url', 'image_url': {'url': str(path)}}), \
         patch.dict(stages.os.environ, {'GAOKAO_REVIEW_PAGES': str(review_pages)}):
        m.STOP.clear()
        m.process_locked(project.task)
    return calls, updates


class DirectApiFlow(unittest.TestCase):
    def test_extract_then_chunked_review_verifies(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Project(directory)
            calls, updates = run(project, [{'questions': [QUESTION], 'notes': ['第2页为答案']},
                                           {'verdict': 'accept', 'issues': []}, {'verdict': 'accept', 'issues': []}])
            self.assertEqual([name for name, _ in calls], ['extract_0', 'review_0_1', 'review_0_2'])
            self.assertEqual(updates[-1]['status'], 'verified')
            data = m.read_json(project.paper)
            # Every controller-owned field is filled in without the model.
            self.assertEqual(data['extraction']['status'], 'verified')
            self.assertEqual(data['paper'], project.task['paper_metadata'])
            self.assertEqual(data['source'], {'file': '../../raw/demo.pdf', 'sha256': sha(b'pdf bytes'), 'page_count': 2})
            self.assertEqual(data['assets']['a_s01_p001_f01'],
                             {'path': 'assets/a_s01_p001_f01.png', 'kind': 'image', 'page': 1,
                              'bbox': [1, 2, 3, 4], 'sha256': sha(b'figure')})
            self.assertEqual((project.paper.parent / 'assets/a_s01_p001_f01.png').read_bytes(), b'figure')
            # The same system prompt and paper open every review call, so the prefix can be cached.
            first, second = calls[1][1], calls[2][1]
            self.assertEqual(first[0], second[0])
            self.assertEqual(first[1]['content'][0], second[1]['content'][0])
            evidence = m.read_json(project.work / 'runs/test/007/visual_evidence_0.json')
            self.assertEqual((evidence['rendered_page_reads'], evidence['asset_reads']), (2, 1))

    def test_reject_leads_to_targeted_edit_not_reextraction(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Project(directory)
            issue = {'source': 1, 'page': 1, 'node': 'q001', 'field': 'stem', 'problem': '漏字', 'expected': '完整题干'}
            calls, updates = run(project, [
                {'questions': [QUESTION]}, {'verdict': 'reject', 'issues': [issue]},
                {'ops': [{'op': 'set', 'node': 'q001', 'field': 'stem', 'value': '完整题干'}], 'summary': '补字'},
                {'verdict': 'accept', 'issues': []}], review_pages=4)
            self.assertEqual([name for name, _ in calls], ['extract_0', 'review_0_1', 'extract_1', 'review_1_1'])
            repair_text = json.dumps(calls[2][1], ensure_ascii=False)
            self.assertIn('定点返修', repair_text)
            self.assertIn('漏字', repair_text)
            # Only the page named in the report is resent.
            self.assertIn('第1页文字', repair_text)
            self.assertNotIn('第2页文字', repair_text)
            data = m.read_json(project.paper)
            self.assertEqual(data['questions'][0]['stem'], '完整题干')
            # The figure is no longer referenced, so it leaves the table and the directory.
            self.assertNotIn('assets', data)
            self.assertFalse((project.paper.parent / 'assets/a_s01_p001_f01.png').exists())
            self.assertEqual(updates[-1]['status'], 'verified')

    def test_validation_error_gets_fix_call_without_spending_a_repair(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Project(directory)
            calls, updates = run(project, [
                {'questions': [QUESTION]}, {'ops': [{'op': 'unset', 'node': 'q001', 'field': 'pages'}]},
                {'verdict': 'accept', 'issues': []}], validations=['schema questions/0: bad'], review_pages=4)
            self.assertEqual([name for name, _ in calls], ['extract_0', 'fix_0_1', 'review_0_1'])
            self.assertIn('schema questions/0: bad', json.dumps(calls[1][1], ensure_ascii=False))
            self.assertEqual(max(update.get('retry_count', 0) for update in updates), 0)
            self.assertEqual(updates[-1]['status'], 'verified')

    def test_one_rejecting_range_rejects_the_paper(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Project(directory)
            _, updates = run(project, [{'questions': [QUESTION]}, {'verdict': 'accept', 'issues': []},
                                       {'verdict': 'reject', 'issues': [{'page': 2, 'problem': 'x'}]}],
                             item={'status': 'pending', 'retry_count': 2})
            self.assertEqual(updates[-1]['status'], 'blocked')
            self.assertEqual(m.read_json(project.paper)['extraction']['status'], 'draft')

    def test_unusable_or_contradictory_review_never_verifies(self):
        for reply in ['没有 JSON', {'verdict': 'accept', 'issues': [{'problem': '但有问题'}]}, {'verdict': 'ok'}]:
            with self.subTest(reply=reply), tempfile.TemporaryDirectory() as directory:
                project = Project(directory)
                _, updates = run(project, [{'questions': [QUESTION]}, reply, reply], review_pages=4)
                self.assertEqual(updates[-1]['status'], 'blocked')
                self.assertNotEqual(m.read_json(project.paper)['extraction']['status'], 'verified')

    def test_bad_extraction_output_is_retried_then_counted(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Project(directory)
            calls, updates = run(project, ['不是 JSON', '还不是', {'questions': [QUESTION]},
                                           {'verdict': 'accept', 'issues': []}], review_pages=4)
            self.assertEqual([name for name, _ in calls], ['extract_0', 'extract_0', 'extract_1', 'review_1_1'])
            self.assertEqual(updates[-1]['status'], 'verified')

    def test_existing_draft_is_reviewed_first_and_docx_is_blocked(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Project(directory)
            data = stages.assemble(project.root, project.task, project.bundle, {'questions': [QUESTION]}, 'fake')
            stages.write_paper(project.root, project.task, data)
            calls, updates = run(project, [{'verdict': 'accept', 'issues': []}], review_pages=4)
            self.assertEqual([name for name, _ in calls], ['review_0_1'])
            self.assertEqual(updates[-1]['status'], 'verified')
            project.task['source_files'] = ['raw/demo.docx']
            calls, updates = run(project, [])
            self.assertEqual((calls, updates[-1]['status']), ([], 'blocked'))


class Operations(unittest.TestCase):
    def setUp(self):
        self.data = {'extraction': {'status': 'draft'}, 'questions': [
            {'id': 'q001', 'stem': 'a'},
            {'id': 'q002', 'type': 'composite', 'parts': [{'id': 'p1', 'stem': 'b'}, {'id': 'p2', 'stem': 'c'}]}]}

    def test_edits_address_nodes_by_id_path(self):
        result = stages.apply_ops(self.data, [
            {'op': 'set', 'node': 'q002/p2', 'field': 'stem', 'value': 'C'},
            {'op': 'insert_node', 'after': 'q002/p1', 'value': {'id': 'p1b', 'stem': 'x'}},
            {'op': 'insert_node', 'before': 'q001', 'value': {'id': 'q000', 'stem': 'first'}},
            {'op': 'insert_node', 'parent': 'q001', 'value': {'id': 'p1', 'stem': 'child'}},
            {'op': 'delete_node', 'node': 'q002/p1'},
            {'op': 'set_material', 'id': 'm001', 'value': {'kind': 'passage', 'content': 't'}},
            {'op': 'set_notes', 'value': ['备注']}])
        self.assertEqual([q['id'] for q in result['questions']], ['q000', 'q001', 'q002'])
        self.assertEqual([p['id'] for p in result['questions'][2]['parts']], ['p1b', 'p2'])
        self.assertEqual(result['questions'][2]['parts'][1]['stem'], 'C')
        self.assertEqual(result['questions'][1]['parts'][0]['stem'], 'child')
        self.assertEqual(result['extraction'], {'status': 'draft', 'notes': ['备注']})
        self.assertEqual(self.data['questions'][0], {'id': 'q001', 'stem': 'a'})

    def test_invalid_batch_changes_nothing(self):
        for ops in [[{'op': 'set', 'node': 'q009', 'field': 'stem', 'value': 1}], [{'op': 'status', 'value': 'verified'}],
                    [{'op': 'set', 'node': 'q001'}], 'not a list']:
            with self.subTest(ops=ops), self.assertRaises(ValueError):
                stages.apply_ops(self.data, ops)

    def test_model_cannot_set_controller_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Project(directory)
            body = {'questions': [QUESTION], 'paper_extra': {'title': '伪造', 'exam_date': '2026-04'},
                    'answer_sources': [1, 5], 'needs_review': True}
            data = stages.assemble(project.root, project.task, project.bundle, body, 'fake')
            self.assertEqual(data['paper']['title'], '示例')
            self.assertEqual(data['paper']['exam_date'], '2026-04')
            self.assertNotIn('answer_files', data['source'])
            # needs_review without notes would be invalid, so it stays a draft.
            self.assertEqual(data['extraction']['status'], 'draft')


class Client(unittest.TestCase):
    config = llm.Config('http://x/v1', 'secret', 'fake', extra={'reasoning_effort': 'high'})

    def reply(self, text, finish='stop'):
        return {'id': 'r', 'choices': [{'message': {'content': text}, 'finish_reason': finish}],
                'usage': {'prompt_tokens': 100, 'completion_tokens': 10, 'prompt_cache_hit_tokens': 80}}

    def test_truncated_output_is_continued(self):
        bodies = []
        replies = [self.reply('{"a":', 'length'), self.reply(' 1}')]
        result = llm.chat(self.config, [{'role': 'user', 'content': 'q'}],
                          poster=lambda config, body: bodies.append(body) or replies.pop(0))
        self.assertEqual(llm.parse_json(result['text']), {'a': 1})
        self.assertEqual(bodies[1]['messages'][1], {'role': 'assistant', 'content': '{"a":'})
        self.assertEqual(bodies[0]['reasoning_effort'], 'high')
        self.assertEqual(result['usage'], {'prompt_tokens': 200, 'completion_tokens': 20, 'cached_tokens': 160})

    def test_transient_errors_retry_and_quota_does_not(self):
        attempts = []

        def flaky(config, body):
            attempts.append(1)
            if len(attempts) < 3:
                raise llm.TransientError('HTTP 503')
            return self.reply('{}')

        with patch.object(llm, 'RETRY_DELAYS', (0, 0, 0, 0)):
            self.assertEqual(llm.chat(self.config, [], poster=flaky)['requests'], 3)
            calls = []

            def exhausted(config, body):
                calls.append(1)
                raise llm.QuotaError('usage limit')

            with self.assertRaises(llm.QuotaError):
                llm.chat(self.config, [], poster=exhausted)
            self.assertEqual(len(calls), 1)
            stop = threading.Event()
            stop.set()
            with self.assertRaises(llm.TransientError):
                llm.chat(self.config, [], stop=stop, poster=flaky)

    def test_log_omits_image_payloads_and_key(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / 'call.jsonl'
            image = {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,' + 'A' * 5000}}
            llm.chat(self.config, [{'role': 'user', 'content': [{'type': 'text', 'text': 'q'}, image]}], log,
                     poster=lambda config, body: self.reply('{}'))
            text = log.read_text(encoding='utf-8')
            self.assertLess(len(text), 1500)
            self.assertNotIn('secret', text)
            self.assertNotIn('secret', repr(self.config))

    def test_configuration_is_required(self):
        with self.assertRaisesRegex(RuntimeError, 'GAOKAO_API_KEY'):
            llm.load_config({'GAOKAO_API_BASE': 'http://x', 'GAOKAO_MODEL': 'fake'})
        config = llm.load_config({'GAOKAO_API_BASE': 'http://x/v1/', 'GAOKAO_API_KEY': 'k', 'GAOKAO_MODEL': 'fake',
                                  'GAOKAO_API_EXTRA': '{"temperature": 0}'})
        self.assertEqual((config.base, config.extra), ('http://x/v1', {'temperature': 0}))

    def test_json_is_found_inside_fences_and_prose(self):
        for text in ['{"a": 1}', '```json\n{"a": 1}\n```', '结果如下：{"a": 1} 完成']:
            self.assertEqual(llm.parse_json(text), {'a': 1})
        for text in ['没有', '[1, 2]']:
            with self.assertRaises(ValueError):
                llm.parse_json(text)


if __name__ == '__main__':
    unittest.main(verbosity=2)
