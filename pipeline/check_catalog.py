"""Regression checks for a split catalog and the imported exam packages."""
import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'pipeline' / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read(path):
    return json.loads((ROOT / path).read_bytes())


validator = load_module('validate_exam_paper')
builder = load_module('build_index')


class CatalogTests(unittest.TestCase):
    def test_image_marker(self):
        marker = 'a_s01_p002_q07'
        self.assertEqual(list(validator.unresolved_images('图：' + marker)), [marker])
        self.assertEqual(list(validator.unresolved_images([{'asset': marker}])), [])

    def test_coverage(self):
        index = read('Index.json')
        self.assertEqual(index['format'], 'exam-library-index/v3')
        self.assertNotIn('summary', index)
        self.assertNotIn('batches', index)
        progress = read('metadata/progress.json')
        paths = [p for row in index['papers'] for p in row['results']]
        self.assertEqual(len(paths), len(set(paths)))
        self.assertEqual(set(paths) | set(progress['unmatched']), set(progress['by_paper']))
        self.assertFalse(set(paths) & set(progress['unmatched']))
        self.assertFalse(progress['errors'])
        for row in index['papers']:
            for path in row['results']:
                self.assertEqual(row['subject'], progress['by_paper'][path]['subject'])
        self.assertEqual((ROOT / 'index.html').read_text(encoding='utf-8'), builder.dashboard(index))
        ids = [row['id'] for row in progress['by_paper'].values()]
        self.assertEqual(len(ids), len(set(ids)))

    def test_live_counts(self):
        row = dict(year=2030, kind='一模', downloaded=True, verified=True, results=['a', 'b'])
        index = {'papers': [row], 'summary': {'total': 999}}
        self.assertEqual(builder.catalog_stats(index)['summary']['processed'], 1)
        row['results'].clear()
        index['papers'].append(dict(row, kind='二模', downloaded=False))
        counts = builder.catalog_stats(index)
        self.assertEqual(counts['summary'], dict(total=2, downloaded=1, missing=1, processed=0, verified=0))
        self.assertEqual(counts['batches']['2030年二模']['missing'], 1)

    def test_assigned_metadata(self):
        papers = read('metadata/progress.json')['by_paper']
        for task in read('pipeline/tasks_2026.json'):
            name = task['output_dir'] + '/paper.json'
            if name not in papers:
                continue
            with self.subTest(path=name):
                data = read(name)['paper']
                for field, expected in task['paper_metadata'].items():
                    self.assertEqual(data.get(field), expected, field)

    def test_packages_with_recorded_sources(self):
        """Check asset bytes locally. This never certifies the original attachments."""
        schema = 'pipeline/docs/question-json-v1.schema.json'
        compiled = validator.Draft202012Validator(read(schema))
        files = read('metadata/files.json')
        raw = {(ROOT / f['path']).resolve(): f['sha256'] for f in files if f['category'] == 'raw'}
        for name in read('metadata/progress.json')['by_paper']:
            with self.subTest(path=name):
                report = validator.validate_paper(ROOT / name, ROOT / schema, compiled,
                                                  source_inventory=raw)
                self.assertEqual(report['errors'], [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
