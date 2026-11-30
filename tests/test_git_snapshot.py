import hashlib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from core.git_snapshot import SourceFile, read_source_files
from core.git_candidate import build_candidate, import_reviewed_candidate
from core.git_delivery import DeliveryConflict, delivery_diff


class SnapshotTests(unittest.TestCase):
    def test_pinned_bytes_modes_and_allowlist(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)

            def git(*args):
                return subprocess.run(
                    ["git", "-C", directory, *args], check=True, capture_output=True,
                ).stdout.strip()

            git("init")
            git("config", "core.autocrlf", "true")
            (repo / "run.sh").write_bytes(b"true\r\n")
            (repo / "data.bin").write_bytes(b"\0\r\n\xff")
            (repo / "private.txt").write_text("unapproved")
            git("add", ".")
            git("update-index", "--chmod=+x", "run.sh")
            git("-c", "user.name=Fixture", "-c", "user.email=test@invalid",
                "-c", "commit.gpgsign=false", "commit", "-m", "fixture")
            commit = git("rev-parse", "HEAD").decode("ascii")
            (repo / "run.sh").write_bytes(b"uncommitted")
            previous = os.environ.get("GIT_DIR")
            try:
                os.environ["GIT_DIR"] = str(repo / "nonexistent.git")
                self.assertEqual(read_source_files(repo, commit, {"run.sh"}),
                                 [SourceFile("run.sh", "100755", b"true\n")])
            finally:
                if previous is None:
                    del os.environ["GIT_DIR"]
                else:
                    os.environ["GIT_DIR"] = previous
            self.assertEqual(
                read_source_files(repo, commit, {"run.sh", "data.bin"}),
                [SourceFile("data.bin", "100644", b"\0\r\n\xff"),
                 SourceFile("run.sh", "100755", b"true\n")],
            )
            with self.assertRaises(ValueError):
                read_source_files(repo, commit, {"missing"})
            with self.assertRaises(ValueError):
                read_source_files(repo, "HEAD", {"run.sh"})
            with tempfile.TemporaryDirectory() as host:
                storage = Path(host) / "candidate.git"
                returned = SourceFile("run.sh", "100755", b"echo changed\n")
                with self.assertRaises(ValueError):
                    build_candidate(repo, storage, commit, {"run.sh"}, [returned, returned])
                candidate = build_candidate(repo, storage, commit, {"run.sh"}, [returned])
                self.assertEqual(read_source_files(storage, candidate, {"run.sh"}), [returned])
                self.assertEqual(read_source_files(storage, candidate, {"private.txt", "data.bin"}),
                                 read_source_files(repo, commit, {"private.txt", "data.bin"}))
                self.assertEqual((repo / "run.sh").read_bytes(), b"uncommitted")
                self.assertEqual(git("rev-parse", "HEAD"), commit.encode())
                self.assertNotEqual(subprocess.run(
                    ["git", "-C", directory, "cat-file", "-e", candidate],
                    capture_output=True,
                ).returncode, 0)
                with self.assertRaises(DeliveryConflict):
                    import_reviewed_candidate(storage, repo, commit, candidate, "0" * 64)
                digest = hashlib.sha256(delivery_diff(storage, commit, candidate)).hexdigest()
                import_reviewed_candidate(storage, repo, commit, candidate, digest)
                self.assertEqual(read_source_files(repo, candidate, {"run.sh"}), [returned])
                self.assertEqual(git("rev-parse", "HEAD"), commit.encode())
