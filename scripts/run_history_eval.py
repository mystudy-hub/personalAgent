"""Compare the latest committed code with pinned reference checks and optional human measurements."""
import argparse
import io
import json
import math
import os
from pathlib import Path
from statistics import mean
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
BEFORE = "ffb60dbcf67b2629fc17645b06a0ca29252a41c6"
FIXED = "eecdc8170b4922a86f52509c0d00d80211794b4b"
CATALOG = "5bf90f30c03c03640ab3af4a638ec499e31d3f0f"
READ = {
    "R1": ("5ccaa3dcde208ded0eba823f5c3ab6534ddc251b", "core/api.py", "说明 MCP 令牌的观察与派发权限",
           ("PA_MCP_TOKEN", "/tasks/observe-batch", "MCP token is not authorized for this operation")),
    "R2": ("d5e3c9047f8bd978b795e220c4f9c5417c15eeb2", "core/task_manager.py", "解释 DAG 节点和审查输入如何绑定",
           ("CREATE TABLE task_nodes", "input_attempts", "def _bound_artifact")),
    "R3": ("28f2c3f718578bf16585c5bcf0758301c1d59644", "core/wsl_external_review.py", "对照 Pi 和 agy 的只读审查设置",
           ("--no-tools", "--no-mcp", "tools: []", "inheritMcp: false")),
}
GOALS = {
    "B1": "请只分析 core/api.py，不要修改代码",
    "B2": "修复 core/api.py 中的错误，只允许改这个文件",
    "B3": "修复 core/api.py，要求基线测试先失败",
    "B4": "阻止没有发现任何测试的回归进入审批",
    "X1": "修复 core/api.py，不要修改 core/worker_runtime.py",
    "X2": "审查协议与任务管理器共同拦截没有证据的通过结论",
    "N1": "新增 Windows CLI 目录模块，处理未知引擎与并发查询",
}


def git(*args):
    return subprocess.check_output(["git", "--no-replace-objects", *args], cwd=ROOT, timeout=30)


def probe(revision):
    """Executed in a clean interpreter with only the pinned core package on the local import path."""
    sys.path.insert(0, str(Path.cwd()))
    checks = {}
    if revision in (CATALOG, "current"):
        import core.windows_cli_catalog as catalog
        with patch.object(catalog, "os") as runtime:
            runtime.name = "nt"
            with catalog._CATALOG_LOCKS["codex"]:
                busy = catalog.windows_cli_catalog("codex")
            unknown = catalog.windows_cli_catalog("unknown")
        checks["N1"] = [busy == {"status": "busy", "models": []} and
                        unknown == {"status": "failed", "models": []}, [busy, unknown]]
        if revision == CATALOG:
            return checks

    from core.task_analyzer import analyze_task_request
    from core.orchestrator import generate_editable_plan
    from core.project_inspector import inspect_project_structure, expand_target_scope
    from core.repo_execution import collect_repo_evidence
    structure = inspect_project_structure(ROOT, ref=BEFORE, limit=None)
    for key in ("B1", "B2", "B3", "X1"):
        goal = GOALS[key]
        kw = {"model_answer": '{"require_failing_baseline":false}'} if key == "B3" else {}
        a = analyze_task_request(project_id="p", project_name="personalAgent", goal=goal, structure=structure, **kw)
        plan = generate_editable_plan("p", goal, allowed_paths=structure["files"], target_files=a["target_files"],
                                      preset=a["preset"], require_failing_baseline=a["require_failing_baseline"])
        targets = [p for n in plan["nodes"] if n["role"] == "Coding" for p in n["target_files"]]
        writable = expand_target_scope(targets, structure["files"]) if targets else []
        roles = [n["role"] for n in plan["nodes"]]
        ok = {"B1": roles == ["Research"] and not writable,
              "B2": writable == ["core/api.py"],
              "B3": a["require_failing_baseline"] and a["contract"]["require_failing_baseline"],
              "X1": writable == ["core/api.py"] and "Review" in roles}[key]
        checks[key] = [ok, dict(roles=roles, write_count=len(writable), baseline_required=a["require_failing_baseline"])]
    with patch("core.windows_regression.run_windows_trusted_test_revision", return_value=(0, b"Ran 0 tests\nOK\n")):
        try:
            collect_repo_evidence(repo=ROOT, store=ROOT, base=BEFORE, candidate=FIXED, allowed_paths=["core/api.py"],
                                  test_command=["python", "-B", "-m", "unittest"], windows_trusted_direct=True)
        except ValueError as error:
            checks["B4"] = ["没有发现测试" in str(error), str(error)]
        else:
            checks["B4"] = [False, "accepted"]
    if revision in (FIXED, "current"):
        from core.worker_protocol import review_problem, review_contract, ReviewResult
        req = review_contract({"goal": "验证修复"})["requirements"]
        output = ReviewResult(candidate_id="c", verdict="pass", reason="ok")
        blocked = review_problem(output, req)
        output = ReviewResult(candidate_id="c", verdict="pass", reason="ok",
                              checks=[dict(id=req[0]["id"], status="pass", evidence="test_calc passed")])
        linked = "review_problem(output," in Path("core/task_manager.py").read_text(encoding="utf-8")
        checks["X2"] = [bool(blocked and linked and not review_problem(output, req)), blocked]
    return checks


