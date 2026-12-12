import React from "react";
import type { TestResult, TestSummary } from "./api";

function counts(result: TestResult) {
  if (result.executed != null) return "实际执行 " + result.executed + " 项，跳过或待办 " + (result.skipped ?? 0) + " 项";
  if (result.tests != null) return "共 " + result.tests + " 项";
  return "未报告用例数";
}

export default function TestEvidence({ command, summary }: { command?: string; summary?: TestSummary }) {
  if (!summary) return null;
  const runs = summary.runs ?? (summary.baseline && summary.candidate
    ? [{ command, baseline: summary.baseline, candidate: summary.candidate }] : []);
  return <>{runs.map((run, i) => (
    <div className="mb-sm" key={i}>
      {run.command && <code>{run.command}</code>}
      <div className="muted">基线 · 退出码 {run.baseline.exit} · {counts(run.baseline)}</div>
      <div>候选 · 退出码 {run.candidate.exit} · {counts(run.candidate)}</div>
      {run.baseline.failed_cases?.map((name) => <div key={name}>基线失败 · {name}</div>)}
      {run.candidate.failed_cases?.map((name) => <div className="error-banner" key={name}>候选失败 · {name}</div>)}
    </div>
  ))}</>;
}
