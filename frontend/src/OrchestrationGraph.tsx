import React, { useLayoutEffect, useMemo, useRef, useState } from "react";
import {
  PlanNode,
  PreflightIssue,
  PreflightNodeRoute,
  TaskNodeState,
} from "./api";

export const HUMAN_APPROVAL_NODE_ID = "__human_approval__";

export interface GraphNodeItem {
  id: string;
  role: string;
  dependsOn: string[];
  status: string;
  mergeCandidates: boolean;
  engineMode?: string | null;
  plannedEngine?: string | null;
  actualEngine?: string | null;
  modelLabel?: string | null;
  effortHint?: string | null;
  fallbackReason?: string | null;
  targetFiles: string[];
  waitingReason?: string | null;
  elapsedSeconds?: number | null;
  isApprovalNode?: boolean;
}

interface Props {
  items: GraphNodeItem[];
  selectedNodeId: string;
  onSelectNode: (nodeId: string) => void;
  issues?: PreflightIssue[];
  warnings?: PreflightIssue[];
}

interface EdgePath {
  key: string;
  from: string;
  to: string;
  d: string;
  tone: "error" | "warn" | "ok" | "idle";
}

function roleLabel(item: GraphNodeItem): string {
  if (item.isApprovalNode) return "人工审批";
  if (item.mergeCandidates) return "宿主汇聚";
  if (item.role === "Research") return "调研";
  if (item.role === "Coding") return "编码";
  if (item.role === "Review") return "独立审查";
  return item.role;
}

function modeBadgeText(mode?: string | null): string {
  if (mode === "lock") return "锁定";
  if (mode === "prefer") return "优先";
  if (mode === "auto") return "自动";
  return "";
}

export function buildGraphItemsFromTask(
  taskStatus: string,
  nodes: TaskNodeState[] | undefined,
  planNodes: PlanNode[] | undefined,
  hasCoding: boolean,
  approvalDecision: string | null | undefined,
  approvalReceipt: string | null | undefined,
): GraphNodeItem[] {
  const planById = new Map<string, PlanNode>((planNodes ?? []).map((n) => [n.id, n]));
  const items: GraphNodeItem[] = (nodes ?? []).map((node) => {
    const p = planById.get(node.node_id);
    const exec = node.execution;
    const latestAttempt = node.attempts && node.attempts.length > 0
      ? node.attempts[node.attempts.length - 1]
      : undefined;
    const isMerge = Boolean(node.merge_candidates ?? p?.merge_candidates);
    const effort = node.effort ?? p?.effort;
    const mode = exec?.engine_mode ?? node.engine_mode ?? p?.engine_mode ?? (p?.preferred_engine ? "prefer" : "auto");
    const planned = exec?.planned_engine ?? (isMerge ? "host_merge" : (node.preferred_engine ?? p?.preferred_engine ?? "auto"));
    return {
      id: node.node_id,
      role: node.role,
      dependsOn: node.depends_on ?? p?.depends_on ?? [],
      status: node.status,
      mergeCandidates: isMerge,
      engineMode: mode,
      plannedEngine: planned,
      actualEngine: exec?.actual_engine ?? null,
      modelLabel: exec?.model_label ?? (isMerge ? "宿主合并" : node.role === "Research" ? "宿主模型/模拟" : "继承 CLI 模型"),
      effortHint: exec?.effort_hint ?? (effort ? `${effort} (prompt hint)` : null),
      fallbackReason: exec?.fallback_reason ?? null,
      targetFiles: node.target_files ?? p?.target_files ?? [],
      waitingReason: node.waiting_reason ?? null,
      elapsedSeconds: latestAttempt?.elapsed_seconds ?? null,
    };
  });

  if (items.length > 0 && hasCoding) {
    const reviews = items.filter((item) => item.role.toLowerCase() === "review");
    const sources = reviews.length > 0
      ? reviews.map((r) => r.id)
      : [items[items.length - 1].id];
    const approvalStatus = taskStatus === "SUCCEEDED" || approvalDecision === "approve"
      ? (approvalReceipt ? "SUCCEEDED" : "RUNNING")
      : taskStatus === "WAITING_APPROVAL"
        ? "WAITING_APPROVAL"
        : taskStatus === "CANCELLED" || approvalDecision === "reject"
          ? "CANCELLED"
          : taskStatus === "BLOCKED"
            ? "BLOCKED"
            : "PENDING";
    items.push({
      id: HUMAN_APPROVAL_NODE_ID,
      role: "Approval",
      dependsOn: sources,
      status: approvalStatus,
      mergeCandidates: false,
      plannedEngine: "human_operator",
      actualEngine: approvalDecision ? "human_operator" : null,
      modelLabel: approvalReceipt ? `分支已交付 ${approvalReceipt.slice(0, 8)}` : "待确认最终候选",
      targetFiles: [],
      waitingReason: taskStatus === "WAITING_APPROVAL" ? "待人工审批" : null,
      isApprovalNode: true,
    });
  }
  return items;
}

