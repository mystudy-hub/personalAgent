"""Static source relationships scoped to a bounded set of pinned Git blobs."""

import ast
from collections import defaultdict
from pathlib import PurePosixPath
import posixpath
import re

from core.git_snapshot import read_source_files
from core.project_inspector import _git


MAX_INDEX_FILES = 192
MAX_INDEX_BYTES = 4 << 20
MAX_SOURCE_BYTES = 256 << 10
_EXTENSIONS = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_JS_IMPORT = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(?\s*|\brequire\s*\(\s*)['"](\.\.?/[^'"\n]+)['"]""")
_JS_DEF = re.compile(r"(?m)^[ \t]*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function|class|const|interface|type)\s+(\w+)")


def _module_paths(folder, module, level):
    tail = module.replace(".", "/")
    if level:
        yield posixpath.normpath(posixpath.join(folder, *[".."] * (level - 1), tail))
    elif tail:
        yield tail
        yield "src/" + tail
        if folder:
            yield posixpath.join(folder, tail)


def _python_info(text, folder, visible):
    tree = ast.parse(text)
    imports = set()
    bindings = {}
    definitions = {}
    calls = []

    def resolve(module, level):
        for prefix in _module_paths(folder, module, level):
            for path in (prefix + ".py", prefix + "/__init__.py"):
                if path in visible:
                    imports.add(path)
                    return path
        return None

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            definitions.setdefault(node.name, node.lineno)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if path := resolve(alias.name, 0):
                    bindings[alias.asname or alias.name] = (path, "")
        elif isinstance(node, ast.ImportFrom):
            parent = resolve(node.module or "", node.level)
            for alias in node.names:
                child = resolve(".".join(filter(None, (node.module, alias.name))), node.level)
                if (child or parent) and alias.name != "*":
                    bindings[alias.asname or alias.name] = (child or parent, "" if child else alias.name)
        elif isinstance(node, ast.Call):
            expr, parts = node.func, []
            while isinstance(expr, ast.Attribute):
                parts.append(expr.attr)
                expr = expr.value
            if isinstance(expr, ast.Name):
                calls.append((".".join([expr.id, *reversed(parts)]), node.lineno))
    sites = []
    for name, line in calls:
        module, _, symbol = name.rpartition(".")
        if name in bindings:
            target, symbol = bindings[name]
        elif module in bindings:
            target, _ = bindings[module]
        else:
            continue
        if symbol:
            sites.append((line, target, symbol))
    return imports, definitions, sites


def _js_info(text, folder, visible):
    text = re.sub(r"(?m)^[ \t]*//.*|/\*[\s\S]*?\*/", lambda m: "\n" * m[0].count("\n"), text)
    refs = set()
    for spec in _JS_IMPORT.findall(text):
        path = posixpath.normpath(posixpath.join(folder, spec))
        variants = [path, *(path + ext for ext in _EXTENSIONS[1:]),
                    *(path + "/index" + ext for ext in _EXTENSIONS[1:])]
        if path.endswith((".js", ".jsx")):
            variants.extend(posixpath.splitext(path)[0] + ext for ext in (".ts", ".tsx"))
        refs.update(p for p in variants if p in visible)
    definitions = {}
    for number, line in enumerate(text.splitlines(), 1):
        if match := _JS_DEF.match(line):
            definitions.setdefault(match[1], number)
    return refs, definitions, []


class SourceIndex:
    def __init__(self, files, authorized):
        visible = set(authorized)
        self.files = {item.path: item for item in files if item.path in visible}
        self.imports = defaultdict(set)
        self.neighbours = defaultdict(set)
        self.symbols = {}
        self.calls = []
        self.unparsed = set()
        by_name = defaultdict(set)
        for path in visible:
            by_name[PurePosixPath(path).name].add(path)
        for path, item in self.files.items():
            folder, name = posixpath.split(path)
            if not name.endswith(_EXTENSIONS):
                continue
            stem = PurePosixPath(name).stem
            tests = ["test_" + name, stem + "_test.py"] if name.endswith(".py") else [
                stem + marker + ext for marker in (".test", ".spec") for ext in _EXTENSIONS[1:]]
            for test in tests:
                self.neighbours[path].update(by_name[test] - {path})
            try:
                if len(item.data) > MAX_SOURCE_BYTES:
                    raise ValueError("source too large")
                text = item.data.decode("utf-8-sig")
                parser = _python_info if name.endswith(".py") else _js_info
                refs, definitions, sites = parser(text, folder, visible)
            except (SyntaxError, ValueError, RecursionError):
                self.unparsed.add(path)
                continue
            self.imports[path] = refs - {path}
            self.symbols[path] = definitions
            self.calls.extend((path, *site) for site in sites if site[1] != path)

    def edges(self, paths):
        visible = set(paths)
        return [(path, dest) for path in sorted(self.files.keys() & visible)
                for dest in sorted((self.imports[path] | self.neighbours[path]) & visible)]

    def call_sites(self, paths, goal, maximum=40):
        visible = set(paths)
        sites = [(src, line, dest, name, self.symbols[dest][name]) for src, line, dest, name in self.calls
                 if src in visible and dest in visible and name in self.symbols.get(dest, {})]
        sites.sort(key=lambda s: (s[3].casefold() not in goal.casefold(), s[0], s[1]))
        return sites[:maximum]

    def prioritize(self, goal, ranked, explicit, rounds):
        """Reserve context for named symbols and their callers without losing project-wide breadth."""
        words = set(re.findall(r"[a-z_][a-z_0-9]{2,}", goal.casefold()))
        hits = [p for p in ranked if any(name.casefold() in words for name in self.symbols.get(p, {}))]
        seeds = list(dict.fromkeys(explicit + hits[:4] + ranked[:3]))
        visible = set(ranked)
        focused = set(explicit + hits[:4]) or set(seeds)
        direct = {p for p in self.imports if self.imports[p] & focused}
        related = set()
        for path in seeds:
            related.update(self.neighbours[path])
        for path in focused:
            related.update(self.imports[path])
        order = {p: i for i, p in enumerate(ranked)}
        def priority(paths):
            return sorted((paths & visible) - set(seeds), key=order.get)
        tests = {p for p in direct if PurePosixPath(p).name.startswith("test_") or ".test." in p}
        first = list(dict.fromkeys(priority(tests)[:2] + priority(direct)[:3] + priority(related)[:4]))
        second = []
        if rounds > 1:
            adjacent = {dest for path in first for dest in self.imports[path]}
            second = priority(adjacent - set(first))[:3]
        return list(dict.fromkeys(seeds + first + second + ranked))


def scan_sources(repo, base, ranked, authorized):
    """Never check out or import repository code. Only paths from the ranked read grant may be loaded."""
    visible = set(authorized)
    sizes = {}
    for entry in _git(repo, "ls-tree", "-rlz", base).split(b"\0"):
        if not entry:
            continue
        meta, raw = entry.split(b"\t", 1)
        path = raw.decode("utf-8", "surrogateescape")
        mode, kind, _, size = meta.split()
        if path in visible and mode in (b"100644", b"100755") and kind == b"blob":
            sizes[path] = int(size)
    budget = MAX_INDEX_BYTES
    subset = set()
    for path in ranked:
        size = sizes.get(path)
        if not path.endswith(_EXTENSIONS) or size is None or size > min(MAX_SOURCE_BYTES, budget):
            continue
        subset.add(path)
        budget -= size
        if len(subset) == MAX_INDEX_FILES:
            break
    files = read_source_files(repo, base, subset) if subset else []
    return SourceIndex(files, visible), sizes
