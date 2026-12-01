"""Unit tests for deterministic local preparation and asset cleanup."""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


local = load('local_extraction_under_test', ROOT / 'pipeline/local_extraction.py')
controller = load('local_controller_under_test', ROOT / 'pipeline/run_2026_all.py')


class LocalExtractionTests(unittest.TestCase):
    def test_text_layer_route(self):
        self.assertEqual(local.text_route('汉字' * 50), 'text_layer')
        self.assertEqual(local.text_route(''), 'paddle_ocr')
        self.assertEqual(local.text_route('A' * 80 + chr(0xE000) * 3), 'paddle_ocr')

    def test_question_hint_uses_left_margin_and_previous_anchor(self):
        lines = [{'text': '1. 第一题', 'bbox': [10, 100, 100, 120]},
                 {'text': '答案：2. B', 'bbox': [500, 200, 700, 220]},
                 {'text': '2. 第二题', 'bbox': [10, 300, 100, 320]}]
        anchors = local.question_anchors(lines, 1000)
        self.assertEqual(local.assign_question([20, 250, 200, 280], anchors), 1)
        self.assertEqual(local.assign_question([20, 340, 200, 400], anchors), 2)

    def test_agent_bundle_omits_line_boxes_and_internal_master_paths(self):
        bundle = {'pipeline': local.PIPELINE_VERSION, 'mode': 'pdf_local',
                  'pages': [{'text': '题', 'lines': [{'text': '题', 'bbox': [0, 0, 1, 1]}]}],
                  'assets': [{'id': 'a_s01_p001_f01', 'sha256': 'abc', 'master_path': '/internal',
                              'crop_sha256': 'abc', 'created_by_pipeline': True}]}
        view = local.agent_view(bundle)
        self.assertNotIn('lines', view['pages'][0])
        self.assertNotIn('master_path', view['assets'][0])
        self.assertNotIn('created_by_pipeline', view['assets'][0])

    def test_materialize_does_not_reuse_unrelated_same_name_asset(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            master = root / 'candidate.png'
            master.write_bytes(b'new candidate')
            original = root / 'output/assets/a_s01_p001_f01.png'
            original.parent.mkdir(parents=True)
            original.write_bytes(b'pre-existing different image')
            crop_hash = local.digest(master)
            processor = local.Processor(root, {}, root, root / 'output', root / 'weights', 1)
            processor.pages = [{'figure_candidates': ['a_s01_p001_f01']}]
            processor.assets = [{'id': 'a_s01_p001_f01', 'path': 'assets/a_s01_p001_f01.png',
                                 'master_path': str(master), 'crop_sha256': crop_hash}]
            processor.materialize()
            record = processor.assets[0]
            self.assertEqual(original.read_bytes(), b'pre-existing different image')
            self.assertEqual(record['id'], f'a_s01_p001_f01_{crop_hash[:12]}')
            self.assertEqual(processor.pages[0]['figure_candidates'], [record['id']])
            self.assertEqual(local.digest(root / 'output' / record['path']), crop_hash)

    def test_prune_only_removes_unchanged_unreferenced_pipeline_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task = {'output_dir': 'parsed/test', 'sequence': 7}
            assets = root / task['output_dir'] / 'assets'
            assets.mkdir(parents=True)
            records = []
            for name, created in [('referenced', True), ('removed', True), ('modified', True), ('preexisting', False)]:
                path = assets / f'{name}.png'
                path.write_bytes(name.encode())
                record = {'path': f'assets/{name}.png', 'sha256': controller.digest(path)}
                if created:
                    record['created_by_pipeline'] = True
                records.append(record)
            paper = {'assets': {'a_keep': {'path': 'assets/referenced.png'}}}
            (assets.parent / 'paper.json').write_text(json.dumps(paper), encoding='utf-8')
            (assets / 'modified.png').write_bytes(b'agent edit')
            run = root / 'run'
            run.mkdir()
            with patch.object(controller, 'ROOT', root), patch.object(controller, 'WORK', root / 'pipeline'):
                controller.atomic_json(controller.local_dir(task) / 'source_bundle.json',
                                       {'mode': 'pdf_local', 'assets': records})
                report = controller.prune_local_assets(task, run)
            self.assertEqual(report['removed_unreferenced'], ['assets/removed.png'])
            self.assertEqual(report['preserved_modified'], ['assets/modified.png'])
            self.assertFalse((assets / 'removed.png').exists())
            self.assertTrue((assets / 'referenced.png').exists())
            self.assertTrue((assets / 'modified.png').exists())
            self.assertTrue((assets / 'preexisting.png').exists())

    def test_prompt_uses_local_bundle(self):
        task = {'entry_key': 'k', 'sequence': 7, 'paper_metadata': {'subject': '数学'}, 'output_dir': 'parsed/test'}
        prompt = controller.extraction_prompt(task, 0, None)
        self.assertIn('pipeline/local_cache/007/agent_bundle.json', prompt)
        self.assertIn('pipeline/scratch/007/extract', prompt)
        self.assertIn('pipeline/scratch/007/review', controller.review_prompt(task, None))
        self.assertIn('禁止重新运行 OCR', prompt)
        self.assertIn('mode=agent_only', prompt)

    def test_repair_is_targeted_unless_draft_is_untrusted(self):
        task = {'entry_key': 'k', 'sequence': 7, 'paper_metadata': {'subject': '数学'}, 'output_dir': 'parsed/test'}
        targeted = controller.extraction_prompt(task, 1, 'report.json', True)
        self.assertIn('定点返修', targeted)
        self.assertIn('禁止从头重新提取', targeted)
        full = controller.extraction_prompt(task, 1, 'report.json', False)
        self.assertIn('重新逐页检查整卷', full)
        self.assertNotIn('定点返修', full)
        self.assertNotIn('返修', controller.extraction_prompt(task, 0, None))

    def test_ocr_slots_cap_concurrent_inference(self):
        with tempfile.TemporaryDirectory() as directory:
            slots = Path(directory) / 'slots'
            with local.ocr_slot(slots, 2) as first, local.ocr_slot(slots, 2) as second:
                self.assertEqual({first, second}, {0, 1})
                # Both slots are held: a third paper must wait rather than run.
                for index in range(2):
                    with (slots / f'slot_{index:02d}.lock').open('a+b') as handle:
                        self.assertFalse(local.try_lock(handle))
            with local.ocr_slot(slots, 2) as again:
                self.assertEqual(again, 0)
        with patch.dict(local.os.environ, {'GAOKAO_OCR_SLOTS': '5'}):
            self.assertEqual(local.slot_count(4), 5)
        with patch.dict(local.os.environ, {'GAOKAO_OCR_SLOTS': ''}), patch.object(local.os, 'cpu_count', return_value=12):
            self.assertEqual(local.slot_count(4), 3)


if __name__ == '__main__':
    unittest.main(verbosity=2)
