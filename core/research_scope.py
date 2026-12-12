"""Budgeted selection of tracked, authorized source excerpts for read-only tasks."""

from collections import defaultdict
from pathlib import PurePosixPath
import re
import posixpath

from core.task_constraints import named_files


MAX_FILES = 20
MAX_FILE_BYTES = 32 * 1024
MAX_BYTES = 128 * 1024
_TOOL_DIRS = {".agents", ".claude", ".codex", ".trellis", ".pi", ".github", ".cursor"}
_ENTRY_NAMES = (
    "api", "main", "app", "index", "orchestrator", "task_manager", "worker_runtime",
    "git_delivery", "worker_protocol", "task_analyzer", "plan_preflight", "router", "server",
)
_CONFIG_NAMES = {"package.json", "requirements.txt", "pyproject.toml", "go.mod", "cargo.toml", "pom.xml"}


def _terms(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]{3,}", text.casefold()))


def select_paths(paths: list[str], goal: str, maximum: int = MAX_FILES) -> list[str]:
    mentioned = named_files(goal, paths)
    terms = _terms(goal)
    subject = goal.casefold()
    modules = defaultdict(list)
    for path in sorted(set(paths) - set(mentioned)):
        rel = PurePosixPath(path)
        root = rel.parts[0]
        if root in _TOOL_DIRS and root not in subject and not re.search(r"工具配置|工作流|hooks?|\bci\b", subject):
            continue
        if rel.name in {".gitattributes", ".gitignore", "package-lock.json"}:
            continue
        if rel.suffix.lower() in {".png", ".jpg", ".ico", ".pdf", ".woff", ".woff2", ".zip"} or rel.name.endswith(".lock"):
            continue
        stem = rel.stem.casefold().removeprefix("test_")
        relevant = len(terms & _terms(stem))
        rank = _ENTRY_NAMES.index(stem) if stem in _ENTRY_NAMES else len(_ENTRY_NAMES)
        if rank < len(_ENTRY_NAMES) and root not in ("tests", "test") and not rel.name.startswith("test_"):
            module = f"entry:{stem}"
        elif rel.name.lower() in _CONFIG_NAMES:
            module = "config"
        elif root in ("test", "tests") or stem != rel.stem.casefold():
            module = "tests"
        else:
            module = root if len(rel.parts) > 1 else "root"
        modules[module].append((-relevant, rank, path))
    groups = [sorted(values) for values in modules.values()]
    groups.sort(key=lambda group: group[0])
    result = mentioned[:maximum]
    # Reserve slots across modules, then fill in priority order within each.
    for idx in range(maximum):
        for group in groups:
            if len(result) >= maximum:
                return result
            if idx < len(group):
                result.append(group[idx][2])
    return result


def dependency_edges(files, authorized):
    """Index imports and neighbouring tests without resolving paths on the working tree."""
    visible = set(authorized)
    by_name = defaultdict(list)
    for path in authorized:
        by_name[PurePosixPath(path).name].append(path)
    edges = []
    for item in files:
        text = item.data[:MAX_BYTES].decode("utf-8", "ignore")
        folder, name = posixpath.split(item.path)
        refs = set()
        for module in re.findall(r"(?m)^\s*(?:from|import)\s+([\w.]+)", text):
            depth = len(module) - len(module.lstrip("."))
            path = module.lstrip(".").replace(".", "/")
            if depth:
                path = posixpath.normpath(posixpath.join(folder, *[".."] * (depth - 1), path))
            refs.update([path + ".py", path + "/__init__.py", posixpath.join(folder, path + ".py")])
        for module in re.findall(r"""(?:from\s*|import\s*\(?|require\s*\()\s*['"](\.\.?/[^'"]+)['"]""", text):
            path = posixpath.normpath(posixpath.join(folder, module))
            refs.update(path + ext for ext in ("", ".ts", ".tsx", ".js", ".jsx", "/index.ts", "/index.tsx"))
        refs.update(by_name.get("test_" + name, []))
        for suffix in (".test.ts", ".test.tsx", ".test.js", ".spec.ts"):
            refs.update(by_name.get(PurePosixPath(name).stem + suffix, []))
        edges.extend((item.path, target) for target in sorted((refs & visible) - {item.path}))
    return edges


def related_paths(files, selected: list[str], authorized: list[str]) -> list[str]:
    return list(dict.fromkeys(dest for _, dest in dependency_edges(files, authorized) if dest not in selected))


def module_batches(entries, rounds):
    if rounds <= 1:
        return [entries]
    modules = defaultdict(list)
    for entry in entries:
        modules[entry["path"].partition("/")[0]].append(entry)
    batches = [[] for _ in range(min(rounds, len(entries)))]
    for group in sorted(modules.values(), key=len, reverse=True):
        min(batches, key=len).extend(group)
    for batch in batches:
        if not batch:
            largest = max(batches, key=len)
            batch.extend(largest[len(largest) // 2:])
            del largest[len(largest) // 2:]
    return batches


def _excerpt(data: bytes, limit: int, terms: set[str]) -> tuple[str, list[int]]:
    if len(data) <= limit:
        return data.decode("utf-8", "replace"), [1]
    lines = data.decode("utf-8", "replace").splitlines(keepends=True)
    definitions = [i for i, line in enumerate(lines)
                   if re.match(r"^\s*(?:export\s+)?(?:async\s+)?(?:def|class|function|const)\s+", line)]
    relevant = sorted((i for i in definitions if terms & _terms(lines[i])),
                      key=lambda i: -len(terms & _terms(lines[i])))
    anchors = list(dict.fromkeys(relevant + [0] + (
        [definitions[len(definitions) // 2], definitions[-1]] if definitions else [len(lines) // 2]
    )))[:4]
    chunks = []
    size = limit // len(anchors)
    for i in anchors:
        prefix = f"\n… L{i + 1} …\n".encode()
        excerpt = bytearray(prefix)
        for line in lines[i:]:
            excerpt.extend(line.encode()[:size - len(excerpt)])
            if len(excerpt) >= size:
                break
        chunks.append(excerpt[:size].decode("utf-8", "ignore"))
    return "".join(chunks), [i + 1 for i in anchors]


def build_entries(files, selected: list[str], goal: str, *, total=MAX_BYTES, per_file=MAX_FILE_BYTES):
    by_path = {item.path: item.data for item in files}
    entries = []
    terms = _terms(goal) | {"review", "worker", "task", "plan", "dispatch", "delivery"}
    for index, path in enumerate(selected):
        if total <= 0:
            break
        data = by_path[path]
        if b"\0" in data[:8192]:
            continue
        limit = min(per_file, total, max(1024, total // (len(selected) - index)))
        content, starts = _excerpt(data, limit, terms)
        content = content.encode()[:limit].decode("utf-8", "ignore")
        total -= len(content.encode())
        entries.append({"path": path, "content": content, "truncated": len(data) > limit, "start_lines": starts})
    return entries
