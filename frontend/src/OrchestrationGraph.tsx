import React, { useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import {
  PlanNode,
  PreflightIssue,
  PreflightNodeRoute,
  TaskNodeState,
  TaskNodeAttempt,
} from "./api";
import ElapsedTime from "./ElapsedTime";
import { formatExecutionTarget } from "./ExecutionTargetSelect";
import { statusLabel } from "./uiLabels";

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
  elapsedSample?: TaskNodeAttempt;
  isApprovalNode?: boolean;
}

interface Props {
  items: GraphNodeItem[];
  selectedNodeId: string;
  onSelectNode: (nodeId: string) => void;
  issues?: PreflightIssue[];
  warnings?: PreflightIssue[];
  reviewRound?: number;
  rerunNodeIds?: string[];
}

interface EdgePath {
  key: string;
  from: string;
  to: string;
  d: string;
  tone: "error" | "warn" | "ok" | "idle" | "revise";
  active?: boolean;
  label?: { x: number; y: number; text: string };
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
      elapsedSample: latestAttempt,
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
      plannedEngine: "人工确认",
      actualEngine: approvalDecision ? "人工确认" : null,
      modelLabel: approvalReceipt ? `已交付 ${approvalReceipt.slice(0, 8)}` : "待确认最终候选",
      targetFiles: [],
      waitingReason: taskStatus === "WAITING_APPROVAL" ? "等待人工审批" : null,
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
      plannedEngine: "人工确认",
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
  reviewRound = 0,
  rerunNodeIds = [],
}: Props) {
  const rawId = useId();
  const markerPrefix = useMemo(() => `dag-${rawId.replace(/[^a-zA-Z0-9_-]/g, "")}`, [rawId]);
  const containerRef = useRef<HTMLDivElement | null>(null);
  const columnsRef = useRef<HTMLDivElement | null>(null);
  const nodeRefs = useRef<Record<string, HTMLButtonElement | null>>({});
  const [edges, setEdges] = useState<EdgePath[]>([]);
  const [svgSize, setSvgSize] = useState<{ width: number; height: number }>({ width: 0, height: 0 });
  const [hoveredNodeId, setHoveredNodeId] = useState<string | null>(null);

  const { columns, itemMap, errorNodeIds, warnNodeIds, errorEdges, warnEdges, revisePairs, rerunSet } = useMemo(() => {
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

    const validRerun = new Set(rerunNodeIds.filter((id) => map.has(id)));
    const revPairs: Array<{ from: string; to: string }> = [];
    if (reviewRound > 0) {
      const reviewNode = [...items].reverse().find((it) => it.role.toLowerCase() === "review");
      if (reviewNode) {
        if (validRerun.size > 0) {
          const rerunNonMergeCoding = items.filter(
            (it) => validRerun.has(it.id) && it.role.toLowerCase() === "coding" && !it.mergeCandidates,
          );
          const targets = rerunNonMergeCoding.length > 0
            ? rerunNonMergeCoding
            : items.filter((it) => validRerun.has(it.id) && it.id !== reviewNode.id);
          for (const target of targets) {
            revPairs.push({ from: reviewNode.id, to: target.id });
          }
        } else {
          const directNonMergeCoding = reviewNode.dependsOn
            .map((dep) => map.get(dep))
            .filter((n): n is GraphNodeItem => Boolean(n && n.role.toLowerCase() === "coding" && !n.mergeCandidates));
          if (directNonMergeCoding.length === 1) {
            revPairs.push({ from: reviewNode.id, to: directNonMergeCoding[0].id });
          }
        }
      }
    }

    return {
      columns: sortedCols,
      itemMap: map,
      errorNodeIds: errNodes,
      warnNodeIds: wrnNodes,
      errorEdges: errEdges,
      warnEdges: wrnEdges,
      revisePairs: revPairs,
      rerunSet: validRerun,
    };
  }, [items, issues, warnings, reviewRound, rerunNodeIds]);

  const hoverHighlight = useMemo(() => {
    if (!hoveredNodeId || !itemMap.has(hoveredNodeId)) return null;
    const relatedNodes = new Set<string>([hoveredNodeId]);
    const relatedEdges = new Set<string>();

    const upQueue = [hoveredNodeId];
    while (upQueue.length > 0) {
      const cur = upQueue.shift()!;
      const node = itemMap.get(cur);
      if (!node) continue;
      for (const dep of node.dependsOn) {
        if (!itemMap.has(dep)) continue;
        relatedEdges.add(`${dep}->${cur}`);
        if (!relatedNodes.has(dep)) {
          relatedNodes.add(dep);
          upQueue.push(dep);
        }
      }
    }

    const childrenMap = new Map<string, string[]>();
    for (const item of items) {
      for (const dep of item.dependsOn) {
        const list = childrenMap.get(dep) ?? [];
        list.push(item.id);
        childrenMap.set(dep, list);
      }
    }
    const downQueue = [hoveredNodeId];
    while (downQueue.length > 0) {
      const cur = downQueue.shift()!;
      for (const child of childrenMap.get(cur) ?? []) {
        relatedEdges.add(`${cur}->${child}`);
        if (!relatedNodes.has(child)) {
          relatedNodes.add(child);
          downQueue.push(child);
        }
      }
    }

    for (const pair of revisePairs) {
      if (relatedNodes.has(pair.from) && relatedNodes.has(pair.to)) {
        relatedEdges.add(`revise:${pair.from}->${pair.to}`);
      }
    }

    return { nodes: relatedNodes, edges: relatedEdges };
  }, [hoveredNodeId, itemMap, items, revisePairs]);

  const graphSignature = useMemo(
    () =>
      items
        .map(
          (i) =>
            `${i.id}:${i.status}:${i.dependsOn.join(",")}:${i.plannedEngine ?? ""}:${i.actualEngine ?? ""}:${i.modelLabel ?? ""}:${i.effortHint ?? ""}:${i.waitingReason ?? ""}:${i.fallbackReason ?? ""}:${i.targetFiles.join(",")}`,
        )
        .join("|")
      + `||E:${Array.from(errorEdges).join(",")}|W:${Array.from(warnEdges).join(",")}|EN:${Array.from(errorNodeIds).join(",")}|WN:${Array.from(warnNodeIds).join(",")}|R:${reviewRound}|RR:${Array.from(rerunSet).join(",")}`,
    [items, errorEdges, warnEdges, errorNodeIds, warnNodeIds, reviewRound, rerunSet],
  );

  useLayoutEffect(() => {
    let rafId = 0;
    const computeEdges = () => {
      const root = containerRef.current;
      const cols = columnsRef.current;
      if (!root) return;
      const rootRect = root.getBoundingClientRect();
      const next: EdgePath[] = [];
      let maxBottom = cols ? cols.scrollHeight : root.clientHeight;

      for (const item of items) {
        const toEl = nodeRefs.current[item.id];
        if (!toEl) continue;
        const toRect = toEl.getBoundingClientRect();
        const x2 = Math.round(toRect.left - rootRect.left + root.scrollLeft) - 2;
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
          const active = ["RUNNING", "REVIEWING", "PLANNING"].includes(item.status) && fromItem?.status === "SUCCEEDED";
          next.push({ key: edgeKey, from: dep, to: item.id, d, tone, active });
        }
      }

      if (revisePairs.length > 0 && reviewRound > 0) {
        const baseBottom = cols ? cols.scrollHeight : root.clientHeight;
        revisePairs.forEach((pair, idx) => {
          const fromEl = nodeRefs.current[pair.from];
          const toEl = nodeRefs.current[pair.to];
          if (!fromEl || !toEl) return;
          const fromRect = fromEl.getBoundingClientRect();
          const toRect = toEl.getBoundingClientRect();
          const x1 = Math.round(fromRect.left - rootRect.left + root.scrollLeft + fromRect.width / 2);
          const y1 = Math.round(fromRect.bottom - rootRect.top + root.scrollTop);
          const x2 = Math.round(toRect.left - rootRect.left + root.scrollLeft + toRect.width / 2);
          const y2 = Math.round(toRect.bottom - rootRect.top + root.scrollTop) + 2;
          const curveY = Math.max(baseBottom, y1, y2) + 22 + idx * 16;
          const d = `M ${x1} ${y1} C ${x1} ${curveY}, ${x2} ${curveY}, ${x2} ${y2}`;
          const labelX = Math.round((x1 + x2) / 2);
          const labelY = Math.round(curveY - 2);
          maxBottom = Math.max(maxBottom, curveY + 18);
          next.push({
            key: `revise:${pair.from}->${pair.to}`,
            from: pair.from,
            to: pair.to,
            d,
            tone: "revise",
            label: idx === revisePairs.length - 1
              ? { x: labelX, y: labelY, text: `退回返工 ×${reviewRound}` }
              : undefined,
          });
        });
      }

      setEdges((prev) => {
        if (
          prev.length === next.length
          && prev.every(
            (p, idx) =>
              p.key === next[idx].key
              && p.d === next[idx].d
              && p.tone === next[idx].tone
              && p.active === next[idx].active
              && p.label?.text === next[idx].label?.text
              && p.label?.x === next[idx].label?.x
              && p.label?.y === next[idx].label?.y,
          )
        ) {
          return prev;
        }
        return next;
      });
      const targetW = Math.max(cols ? cols.scrollWidth : 0, root.clientWidth);
      const targetH = Math.max(maxBottom, root.clientHeight);
      setSvgSize((prev) => (prev.width === targetW && prev.height === targetH ? prev : { width: targetW, height: targetH }));
    };

    computeEdges();
    const observer = new ResizeObserver(() => {
      cancelAnimationFrame(rafId);
      rafId = requestAnimationFrame(computeEdges);
    });
    if (columnsRef.current) observer.observe(columnsRef.current);
    for (const item of items) {
      const el = nodeRefs.current[item.id];
      if (el) observer.observe(el);
    }
    return () => {
      cancelAnimationFrame(rafId);
      observer.disconnect();
    };
  }, [graphSignature]); // eslint-disable-line react-hooks/exhaustive-deps

  if (items.length === 0) {
    return <p className="muted">当前任务暂无可展示的编排节点。</p>;
  }

  const arrowColors: Record<EdgePath["tone"], string> = {
    idle: "#4b5563",
    ok: "#22c55e",
    warn: "#e5a00d",
    error: "#ef4444",
    revise: "#e5a00d",
  };

  const revisePadBottom = revisePairs.length > 0 ? 44 + Math.max(0, revisePairs.length - 1) * 16 : undefined;

  return (
    <div className="dag-wrapper">
      <div
        className={`dag-stage-scroll ${revisePairs.length > 0 ? "has-revise-arc" : ""}`}
        style={revisePadBottom ? { paddingBottom: revisePadBottom } : undefined}
        ref={containerRef}
      >
        <svg
          className="dag-svg-overlay"
          aria-hidden="true"
          style={svgSize.width > 0 ? { width: svgSize.width, height: svgSize.height } : undefined}
        >
          <defs>
            {(Object.keys(arrowColors) as EdgePath["tone"][]).map((tone) => (
              <marker
                key={tone}
                id={`${markerPrefix}-arrow-${tone}`}
                viewBox="0 0 10 10"
                refX="8"
                refY="5"
                markerWidth="6"
                markerHeight="6"
                orient="auto-start-reverse"
              >
                <path d="M 0 1.5 L 9 5 L 0 8.5 z" fill={arrowColors[tone]} />
              </marker>
            ))}
          </defs>
          {edges.map((edge) => {
            const isHighlighted = hoverHighlight ? hoverHighlight.edges.has(edge.key) : false;
            const isDimmed = hoverHighlight ? !isHighlighted : false;
            return (
              <g key={edge.key}>
                <path
                  d={edge.d}
                  className={[
                    "dag-edge",
                    `dag-edge-${edge.tone}`,
                    edge.active ? "dag-edge-active" : "",
                    isHighlighted ? "dag-edge-highlighted" : "",
                    isDimmed ? "dag-edge-dimmed" : "",
                  ]
                    .filter(Boolean)
                    .join(" ")}
                  markerEnd={`url(#${markerPrefix}-arrow-${edge.tone})`}
                  fill="none"
                />
                {edge.label && (
                  <text
                    x={edge.label.x}
                    y={edge.label.y}
                    textAnchor="middle"
                    className={`dag-edge-label ${isDimmed ? "dag-edge-dimmed" : ""}`}
                  >
                    {edge.label.text}
                  </text>
                )}
              </g>
            );
          })}
        </svg>
        <div
          ref={columnsRef}
          className="dag-stage-columns"
          style={{ gridTemplateColumns: `repeat(${columns.length}, minmax(172px, 1fr))` }}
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
                  const isRunning = ["RUNNING", "REVIEWING", "PLANNING"].includes(item.status);
                  const isDimmed = hoverHighlight ? !hoverHighlight.nodes.has(item.id) : false;
                  const displayName = item.isApprovalNode ? "人工审批" : item.id;
                  const modeLabel = modeBadgeText(item.engineMode);
                  const filesSummary = item.targetFiles.join(", ");
                  const plannedLabel = item.isApprovalNode
                    ? (item.plannedEngine || "人工确认")
                    : formatExecutionTarget(item.plannedEngine);
                  const actualLabel = item.isApprovalNode
                    ? item.actualEngine
                    : (item.actualEngine ? formatExecutionTarget(item.actualEngine) : null);
                  const engineText = actualLabel
                    ? degraded
                      ? `${actualLabel} ← ${plannedLabel}`
                      : actualLabel
                    : (plannedLabel || "自动路由");
                  const showModeLabel = Boolean(
                    modeLabel && !(modeLabel === "自动" && !actualLabel && (engineText === "自动路由" || engineText === "默认路由")),
                  );
                  const metaParts: string[] = [];
                  if (item.targetFiles.length > 0) {
                    metaParts.push(`${item.targetFiles.length} 个文件`);
                  }
                  if (item.waitingReason) {
                    metaParts.push(item.waitingReason);
                  } else if (item.isApprovalNode && item.modelLabel) {
                    metaParts.push(item.modelLabel);
                  }
                  if (!item.elapsedSample && item.elapsedSeconds !== undefined && item.elapsedSeconds !== null) {
                    metaParts.push(`${item.elapsedSeconds.toFixed(1)}s`);
                  }

                  return (
                    <button
                      key={item.id}
                      type="button"
                      aria-pressed={isSelected}
                      ref={(el) => {
                        nodeRefs.current[item.id] = el;
                      }}
                      className={[
                        "dag-stage-card",
                        item.status,
                        isSelected ? "selected" : "",
                        hasError ? "dag-card-error" : "",
                        hasWarn ? "dag-card-warn" : "",
                        isDimmed ? "dag-card-dimmed" : "",
                      ]
                        .filter(Boolean)
                        .join(" ")}
                      onClick={() => onSelectNode(item.id)}
                      onMouseEnter={() => setHoveredNodeId(item.id)}
                      onMouseLeave={() => setHoveredNodeId((prev) => (prev === item.id ? null : prev))}
                    >
                      <div className="dag-card-head">
                        <span className="dag-card-title-wrap">
                          {isRunning && <span className="pulse-dot running" aria-hidden="true" />}
                          <strong className="mono dag-card-title" title={displayName}>
                            {displayName}
                          </strong>
                        </span>
                        <span className={`badge ${item.status}`}>{statusLabel(item.status)}</span>
                      </div>

                      <div className="dag-card-sub">
                        <span className="dag-card-tags">
                          <span className="dag-role-chip">{roleLabel(item)}</span>
                          {reviewRound > 0 && rerunSet.has(item.id) && item.status !== "SUCCEEDED" && (
                            <span className="dag-degraded-tag">返工</span>
                          )}
                        </span>
                        {showModeLabel && <span className="muted mono dag-mode-tag">{modeLabel}</span>}
                      </div>

                      <div
                        className={`mono dag-card-line ${degraded ? "dag-degraded-tag" : "muted"}`}
                        title={
                          actualLabel
                            ? `实际执行: ${actualLabel}${degraded ? `（原计划 ${plannedLabel}）` : ""}`
                            : `计划执行: ${engineText}`
                        }
                      >
                        {engineText}
                      </div>

                      {(metaParts.length > 0 || item.elapsedSample) && (
                        <div
                          className="muted dag-card-line tabular-nums"
                          title={filesSummary || metaParts.join(" · ")}
                        >
                          {metaParts.join(" · ")}
                          {item.elapsedSample && <>
                            {metaParts.length > 0 ? " · " : ""}
                            <ElapsedTime sample={item.elapsedSample} running={item.elapsedSample.finished_at === null && item.elapsedSample.outcome === null} compact />
                          </>}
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
      <div className="dag-legend" aria-label="编排图图例">
        <span className="dag-legend-item"><span className="dag-legend-swatch ok" />已完成依赖</span>
        <span className="dag-legend-item"><span className="dag-legend-swatch idle" />未完成依赖</span>
        <span className="dag-legend-item"><span className="dag-legend-swatch warn" />警告 / 降级</span>
        <span className="dag-legend-item"><span className="dag-legend-swatch error" />阻塞错误</span>
        {reviewRound > 0 && (
          <span className="dag-legend-item"><span className="dag-legend-swatch revise" />退回返工（{reviewRound} 轮）</span>
        )}
      </div>
    </div>
  );
}
