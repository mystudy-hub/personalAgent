import React, { useMemo, useState } from "react";
import { ApprovalListItem, ApprovalRecord } from "./api";
import { DiffViewer, ExpiryLabel, formatUsage } from "./DiffViewer";
import { GitFollowupBox, decisionLabel, verdictLabel } from "./uiLabels";

interface Props {
  approvals: ApprovalListItem[];
  selectedApprovalId: string;
  selectedApproval: ApprovalRecord | null;
  approvalRow: ApprovalListItem | undefined;
  approvalError: string;
  approvalBusy: "approve" | "return" | "reject" | null;
  approvalComment: string;
  setApprovalComment: (comment: string) => void;
  setSelectedApprovalId: (id: string) => void;
  handleDecision: (approval: ApprovalRecord, decision: "approve" | "return" | "reject") => Promise<void>;
  onOpenTask?: (taskId: string) => void;
}

export default function ApprovalPanel({
  approvals, selectedApprovalId, selectedApproval, approvalRow, approvalError, approvalBusy,
  approvalComment, setApprovalComment, setSelectedApprovalId, handleDecision, onOpenTask,
}: Props) {
  const [filter, setFilter] = useState<"pending" | "all">("pending");
  const pendingCount = useMemo(
    () => approvals.filter((a) => a.decision === null).length,
    [approvals],
  );
  const visibleApprovals = useMemo(() => {
    const ordered = [...approvals].sort((a, b) => {
      if (a.decision === null && b.decision !== null) return -1;
      if (a.decision !== null && b.decision === null) return 1;
      return 0;
    });
    if (filter === "pending") {
      return ordered.filter((a) => a.decision === null);
    }
    return ordered;
  }, [approvals, filter]);

  const usageText = selectedApproval ? formatUsage(selectedApproval.evidence.usage) : null;
  const reviewInfo = selectedApproval?.evidence.review;
  const canReturn = Boolean(approvalComment.trim());

  return (
    <div className="approval-layout">
      <section className="card">
        <div className="row row-between mb-sm">
          <h2 className="panel-heading">审批队列</h2>
          <div className="sub-tabs" role="tablist" aria-label="审批筛选">
            <button
              type="button"
              role="tab"
              aria-selected={filter === "pending"}
              className={`sub-tab ${filter === "pending" ? "active" : ""}`}
              onClick={() => setFilter("pending")}
            >
              待审批 ({pendingCount})
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={filter === "all"}
              className={`sub-tab ${filter === "all" ? "active" : ""}`}
              onClick={() => setFilter("all")}
            >
              全部 ({approvals.length})
            </button>
          </div>
        </div>
        {visibleApprovals.length === 0 ? (
          <div className="empty-state">
            <p className="muted mb-sm">
              {filter === "pending" && approvals.length > 0
                ? "当前没有待审批项。"
                : "暂无审批记录。"}
            </p>
            {filter === "pending" && approvals.length > 0 && (
              <button
                type="button"
                className="btn sm"
                onClick={() => setFilter("all")}
              >
                查看全部历史（{approvals.length}）
              </button>
            )}
          </div>
        ) : (
          <div className="queue-group-list">
            {visibleApprovals.map((a) => (
              <button
                key={a.id}
                type="button"
                aria-current={a.id === selectedApprovalId ? "true" : undefined}
                className={`rail-item ${a.id === selectedApprovalId ? "selected" : ""}`}
                onClick={() => setSelectedApprovalId(a.id)}
              >
                <div className="row row-between row-nowrap">
                  <strong className="truncate queue-item-title">
                    {a.task_title || a.task_id.slice(0, 12)}
                  </strong>
                  <span className={`badge ${a.decision || "WAITING_APPROVAL"}`}>
                    {decisionLabel(a.decision)}
                  </span>
                </div>
                <div className="muted mono text-xs mt-2xs truncate">
                  {a.target.replace(/^refs\/heads\//, "")} · {a.candidate.slice(0, 10)}
                </div>
              </button>
            ))}
          </div>
        )}
      </section>

      <section className="card">
        <div className="row row-between mb-sm">
          <h2 className="view-heading">
            {selectedApproval?.task_title || "审批详情与候选差异"}
          </h2>
          <div className="row row-tight">
            {selectedApproval && (
              <span className={`badge ${selectedApproval.decision || "WAITING_APPROVAL"}`}>
                {decisionLabel(selectedApproval.decision)}
              </span>
            )}
            {selectedApproval && onOpenTask && (
              <button
                type="button"
                className="btn sm"
                onClick={() => onOpenTask(selectedApproval.task_id)}
              >
                查看所属任务
              </button>
            )}
          </div>
        </div>

        {selectedApproval ? (
          <>
            <div className="meta-strip mb-sm">
              <div><span className="muted">目标分支</span><span className="mono">{selectedApproval.target}</span></div>
              <div>
                <span className="muted">提交区间</span>
                <span className="mono">
                  {selectedApproval.base.slice(0, 12)} → {selectedApproval.candidate.slice(0, 12)}
                </span>
              </div>
              <div>
                <span className="muted">执行引擎</span>
                <span className="mono">
                  Coding={selectedApproval.evidence.coding_executor || selectedApproval.executor} / Review={selectedApproval.evidence.review_executor || "host_model"}
                </span>
              </div>
              <div>
                <span className="muted">回归测试</span>
                <span className="mono tabular-nums">
                  基线 exit={selectedApproval.evidence.baseline_exit ?? "-"} → 候选 exit={selectedApproval.evidence.candidate_exit ?? "-"}
                  {selectedApproval.evidence.command ? ` (${selectedApproval.evidence.command})` : ""}
                </span>
              </div>
              {selectedApproval.expires_at !== undefined && selectedApproval.expires_at !== null && (
                <div>
                  <span className="muted">有效期</span>
                  <ExpiryLabel
                    expiresAt={selectedApproval.expires_at}
                    pending={selectedApproval.decision === null}
                  />
                </div>
              )}
              {usageText && (
                <div>
                  <span className="muted">用量</span>
                  <span className="mono tabular-nums">{usageText}</span>
                </div>
              )}
              {selectedApproval.receipt && (
                <div><span className="muted">交付回执</span><span className="mono">{selectedApproval.receipt}</span></div>
              )}
            </div>

            {selectedApproval.receipt && (
              <div className="mb-sm">
                <GitFollowupBox
                  target={selectedApproval.target}
                  baseRef={selectedApproval.base_ref}
                  baseCommit={selectedApproval.base}
                />
              </div>
            )}

            {reviewInfo && (reviewInfo.verdict || reviewInfo.reason) && (
              <div className="artifact-summary-box mb-sm">
                <div className="row row-between mb-xs">
                  <strong>独立审查结论</strong>
                  {!reviewInfo.checks?.length && <span className="warn-banner">旧记录未提供逐项验收证据</span>}
                  {reviewInfo.verdict && (
                    <span className={`badge ${reviewInfo.verdict === "pass" ? "SUCCEEDED" : "BLOCKED"}`}>
                      {verdictLabel(reviewInfo.verdict)}
                    </span>
                  )}
                </div>
                {selectedApproval.evidence.contract && (
                  <p className="artifact-text">{selectedApproval.evidence.contract.goal}</p>
                )}
                {reviewInfo.checks?.map((check) => (
                  <div key={check.id} className="mb-xs">
                    <strong>{check.status === "pass" ? "已验证" : "未通过或待验证"}</strong>{" "}
                    {selectedApproval.evidence.contract?.requirements.find((r) => r.id === check.id)?.text || check.id}
                    <div className="muted">{check.evidence}</div>
                  </div>
                ))}
                {selectedApproval.evidence.test_summary?.runs?.map((run, i) => (
                  <div className="mono" key={i}>{run.command} · 基线 {run.baseline.exit} → 候选 {run.candidate.exit}</div>
                ))}
                {selectedApproval.evidence.test_summary?.baseline?.failed_cases?.map((name) => (
                  <div key={name} className="mono">基线失败用例 {name}</div>
                ))}
                {reviewInfo.reason && (
                  <div className="artifact-text">{reviewInfo.reason}</div>
                )}
              </div>
            )}

            <DiffViewer
              diffText={selectedApproval.evidence.diff || ""}
              title={`候选差异 · ${selectedApproval.target.replace(/^refs\/heads\//, "")}`}
              emptyText="无 diff 文本"
              compactMaxHeight={440}
            />

            {selectedApproval.decision === null && (
              <div className="approval-decision-bar">
                <div className="field">
                  <label htmlFor="approval-panel-comment">审批意见（退回修改时必填）</label>
                  <input
                    id="approval-panel-comment"
                    placeholder="输入批准、退回或拒绝说明..."
                    value={approvalComment}
                    disabled={approvalBusy !== null}
                    onChange={(e) => setApprovalComment(e.target.value)}
                  />
                </div>
                <div className="row row-between">
                  <div className="row row-tight">
                    <button
                      type="button"
                      className="btn ok"
                      disabled={approvalBusy !== null}
                      onClick={() => void handleDecision(selectedApproval, "approve")}
                    >
                      {approvalBusy === "approve" ? "正在交付..." : "批准并创建交付分支"}
                    </button>
                    <button
                      type="button"
                      className="btn"
                      disabled={approvalBusy !== null || !canReturn}
                      title={!canReturn ? "请先填写退回意见" : undefined}
                      onClick={() => void handleDecision(selectedApproval, "return")}
                    >
                      {approvalBusy === "return" ? "提交中..." : "附意见退回修改"}
                    </button>
                    <button
                      type="button"
                      className="btn danger"
                      disabled={approvalBusy !== null}
                      onClick={() => void handleDecision(selectedApproval, "reject")}
                    >
                      {approvalBusy === "reject" ? "提交中..." : "拒绝交付"}
                    </button>
                  </div>
                  {!canReturn && (
                    <span className="muted text-xs">填写意见后可「附意见退回修改」</span>
                  )}
                </div>
              </div>
            )}
          </>
        ) : (
          <p className="muted">
            {approvalError || (
              approvalRow
                ? "正在读取审批证据…"
                : approvals.length === 0
                  ? "暂无审批记录。提交包含编码节点的任务并通过审查后，审批项会自动出现在列表中。"
                  : visibleApprovals.length === 0
                    ? "当前筛选条件下没有待审批项，可切换到「全部」查看历史记录。"
                    : "从列表中选择审批项，查看候选差异与回归证据。"
            )}
          </p>
        )}
      </section>
    </div>
  );
}
