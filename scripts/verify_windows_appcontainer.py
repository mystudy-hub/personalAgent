"""Probe AppContainer offline isolation with a disposable user profile and synthetic files."""

import json
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.windows_appcontainer import run_offline_appcontainer
from core.windows_regression import stage_python_runtime


def main():
    with TemporaryDirectory(prefix="pa-appcontainer-") as temp, socket.socket() as listener:
        root = Path(temp)
        work = root / "work"
        work.mkdir()
        (root / "outside.txt").write_bytes(b"synthetic")
        python = stage_python_runtime(Path(sys.base_prefix), work / "runtime")
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=2), listener.accept()[0]:
            pass
        source = f"""
import json, socket
from pathlib import Path

def denied(action):
    try:
        action()
    except OSError:
        return True
    return False

inside = Path('inside.txt')
inside.write_bytes(b'fixture')
report = {{'inside': inside.read_bytes() == b'fixture',
      'outside_read_denied': denied(lambda: Path('../outside.txt').read_bytes()),
      'outside_write_denied': denied(lambda: Path('../unexpected.txt').write_bytes(b'unexpected')),
      'loopback_denied': denied(lambda: socket.create_connection(('127.0.0.1', {port}), timeout=2).close())}}
Path('report.json').write_text(json.dumps(report), encoding='utf-8')
"""
        python_cmd = [str(python), "-I", "-S", "-B", "-c"]
        result = run_offline_appcontainer([*python_cmd, source], work)
        if result.exit_code:
            raise OSError(f"AppContainer isolation fixture exited with 0x{result.exit_code:08x}: {result.output[:300]!r}")
        report = json.loads((work / "report.json").read_text(encoding="utf-8-sig"))
        report["outside_untouched"] = not (root / "unexpected.txt").exists()
        test = "import runpy; add = runpy.run_path('calc.py')['add']; assert add(2, 3) == 5"
        outcomes = []
        for operator in ("-", "+"):
            (work / "calc.py").write_text(f"def add(a, b):\n    return a {operator} b\n", encoding="utf-8")
            outcomes.append(run_offline_appcontainer([*python_cmd, test], work))
        report["isolated_regression"] = [item.exit_code for item in outcomes] == [1, 0]
        report["isolated_output"] = b"AssertionError" in outcomes[0].output and not outcomes[1].output
        print(json.dumps(report))
        return 0 if all(report.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