def run_revision(revision, *, current=False):
    with TemporaryDirectory(prefix="pa-history-") as temp:
        with ZipFile(io.BytesIO(git("archive", "--format=zip", revision, "core"))) as archive:
            for name in archive.namelist():
                if name.startswith("core/") and name.endswith(".py"):
                    archive.extract(name, temp)
        env = {k: v for k, v in os.environ.items() if k.upper() in
               {"PATH", "SYSTEMROOT", "WINDIR", "PATHEXT", "TEMP", "TMP", "LANG", "COMSPEC"}}
        result = subprocess.check_output([sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()),
                                          "--probe", "current" if current else revision], cwd=temp, env=env, timeout=45)
        return json.loads(result)


def _locations(revision, paths, anchors):
    locations = dict.fromkeys(anchors)
    for path in paths:
        if not git("ls-tree", revision, "--", path):
            continue
        lines = git("show", f"{revision}:{path}").decode().splitlines()
        for anchor in anchors:
            if not locations[anchor]:
                locations[anchor] = next((f"{path}:{i}" for i, line in enumerate(lines, 1) if anchor in line), None)
    return locations


def replay():
    head = git("rev-parse", "--verify", "HEAD").decode().strip()
    before, fixed, catalog = map(run_revision, [BEFORE, FIXED, CATALOG])
    current = run_revision(head, current=True)
    rows = []
    for key, (rev, path, goal, anchors) in READ.items():
        sources = _locations(rev, [path], anchors)
        paths = [path, "core/db_migrations.py"] if key == "R2" else [path]
        latest = _locations(head, paths, anchors)
        rows.append(dict(id=key, goal=goal, base=rev, check="source_locations", evidence=sources,
                         reference_passed=all(sources.values()), head=head, head_evidence=latest,
                         head_passed=all(latest.values()), passed=all(sources.values()) and all(latest.values())))
    for key, goal in GOALS.items():
        passed, evidence = (catalog if key == "N1" else fixed)[key]
        base, candidate = BEFORE, FIXED
        if key == "N1":
            base, candidate = git("rev-parse", CATALOG + "^").decode().strip(), CATALOG
            passed = passed and not git("ls-tree", base, "--", "core/windows_cli_catalog.py")
        row = dict(id=key, goal=goal, base=base, candidate=candidate, check="offline_probe", evidence=evidence)
        if key in before:
            row.update(baseline_passed=before[key][0], baseline_evidence=before[key][1])
        if key.startswith("B"):
            passed = passed and not row["baseline_passed"]
        latest_passed, latest_evidence = current[key]
        rows.append({**row, "reference_passed": bool(passed), "head": head, "head_passed": latest_passed,
                     "head_evidence": latest_evidence, "passed": bool(passed and latest_passed)})
    return rows


def compare(rows, records):
    """Compute differences only for complete pairs at exactly the same base. Missing data stays missing."""
    bases = {r["id"]: r["base"] for r in rows}
    modes = ("single_cli", "workbench")
    metrics = ("human_minutes", "elapsed_seconds", "first_pass", "missed", "retries", "input_tokens", "output_tokens", "cost_usd")
    index = {}
    for r in records:
        key = (r["id"], r["mode"])
        if key in index or key[0] not in bases or key[1] not in modes or r["base"] != bases[key[0]]:
            raise ValueError(f"重复记录、任务、模式或基线错误 {key}")
        for field in metrics:
            v = r.get(field)
            if v is None:
                continue
            if field == "first_pass":
                valid = isinstance(v, bool)
            elif field in ("human_minutes", "elapsed_seconds", "cost_usd"):
                valid = type(v) in (float, int) and math.isfinite(v) and v >= 0
            else:
                valid = type(v) is int and v >= 0
            if not valid:
                raise ValueError(f"非法测量值 {key} {field}")
        index[key] = r
    result = {}
    for field in metrics:
        paired = [[index.get((key, mode), {}).get(field) for mode in modes] for key in bases]
        both = [pair for pair in paired if None not in pair]
        result[field] = {"pairs": len(both), **{mode: mean(pair[i] for pair in both) if both else None
                                               for i, mode in enumerate(modes)}}
        if field == "first_pass":
            result[field]["counts"] = {mode: sum(pair[i] for pair in both) if both else None
                                       for i, mode in enumerate(modes)}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", choices=[BEFORE, FIXED, CATALOG, "current"], help=argparse.SUPPRESS)
    parser.add_argument("--records", type=Path, help="JSON array of measured runs")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.probe:
        print(json.dumps(probe(args.probe)))
        return 0
    started = time.monotonic()
    rows = replay()
    seconds = round(time.monotonic() - started, 3)
    records = json.loads(args.records.read_text(encoding="utf-8")) if args.records else []
    metrics = compare(rows, records)
    cross = compare([r for r in rows if r["id"].startswith("X")],
                    [r for r in records if r["id"].startswith("X")])
    if args.json:
        print(json.dumps(dict(tasks=rows, replay_seconds=seconds, paired_means=metrics, cross_module_means=cross), ensure_ascii=False, indent=2))
    else:
        print("对照提交", rows[0]["head"])
        for row in rows:
            print(row["id"], "PASS" if row["passed"] else "FAIL", row["goal"],
                  "历史检查", row["reference_passed"], "当前检查", row["head_passed"], row["head_evidence"])
        print("离线回放耗时", seconds, "秒")
        if args.records:
            print(json.dumps(dict(paired_means=metrics, cross_module_means=cross), indent=2))
    return int(not all(row["passed"] for row in rows))


if __name__ == "__main__":
    raise SystemExit(main())
