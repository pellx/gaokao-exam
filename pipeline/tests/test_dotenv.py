import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import llm_client  # noqa: E402


class DotenvTests(unittest.TestCase):
    def write(self, text):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / '.env'
        path.write_text(text, encoding='utf-8')
        return path

    def test_parses_and_keeps_existing(self):
        path = self.write('# c\n\nGAOKAO_API_KEY="sk-1"\nexport GAOKAO_MODEL = m\nGAOKAO_API_BASE=https://x/v1\n'
                          'GAOKAO_API_EXTRA={"a": "b=c"}\nGAOKAO_RPM=\n')
        env = {'GAOKAO_API_BASE': 'from-shell'}
        loaded = llm_client.load_dotenv(path, env)
        self.assertEqual(env['GAOKAO_API_KEY'], 'sk-1')
        self.assertEqual(env['GAOKAO_MODEL'], 'm')
        self.assertEqual(env['GAOKAO_API_BASE'], 'from-shell')
        self.assertEqual(env['GAOKAO_API_EXTRA'], '{"a": "b=c"}')
        self.assertEqual(env['GAOKAO_RPM'], '')
        self.assertNotIn('GAOKAO_API_BASE', loaded)
        self.assertEqual(llm_client.load_config(env).key, 'sk-1')

    def test_missing_file_and_bad_line(self):
        self.assertEqual(llm_client.load_dotenv(Path('/nonexistent/.env'), {}), [])
        with self.assertRaises(RuntimeError) as caught:
            llm_client.load_dotenv(self.write('GAOKAO_API_KEY sk-secret\n'), {})
        self.assertNotIn('sk-secret', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
