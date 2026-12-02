import React, { useEffect, useMemo, useState } from "react";
import { ApiClient, ApprovalRecord, TaskEvent, TaskNodeState, TaskSummary } from "./api";
import { HUMAN_APPROVAL_NODE_ID } from "./OrchestrationGraph";

interface Props {
  client: ApiClient | null;
  taskSummary: TaskSummary | null;
  selectedNodeId: string;
  taskEvents: TaskEvent[];
  approvalDetails: ApprovalRecord | null;
  approvalError: string;
  onLoadApproval: (approvalId: string) => void;
  approvalComment: string;
  setApprovalComment: (comment: string) => void;
  onDecision: (approval: ApprovalRecord, decision: "approve" | "return" | "reject") => Promise<void>;
  onJumpToApprovalsTab: (approvalId: string) => void;
}

function decodeLogPayload(raw: unknown): string {
  if (!raw) return "";
  if (typeof raw === "string") return raw;
  if (typeof raw === "object" && raw !== null) {
    const obj = raw as { encoding?: string; data?: string };
    if (obj.encoding === "base64" && typeof obj.data === "string") {
      try {
        const bytes = Uint8Array.from(atob(obj.data), (c) => c.charCodeAt(0));
        return new TextDecoder("utf-8", { fatal: false }).decode(bytes);
      } catch {
        return obj.data;
      }
    }
  }
  return JSON.stringify(raw);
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

function modeText(mode?: string | null): string {
  if (mode === "lock") return "锁定 (lock)";
  if (mode === "prefer") return "优先 (prefer)";
  return "自动 (auto)";
}

export default function NodeDetailPanel({
  client,
  taskSummary,
  selectedNodeId,
  taskEvents,
  approvalDetails,
  approvalError,
  onLoadApproval,
  approvalComment,
  setApprovalComment,
  onDecision,
  onJumpToApprovalsTab,
}: Props) {
  const [showEvents, setShowEvents] = useState(false);
  const [showLogs, setShowLogs] = useState(false);
  const [showDiff, setShowDiff] = useState(false);
  const [artifactDetails, setArtifactDetails] = useState<TaskSummary["artifacts"][number] | null>(null);
  const [artifactError, setArtifactError] = useState("");

  const selectedNode: TaskNodeState | null = useMemo(() => {
    if (!taskSummary?.nodes || !selectedNodeId || selectedNodeId === HUMAN_APPROVAL_NODE_ID) return null;
    return taskSummary.nodes.find((n) => n.node_id === selectedNodeId) ?? null;
  }, [taskSummary, selectedNodeId]);

  const latestDelivery = taskSummary?.deliveries && taskSummary.deliveries.length > 0
    ? taskSummary.deliveries[taskSummary.deliveries.length - 1]
    : null;

  const nodeArtifact = useMemo(() => {
    if (!taskSummary) return null;
    const targetAttempt = selectedNode?.artifact_attempt_id
      ?? (selectedNodeId === HUMAN_APPROVAL_NODE_ID ? latestDelivery?.evidence.coding_attempt : null);
    return targetAttempt ? taskSummary.artifacts.find((a) => a.attempt_id === targetAttempt) ?? null : null;
  }, [taskSummary, selectedNode, selectedNodeId, latestDelivery]);

  const taskId = taskSummary?.id;
  const artifactId = nodeArtifact?.attempt_id;
  useEffect(() => {
    setShowEvents(false);
    setShowLogs(false);
    setShowDiff(false);
    setArtifactError("");
  }, [taskId, selectedNodeId]);

  const evidenceVisible = showLogs || showDiff;
  const loadedArtifact = artifactDetails?.attempt_id === artifactId ? artifactDetails : null;
  useEffect(() => {
    if (!client || !taskId || !artifactId || !evidenceVisible || loadedArtifact) return;
    const request = new AbortController();
    setArtifactError("");
    void client.getTaskArtifact(taskId, artifactId, request.signal).then((artifact) => {
      if (!request.signal.aborted) setArtifactDetails(artifact);
    }).catch((error) => {
      if (!request.signal.aborted) setArtifactError(String(error));
    });
    return () => request.abort();
  }, [client, taskId, artifactId, evidenceVisible, loadedArtifact]);

  const artifactPayload = loadedArtifact?.payload;
  const canHaveEvidence = nodeArtifact?.payload?.kind === "tested_git_candidate";
  const evidenceNotice = evidenceVisible && artifactId && !artifactPayload
    ? <p className="muted">{artifactError || "正在读取证据…"}</p> : null;

  const nodeEvents = useMemo(() => {
    if (!selectedNode) return taskEvents.slice(-30);
    const attemptIds = new Set((selectedNode.attempts ?? []).map((a) => a.attempt_id));
    if (selectedNode.attempt_id) attemptIds.add(selectedNode.attempt_id);
    if (selectedNode.artifact_attempt_id) attemptIds.add(selectedNode.artifact_attempt_id);
    return taskEvents.filter((ev) => {
      const nid = ev.payload?.node_id;
      const aid = ev.payload?.attempt_id;
      return nid === selectedNode.node_id || (typeof aid === "string" && attemptIds.has(aid));
    });
  }, [taskEvents, selectedNode]);

  if (!taskSummary) {
    return (
      <section className="card detail-panel">
        <h2>节点详情</h2>
        <p className="muted">选择任务及中间编排图节点，查看执行目标、绑定产物与实际尝试。</p>
      </section>
    );
  }

  if (selectedNodeId === HUMAN_APPROVAL_NODE_ID) {
    const activeApproval = approvalDetails && approvalDetails.task_id === taskSummary.id
      ? approvalDetails
      : null;
    const diffText = activeApproval?.evidence.diff || String(artifactPayload?.diff || "");
    const baselineLog = showLogs ? decodeLogPayload(artifactPayload?.baseline_log) : "";
    const candidateLog = showLogs ? decodeLogPayload(artifactPayload?.candidate_log) : "";
    return (
      <section className="card detail-panel">
        <div className="row" style={{ justifyContent: "space-between", marginBottom: 8 }}>
          <h2 style={{ margin: 0 }}>人工审批与最终候选</h2>
          <span className={`badge ${taskSummary.status}`}>{taskSummary.status}</span>
        </div>

        {latestDelivery ? (
          <div className="detail-kv">
            <div><span className="muted">交付分支：</span><span className="mono">{latestDelivery.target}</span></div>
            <div><span className="muted">候选提交：</span><span className="mono">{latestDelivery.candidate.slice(0, 12)}</span></div>
            <div>
              <span className="muted">执行链路：</span>
              Coding={latestDelivery.evidence.coding_executor || "-"} / Review={latestDelivery.evidence.review_executor || "-"}
            </div>
            <div>
              <span className="muted">宿主测试：</span>
              baseline exit={latestDelivery.evidence.baseline_exit ?? "-"} → candidate exit={latestDelivery.evidence.candidate_exit ?? "-"}
            </div>
            {latestDelivery.evidence.sources && latestDelivery.evidence.sources.length > 0 && (
              <div>
                <span className="muted">汇聚来源：</span>
                {latestDelivery.evidence.sources.map((s) => `${s.node_id}(${s.executor})`).join(" + ")}
              </div>
            )}
            {latestDelivery.receipt && (
              <div><span className="muted">交付回执：</span><span className="mono">{latestDelivery.receipt}</span></div>
            )}
          </div>
        ) : (
          <p className="muted">最终候选尚未签发审批记录，等待上游 Coding 与 Review 完成。</p>
        )}

        {activeApproval && activeApproval.decision === null && latestDelivery?.decision === null
          && taskSummary.status === "WAITING_APPROVAL" && (
          <div className="detail-section">
            <div className="field">
              <label>审批意见（退回修改时必填）</label>
              <input
                placeholder="输入批准、退回或拒绝说明..."
                value={approvalComment}
                onChange={(e) => setApprovalComment(e.target.value)}
              />
            </div>
            <div className="row">
              <button className="btn ok sm" type="button" onClick={() => void onDecision(activeApproval, "approve")}>
                批准并创建分支
              </button>
              <button className="btn sm" type="button" onClick={() => void onDecision(activeApproval, "return")}>
                退回修改
              </button>
              <button className="btn danger sm" type="button" onClick={() => void onDecision(activeApproval, "reject")}>
                拒绝交付
              </button>
            </div>
          </div>
        )}

        {latestDelivery && (
          <div className="detail-section">
            <div className="row" style={{ gap: 6 }}>
              {latestDelivery.decision === null && !activeApproval && (
                <button type="button" className="btn sm" onClick={() => onLoadApproval(latestDelivery.id)}>
                  加载审批证据
                </button>
              )}
              {(canHaveEvidence || activeApproval?.evidence.diff) && (
                <button type="button" className="btn sm" onClick={() => setShowDiff((v) => !v)}>
                  {showDiff ? "收起最终 Diff" : "展开最终 Diff"}
                </button>
              )}
              {canHaveEvidence && (
                <button type="button" className="btn sm" onClick={() => setShowLogs((v) => !v)}>
                  {showLogs ? "收起测试日志" : "展开测试日志"}
                </button>
              )}
              <button type="button" className="btn sm" onClick={() => onJumpToApprovalsTab(latestDelivery.id)}>
                在审批中心打开
              </button>
            </div>
            {approvalError && <p className="muted">{approvalError}</p>}
            {evidenceNotice}
            {showDiff && (
              <div className="diff-view" style={{ marginTop: 8 }}>
                {diffText ? renderDiff(diffText) : "暂无 Diff 文本"}
              </div>
            )}
            {showLogs && (
              <div className="detail-log-box" style={{ marginTop: 8 }}>
                {baselineLog && (
                  <>
                    <div className="muted">基线测试日志：</div>
                    <pre className="mono">{baselineLog.slice(0, 4000)}</pre>
                  </>
                )}
                {candidateLog && (
                  <>
                    <div className="muted">候选测试日志：</div>
                    <pre className="mono">{candidateLog.slice(0, 4000)}</pre>
                  </>
                )}
              </div>
            )}
          </div>
        )}
      </section>
    );
  }

  if (!selectedNode) {
    return (
      <section className="card detail-panel">
        <h2>节点详情</h2>
        <p className="muted">点击中间编排图中的任意节点查看配置、依赖产物与实际尝试。</p>
      </section>
    );
  }

  const exec = selectedNode.execution;
  const handoff = exec?.handoff;
  const payload = artifactPayload ?? nodeArtifact?.payload ?? {};
  const diffText = typeof payload.diff === "string" ? payload.diff : "";
  const baselineLog = showLogs ? decodeLogPayload(payload.baseline_log) : "";
  const candidateLog = showLogs ? decodeLogPayload(payload.candidate_log) : "";
  const upstreamList = handoff?.upstream_artifacts ?? [];
  const revision = handoff?.prior_revision ?? (selectedNode.status !== "SUCCEEDED" ? taskSummary.latest_revision : null);

  return (
    <section className="card detail-panel">
      <div className="row" style={{ justifyContent: "space-between", marginBottom: 8 }}>
        <div>
          <h2 className="mono" style={{ margin: 0 }}>{selectedNode.node_id}</h2>
          <div className="muted">
            角色={selectedNode.role}
            {selectedNode.merge_candidates ? "（宿主汇聚）" : ""}
            {selectedNode.waiting_reason ? ` · ${selectedNode.waiting_reason}` : ""}
          </div>
        </div>
        <span className={`badge ${selectedNode.status}`}>{selectedNode.status}</span>
      </div>

      <div className="detail-section">
        <h3>执行目标与模型映射</h3>
        <div className="detail-kv">
          <div>
            <span className="muted">调度模式：</span>
            {modeText(exec?.engine_mode ?? selectedNode.engine_mode)}
          </div>
          <div>
            <span className="muted">计划 CLI：</span>
            <span className="mono">{exec?.planned_engine ?? selectedNode.preferred_engine ?? (selectedNode.merge_candidates ? "host_merge" : "自动路由")}</span>
            {" · "}
            <span className="muted">实际 CLI：</span>
            <span className="mono">{exec?.actual_engine ?? "-"}</span>
          </div>
          <div>
            <span className="muted">模型说明：</span>
            {exec?.model_label ?? (selectedNode.merge_candidates ? "宿主合并" : selectedNode.role === "Research" ? "宿主模型/模拟" : "继承 CLI 模型")}
            {(exec?.effort_hint || selectedNode.effort) && (
              <span> · 推理提示={exec?.effort_hint ?? `${selectedNode.effort} (prompt hint)`}</span>
            )}
          </div>
          {exec?.fallback_reason && (
            <div className="warn-inline">
              降级原因：{exec.fallback_reason}
            </div>
          )}
          {selectedNode.acceptance && (
            <div>
              <span className="muted">验收条件：</span>
              {selectedNode.acceptance}
            </div>
          )}
          <div>
            <span className="muted">读写范围：</span>
            <span className="mono">
              {selectedNode.target_files && selectedNode.target_files.length > 0
                ? selectedNode.target_files.join(", ")
                : selectedNode.role === "Review"
                  ? "只读审查（不可写工作区）"
                  : selectedNode.merge_candidates
                    ? "宿主合并各分支互斥范围"
                    : "无写权限"}
            </span>
          </div>
        </div>
      </div>

      <div className="detail-section">
        <h3>依赖与绑定产物交接</h3>
        {upstreamList.length > 0 ? (
          upstreamList.map((item) => (
            <div key={item.attempt_id} className="timeline-row">
              <strong className="mono">{item.node_id}</strong>
              <span className="muted mono"> · attempt={item.attempt_id.slice(0, 8)} · {item.kind}</span>
              {item.executor && <span className="muted"> · {item.executor}</span>}
              <div className="muted mono" style={{ marginTop: 2 }}>{item.summary}</div>
            </div>
          ))
        ) : Object.keys(selectedNode.input_attempts).length > 0 ? (
          Object.entries(selectedNode.input_attempts).map(([dep, aid]) => (
            <div key={dep} className="muted mono">
              {dep} ← attempt={aid.slice(0, 8)}
            </div>
          ))
        ) : (
          <div className="muted">无上游绑定产物</div>
        )}
        {revision && (
          <div className="error-banner" style={{ marginTop: 8, marginBottom: 0 }}>
            <div><strong>退回续作上下文（{revision.source}）：</strong>{revision.reason}</div>
            {revision.missing_evidence.length > 0 && (
              <div className="muted" style={{ marginTop: 3 }}>
                需补证据：{revision.missing_evidence.join("；")}
              </div>
            )}
            {revision.rerun_nodes.length > 0 && (
              <div className="muted mono" style={{ marginTop: 3 }}>
                需重跑节点：{revision.rerun_nodes.join(", ")}
              </div>
            )}
          </div>
        )}
      </div>

      <div className="detail-section">
        <h3>实际尝试记录（{selectedNode.attempts?.length ?? 0} 次）</h3>
        {selectedNode.attempts && selectedNode.attempts.length > 0 ? (
          selectedNode.attempts.map((att, idx) => (
            <div key={att.attempt_id} className="timeline-row">
              <div className="row" style={{ justifyContent: "space-between" }}>
                <span className="mono">
                  #{idx + 1} {att.attempt_id.slice(0, 8)}
                  {att.execution?.actual_engine ? ` · ${att.execution.actual_engine}` : ""}
                </span>
                <span className="muted mono">
                  {att.outcome || "active"} · {att.elapsed_seconds.toFixed(1)}s
                </span>
              </div>
            </div>
          ))
        ) : (
          <div className="muted">尚未被 Worker 领取</div>
        )}
      </div>

      <div className="detail-section">
        <div className="row" style={{ gap: 6 }}>
          <button type="button" className="btn sm" onClick={() => setShowEvents((v) => !v)}>
            {showEvents ? "收起节点事件" : `展开事件 (${nodeEvents.length})`}
          </button>
          {canHaveEvidence && (
            <button type="button" className="btn sm" onClick={() => setShowLogs((v) => !v)}>
              {showLogs ? "收起测试日志" : "展开测试日志"}
            </button>
          )}
          {canHaveEvidence && (
            <button type="button" className="btn sm" onClick={() => setShowDiff((v) => !v)}>
              {showDiff ? "收起 Diff" : "展开 Diff"}
            </button>
          )}
        </div>
        {evidenceNotice}

        {showEvents && (
          <div className="timeline" style={{ marginTop: 8 }}>
            {nodeEvents.length === 0 ? (
              <p className="muted">暂无关联事件。</p>
            ) : (
              nodeEvents.map((ev) => (
                <div key={ev.sequence} className="timeline-row">
                  <strong>#{ev.sequence}</strong> [{ev.kind}]{" "}
                  <span className="muted">{JSON.stringify(ev.payload)}</span>
                </div>
              ))
            )}
          </div>
        )}

        {showLogs && (
          <div className="detail-log-box" style={{ marginTop: 8 }}>
            {baselineLog && (
              <>
                <div className="muted">基线测试日志：</div>
                <pre className="mono">{baselineLog.slice(0, 4000)}</pre>
              </>
            )}
            {candidateLog && (
              <>
                <div className="muted">候选测试日志：</div>
                <pre className="mono">{candidateLog.slice(0, 4000)}</pre>
              </>
            )}
          </div>
        )}

        {showDiff && diffText && (
          <div className="diff-view" style={{ marginTop: 8 }}>
            {renderDiff(diffText)}
          </div>
        )}
      </div>
    </section>
  );
}
