import React, { useEffect, useState } from "react";
import {
  ApiClient,
  CustomPlan,
  GuardHint,
  MemoryRecord,
  PlanNode,
  PreflightReport,
  ProjectConfig,
  TaskRecord,
} from "./api";
import OrchestrationGraph, { buildGraphItemsFromPlan } from "./OrchestrationGraph";

interface Props {
  open: boolean;
  onClose: () => void;
  client: ApiClient | null;
  projectId: string;
  projectName: string;
  projectConfig: ProjectConfig | null;
  codingEngines: string[];
  reviewEngines: string[];
  modelConfigured: boolean;
  defaultRequireFailingBaseline: boolean;
  defaultUseModelPlan: boolean;
  onCreated: (task: TaskRecord) => Promise<void>;
}

type PresetKind = "standard" | "parallel";
type EngineMode = "auto" | "prefer" | "lock";

export default function PlanComposerDrawer({
  open,
  onClose,
  client,
  projectId,
  projectName,
  projectConfig,
  codingEngines,
  reviewEngines,
  modelConfigured,
  defaultRequireFailingBaseline,
  defaultUseModelPlan,
  onCreated,
}: Props) {
  const [title, setTitle] = useState("通用代码修改任务");
  const [goal, setGoal] = useState("根据目标修改授权文件并运行项目回归测试");
  const [template, setTemplate] = useState<"multi_step" | "repo_change" | "csv_blank_line" | "none">("multi_step");
  const [preset, setPreset] = useState<PresetKind>("standard");
  const [targetFilesInput, setTargetFilesInput] = useState("");
  const [groupAInput, setGroupAInput] = useState("");
  const [groupBInput, setGroupBInput] = useState("");
  const [codingEngine, setCodingEngine] = useState("");
  const [codingMode, setCodingMode] = useState<EngineMode>("auto");
  const [reviewEngine, setReviewEngine] = useState("");
  const [reviewMode, setReviewMode] = useState<EngineMode>("auto");
  const [requireFailingBaseline, setRequireFailingBaseline] = useState(defaultRequireFailingBaseline);
  const [useModelForPlan, setUseModelForPlan] = useState(defaultUseModelPlan);

  const [editablePlan, setEditablePlan] = useState<CustomPlan | null>(null);
  const [preflight, setPreflight] = useState<PreflightReport | null>(null);
  const [recalledMemories, setRecalledMemories] = useState<MemoryRecord[]>([]);
  const [guardHints, setGuardHints] = useState<GuardHint[]>([]);
  const [selectedPreviewNode, setSelectedPreviewNode] = useState("");
  const [showAdvancedNodes, setShowAdvancedNodes] = useState(false);
  const [composerError, setComposerError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    setRequireFailingBaseline(defaultRequireFailingBaseline);
  }, [defaultRequireFailingBaseline]);

  useEffect(() => {
    setUseModelForPlan(defaultUseModelPlan);
  }, [defaultUseModelPlan]);

  useEffect(() => {
    setEditablePlan(null);
    setPreflight(null);
    setComposerError("");
  }, [projectId]);

  useEffect(() => {
    if (!open || !client || !projectId || template !== "multi_step" || !editablePlan) {
      return;
    }
    let cancelled = false;
    const timer = setTimeout(() => {
      void client
        .preflightPlan(editablePlan)
        .then((report) => {
          if (!cancelled) {
            setPreflight(report);
            setComposerError("");
          }
        })
        .catch((err) => {
          if (!cancelled) {
            setComposerError(err instanceof Error ? err.message : String(err));
          }
        });
    }, 220);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [open, client, projectId, template, editablePlan]);

  if (!open) return null;

  const allowedPaths = projectConfig?.allowed_paths ?? [];
  const parseList = (raw: string) => raw.split(/[,\n]+/).map((s) => s.trim()).filter(Boolean);

  const handleGenerate = async (targetPreset: PresetKind = preset) => {
    if (!client || !projectId || !title.trim() || !goal.trim()) return;
    setComposerError("");
    const groupA = parseList(groupAInput);
    const groupB = parseList(groupBInput);
    if (targetPreset === "parallel") {
      if (groupA.length === 0 || groupB.length === 0) {
        setComposerError("并行预设要求为分支 A 和分支 B 各自显式指定至少一个目标文件。");
        return;
      }
      const overlap = groupA.filter((p) => groupB.some((b) => b.toLowerCase() === p.toLowerCase()));
      if (overlap.length > 0) {
        setComposerError(`并行分支写入范围重叠（${overlap.join(", ")}），请分配互不重叠的文件。`);
        return;
      }
    }
    if ((codingMode === "prefer" || codingMode === "lock") && !codingEngine) {
      setComposerError("Coding 处于优先/锁定模式时必须指定引擎。");
      return;
    }
    if ((reviewMode === "prefer" || reviewMode === "lock") && !reviewEngine) {
      setComposerError("Review 处于优先/锁定模式时必须指定引擎。");
      return;
    }

    setBusy(true);
    try {
      const targets = parseList(targetFilesInput);
      const res = await client.generatePlan({
        project_id: projectId,
        title: title.trim(),
        goal: goal.trim(),
        target_files: targets.length > 0 ? targets : null,
        require_failing_baseline: requireFailingBaseline,
        use_model: targetPreset === "standard" && modelConfigured && useModelForPlan,
        preset: targetPreset,
        parallel_groups: targetPreset === "parallel" ? [groupA, groupB] : null,
        coding_engine: codingMode === "auto" ? null : codingEngine,
        coding_engine_mode: codingMode,
        review_engine: reviewMode === "auto" ? null : reviewEngine,
        review_engine_mode: reviewMode,
      });
      setEditablePlan(res.plan);
      setPreflight(res.preflight ?? null);
      setRecalledMemories(res.recalled_memories || []);
      setGuardHints(res.guard_hints || []);
      if (res.plan.nodes.length > 0) {
        setSelectedPreviewNode(res.plan.nodes[0].id);
      }
    } catch (err) {
      setComposerError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const updateNode = (index: number, patch: Partial<PlanNode>) => {
    setEditablePlan((prev) => {
      if (!prev) return prev;
      return {
        ...prev,
        nodes: prev.nodes.map((n, i) => (i === index ? { ...n, ...patch } : n)),
      };
    });
  };

  const addNode = () => {
    setEditablePlan((prev) => {
      if (!prev) return prev;
      const idx = prev.nodes.length + 1;
      return {
        ...prev,
        nodes: [
          ...prev.nodes,
          {
            id: `step_${idx}`,
            role: "Coding",
            depends_on: prev.nodes.length > 0 ? [prev.nodes[prev.nodes.length - 1].id] : [],
            input: "scope",
            artifact: `artifact_${idx}`,
            acceptance: "完成本步骤改动或验证",
            target_files: allowedPaths.slice(0, 1),
          },
        ],
      };
    });
  };

  const removeNode = (index: number) => {
    setEditablePlan((prev) => {
      if (!prev) return prev;
      return { ...prev, nodes: prev.nodes.filter((_, i) => i !== index) };
    });
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!client || !projectId || !title.trim() || !goal.trim()) return;
    setComposerError("");
    setBusy(true);
    try {
      const body: Record<string, unknown> = {
        project_id: projectId,
        submission_key: `ui-${Date.now()}-${Math.random().toString(16).slice(2, 8)}`,
        title: title.trim(),
        goal: goal.trim(),
      };
      if (template === "multi_step") {
        if (!editablePlan) {
          setComposerError("请先生成或预览编排路线，确认预检通过后再提交。");
          return;
        }
        const report = await client.preflightPlan(editablePlan);
        setPreflight(report);
        if (report.blocking || !report.plan) {
          setComposerError(report.issues.map((i) => i.message).join("；") || "路线预检未通过");
          return;
        }
        body.custom_plan = {
          project_id: report.plan.project_id,
          template: "multi_step",
          target_files: report.plan.target_files,
          require_failing_baseline: requireFailingBaseline,
          nodes: report.plan.nodes,
        };
      } else if (template === "csv_blank_line") {
        body.plan_parameters = {
          project_id: projectId,
          template: "csv_blank_line",
          source_file: "csv_import.py",
          test: "unittest",
        };
      } else if (template === "repo_change") {
        body.plan_parameters = {
          project_id: projectId,
          template: "repo_change",
          target_files: parseList(targetFilesInput),
          require_failing_baseline: requireFailingBaseline,
        };
      }
      const created = await client.submitTask(body);
      setEditablePlan(null);
      setPreflight(null);
      await onCreated(created);
      onClose();
    } catch (err) {
      setComposerError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const previewItems = editablePlan
    ? buildGraphItemsFromPlan(editablePlan.nodes, preflight?.node_routes, true)
    : [];

  return (
    <section className="card composer-drawer" aria-label="新建编排任务">
      <div className="row" style={{ justifyContent: "space-between", marginBottom: 10 }}>
        <div>
          <h2 style={{ margin: 0 }}>新建任务与路线预检（{projectName || "未选择项目"}）</h2>
          <div className="muted">提交前验证 DAG 汇聚、引擎三态、异构审查可行性与最终交付候选</div>
        </div>
        <button type="button" className="btn sm" onClick={onClose}>
          关闭编排面板
        </button>
      </div>

      {composerError && <div className="error-banner">{composerError}</div>}

      <form onSubmit={handleSubmit}>
        <div className="composer-grid">
          <div>
            <div className="row" style={{ marginBottom: 8 }}>
              <div className="field" style={{ flex: 1, marginBottom: 0 }}>
                <label>任务标题</label>
                <input value={title} onChange={(e) => setTitle(e.target.value)} />
              </div>
              <div className="field" style={{ width: 210, marginBottom: 0 }}>
                <label>执行模板</label>
                <select
                  aria-label="任务模板"
                  value={template}
                  onChange={(e) => {
                    setTemplate(e.target.value as "multi_step" | "repo_change" | "csv_blank_line" | "none");
                    setEditablePlan(null);
                    setPreflight(null);
                  }}
                >
                  <option value="multi_step">多步骤 DAG 编排 (V2)</option>
                  <option value="repo_change">通用仓库模板 (repo_change)</option>
                  <option value="csv_blank_line">CSV 验收模板</option>
                  <option value="none">轻量模拟步骤</option>
                </select>
              </div>
            </div>

            <div className="field">
              <label>任务目标</label>
              <textarea rows={2} value={goal} onChange={(e) => setGoal(e.target.value)} />
            </div>

            {template === "multi_step" && (
              <>
                <div className="preset-grid" style={{ gridTemplateColumns: "repeat(2, minmax(0, 1fr))" }}>
                  <button
                    type="button"
                    className={`preset-btn ${preset === "standard" ? "selected" : ""}`}
                    onClick={() => {
                      setPreset("standard");
                      void handleGenerate("standard");
                    }}
                  >
                    <div className="title">标准预设：编码 → 独立审查</div>
                    <div className="desc">默认直达路径，无伪调研空转</div>
                  </button>
                  <button
                    type="button"
                    className={`preset-btn ${preset === "parallel" ? "selected" : ""}`}
                    onClick={() => setPreset("parallel")}
                  >
                    <div className="title">并行预设：双分支编码 → 宿主汇聚 → 审查</div>
                    <div className="desc">仅在显式分配互不重叠文件时启用</div>
                  </button>
                </div>

                {preset === "standard" ? (
                  <div className="field">
                    <label>目标文件（逗号分隔，留空按目标自动匹配）</label>
                    <input
                      placeholder="例如 core/api.py, frontend/src/App.tsx"
                      value={targetFilesInput}
                      onChange={(e) => setTargetFilesInput(e.target.value)}
                    />
                  </div>
                ) : (
                  <div className="parallel-allocator">
                    <div className="row">
                      <div className="field" style={{ flex: 1, marginBottom: 6 }}>
                        <label>分支 A 写入文件（互斥范围）</label>
                        <input
                          placeholder="例如 src/backend.py"
                          value={groupAInput}
                          onChange={(e) => setGroupAInput(e.target.value)}
                        />
                      </div>
                      <div className="field" style={{ flex: 1, marginBottom: 6 }}>
                        <label>分支 B 写入文件（互斥范围）</label>
                        <input
                          placeholder="例如 src/frontend.tsx"
                          value={groupBInput}
                          onChange={(e) => setGroupBInput(e.target.value)}
                        />
                      </div>
                    </div>
                    {allowedPaths.length > 0 && (
                      <div className="chip-list" style={{ marginTop: 0, marginBottom: 8 }}>
                        {allowedPaths.slice(0, 12).map((p) => (
                          <span key={p} className="chip-pair">
                            <button
                              type="button"
                              className="chip-btn"
                              onClick={() => {
                                const list = parseList(groupAInput);
                                if (!list.includes(p)) setGroupAInput([...list, p].join(", "));
                              }}
                            >
                              A+{p}
                            </button>
                            <button
                              type="button"
                              className="chip-btn"
                              onClick={() => {
                                const list = parseList(groupBInput);
                                if (!list.includes(p)) setGroupBInput([...list, p].join(", "));
                              }}
                            >
                              B+{p}
                            </button>
                          </span>
                        ))}
                      </div>
                    )}
                  </div>
                )}

                <div className="row" style={{ marginBottom: 8 }}>
                  <div className="field" style={{ flex: 1, marginBottom: 0 }}>
                    <label>Coding 调度模式</label>
                    <div className="row" style={{ flexWrap: "nowrap" }}>
                      <select
                        value={codingMode}
                        onChange={(e) => setCodingMode(e.target.value as EngineMode)}
                        style={{ width: 95 }}
                      >
                        <option value="auto">自动</option>
                        <option value="prefer">优先</option>
                        <option value="lock">锁定</option>
                      </select>
                      <select
                        disabled={codingMode === "auto"}
                        value={codingEngine}
                        onChange={(e) => setCodingEngine(e.target.value)}
                      >
                        <option value="">选择 Coding CLI</option>
                        {codingEngines.map((eng) => (
                          <option key={eng} value={eng}>{eng}</option>
                        ))}
                      </select>
                    </div>
                  </div>
                  <div className="field" style={{ flex: 1, marginBottom: 0 }}>
                    <label>Review 调度模式</label>
                    <div className="row" style={{ flexWrap: "nowrap" }}>
                      <select
                        value={reviewMode}
                        onChange={(e) => setReviewMode(e.target.value as EngineMode)}
                        style={{ width: 95 }}
                      >
                        <option value="auto">自动</option>
                        <option value="prefer">优先</option>
                        <option value="lock">锁定</option>
                      </select>
                      <select
                        disabled={reviewMode === "auto"}
                        value={reviewEngine}
                        onChange={(e) => setReviewEngine(e.target.value)}
                      >
                        <option value="">选择 Review CLI</option>
                        {reviewEngines.map((eng) => (
                          <option key={eng} value={eng}>{eng}</option>
                        ))}
                      </select>
                    </div>
                  </div>
                </div>
              </>
            )}

            {template === "repo_change" && (
              <div className="field">
                <label>目标修改文件（逗号分隔）</label>
                <input
                  placeholder="例如 src/app.py"
                  value={targetFilesInput}
                  onChange={(e) => setTargetFilesInput(e.target.value)}
                />
              </div>
            )}

            <div className="row" style={{ justifyContent: "space-between", marginTop: 8 }}>
              <div className="row">
                {(template === "multi_step" || template === "repo_change") && (
                  <label className="check-row">
                    <input
                      type="checkbox"
                      checked={requireFailingBaseline}
                      onChange={(e) => {
                        const checked = e.target.checked;
                        setRequireFailingBaseline(checked);
                        setEditablePlan((prev) => (prev ? { ...prev, require_failing_baseline: checked } : prev));
                      }}
                    />
                    要求基线测试先失败
                  </label>
                )}
                {template === "multi_step" && preset === "standard" && (
                  <label className="check-row">
                    <input
                      type="checkbox"
                      disabled={!modelConfigured}
                      checked={modelConfigured && useModelForPlan}
                      onChange={(e) => setUseModelForPlan(e.target.checked)}
                    />
                    由模型生成计划
                  </label>
                )}
              </div>
              <div className="row">
                {template === "multi_step" && (
                  <>
                    <button
                      type="button"
                      className="btn"
                      disabled={busy || !projectId}
                      onClick={() => void handleGenerate(preset)}
                    >
                      生成并预检路线
                    </button>
                    {editablePlan && (
                      <button
                        type="button"
                        className="btn"
                        onClick={() => setShowAdvancedNodes((v) => !v)}
                      >
                        {showAdvancedNodes ? "收起节点编辑" : "高级节点编辑"}
                      </button>
                    )}
                  </>
                )}
                <button
                  type="submit"
                  className="btn primary"
                  disabled={
                    busy
                    || !projectId
                    || (template === "multi_step" && (!editablePlan || Boolean(preflight?.blocking)))
                  }
                >
                  {template === "multi_step" ? "确认并提交执行" : "提交任务"}
                </button>
              </div>
            </div>
          </div>

          <div className="composer-preview">
            <div className="row" style={{ justifyContent: "space-between", marginBottom: 6 }}>
              <strong>提交前路线预检与交付预览</strong>
              {preflight && (
                <span className={`badge ${preflight.blocking ? "BLOCKED" : "SUCCEEDED"}`}>
                  {preflight.blocking ? `存在 ${preflight.issues.length} 项阻塞` : "预检通过"}
                </span>
              )}
            </div>

            {!editablePlan ? (
              <p className="muted">选择上方预设并点击“生成并预检路线”，提交前确认每个节点的 CLI、模型映射与最终交付候选。</p>
            ) : (
              <>
                <OrchestrationGraph
                  items={previewItems}
                  selectedNodeId={selectedPreviewNode}
                  onSelectNode={setSelectedPreviewNode}
                  issues={preflight?.issues ?? []}
                  warnings={preflight?.warnings ?? []}
                />
                {preflight?.issues.map((issue, idx) => (
                  <div key={idx} className="error-banner" style={{ marginTop: 8, marginBottom: 4 }}>
                    <strong>[{issue.code}]</strong> {issue.message}
                  </div>
                ))}
                {preflight?.warnings.map((warn, idx) => (
                  <div key={idx} className="warn-banner" style={{ marginTop: 6, marginBottom: 4 }}>
                    <strong>[{warn.code}]</strong> {warn.message}
                  </div>
                ))}
                {preflight?.delivery_preview && (
                  <div className="muted mono" style={{ marginTop: 8 }}>
                    最终候选节点={preflight.delivery_preview.final_candidate_node || "-"} ·
                    终审={preflight.delivery_preview.final_review_node || "-"} ·
                    基线={preflight.delivery_preview.base_ref}
                    {preflight.delivery_preview.base_commit
                      ? `(${preflight.delivery_preview.base_commit.slice(0, 8)})`
                      : ""}
                  </div>
                )}
                {(recalledMemories.length > 0 || guardHints.length > 0) && (
                  <div className="muted" style={{ marginTop: 6 }}>
                    已唤起记忆 {recalledMemories.length} 条 · 命中守卫提示 {guardHints.length} 条
                  </div>
                )}
              </>
            )}
          </div>
        </div>

        {template === "multi_step" && editablePlan && showAdvancedNodes && (
          <div className="card" style={{ marginTop: 12, marginBottom: 0, background: "var(--panel-alt)" }}>
            <div className="row" style={{ justifyContent: "space-between", marginBottom: 8 }}>
              <strong>高级节点编辑（共 {editablePlan.nodes.length} 步）</strong>
              <button type="button" className="btn sm" onClick={addNode}>
                + 添加节点
              </button>
            </div>
            {editablePlan.nodes.map((node, idx) => {
              const modeVal: EngineMode = node.engine_mode ?? (node.preferred_engine ? "prefer" : "auto");
              return (
                <div key={idx} className="list-item" style={{ cursor: "default" }}>
                  <div className="row" style={{ marginBottom: 6 }}>
                    <input
                      value={node.id}
                      onChange={(e) => updateNode(idx, { id: e.target.value })}
                      placeholder="节点 ID"
                      style={{ width: 145 }}
                    />
                    <select
                      value={node.role}
                      onChange={(e) => updateNode(idx, { role: e.target.value as PlanNode["role"], merge_candidates: undefined })}
                      style={{ width: 105 }}
                    >
                      <option value="Research">Research</option>
                      <option value="Coding">Coding</option>
                      <option value="Review">Review</option>
                    </select>
                    <input
                      value={node.depends_on.join(", ")}
                      onChange={(e) => updateNode(idx, { depends_on: parseList(e.target.value) })}
                      placeholder="依赖节点 ID（逗号分隔）"
                      style={{ flex: 1 }}
                    />
                    <button type="button" className="btn danger sm" onClick={() => removeNode(idx)}>
                      删除
                    </button>
                  </div>
                  <div className="row" style={{ marginBottom: 6 }}>
                    <select
                      disabled={node.merge_candidates || node.role === "Research"}
                      value={modeVal}
                      onChange={(e) => {
                        const nextMode = e.target.value as EngineMode;
                        const pool = node.role === "Coding" ? codingEngines : reviewEngines;
                        updateNode(idx, {
                          engine_mode: nextMode,
                          preferred_engine: nextMode === "auto"
                            ? undefined
                            : (node.preferred_engine || pool[0] || undefined),
                        });
                      }}
                      style={{ width: 95 }}
                    >
                      <option value="auto">自动</option>
                      <option value="prefer">优先</option>
                      <option value="lock">锁定</option>
                    </select>
                    <select
                      disabled={node.merge_candidates || node.role === "Research" || modeVal === "auto"}
                      value={node.preferred_engine || ""}
                      onChange={(e) => updateNode(idx, { preferred_engine: e.target.value || undefined })}
                      style={{ width: 135 }}
                    >
                      <option value="">继承默认</option>
                      {(node.role === "Coding" ? codingEngines : node.role === "Review" ? reviewEngines : []).map((eng) => (
                        <option key={eng} value={eng}>{eng}</option>
                      ))}
                    </select>
                    <select
                      disabled={node.role !== "Coding" || node.merge_candidates}
                      title="仅写入提示词，模型继承 CLI 配置"
                      value={node.effort || ""}
                      onChange={(e) => updateNode(idx, {
                        effort: e.target.value ? (e.target.value as "low" | "medium" | "high") : undefined,
                      })}
                      style={{ width: 120 }}
                    >
                      <option value="">推理提示:默认</option>
                      <option value="low">low (提示)</option>
                      <option value="medium">medium (提示)</option>
                      <option value="high">high (提示)</option>
                    </select>
                    <input
                      value={node.acceptance}
                      onChange={(e) => updateNode(idx, { acceptance: e.target.value })}
                      placeholder="验收条件"
                      style={{ flex: 1 }}
                    />
                  </div>
                  {node.role === "Coding" && (
                    <div className="row">
                      <label className="check-row">
                        <input
                          type="checkbox"
                          checked={node.merge_candidates ?? false}
                          onChange={(e) =>
                            updateNode(
                              idx,
                              e.target.checked
                                ? {
                                    merge_candidates: true,
                                    target_files: [],
                                    preferred_engine: undefined,
                                    engine_mode: undefined,
                                    effort: undefined,
                                  }
                                : { merge_candidates: undefined },
                            )
                          }
                        />
                        宿主汇聚节点
                      </label>
                      {!node.merge_candidates && (
                        <input
                          key={node.id + (node.target_files || []).join(",")}
                          placeholder="目标文件（逗号分隔）"
                          defaultValue={(node.target_files || []).join(", ")}
                          onBlur={(e) => updateNode(idx, { target_files: parseList(e.target.value) })}
                          style={{ flex: 1 }}
                        />
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </form>
    </section>
  );
}
