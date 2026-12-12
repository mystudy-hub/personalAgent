"""Operator-specified options for one repository task. Never inferred from CLI output."""

from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from core.execution_grant import safe_project_path
from core.git_snapshot import SourceFile, read_source_files
from core.project_inspector import _git
from core.task_constraints import write_scopes
from core.research_scope import dependency_edges


class FileOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["create", "rename", "delete"]
    path: str
    destination: str | None = None

    @model_validator(mode="after")
    def check_paths(self):
        if (self.kind == "rename") != (self.destination is not None):
            raise ValueError("只有重命名操作需要目标路径。")
        for path in [self.path] + ([self.destination] if self.destination is not None else []):
            safe_project_path(path)
            if path != path.strip() or len(path) > 260:
                raise ValueError("请输入准确的项目相对路径。")
        return self


Argument = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class WorkflowOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operations: list[FileOperation] = Field(default_factory=list, max_length=12)
    additional_tests: list[Annotated[list[Argument], Field(min_length=1, max_length=20)]] = Field(
        default_factory=list, max_length=4)
    research_rounds: int = Field(default=1, ge=1, le=3)

    @property
    def additions(self):
        return [op.destination or op.path for op in self.operations if op.kind != "delete"]

    @property
    def removals(self):
        return [op.path for op in self.operations if op.kind != "create"]

    def candidate_files(self, files):
        return [p for p in files if p not in self.removals] + self.additions

    def validate_plan(self, repo: Path, base: str, files: list[str], plan: dict):
        coding = [n for n in plan["nodes"] if n["role"] == "Coding"]
        if self.additional_tests and not coding:
            raise ValueError("只读调研不能执行测试命令。")
        if not self.operations:
            return
        if (len(coding) != 1 or coding[0].get("merge_candidates")
                or not any(n["role"] == "Review" for n in plan["nodes"])):
            raise ValueError("文件操作需要单路编码和独立审查，请切换到标准模式。")
        paths = self.additions + self.removals
        targets = write_scopes(plan)
        if any(p.endswith("/") for p in targets) or not set(paths) <= set(targets):
            raise ValueError("增删或重命名时须逐个列出可写文件，包括原路径和新路径。")
        if len({p.casefold() for p in paths}) != len(paths):
            raise ValueError("文件操作路径重复或存在大小写冲突。")
        if not set(self.removals) <= set(files):
            raise ValueError("删除或重命名的源文件必须存在且已授权。")
        if any(set(n.get("target_files", [])) & set(self.additions) for n in plan["nodes"] if n["role"] == "Research"):
            raise ValueError("调研只能访问基线已有文件，请调整调研节点。")
        # Include symlinks, submodules and files outside the readable subset when testing collisions.
        existing = {raw.decode("utf-8", "surrogateescape").casefold()
                    for raw in _git(repo, "ls-tree", "-rz", "--name-only", base).split(b"\0") if raw}
        for path in self.additions:
            key = path.casefold()
            if any(p == key or p.startswith(key + "/") or key.startswith(p + "/") for p in existing):
                raise ValueError(f"新路径与基线已有路径冲突，禁止覆盖 {path}")
            existing.add(key)

    def impact(self, repo, base, files):
        """Bound the advisory import scan to the operator's proposed readable snapshot."""
        allowed = set(files) - set(self.removals)
        subset = set()
        for entry in _git(repo, "ls-tree", "-rlz", base).split(b"\0"):
            if not entry:
                continue
            info, raw = entry.split(b"\t", 1)
            path = raw.decode("utf-8", "surrogateescape")
            if path not in allowed or not path.endswith((".py", ".ts", ".tsx", ".js", ".jsx")):
                continue
            mode, _, _, size = info.split()
            if mode in (b"100644", b"100755") and int(size) <= 131072:
                subset.add(path)
            if len(subset) == 40:
                break
        data = read_source_files(repo, base, subset) if subset else []
        refs = {src for src, dest in dependency_edges(data, files) if dest in self.removals}
        return {"scanned": len(subset), "references": sorted(refs)}

    def describe(self):
        labels = {"create": "新增", "delete": "删除", "rename": "重命名"}
        return [labels[op.kind] + " " + op.path + (" → " + op.destination if op.destination else "")
                for op in self.operations]

    def initial_files(self, repo, base):
        originals = {item.path: item for item in read_source_files(repo, base, set(self.removals))}
        result = []
        for op in self.operations:
            if op.kind == "create":
                result.append(SourceFile(op.path, "100644", b""))
            elif op.kind == "rename":
                item = originals[op.path]
                result.append(SourceFile(op.destination, item.mode, item.data))
        return result

    def validate_diff(self, store, base, candidate, writable):
        changes = {}
        raw = _git(store, "diff", "--raw", "-z", "--no-renames", "--no-abbrev",
                   "--no-ext-diff", base, candidate, "--").split(b"\0")[:-1]
        if not raw:
            raise ValueError("candidate contains no changes")
        for header, path in zip(raw[::2], raw[1::2], strict=True):
            before, after, old, new, status = header[1:].split()
            name = path.decode("utf-8")
            action = b"A" if name in self.additions else b"D" if name in self.removals else b"M"
            if (name not in writable or status != action or (status == b"M" and before != after)
                    or (status == b"A" and after not in (b"100644", b"100755"))):
                raise ValueError(f"候选提交存在超出可写范围的文件操作 {name}")
            changes[name] = (before, after, old, new)
        if not set(self.additions + self.removals) <= changes.keys():
            raise ValueError("候选提交缺少已声明的文件操作。")
        for op in self.operations:
            if op.kind == "rename":
                src, dst = changes[op.path], changes[op.destination]
                if (src[0], src[2]) != (dst[1], dst[3]):
                    raise ValueError("重命名必须保留文件内容和模式。")
            elif op.kind == "create" and changes[op.path][1] != b"100644":
                raise ValueError("新文件只能是普通非可执行文件。")


def workflow(plan):
    return WorkflowOptions.model_validate((plan or {}).get("workflow") or {})
