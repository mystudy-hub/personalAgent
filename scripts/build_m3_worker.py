"""Build the Linux Worker zipapp without bundling configuration or credentials."""

import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


ROOT = Path(__file__).resolve().parents[1]
MODULES = ("__init__.py", "csv_scope.py", "wsl_artifacts.py",
           "wsl_codex_worker.py", "wsl_claude_worker.py", "wsl_repo_worker.py",
           "wsl_external_review.py", "wsl_supervisor.py")

ENTRYPOINT = """import sys
if len(sys.argv) >= 3 and sys.argv[1] == "--engine":
    engine = sys.argv[2]
    rest = sys.argv[3:]
    if engine == "claude_code":
        from core.wsl_claude_worker import main
        raise SystemExit(main(rest))
    if engine in ("agy", "pi"):
        from core.wsl_external_review import main
        raise SystemExit(main(engine, rest))
    if engine == "repo":
        from core.wsl_repo_worker import main
        raise SystemExit(main(rest))
    if engine == "codex":
        sys.argv = [sys.argv[0], *rest]
        from core.wsl_codex_worker import main
        raise SystemExit(main())
    raise SystemExit(f"unknown worker engine: {engine}")
from core.wsl_codex_worker import main
raise SystemExit(main())
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    with ZipFile(args.output, "x", compression=ZIP_DEFLATED) as archive:
        for module in MODULES:
            archive.write(ROOT / "core" / module, f"core/{module}")
        archive.writestr("__main__.py", ENTRYPOINT)


if __name__ == "__main__":
    main()
