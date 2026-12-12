"""Exercise the source index independently of any model or working-tree state."""

from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from core.git_snapshot import SourceFile, read_source_files
from core.research_scope import prepare_research
from core.source_index import SourceIndex
from core.workflow_options import WorkflowOptions
from scripts.run_agent_eval import _init_repo


class IndexTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name) / "repo"

    def test_python_relative_and_multiple_imports_alias_calls_and_scope(self):
        src = {
            "pkg/start.py": b"from . import helper as h\nimport a, b as second\nfrom pkg.api import action as run\n"
                            b"from secret import private\n# import ghost\nh.f()\nsecond.b()\nrun()\n",
            "pkg/helper.py": b"def f(): pass\n", "pkg/api.py": b"async def action(): pass\n",
            "b.py": b"def b(): pass\n", "a.py": b"", "secret.py": b"def private(): pass\n", "ghost.py": b"",
            "bad.py": b"def oops(:\n",
        }
        visible = set(src) - {"secret.py"}
        index = SourceIndex([SourceFile(p, "100644", data) for p, data in src.items()], visible)
        self.assertEqual(index.imports["pkg/start.py"], {"pkg/helper.py", "pkg/api.py", "a.py", "b.py"})
        self.assertEqual(index.unparsed, {"bad.py"})
        self.assertNotIn("secret.py", index.files)
        self.assertIn(("pkg/start.py", 6, "pkg/helper.py", "f", 1), index.call_sites(visible, "f"))
        self.assertIn(("pkg/start.py", 8, "pkg/api.py", "action", 1), index.call_sites(visible, "action"))
        self.assertEqual(index.call_sites({"pkg/start.py"}, "action"), [])

    def test_typescript_relative_modules_dynamic_import_and_reexport(self):
        src = SourceFile("ui/index.ts", "100644",
                         b"export { helper } from './helper.js'\nconst p = import('./widget')\n// import './old'\n")
        visible = {src.path, "ui/helper.ts", "ui/widget/index.tsx", "ui/old.ts"}
        self.assertEqual(SourceIndex([src], visible).imports[src.path], {"ui/helper.ts", "ui/widget/index.tsx"})

    def test_symbol_and_related_tests_survive_context_limit(self):
        src = {f"pkg/a_{i}.py": b"" for i in range(65)}
        src.update({"pkg/z.py": b"def round_amount(n): return round(n)\n",
                    "pkg/client.py": b"from .z import round_amount as f\nf(2)\n",
                    "tests/test_z.py": b"from pkg.z import round_amount\nround_amount(3)\n",
                    "private.py": b"from pkg.z import round_amount\nround_amount(4)\n"})
        base = _init_repo(self.repo, src)
        (self.repo / "pkg/z.py").write_text("def unrelated(): pass", encoding="utf-8")
        allowed = sorted(src.keys() - {"private.py"})
        items, info = prepare_research(self.repo, base, allowed, "解释 round_amount", 2, 8, 4096, 2048)
        paths = {item["path"] for item in items}
        self.assertLessEqual(len(items), 8)
        self.assertLessEqual(sum(len(e["content"].encode()) for e in items), 4096)
        self.assertTrue({"pkg/z.py", "pkg/client.py", "tests/test_z.py"} <= paths)
        self.assertNotIn("private.py", paths)
        self.assertNotIn("private.py", str(info))
        self.assertIn(("pkg/client.py", 2, "pkg/z.py", "round_amount", 1), info["call_sites"])
        options = WorkflowOptions(operations=[{"kind": "delete", "path": "pkg/z.py"}])
        self.assertEqual(options.impact(self.repo, base, allowed)["references"], ["pkg/client.py", "tests/test_z.py"])

    def test_batch_read_keeps_binary_boundaries_modes_and_duplicate_blobs(self):
        files = {f"file-{i}.bin": b"\x00\xff\nblob 1\n\n" for i in range(64)}
        files.update({"empty": b"", "private": b"unread"})
        base = _init_repo(self.repo, files)
        allowed = set(files) - {"private"}
        with patch("core.git_snapshot.subprocess.run", wraps=subprocess.run) as run:
            result = read_source_files(self.repo, base, allowed)
        self.assertEqual({item.path: item.data for item in result}, {p: files[p] for p in allowed})
        self.assertEqual(run.call_count, 3)
        self.assertEqual(len(run.call_args.kwargs["input"].splitlines()), 2)
