import React, { useState } from "react";

const TASK_STATUS_LABELS: Record<string, string> = {
  CREATED: "待调度",
  PLANNING: "规划中",
  PENDING: "待执行",
  READY: "就绪",
  RUNNING: "运行中",
  REVIEWING: "审查中",
  WAITING_APPROVAL: "待审批",
  PAUSED: "已暂停",
  SUCCEEDED: "已完成",
  BLOCKED: "已阻塞",
  FAILED: "已失败",
  CANCELLED: "已取消",
};

const DECISION_LABELS: Record<string, string> = {
  approve: "已批准",
  return: "已退回",
  reject: "已拒绝",
  expired: "已过期",
  revoked: "已撤销",
};

const VERDICT_LABELS: Record<string, string> = {
  pass: "通过",
  revise: "退回修改",
};

const ARTIFACT_KIND_LABELS: Record<string, string> = {
  findings: "调研结论",
  review: "审查结论",
  partial_git_candidate: "并行候选",
  tested_git_candidate: "已验证候选",
};

export function statusLabel(status: string | null | undefined): string {
  if (!status) return "-";
  return TASK_STATUS_LABELS[status] ?? status;
}

export function decisionLabel(decision: string | null | undefined): string {
  if (!decision) return "待审批";
  return DECISION_LABELS[decision] ?? decision;
}

export function verdictLabel(verdict: string | null | undefined): string {
  if (!verdict) return "-";
  return VERDICT_LABELS[verdict] ?? verdict;
}

export function artifactKindLabel(kind: string | null | undefined): string {
  if (!kind) return "产物";
  return ARTIFACT_KIND_LABELS[kind] ?? kind;
}

export function sseStatusLabel(sseStatus: string): { text: string; tone: "ok" | "warn" | "muted" } {
  if (sseStatus === "live") return { text: "实时同步", tone: "ok" };
  if (sseStatus === "connecting") return { text: "连接中", tone: "warn" };
  if (sseStatus.startsWith("error")) return { text: "连接异常", tone: "warn" };
  return { text: "已就绪", tone: "muted" };
}

export function GitFollowupBox({
  target,
  baseRef,
  baseCommit,
}: {
  target: string;
  baseRef?: string | null;
  baseCommit: string;
}) {
  const [copyStatus, setCopyStatus] = useState<{ key: string; state: "copied" | "failed" } | null>(null);
  const branch = target.replace(/^refs\/heads\//, "");
  const baseLabel = baseRef ? baseRef.replace(/^refs\/heads\//, "") : baseCommit.slice(0, 12);

  const commands = [
    { key: "diff", label: "查看差异", cmd: `git diff ${baseLabel}..${branch}` },
    { key: "checkout", label: "切换分支", cmd: `git checkout ${branch}` },
    { key: "merge", label: "合并分支", cmd: `git merge --no-ff ${branch}` },
  ];

  const copyCommand = async (key: string, cmd: string) => {
    try {
      await navigator.clipboard.writeText(cmd);
      setCopyStatus({ key, state: "copied" });
    } catch {
      setCopyStatus({ key, state: "failed" });
    }
    setTimeout(() => {
      setCopyStatus((cur) => (cur?.key === key ? null : cur));
    }, 1800);
  };

  return (
    <div className="artifact-summary-box">
      <div className="row row-between mb-xs">
        <strong>交付后快捷 Git 命令</strong>
        <span className="muted text-xs">仅复制，不修改工作区</span>
      </div>
      {commands.map((item) => {
        const status = copyStatus?.key === item.key ? copyStatus.state : null;
        return (
          <div key={item.key} className="git-cmd-row">
            <span className="muted git-cmd-label">{item.label}</span>
            <code className="mono git-cmd-code">{item.cmd}</code>
            <button
              type="button"
              className="btn sm"
              onClick={() => void copyCommand(item.key, item.cmd)}
            >
              {status === "copied" ? "已复制" : status === "failed" ? "复制失败" : "复制"}
            </button>
          </div>
        );
      })}
    </div>
  );
}
