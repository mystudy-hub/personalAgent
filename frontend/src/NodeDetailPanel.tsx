import React, { useEffect, useMemo, useState } from "react";
import TestEvidence from "./TestEvidence";
import ElapsedTime from "./ElapsedTime";
import { ApiClient, ApprovalRecord, TaskEvent, TaskNodeState, TaskSummary, TestSummary } from "./api";
import { DiffViewer, EvidenceLogViewer, ExpiryLabel, formatUsage } from "./DiffViewer";
import { formatExecutionTarget, formatRuntimeName } from "./ExecutionTargetSelect";
import { HUMAN_APPROVAL_NODE_ID } from "./OrchestrationGraph";
import { GitFollowupBox, artifactKindLabel, outcomeLabel, roleDisplayLabel, statusLabel, verdictLabel } from "./uiLabels";

interface Props {
  client: ApiClient | null;
  taskSummary: TaskSummary | null;
  selectedNodeId: string;
  taskEvents: TaskEvent[];
  approvalDetails: ApprovalRecord | null;
  approvalLoading: boolean;
  approvalError: string;
  approvalBusy: "approve" | "return" | "reject" | null;
  onLoadApproval: (approvalId: string) => void;
  approvalComment: string;
  setApprovalComment: (comment: string) => void;
  onDecision: (approval: ApprovalRecord, decision: "approve" | "return" | "reject") => Promise<void>;
  onJumpToApprovalsTab: (approvalId: string) => void;
  onClose?: () => void;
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

function modeText(mode?: string | null): string {
  if (mode === "lock") return "锁定";
  if (mode === "prefer") return "优先";
  return "自动";
}

export function renderArtifactSummary(payload: Record<string, unknown>) {
  const kind = typeof payload.kind === "string" ? payload.kind : "artifact";
  const usageText = formatUsage(payload.usage as Record<string, number> | undefined);

  if (kind === "findings") {
    const coverage = payload.coverage as {
      partial: boolean; total: number; read_files: string[]; unread_modules: string[];
      indexed?: number; unparsed?: string[]; call_sites?: Array<[string, number, string, string, number]>;
      unread_files: string[]; truncated: string[]; rounds?: number; dependencies?: string[][];
    } | undefined;
    const findings = (payload.findings ?? []) as Array<{finding: string; sources: string[]}>;
    const sourceFile = typeof payload.source_file === "string" ? payload.source_file : "";
    const finding = typeof payload.finding === "string" ? payload.finding : "";
    return (
      <div className="artifact-summary-box">
        <div className="row row-between mb-xs">
          <strong>调研结论</strong>
          <span className="badge active">{artifactKindLabel(kind)}</span>
        </div>
        {sourceFile && (
          <div className="muted mono mb-xs">
            目标文件：{sourceFile}
          </div>
        )}
        <div className="artifact-text">{finding || "（无摘要文本）"}</div>
        {findings.map((item, i) => (
          <p className="artifact-text" key={i}>{item.finding}<br /><code>{item.sources.join(" · ")}</code></p>
        ))}
        {coverage && (
          <details open={coverage.partial}>
            <summary>{coverage.partial ? "部分覆盖" : "完整覆盖"} · 已读 {coverage.read_files.length}/{coverage.total} 个文件</summary>
            <div className="mono">已读 {coverage.read_files.join("、")}</div>
            {!!coverage.rounds && <div>实际调研 {coverage.rounds} 轮</div>}
            {coverage.indexed != null && <div>本地索引 {coverage.indexed} 个文件，模型读取 {coverage.read_files.length} 个文件</div>}
            {!!coverage.unparsed?.length && <div>未解析 {coverage.unparsed.join("、")}</div>}
            {!!coverage.call_sites?.length && <details><summary>Python 静态调用线索（{coverage.call_sites.length}）</summary>
              {coverage.call_sites.map(([src, line, dest, name, targetLine], i) =>
                <div key={i} className="mono">{src} 第 {line} 行 → {name} · {dest} 第 {targetLine} 行</div>)}
            </details>}
            {!!coverage.dependencies?.length && <details><summary>导入与相关测试（{coverage.dependencies.length}）</summary>
              {coverage.dependencies.map(([from, to], i) => <div key={i} className="mono">{from} → {to}</div>)}
            </details>}
            {!!coverage.truncated.length && <div>仅片段 {coverage.truncated.join("、")}</div>}
            {!!coverage.unread_modules.length && <div>含未读文件的模块 {coverage.unread_modules.join("、")}</div>}
            {!!coverage.unread_files.length && <div className="mono">未读（最多显示 50 项） {coverage.unread_files.join("、")}</div>}
          </details>
        )}
      </div>
    );
  }

  if (kind === "review") {
    const checks = (payload.checks ?? []) as Array<{ id: string; status: string; evidence: string }>;
    const verdict = typeof payload.verdict === "string" ? payload.verdict : "";
    const reason = typeof payload.reason === "string" ? payload.reason : "";
    const candidateId = typeof payload.candidate_id === "string" ? payload.candidate_id : "";
    const defects = Array.isArray(payload.defects)
      ? (payload.defects as Array<{ id?: string; severity?: string; file?: string; summary?: string; fix_hint?: string }>)
      : [];
    return (
      <div className="artifact-summary-box">
        <div className="row row-between mb-xs">
          <strong>独立审查结论</strong>
          {verdict && (
            <span className={`badge ${verdict === "pass" ? "SUCCEEDED" : "BLOCKED"}`}>
              {verdictLabel(verdict)}
            </span>
          )}
        </div>
        {candidateId && (
          <div className="muted mono mb-xs">
            审查候选：{candidateId.slice(0, 12)}
          </div>
        )}
        <div className="artifact-text">{reason || "（无审查意见）"}</div>
        {checks.map((check) => (
          <div key={check.id} className="mt-xs">
            <strong>{check.id} · {check.status === "pass" && check.evidence.trim() ? "已验证" : "未通过或待验证"}</strong>
            <div className="muted">{check.evidence || "缺少证据"}</div>
          </div>
        ))}
        {defects.length > 0 && (
          <ul className="defect-list mt-xs">
            {defects.map((d, idx) => (
              <li key={d.id || idx}>
                <span className="pill" style={{ fontSize: 10.5, marginRight: 6 }}>{d.severity || "major"}</span>
                {d.file && <span className="mono" style={{ marginRight: 6 }}>{d.file}</span>}
                <span>{d.summary}</span>
                {d.fix_hint && <span className="muted"> · 建议：{d.fix_hint}</span>}
              </li>
            ))}
          </ul>
        )}
      </div>
    );
  }

  if (kind === "partial_git_candidate") {
    const candidate = typeof payload.candidate === "string" ? payload.candidate : "";
    const base = typeof payload.base === "string" ? payload.base : "";
    const executor = typeof payload.executor === "string" ? payload.executor : "";
    const diffDigest = typeof payload.diff_digest === "string" ? payload.diff_digest : "";
    return (
      <div className="artifact-summary-box">
        <div className="row row-between mb-xs">
          <strong>并行分支候选提交</strong>
          <span className="badge active">{artifactKindLabel(kind)}</span>
        </div>
        <div className="detail-kv">
          {executor && <div><span className="muted">执行引擎：</span><span className="mono">{executor}</span></div>}
          {base && candidate && (
            <div>
              <span className="muted">提交区间：</span>
              <span className="mono">{base.slice(0, 12)} → {candidate.slice(0, 12)}</span>
            </div>
          )}
          {diffDigest && <div><span className="muted">Diff 摘要：</span><span className="mono">{diffDigest.slice(0, 16)}</span></div>}
          {usageText && <div><span className="muted">用量：</span><span className="mono tabular-nums">{usageText}</span></div>}
        </div>
      </div>
    );
  }

  if (kind === "tested_git_candidate") {
    const candidate = typeof payload.candidate === "string" ? payload.candidate : "";
    const executor = typeof payload.executor === "string" ? payload.executor : "";
    const command = typeof payload.command === "string" ? payload.command : "";
    const tests = payload.test_summary as TestSummary | undefined;
    const baseExit = payload.baseline_exit;
    const candExit = payload.candidate_exit;
    const passed = candExit === 0 && (payload.candidate_status ?? "exited") === "exited";
    const regRuntime = typeof payload.regression_runtime === "string" ? payload.regression_runtime : "";
    const diffDigest = typeof payload.diff_digest === "string" ? payload.diff_digest : "";
    return (
      <div className="artifact-summary-box">
        <div className="row row-between mb-xs">
          <strong>Git 候选验证结果</strong>
          <span className={passed ? "badge SUCCEEDED" : "badge BLOCKED"}>
            {passed ? "候选命令通过" : "候选验证未通过"}
          </span>
        </div>
        <TestEvidence command={command} summary={tests} />
        <div className="detail-kv">
          {candidate && <div><span className="muted">候选提交：</span><span className="mono">{candidate.slice(0, 12)}</span></div>}
          {executor && <div><span className="muted">执行目标：</span><span className="mono">{formatExecutionTarget(executor, typeof payload.executor_runtime === "string" ? payload.executor_runtime : undefined, typeof payload.executor_cli === "string" ? payload.executor_cli : undefined)}</span></div>}
          <div>
            <span className="muted">宿主测试{regRuntime ? `（${formatRuntimeName(regRuntime)}）` : ""}：</span>
            <span className="mono tabular-nums">
              基线 exit={baseExit !== undefined ? String(baseExit) : "-"} → 候选 exit={candExit !== undefined ? String(candExit) : "-"}
            </span>
          </div>
          {command && <div><span className="muted">测试命令：</span><span className="mono">{command}</span></div>}
          {diffDigest && <div><span className="muted">Diff 摘要：</span><span className="mono">{diffDigest.slice(0, 16)}</span></div>}
          {usageText && <div><span className="muted">用量：</span><span className="mono tabular-nums">{usageText}</span></div>}
        </div>
      </div>
    );
  }

  const text =
    (typeof payload.finding === "string" && payload.finding)
    || (typeof payload.summary === "string" && payload.summary)
    || (typeof payload.reason === "string" && payload.reason)
    || (typeof payload.change === "string" && payload.change)
    || "";
  const sourceFile = typeof payload.source_file === "string" ? payload.source_file : "";

  return (
    <div className="artifact-summary-box">
      <div className="row row-between mb-xs">
        <strong>节点产物摘要</strong>
        <span className="badge">{artifactKindLabel(kind)}</span>
      </div>
      {sourceFile && (
        <div className="muted mono mb-xs">
          目标文件：{sourceFile}
        </div>
      )}
      {text ? (
        <div className="artifact-text">{text}</div>
      ) : (
        <div className="muted">可展开下方原始产物 JSON 查看完整字段。</div>
      )}
      {usageText && (
        <div className="muted mono tabular-nums mt-xs">
          用量：{usageText}
        </div>
      )}
    </div>
  );
}

export default function NodeDetailPanel({
  client,
  taskSummary,
  selectedNodeId,
  taskEvents,
  approvalDetails,
  approvalLoading,
  approvalError,
  approvalBusy,
  onLoadApproval,
  approvalComment,
  setApprovalComment,
  onDecision,
  onJumpToApprovalsTab,
  onClose,
}: Props) {
  const [showEvents, setShowEvents] = useState(false);
  const [showLogs, setShowLogs] = useState(false);
  const [showDiff, setShowDiff] = useState(false);
  const [showRawArtifact, setShowRawArtifact] = useState(false);
  const [artifactCache, setArtifactCache] = useState<Record<string, TaskSummary["artifacts"][number]>>({});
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
    setArtifactError("");
    setShowRawArtifact(false);
    setShowDiff(false);
    setShowLogs(false);
    setShowEvents(false);
  }, [selectedNodeId]);

  const canHaveEvidence = nodeArtifact?.payload?.kind === "tested_git_candidate";
  const evidenceVisible = canHaveEvidence && (showLogs || showDiff);
  const loadedArtifact = artifactId ? artifactCache[artifactId] ?? null : null;

  useEffect(() => {
    if (!client || !taskId || !artifactId || !evidenceVisible || loadedArtifact) return;
    const request = new AbortController();
    setArtifactError("");
    void client.getTaskArtifact(taskId, artifactId, request.signal).then((artifact) => {
      if (!request.signal.aborted) {
        setArtifactCache((prev) => ({ ...prev, [artifact.attempt_id]: artifact }));
      }
    }).catch((error) => {
      if (!request.signal.aborted) setArtifactError(String(error));
    });
    return () => request.abort();
  }, [client, taskId, artifactId, evidenceVisible, loadedArtifact]);

  const artifactPayload = loadedArtifact?.payload;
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
        <div className="row row-between mb-sm">
          <h2 className="panel-heading">节点检视</h2>
          {onClose && (
            <button type="button" className="btn sm" onClick={onClose}>
              收起
            </button>
          )}
        </div>
        <p className="muted">选择任务及中间编排图节点，查看执行路由、绑定产物与实际尝试。</p>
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
    const reviewInfo = activeApproval?.evidence.review ?? latestDelivery?.evidence.review;
    const usageText = activeApproval ? formatUsage(activeApproval.evidence.usage) : null;
    const canReturn = Boolean(approvalComment.trim());

    return (
      <section className="card detail-panel">
        <div className="row row-between mb-sm">
          <h2 className="panel-heading">人工审批与最终候选</h2>
          <div className="row row-tight">
            <span className={`badge ${taskSummary.status}`}>{statusLabel(taskSummary.status)}</span>
            {onClose && (
              <button type="button" className="btn sm" onClick={onClose}>
                收起
              </button>
            )}
          </div>
        </div>

        {latestDelivery ? (
          <div className="detail-kv">
            <div><span className="muted">交付分支：</span><span className="mono">{latestDelivery.target}</span></div>
            <div><span className="muted">候选提交：</span><span className="mono">{latestDelivery.candidate.slice(0, 12)}</span></div>
            <div>
              <span className="muted">执行链路：</span>
              <span className="mono">
                {latestDelivery.evidence.coding_executor || "-"} / {latestDelivery.evidence.review_executor || "-"}
              </span>
            </div>
            <div>
              <span className="muted">宿主测试：</span>
              <span className="mono tabular-nums">
                基线 exit={latestDelivery.evidence.baseline_exit ?? "-"} → 候选 exit={latestDelivery.evidence.candidate_exit ?? "-"}
              </span>
            </div>
            {latestDelivery.evidence.sources && latestDelivery.evidence.sources.length > 0 && (
              <div>
                <span className="muted">汇聚来源：</span>
                {latestDelivery.evidence.sources.map((s) => `${s.node_id}(${s.executor})`).join(" + ")}
              </div>
            )}
            {activeApproval && activeApproval.expires_at !== undefined && activeApproval.expires_at !== null && (
              <div>
                <span className="muted">审批有效期：</span>
                <ExpiryLabel
                  expiresAt={activeApproval.expires_at}
                  pending={latestDelivery.decision === null}
                />
              </div>
            )}
            {usageText && (
              <div><span className="muted">用量统计：</span><span className="mono tabular-nums">{usageText}</span></div>
            )}
            {latestDelivery.receipt && (
              <div><span className="muted">交付回执：</span><span className="mono">{latestDelivery.receipt}</span></div>
            )}
          </div>
        ) : (
          <p className="muted">最终候选尚未签发审批记录，等待上游编码与审查完成。</p>
        )}

        {latestDelivery?.receipt && (
          <div className="detail-section">
            <GitFollowupBox
              target={latestDelivery.target}
              baseRef={activeApproval?.base_ref}
              baseCommit={latestDelivery.base}
            />
          </div>
        )}

        {(activeApproval?.evidence ?? latestDelivery?.evidence)?.retest_before_delivery &&
          <div className="warn-banner">批准后将对交付提交再运行全部验证命令，通过后才创建分支。</div>}
        {reviewInfo && (reviewInfo.verdict || reviewInfo.reason) && (
          <div className="detail-section">
            <div className="artifact-summary-box">
              <div className="row row-between mb-xs">
                <strong>独立审查结论</strong>
                {reviewInfo.verdict && (
                  <span className={`badge ${reviewInfo.verdict === "pass" ? "SUCCEEDED" : "BLOCKED"}`}>
                    {verdictLabel(reviewInfo.verdict)}
                  </span>
                )}
              </div>
              {reviewInfo.reason && <div className="artifact-text">{reviewInfo.reason}</div>}
            </div>
          </div>
        )}

        {approvalLoading && !activeApproval && (
          <div className="detail-section">
            <p className="muted mb-0">正在自动加载审批证据与决策表单…</p>
          </div>
        )}

        {approvalError && (
          <div className="detail-section">
            <div className="error-banner mb-xs">
              审批证据加载失败：{approvalError}
            </div>
            {latestDelivery && (
              <button
                type="button"
                className="btn sm"
                onClick={() => onLoadApproval(latestDelivery.id)}
              >
                重试加载审批证据
              </button>
            )}
          </div>
        )}

        {activeApproval && activeApproval.decision === null && latestDelivery?.decision === null
          && taskSummary.status === "WAITING_APPROVAL" && (
          <div className="detail-section">
            <div className="field">
              <label htmlFor="node-approval-comment">审批意见（退回修改时必填）</label>
              <input
                id="node-approval-comment"
                placeholder="输入批准、退回或拒绝说明..."
                value={approvalComment}
                disabled={approvalBusy !== null}
                onChange={(e) => setApprovalComment(e.target.value)}
              />
            </div>
            <div className="row row-tight">
              <button
                className="btn ok sm"
                type="button"
                disabled={approvalBusy !== null}
                onClick={() => void onDecision(activeApproval, "approve")}
              >
                {approvalBusy === "approve" ? "提交中..." : "批准并创建分支"}
              </button>
              <button
                className="btn sm"
                type="button"
                disabled={approvalBusy !== null || !canReturn}
                title={!canReturn ? "请先填写退回意见" : undefined}
                onClick={() => void onDecision(activeApproval, "return")}
              >
                {approvalBusy === "return" ? "提交中..." : "退回修改"}
              </button>
              <button
                className="btn danger sm"
                type="button"
                disabled={approvalBusy !== null}
                onClick={() => void onDecision(activeApproval, "reject")}
              >
                {approvalBusy === "reject" ? "提交中..." : "拒绝交付"}
              </button>
            </div>
          </div>
        )}

        {latestDelivery && (
          <div className="detail-section">
            <div className="row row-tight">
              {latestDelivery.decision === null && !activeApproval && !approvalLoading && (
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
            {evidenceNotice}
            {showDiff && (
              <div className="mt-sm">
                <DiffViewer
                  diffText={diffText}
                  title={`最终候选 Diff · ${latestDelivery.target}`}
                  emptyText="暂无 Diff 文本"
                  compactMaxHeight={300}
                />
              </div>
            )}
            {showLogs && (baselineLog || candidateLog) && (
              <EvidenceLogViewer
                baselineLog={baselineLog}
                candidateLog={candidateLog}
                title={`宿主回归测试日志 · ${latestDelivery.target}`}
              />
            )}
          </div>
        )}
      </section>
    );
  }

  if (!selectedNode) {
    return (
      <section className="card detail-panel">
        <div className="row row-between mb-sm">
          <h2 className="panel-heading">节点检视</h2>
          {onClose && (
            <button type="button" className="btn sm" onClick={onClose}>
              收起
            </button>
          )}
        </div>
        <p className="muted">点击中间编排图中的任意节点查看配置、依赖产物与实际尝试。</p>
      </section>
    );
  }

  const exec = selectedNode.execution;
  const handoff = exec?.handoff;
  const payload = artifactPayload ?? nodeArtifact?.payload ?? {};
  const hasArtifactPayload = Boolean(nodeArtifact);
  const diffText = typeof payload.diff === "string" ? payload.diff : "";
  const baselineLog = showLogs ? decodeLogPayload(payload.baseline_log) : "";
  const candidateLog = showLogs ? decodeLogPayload(payload.candidate_log) : "";
  const upstreamList = handoff?.upstream_artifacts ?? [];
  const revision = handoff?.prior_revision ?? (selectedNode.status !== "SUCCEEDED" ? taskSummary.latest_revision : null);

  const showNodeWaitingReason = Boolean(
    selectedNode.waiting_reason
    && selectedNode.waiting_reason.trim() !== (taskSummary.blocked_reason ?? "").trim(),
  );

  return (
    <section className="card detail-panel">
      <div className="row row-between mb-sm">
        <div className="min-w-0">
          <h2 className="mono panel-heading truncate">{selectedNode.node_id}</h2>
          <div className="muted">
            {roleDisplayLabel(selectedNode.role)}
            {selectedNode.merge_candidates ? "（宿主汇聚）" : ""}
            {showNodeWaitingReason ? ` · ${selectedNode.waiting_reason}` : ""}
          </div>
        </div>
        <div className="row row-tight">
          <span className={`badge ${selectedNode.status}`}>{statusLabel(selectedNode.status)}</span>
          {onClose && (
            <button type="button" className="btn sm" onClick={onClose}>
              收起
            </button>
          )}
        </div>
      </div>

      <div className="detail-section">
        <h3>执行目标与模型映射</h3>
        <div className="detail-kv">
          <div>
            <span className="muted">调度模式：</span>
            {modeText(exec?.engine_mode ?? selectedNode.engine_mode)}
          </div>
          <div>
            <span className="muted">计划环境 / CLI：</span>
            <span className="mono">
              {selectedNode.merge_candidates
                ? "宿主合并"
                : formatExecutionTarget(
                    exec?.planned_engine ?? selectedNode.preferred_engine,
                    exec?.planned_runtime,
                    exec?.planned_cli,
                  )}
            </span>
            {" · "}
            <span className="muted">实际环境 / CLI：</span>
            <span className="mono">
              {exec?.actual_engine
                ? formatExecutionTarget(exec.actual_engine, exec.actual_runtime, exec.actual_cli)
                : "-"}
            </span>
          </div>
          {(exec?.regression_runtime || (hasArtifactPayload && typeof payload.regression_runtime === "string")) && (
            <div>
              <span className="muted">回归环境：</span>
              <span className="mono">
                {formatRuntimeName(exec?.regression_runtime ?? (payload.regression_runtime as string))}
              </span>
            </div>
          )}
          <div>
            <span className="muted">模型映射：</span>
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

      {hasArtifactPayload && (
        <div className="detail-section">
          <h3>本节点产出</h3>
          {renderArtifactSummary(payload)}
          <div className="row row-tight mt-xs">
            <button
              type="button"
              className="btn sm"
              onClick={() => setShowRawArtifact((v) => !v)}
            >
              {showRawArtifact ? "收起原始产物 JSON" : "查看原始产物 JSON"}
            </button>
          </div>
          {showRawArtifact && (
            <div className="detail-log-box mt-xs">
              <pre className="mono">{JSON.stringify(payload, null, 2)}</pre>
            </div>
          )}
        </div>
      )}

      <div className="detail-section">
        <h3>依赖与绑定产物交接</h3>
        {upstreamList.length > 0 ? (
          upstreamList.map((item) => (
            <div key={item.attempt_id} className="timeline-row">
              <strong className="mono">{item.node_id}</strong>
              <span className="muted mono"> · #{item.attempt_id.slice(0, 8)} · {artifactKindLabel(item.kind)}</span>
              {item.executor && <span className="muted"> · {item.executor}</span>}
              <div className="muted mono mt-2xs">{item.summary}</div>
            </div>
          ))
        ) : Object.keys(selectedNode.input_attempts).length > 0 ? (
          Object.entries(selectedNode.input_attempts).map(([dep, aid]) => (
            <div key={dep} className="muted mono">
              {dep} ← #{aid.slice(0, 8)}
            </div>
          ))
        ) : (
          <div className="muted">无上游绑定产物</div>
        )}
        {taskSummary.failure_diagnosis && (selectedNode.status === "BLOCKED" || selectedNode.status === "FAILED") && (
          <div className="error-banner mt-sm mb-0">
            <div className="row row-between mb-2xs">
              <strong>分层故障归因</strong>
              <span className="pill">{taskSummary.failure_diagnosis.label}</span>
            </div>
            <div>{taskSummary.failure_diagnosis.reason}</div>
            <div className="muted mt-2xs">排查建议：{taskSummary.failure_diagnosis.hint}</div>
          </div>
        )}
        {revision && (
          <div className="error-banner mt-sm mb-0">
            <div><strong>退回续作上下文（{revision.source}）：</strong>{revision.reason}</div>
            {revision.defects && revision.defects.length > 0 && (
              <ul className="defect-list mt-2xs">
                {revision.defects.map((d, idx) => (
                  <li key={d.id || idx}>
                    <span className="pill" style={{ fontSize: 10.5, marginRight: 6 }}>{d.severity}</span>
                    {d.file && <span className="mono" style={{ marginRight: 6 }}>{d.file}</span>}
                    <span>{d.summary}</span>
                    {d.fix_hint && <span className="muted"> · 建议：{d.fix_hint}</span>}
                  </li>
                ))}
              </ul>
            )}
            {revision.missing_evidence.length > 0 && (
              <div className="muted mt-2xs">
                需补证据：{revision.missing_evidence.join("；")}
              </div>
            )}
            {revision.rerun_nodes.length > 0 && (
              <div className="muted mono mt-2xs">
                需重跑节点：{revision.rerun_nodes.join(", ")}
              </div>
            )}
            {revision.preserved_nodes && revision.preserved_nodes.length > 0 && (
              <div className="muted mono mt-2xs">
                局部复用完好分支：{revision.preserved_nodes.join(", ")}
              </div>
            )}
          </div>
        )}
      </div>

      <div className="detail-section">
        <h3 className="tabular-nums">实际尝试记录（{selectedNode.attempts?.length ?? 0} 次）</h3>
        {selectedNode.attempts && selectedNode.attempts.length > 0 ? (
          selectedNode.attempts.map((att, idx) => (
            <div key={att.attempt_id} className="timeline-row">
              <div className="row row-between">
                <span className="mono">
                  #{idx + 1} {att.attempt_id.slice(0, 8)}
                  {att.execution?.actual_engine
                    ? ` · ${formatExecutionTarget(att.execution.actual_engine, att.execution.actual_runtime, att.execution.actual_cli)}`
                    : ""}
                </span>
                <span className="muted mono tabular-nums">
                  {outcomeLabel(att.outcome)} · <ElapsedTime sample={att} running={att.finished_at === null && att.outcome === null} compact />
                </span>
              </div>
            </div>
          ))
        ) : (
          <div className="muted">尚未被 Worker 领取</div>
        )}
      </div>

      <div className="detail-section">
        <div className="row row-tight">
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
          <div className="timeline mt-sm">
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

        {showLogs && (baselineLog || candidateLog) && (
          <EvidenceLogViewer
            baselineLog={baselineLog}
            candidateLog={candidateLog}
            title={`宿主测试日志 · ${selectedNode.node_id}`}
          />
        )}

        {showDiff && diffText && (
          <div className="mt-sm">
            <DiffViewer
              diffText={diffText}
              title={`节点 Diff · ${selectedNode.node_id}`}
              compactMaxHeight={300}
            />
          </div>
        )}
      </div>
    </section>
  );
}
