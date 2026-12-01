"""Exercise verdict parsing of stored reports and resume states.

The direct-API stages and controller flow are covered by check_ai_stages.py.

All state writes go to a temporary test directory; original papers are read-only.
"""
import copy
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('batch_under_test', ROOT / 'pipeline/run_2026_all.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
TASKS, SKIPPED = m.inventory()
MATH = next(t for t in TASKS if t['entry_key'] == '2026|零模|北师大实验中学|数学|')
CHEM = next(t for t in TASKS if t['entry_key'] == '2026|零模|北师大实验中学|化学|')


class Regressions(unittest.TestCase):
    def test_decision_negations_and_final_line(self):
        examples = {
            '最终结论：不能 accept，应 reject': 'unknown',
            'accept：已核对13页': 'accept',
            '**accept** — 已核对13页': 'accept',
            '结论：无 blocked': 'unknown',
            '> accept\n最终结论：reject': 'reject',
            'accept\n最终结论：不能 accept，应 reject': 'unknown',
            '```\naccept\n```': 'unknown',
            '## 结论：**reject**（需修复）': 'reject',
            '已完成\naccept': 'accept',
        }
        for text, expected in examples.items():
            with self.subTest(text=text):
                self.assertEqual(m.verdict(text), expected)

    def test_verified_paper_wins_over_stale_block(self):
        state = m.read_json(m.STATUS)
        state['full_batch'] = {'tasks': [dict(entry_key=MATH['entry_key'], status='blocked', retry_count=0)]}
        with tempfile.TemporaryDirectory(dir=m.WORK) as directory:
            status = Path(directory) / 'status.json'
            m.atomic_json(status, state)
            with patch.object(m, 'STATUS', status), patch.object(m, 'RUN_ID', 'regression'), \
                 patch.object(m, 'proven_verified', return_value=True):
                m.initialize([MATH], [], 24)
                result = m.read_json(status)['full_batch']['tasks'][0]
                self.assertEqual(result['status'], 'verified')

    def test_valid_draft_is_reviewed_even_if_old_status_verified(self):
        state = m.read_json(m.STATUS)
        state['full_batch'] = {'tasks': [dict(entry_key=CHEM['entry_key'], status='verified', retry_count=0)]}
        original_reader = m.read_json
        paper = m.ROOT / CHEM['output_dir'] / 'paper.json'
        def draft_reader(path):
            data = original_reader(path)
            if Path(path) == paper:
                data['extraction']['status'] = 'draft'
            return data
        with tempfile.TemporaryDirectory(dir=m.WORK) as directory:
            status = Path(directory) / 'status.json'
            m.atomic_json(status, state)
            with patch.object(m, 'STATUS', status), patch.object(m, 'RUN_ID', 'regression'), patch.object(m, 'read_json', draft_reader):
                m.initialize([CHEM], [], 24)
                result = original_reader(status)['full_batch']['tasks'][0]
                self.assertEqual(result['status'], 'pending')
                self.assertEqual(result['resume_stage'], 'in_review')

    def test_unproven_verified_flag_does_not_skip_review(self):
        unproven = copy.deepcopy(CHEM)
        # A self-asserted status has no baseline fingerprint or accepted review evidence.
        self.assertFalse(m.proven_verified(unproven, [{'status': 'verified'}]))

    def test_matching_hash_still_runs_validation(self):
        with patch.object(m, 'validate', side_effect=RuntimeError('asset hash mismatch')) as validate:
            result = m.check_paper(MATH, [{'entry_key': MATH['entry_key'], 'status': 'verified',
                                           'accepted_paper_sha256': m.digest(m.ROOT / MATH['output_dir'] / 'paper.json')}])
        self.assertEqual(result['state'], 'failed')
        self.assertIn('asset hash mismatch', result['error'])
        validate.assert_called_once()

    def test_matching_hash_without_review_proof_does_not_skip(self):
        state = m.read_json(m.STATUS)
        state['full_batch'] = {'tasks': [dict(entry_key=CHEM['entry_key'], status='verified', retry_count=0,
                                              accepted_paper_sha256=m.digest(m.ROOT / CHEM['output_dir'] / 'paper.json'))]}
        state['tasks'] = []
        state['chinese_batch'] = {'tasks': []}
        with tempfile.TemporaryDirectory(dir=m.WORK) as directory:
            status = Path(directory) / 'status.json'
            m.atomic_json(status, state)
            paper = {'extraction': {'status': 'verified'}}
            with patch.object(m, 'STATUS', status), patch.object(m, 'RUN_ID', 'regression'), \
                 patch.object(m, 'check_paper', return_value={'state': 'valid', 'data': paper, 'report': {}}), \
                 patch.object(m, 'proven_verified', return_value=False):
                m.initialize([CHEM], [], 24)
                result = m.read_json(status)['full_batch']['tasks'][0]
        self.assertEqual(result['status'], 'pending')
        self.assertEqual(result['resume_stage'], 'in_review')

    def test_blocked_with_stale_execution_error_is_preserved(self):
        task = next(t for t in TASKS if not (m.ROOT / t['output_dir'] / 'paper.json').exists())
        state = m.read_json(m.STATUS)
        state['full_batch'] = {'tasks': [dict(entry_key=task['entry_key'], status='blocked', retry_count=2,
                                              blocked_reason='Review rejected', error_kind='execution')]}
        with tempfile.TemporaryDirectory(dir=m.WORK) as directory:
            status = Path(directory) / 'status.json'
            m.atomic_json(status, state)
            with patch.object(m, 'STATUS', status), patch.object(m, 'RUN_ID', 'regression'):
                m.initialize([task], [], 24)
                self.assertEqual(m.read_json(status)['full_batch']['tasks'][0]['status'], 'blocked')

if __name__ == '__main__':
    unittest.main(verbosity=2)