export function buildGraphItemsFromPlan(
  planNodes: PlanNode[],
  nodeRoutes?: PreflightNodeRoute[],
  showApprovalNode = true,
): GraphNodeItem[] {
  const routeMap = new Map((nodeRoutes ?? []).map((r) => [r.node_id, r]));
  const items: GraphNodeItem[] = planNodes.map((node) => {
    const route = routeMap.get(node.id);
    const isMerge = Boolean(node.merge_candidates);
    const mode = route?.engine_mode ?? node.engine_mode ?? (node.preferred_engine ? "prefer" : "auto");
    return {
      id: node.id,
      role: node.role,
      dependsOn: node.depends_on ?? [],
      status: "READY",
      mergeCandidates: isMerge,
      engineMode: mode,
      plannedEngine: route?.planned_engine ?? (isMerge ? "host_merge" : (node.preferred_engine ?? "默认路由")),
      actualEngine: null,
      modelLabel: route?.model_label ?? (isMerge ? "宿主合并" : node.role === "Research" ? "宿主模型/模拟" : "继承 CLI 模型"),
      effortHint: route?.effort_hint ?? (node.effort ? `${node.effort} (prompt hint)` : null),
      targetFiles: route?.target_files ?? node.target_files ?? [],
    };
  });
  const hasCoding = items.some((item) => item.role === "Coding");
  if (showApprovalNode && hasCoding && items.length > 0) {
    const reviews = items.filter((item) => item.role === "Review");
    const sources = reviews.length > 0
      ? reviews.map((r) => r.id)
      : [items[items.length - 1].id];
    items.push({
      id: HUMAN_APPROVAL_NODE_ID,
      role: "Approval",
      dependsOn: sources,
      status: "PENDING",
      mergeCandidates: false,
      plannedEngine: "human_operator",
      modelLabel: "创建 pa/<task_id> 本地分支",
      targetFiles: [],
      isApprovalNode: true,
    });
  }
  return items;
}

