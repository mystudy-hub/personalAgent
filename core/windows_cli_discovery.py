"""Host CLI auto-discovery, command resolution, and trusted-direct environment helpers for Windows."""

import os
from pathlib import Path
import shutil


_TRUSTED_HOST_ENV_KEYS = (
    "SystemRoot",
    "WINDIR",
    "PATH",
    "PATHEXT",
    "COMSPEC",
    "ComSpec",
    "TEMP",
    "TMP",
    "SystemDrive",
    "OS",
    "USERPROFILE",
    "HOME",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "USERNAME",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "NODE_EXTRA_CA_CERTS",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "GEMINI_API_KEY",
    "GOOGLE_GEMINI_BASE_URL",
)


def host_trusted_env(overrides: dict[str, str] | None = None) -> dict[str, str]:
    """Build a Windows host environment for opt-in trusted-direct execution, excluding PA_* secrets."""
    env: dict[str, str] = {}
    for key in _TRUSTED_HOST_ENV_KEYS:
        if key in os.environ and not key.upper().startswith("PA_"):
            env[key] = os.environ[key]
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if overrides:
        env.update(overrides)
    env["TRELLIS_HOOKS"] = "0"
    env["TRELLIS_DISABLE_HOOKS"] = "1"
    return env


def resolve_windows_command(command: list[str], *, env: dict[str, str] | None = None) -> list[str]:
    """Resolve an executable on Windows and wrap .cmd/.bat scripts via COMSPEC."""
    if not command or not isinstance(command[0], str) or not command[0].strip() or command[0].startswith("-"):
        raise ValueError("Invalid Windows command")
    exe_raw = command[0].strip()
    search_path = (env or os.environ).get("PATH")
    candidate = Path(exe_raw)
    resolved: Path | None = None
    if candidate.is_absolute() and candidate.is_file():
        resolved = candidate.resolve(strict=True)
    else:
        found = shutil.which(exe_raw, path=search_path)
        if found:
            resolved = Path(found).resolve(strict=True)
    if resolved is None:
        raise FileNotFoundError(f"Command executable not found on Windows PATH: {exe_raw!r}")
    if resolved.suffix.lower() in {".cmd", ".bat"}:
        comspec = (env or os.environ).get("COMSPEC") or (env or os.environ).get("ComSpec")
        if not comspec:
            comspec = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "cmd.exe")
        return [comspec, "/d", "/s", "/c", str(resolved), *command[1:]]
    return [str(resolved), *command[1:]]


def discover_windows_cli(cli_family: str) -> tuple[Path, Path | None] | None:
    """Best-effort discovery of locally installed Windows CLI executables for trusted-direct mode."""
    if os.name != "nt":
        return None
    appdata = Path(os.environ.get("APPDATA", "")) if os.environ.get("APPDATA") else None
    localappdata = Path(os.environ.get("LOCALAPPDATA", "")) if os.environ.get("LOCALAPPDATA") else None
    userprofile = Path(os.environ.get("USERPROFILE", "")) if os.environ.get("USERPROFILE") else None

    if cli_family == "codex":
        candidates: list[Path] = []
        if appdata is not None:
            candidates.extend([
                appdata / "npm/node_modules/@openai/codex/node_modules/@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc/bin/codex.exe",
                appdata / "npm/node_modules/@openai/codex/node_modules/@openai/codex-win32-arm64/vendor/aarch64-pc-windows-msvc/bin/codex.exe",
            ])
        for path in candidates:
            if path.is_absolute() and path.is_file():
                return path.resolve(strict=True), None
        which = shutil.which("codex.exe")
        return (Path(which).resolve(strict=True), None) if which else None

    if cli_family == "claude_code":
        if appdata is not None:
            native = appdata / "npm/node_modules/@anthropic-ai/claude-code/bin/claude.exe"
            if native.is_absolute() and native.is_file():
                return native.resolve(strict=True), None
        which = shutil.which("claude.exe")
        return (Path(which).resolve(strict=True), None) if which else None

    if cli_family == "pi":
        node = shutil.which("node.exe") or shutil.which("node")
        if node and userprofile is not None:
            node_path = Path(node).resolve(strict=True)
            launcher = userprofile / ".pi/agent/bin/pi-launcher.js"
            if launcher.is_file():
                return node_path, launcher.resolve(strict=True)
            current_ver_file = userprofile / ".pi/agent/install/current-version"
            if current_ver_file.is_file():
                ver = current_ver_file.read_text(encoding="utf-8", errors="ignore").strip()
                if ver and "/" not in ver and "\\" not in ver and ver not in {".", ".."}:
                    cli_js = userprofile / ".pi/agent/install/releases" / ver / "node_modules/@earendil-works/pi-coding-agent/dist/cli.js"
                    if cli_js.is_file():
                        return node_path, cli_js.resolve(strict=True)
        return None

    if cli_family == "agy":
        if localappdata is not None:
            native = localappdata / "agy/bin/agy.exe"
            if native.is_absolute() and native.is_file():
                return native.resolve(strict=True), None
        which = shutil.which("agy.exe")
        return (Path(which).resolve(strict=True), None) if which else None

    return None
