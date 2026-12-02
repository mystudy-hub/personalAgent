import React from "react";
import { ApprovalListItem, ApprovalRecord } from "./api";

interface Props {
  approvals: ApprovalListItem[];
  selectedApprovalId: string;
  selectedApproval: ApprovalRecord | null;
  approvalRow: ApprovalListItem | undefined;
  approvalError: string;
  approvalComment: string;
  setApprovalComment: (comment: string) => void;
  setSelectedApprovalId: (id: string) => void;
  handleDecision: (approval: ApprovalRecord, decision: "approve" | "return" | "reject") => Promise<void>;
}

function renderDiff(diffText: string) {
  return diffText.split("\n").map((line, i) => {
    const cls = line.startsWith("+") && !line.startsWith("+++")
      ? "diff-add"
      : line.startsWith("-") && !line.startsWith("---")
        ? "diff-del"
        : line.startsWith("@@") || line.startsWith("diff ")
          ? "diff-hdr"
          : "";
    return (
      <div key={i} className={cls}>
        {line || " "}
      </div>
    );
  });
}

export default function ApprovalPanel({
  approvals, selectedApprovalId, selectedApproval, approvalRow, approvalError,
  approvalComment, setApprovalComment, setSelectedApprovalId, handleDecision,
}: Props) {
  return (
    <div className="split">
      <section className="card">
        <h2>审批列表与历史</h2>
        {approvals.length === 0 ? (
          <p className="muted">暂无待审批或历史审批记录。</p>
        ) : (
          approvals.map((a) => (
            <div
              key={a.id}
              className={`list-item ${a.id === selectedApprovalId ? "selected" : ""}`}
              onClick={() => setSelectedApprovalId(a.id)}
            >
              <div className="row" style={{ justifyContent: "space-between" }}>
                <strong>{a.task_title || a.task_id.slice(0, 12)}</strong>
                <span className={`badge ${a.decision || "WAITING_APPROVAL"}`}>
                  {a.decision || "待审批"}
                </span>
              </div>
              <div className="muted" style={{ marginTop: 4 }}>
                目标分支: {a.target} · 候选: {a.candidate.slice(0, 12)}
              </div>
            </div>
          ))
        )}
      </section>

      <section className="card">
        <h2>审批详情与候选 Diff</h2>
        {selectedApproval ? (
          <>
            <div className="muted" style={{ marginBottom: 10 }}>
              <div>目标分支：{selectedApproval.target}</div>
              <div>
                基线提交：{selectedApproval.base.slice(0, 12)} → 候选提交：
                {selectedApproval.candidate.slice(0, 12)}
              </div>
              <div>
                执行引擎：Coding={selectedApproval.evidence.coding_executor || selectedApproval.executor} /
                Review={selectedApproval.evidence.review_executor || "host_model"}
              </div>
              <div>
                测试证据：基线 exit={selectedApproval.evidence.baseline_exit}，候选 exit=
                {selectedApproval.evidence.candidate_exit}
              </div>
              {selectedApproval.receipt && (
                <div>交付回执：{selectedApproval.receipt}</div>
              )}
            </div>

            <div className="diff-view">
              {selectedApproval.evidence.diff
                ? renderDiff(selectedApproval.evidence.diff)
                : "无 diff 文本"}
            </div>

            {selectedApproval.decision === null && (
              <div style={{ marginTop: 12 }}>
                <div className="field">
                  <label>审批意见（退回修改时必填）</label>
                  <input
                    placeholder="输入批准、退回或拒绝说明..."
                    value={approvalComment}
                    onChange={(e) => setApprovalComment(e.target.value)}
                  />
                </div>
                <div className="row">
                  <button
                    className="btn ok"
                    onClick={() => void handleDecision(selectedApproval, "approve")}
                  >
                    批准并创建交付分支
                  </button>
                  <button
                    className="btn"
                    onClick={() => void handleDecision(selectedApproval, "return")}
                  >
                    附意见退回修改
                  </button>
                  <button
                    className="btn danger"
                    onClick={() => void handleDecision(selectedApproval, "reject")}
                  >
                    拒绝交付
                  </button>
                </div>
              </div>
            )}
          </>
        ) : (
          <p className="muted">{approvalError || (approvalRow ? "正在读取审批证据…" : "选择左侧审批项查看候选 diff 与测试证据。")}</p>
        )}
      </section>
    </div>
  );
}
