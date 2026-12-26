"""python -m unittest discover -s tests   (no network, no Ollama: exact mode)."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from code_search import core  # noqa: E402
from code_search.chunker import chunk  # noqa: E402


class TestChunker(unittest.TestCase):
    def test_python_functions_and_methods(self):
        src = "import os\n\nclass A:\n    '''doc of the class A here'''\n    def trim_silence(self, audio):\n        return audio.strip_silence(threshold=10)\n"
        self.assertIn("A.trim_silence", [c[0] for c in chunk("a.py", src)])

    def test_javascript(self):
        src = "export async function uploadFile(path) {\n  return await fetch('/upload', {method: 'POST', body: path});\n}\n"
        self.assertEqual(chunk("a.ts", src)[0][0], "uploadFile")

    def test_secrets_removed(self):
        src = "def f():\n    api_key = 'abcdefgh12345678'\n    token = 'ghp_" + "a" * 36 + "'\n    return api_key, token\n"
        text = chunk("a.py", src)[0][4]
        self.assertNotIn("abcdefgh12345678", text)
        self.assertNotIn("ghp_aaaa", text)


class TestIndex(unittest.TestCase):
    def test_branch_adds_only_its_changes_and_get_reads_git(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()

            def git(*a):
                subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True)

            body = "def {0}(value):\n    '''a helper that is long enough to be indexed'''\n    return value * 2\n"
            git("init", "-b", "main")
            (repo / "one.py").write_text(body.format("normalize_loudness"), encoding="utf-8")
            git("add", ".")
            git("commit", "-m", "first version of loudness normalisation")
            git("checkout", "-b", "feature")
            (repo / "two.py").write_text(body.format("split_on_pauses"), encoding="utf-8")
            git("add", ".")
            git("commit", "-m", "add pause splitting on a branch")
            data = Path(td) / "data"
            con = core.connect(data)
            r = {"name": "local/repo", "url": "", "clones": [str(repo)]}
            self.assertEqual(core.index_repo(con, r)["files"], 2)
            con.close()
            hit = core.search("split pauses", mode="exact", data_dir=data)["hits"][0]
            self.assertEqual((hit["path"], hit["ref"]), ("two.py", "feature"))
            self.assertIn("return value * 2", core.get(hit["id"], data_dir=data)["text"])


if __name__ == "__main__":
    unittest.main()
