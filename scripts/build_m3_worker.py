"""Build the Linux Worker zipapp without bundling configuration or credentials."""

import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


ROOT = Path(__file__).resolve().parents[1]
MODULES = ("__init__.py", "csv_scope.py", "wsl_artifacts.py", "wsl_codex_worker.py", "wsl_supervisor.py")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    with ZipFile(args.output, "x", compression=ZIP_DEFLATED) as archive:
        for module in MODULES:
            archive.write(ROOT / "core" / module, f"core/{module}")
        archive.writestr("__main__.py",
                         "from core.wsl_codex_worker import main\nraise SystemExit(main())\n")


if __name__ == "__main__":
    main()
