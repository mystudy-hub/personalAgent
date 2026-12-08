"""Dedicated distro entry point. Read one task frame followed by a live control pipe."""

import base64
import configparser
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib

from core.wsl_artifacts import CSV_INPUTS, collect_csv_output
from core.wsl_supervisor import supervise


def validate_codex_config(config):
    settings = tomllib.loads(config.decode("utf-8"))
    profile = settings.get("permissions", {}).get(settings.get("default_permissions"), {})
    if profile.get("network", {}).get("enabled") is not False:
        raise ValueError("Codex command network must be disabled")
    filesystem = profile.get("filesystem", {})
    expected = {":root": "deny", ":minimal": "read", "/proc": "deny",
                ":workspace_roots": {".": "write"}}
    if filesystem != expected:
        raise ValueError("Codex command filesystem profile differs from the verified CSV policy")
    environment = settings.get("shell_environment_policy", {})
    if environment.get("inherit") != "none" or set(environment.get("set", {})) - {"PATH"}:
        raise ValueError("Codex commands require a minimal environment")


def read_exact(stream, size):
    data = bytearray()
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            raise EOFError("incomplete task frame")
        data.extend(chunk)
    return data


def deployment_config():
    if os.getuid() == 0:
        raise ValueError("non-root worker required")
    wsl_config = configparser.ConfigParser()
    wsl_config.read("/etc/wsl.conf", encoding="utf-8")
    if (wsl_config.getboolean("automount", "enabled", fallback=True)
            or wsl_config.getboolean("interop", "enabled", fallback=True)):
        raise ValueError("dedicated WSL worker requires automount and interop disabled")
    for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
        fields = line.split()
        if "drvfs" in fields[fields.index("-") + 1:][0:3] or "aname=drvfs" in line:
            raise ValueError("dedicated WSL worker cannot run with host drives mounted")
    config = Path("/etc/personal-agent/codex.toml").read_bytes()
    validate_codex_config(config)
    return config


def main():
    import resource

    config = deployment_config()
    if sys.argv[1:] == ["--probe"]:
        with tempfile.TemporaryDirectory(dir="/tmp") as home:
            version = subprocess.run(
                ["/usr/local/bin/codex", "--version"], check=True, capture_output=True,
                text=True, timeout=10, env={"HOME": home, "PATH": "/usr/local/bin:/usr/bin:/bin"},
            ).stdout.strip()
        json.dump({"uid": os.getuid(), "version": version, "protocol": "pa-csv-v1"}, sys.stdout)
        return 0
    if sys.argv[1:]:
        raise ValueError("unknown Worker argument")
    # Leave subsequent control bytes in the kernel pipe for the supervisor.
    with os.fdopen(os.dup(0), "rb", buffering=0) as stream:
        size = int.from_bytes(read_exact(stream, 8), "big")
        if not 0 < size <= 4 << 20:
            raise ValueError("invalid task frame size")
        frame = read_exact(stream, size)
    files = json.loads(frame)
    if set(files) != CSV_INPUTS:
        raise ValueError("unexpected CSV inputs")
    with tempfile.TemporaryDirectory(dir="/tmp") as directory, tempfile.TemporaryFile() as log:
        root = Path(directory)
        work = root / "work"
        home = root / "home"
        work.mkdir()
        (home / ".codex").mkdir(parents=True)
        (home / ".codex/config.toml").write_bytes(config)
        baseline = {}
        for name, item in files.items():
            mode = item["mode"]
            data = base64.b64decode(item["data"], validate=True)
            (work / name).write_bytes(data)
            (work / name).chmod({"100644": 0o644, "100755": 0o755}[mode])
            baseline[name] = (mode, data)
        command = [
            "/usr/bin/bwrap", "--unshare-all", "--share-net", "--die-with-parent", "--new-session",
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64", "--symlink", "usr/bin", "/bin",
            "--ro-bind", "/etc/ssl", "/etc/ssl", "--ro-bind", "/etc/resolv.conf", "/etc/resolv.conf",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--bind", str(home), "/home/worker",
            "--bind", str(work), "/work", "--chdir", "/work", "--", "/usr/local/bin/codex", "-a", "never",
            "exec", "--ephemeral", "--skip-git-repo-check", "--ignore-rules", "--disable", "hooks",
            "--json", "Fix the extra empty record produced by a physically empty CSV line by editing "
            "csv_import.py on disk. Preserve delimited empty fields and quoted multiline values. "
            "Edit only csv_import.py and do not change tests or fixtures. "
            "Run python3 -B -m unittest -v to confirm all tests pass before finishing.",
        ]
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/home/worker",
               "CODEX_HOME": "/home/worker/.codex", "LANG": "C.UTF-8"}
        if "PA_WORKER_API_KEY" in os.environ:
            env["PA_WORKER_API_KEY"] = os.environ["PA_WORKER_API_KEY"]
        fd = os.open(work, os.O_RDONLY | os.O_DIRECTORY)
        try:
            # Limit Linux-side files while Codex runs, including the raw event log.
            _, hard_limit = resource.getrlimit(resource.RLIMIT_FSIZE)
            limit = 16 << 20
            if hard_limit != resource.RLIM_INFINITY:
                limit = min(limit, hard_limit)
            resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
            code = supervise(command, 100, stdout=log, stderr=sys.stderr, env=env)
            if code:
                return code
            log.seek(0)
            raw = log.read((8 << 20) + 1)
            if len(raw) > 8 << 20:
                raise ValueError("Codex event stream too large")
            events = [json.loads(line) for line in raw.splitlines() if line.strip()]
            if not events or events[-1].get("type") != "turn.completed":
                raise ValueError("incomplete Codex turn")
            output = collect_csv_output(fd, baseline, output_limit=1 << 20)
            json.dump({"source": base64.b64encode(output).decode("ascii"),
                       "events": base64.b64encode(raw).decode("ascii")}, sys.stdout)
        finally:
            os.close(fd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