export default function OrchestrationGraph({
  items,
  selectedNodeId,
  onSelectNode,
  issues = [],
  warnings = [],
}: Props) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const columnsRef = useRef<HTMLDivElement | null>(null);
  const nodeRefs = useRef<Record<string, HTMLButtonElement | null>>({});
  const [edges, setEdges] = useState<EdgePath[]>([]);
  const [svgSize, setSvgSize] = useState<{ width: number; height: number }>({ width: 0, height: 0 });

  const { columns, itemMap, errorNodeIds, warnNodeIds, errorEdges, warnEdges } = useMemo(() => {
    const map = new Map<string, GraphNodeItem>(items.map((item) => [item.id, item]));
    const depthCache = new Map<string, number>();

    const computeDepth = (id: string, visiting: Set<string>): number => {
      const cached = depthCache.get(id);
      if (cached !== undefined) return cached;
      if (visiting.has(id)) return 0;
      visiting.add(id);
      const item = map.get(id);
      let maxParent = -1;
      if (item) {
        for (const dep of item.dependsOn) {
          if (map.has(dep)) {
            maxParent = Math.max(maxParent, computeDepth(dep, visiting));
          }
        }
      }
      visiting.delete(id);
      const depth = maxParent + 1;
      depthCache.set(id, depth);
      return depth;
    };

    for (const item of items) {
      computeDepth(item.id, new Set());
    }

    const colsMap = new Map<number, GraphNodeItem[]>();
    for (const item of items) {
      const d = depthCache.get(item.id) ?? 0;
      const bucket = colsMap.get(d) ?? [];
      bucket.push(item);
      colsMap.set(d, bucket);
    }
    const sortedCols = Array.from(colsMap.entries())
      .sort((a, b) => a[0] - b[0])
      .map(([stage, nodes]) => ({ stage, nodes }));

    const errNodes = new Set<string>();
    const wrnNodes = new Set<string>();
    const errEdges = new Set<string>();
    const wrnEdges = new Set<string>();
    for (const issue of issues) {
      for (const nid of issue.node_ids) errNodes.add(nid);
      for (const edge of issue.edges) errEdges.add(`${edge.from}->${edge.to}`);
    }
    for (const warn of warnings) {
      for (const nid of warn.node_ids) wrnNodes.add(nid);
      for (const edge of warn.edges) wrnEdges.add(`${edge.from}->${edge.to}`);
    }

    return {
      columns: sortedCols,
      itemMap: map,
      errorNodeIds: errNodes,
      warnNodeIds: wrnNodes,
      errorEdges: errEdges,
      warnEdges: wrnEdges,
    };
  }, [items, issues, warnings]);

  const graphSignature = useMemo(
    () =>
      items.map((i) => `${i.id}:${i.status}:${i.dependsOn.join(",")}`).join("|")
      + `||E:${Array.from(errorEdges).join(",")}|W:${Array.from(warnEdges).join(",")}`,
    [items, errorEdges, warnEdges],
  );

  useLayoutEffect(() => {
    let rafId = 0;
    const computeEdges = () => {
      const root = containerRef.current;
      const cols = columnsRef.current;
      if (!root) return;
      const rootRect = root.getBoundingClientRect();
      const next: EdgePath[] = [];

      for (const item of items) {
        const toEl = nodeRefs.current[item.id];
        if (!toEl) continue;
        const toRect = toEl.getBoundingClientRect();
        const x2 = Math.round(toRect.left - rootRect.left + root.scrollLeft);
        const y2 = Math.round(toRect.top - rootRect.top + root.scrollTop + toRect.height / 2);

        for (const dep of item.dependsOn) {
          const fromEl = nodeRefs.current[dep];
          if (!fromEl) continue;
          const fromRect = fromEl.getBoundingClientRect();
          const x1 = Math.round(fromRect.right - rootRect.left + root.scrollLeft);
          const y1 = Math.round(fromRect.top - rootRect.top + root.scrollTop + fromRect.height / 2);
          const dx = Math.max(24, Math.round(Math.abs(x2 - x1) * 0.5));
          const d = `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;
          const edgeKey = `${dep}->${item.id}`;
          const fromItem = itemMap.get(dep);
          const tone: EdgePath["tone"] = errorEdges.has(edgeKey)
            ? "error"
            : warnEdges.has(edgeKey)
              ? "warn"
              : fromItem?.status === "SUCCEEDED"
                ? "ok"
                : "idle";
          next.push({ key: edgeKey, from: dep, to: item.id, d, tone });
        }
      }

      setEdges((prev) => {
        if (
          prev.length === next.length
          && prev.every((p, idx) => p.key === next[idx].key && p.d === next[idx].d && p.tone === next[idx].tone)
        ) {
          return prev;
        }
        return next;
      });
      const targetW = Math.max(cols ? cols.scrollWidth : 0, root.clientWidth);
      const targetH = Math.max(cols ? cols.scrollHeight : 0, root.clientHeight);
      setSvgSize((prev) => (prev.width === targetW && prev.height === targetH ? prev : { width: targetW, height: targetH }));
    };

    computeEdges();
    const observer = new ResizeObserver(() => {
      cancelAnimationFrame(rafId);
      rafId = requestAnimationFrame(computeEdges);
    });
    if (columnsRef.current) observer.observe(columnsRef.current);
    return () => {
      cancelAnimationFrame(rafId);
      observer.disconnect();
    };
  }, [graphSignature]); // eslint-disable-line react-hooks/exhaustive-deps

  if (items.length === 0) {
    return <p className="muted">当前任务暂无可展示的编排节点。</p>;
  }

  return (
    <div className="dag-stage-scroll" ref={containerRef}>
      <svg
        className="dag-svg-overlay"
        aria-hidden="true"
        style={svgSize.width > 0 ? { width: svgSize.width, height: svgSize.height } : undefined}
      >
        {edges.map((edge) => (
          <path
            key={edge.key}
            d={edge.d}
            className={`dag-edge dag-edge-${edge.tone}`}
            fill="none"
          />
        ))}
      </svg>
      <div
        ref={columnsRef}
        className="dag-stage-columns"
        style={{ gridTemplateColumns: `repeat(${columns.length}, minmax(185px, 1fr))` }}
      >
        {columns.map((col, idx) => (
          <div key={col.stage} className="dag-stage-column">
            <div className="dag-stage-title">阶段 {idx + 1}</div>
            <div className="dag-stage-stack">
              {col.nodes.map((item) => {
                const isSelected = item.id === selectedNodeId;
                const hasError = errorNodeIds.has(item.id);
                const hasWarn = !hasError && warnNodeIds.has(item.id);
                const degraded = Boolean(
                  item.actualEngine && item.plannedEngine && item.actualEngine !== item.plannedEngine,
                );
                const displayName = item.isApprovalNode ? "人工审批" : item.id;
                const modeLabel = modeBadgeText(item.engineMode);
                return (
                  <button
                    key={item.id}
                    type="button"
                    ref={(el) => {
                      nodeRefs.current[item.id] = el;
                    }}
                    className={[
                      "dag-stage-card",
                      item.status,
                      isSelected ? "selected" : "",
                      hasError ? "dag-card-error" : "",
                      hasWarn ? "dag-card-warn" : "",
                    ]
                      .filter(Boolean)
                      .join(" ")}
                    onClick={() => onSelectNode(item.id)}
                  >
                    <div className="row" style={{ justifyContent: "space-between", flexWrap: "nowrap" }}>
                      <strong className="mono" style={{ fontSize: 12, textAlign: "left" }}>
                        {displayName}
                      </strong>
                      <span className={`badge ${item.status}`}>{item.status}</span>
                    </div>
                    <div className="row" style={{ justifyContent: "space-between", marginTop: 4 }}>
                      <span className="dag-role-chip">{roleLabel(item)}</span>
                      {modeLabel && <span className="muted mono" style={{ fontSize: 11 }}>{modeLabel}</span>}
                    </div>
                    <div className="muted mono" style={{ marginTop: 5, fontSize: 11, textAlign: "left" }}>
                      {item.actualEngine ? (
                        <>
                          实执={item.actualEngine}
                          {degraded && (
                            <span className="dag-degraded-tag">（原计划 {item.plannedEngine}）</span>
                          )}
                        </>
                      ) : (
                        <>计划={item.plannedEngine || "自动"}</>
                      )}
                    </div>
                    {item.modelLabel && (
                      <div className="muted" style={{ fontSize: 11, textAlign: "left", marginTop: 2 }}>
                        {item.modelLabel}
                        {item.effortHint ? ` · ${item.effortHint}` : ""}
                      </div>
                    )}
                    {item.targetFiles.length > 0 && (
                      <div className="muted mono" style={{ fontSize: 11, textAlign: "left", marginTop: 2 }}>
                        文件({item.targetFiles.length}): {item.targetFiles.slice(0, 2).join(", ")}
                        {item.targetFiles.length > 2 ? "…" : ""}
                      </div>
                    )}
                    {(item.waitingReason || item.elapsedSeconds !== undefined && item.elapsedSeconds !== null) && (
                      <div className="muted" style={{ fontSize: 11, textAlign: "left", marginTop: 3 }}>
                        {item.waitingReason ? item.waitingReason : ""}
                        {item.elapsedSeconds !== undefined && item.elapsedSeconds !== null
                          ? `${item.waitingReason ? " · " : ""}${item.elapsedSeconds.toFixed(1)}s`
                          : ""}
                      </div>
                    )}
                  </button>
                );
              })}
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}
