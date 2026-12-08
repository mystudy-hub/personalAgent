import { listParentDirectories } from "./fileScopes";
import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  ApiClient,
  CustomPlan,
  EngineHealth,
  ExecutionOption,
  GuardHint,
  MemoryRecord,
  PlanNode,
  PlanProfile,
  PreflightReport,
  ProjectConfig,
  TaskRecord,
  TaskSummary,
} from "./api";
import ExecutionTargetSelect, { formatExecutionTarget, formatRuntimeName } from "./ExecutionTargetSelect";
import OrchestrationGraph, {
  HUMAN_APPROVAL_NODE_ID,
  buildGraphItemsFromPlan,
} from "./OrchestrationGraph";

export interface ResubmitSource {
  task: TaskRecord;
  summary: TaskSummary | null;
  nonce: number;
}

interface Props {
  open: boolean;
  onClose: () => void;
  client: ApiClient | null;
  projectId: string;
  projectName: string;
  projectConfig: ProjectConfig | null;
  codingEngines: string[];
  reviewEngines: string[];
  engineHealth?: Record<string, EngineHealth>;
  executionOptions?: ExecutionOption[];
  codingCliProjects?: Record<string, string[]>;
  reviewCliProjects?: Record<string, string[]>;
  modelConfigured: boolean;
  defaultRequireFailingBaseline: boolean;
  defaultUseModelPlan: boolean;
  initialDraft?: { title: string; goal: string; nonce: number } | null;
  resubmitSource?: ResubmitSource | null;
  onCreated: (task: TaskRecord) => Promise<void>;
}

type PresetKind = "standard" | "parallel";
type EngineMode = "auto" | "prefer" | "lock";

interface EditorPlanNode extends PlanNode {
  _uid: string;
  _targetFilesText: string;
}

interface EditorPlan extends Omit<CustomPlan, "nodes"> {
  nodes: EditorPlanNode[];
}

function parseList(raw: string): string[] {
  return raw.split(/[,\n]+/).map((s) => s.trim()).filter(Boolean);
}

function stripEditorPlan(plan: EditorPlan): CustomPlan {
  return {
    project_id: plan.project_id,
    template: "multi_step",
    target_files: plan.target_files,
    require_failing_baseline: plan.require_failing_baseline,
    execution_order: plan.execution_order,
    nodes: plan.nodes.map(({ _uid: _u, _targetFilesText: _tf, ...node }) => node),
  };
}

function nextUniqueId(base: string, existingIds: Set<string>): string {
  if (!existingIds.has(base)) return base;
  let i = 2;
  while (existingIds.has(`${base}_${i}`)) i += 1;
  return `${base}_${i}`;
}

function deriveTitle(title: string, goal: string): string {
  const cleanTitle = title.trim();
  if (cleanTitle) return cleanTitle;
  const firstLine = goal.trim().split(/\r?\n/)[0]?.trim() || "";
  return firstLine.slice(0, 60) || "代码修改任务";
}

function extractFailureHint(task: TaskRecord, summary: TaskSummary | null): string {
  const lines: string[] = [];
  if (task.blocked_reason) {
    lines.push(`上次阻塞原因：${task.blocked_reason}`);
  }
  const rev = summary?.latest_revision;
  if (rev?.reason && rev.reason !== task.blocked_reason) {
    lines.push(`上次退回意见（${rev.source}）：${rev.reason}`);
  }
  if (rev?.missing_evidence && rev.missing_evidence.length > 0) {
    lines.push(`缺失验证证据：${rev.missing_evidence.join("；")}`);
  }
  return lines.join("\n");
}

export default function PlanComposerDrawer({
  open,
  onClose,
  client,
  projectId,
  projectName,
  projectConfig,
  codingEngines,
  reviewEngines,
  engineHealth,
  executionOptions,
  codingCliProjects,
  reviewCliProjects,
  modelConfigured,
  defaultRequireFailingBaseline,
  defaultUseModelPlan,
  initialDraft = null,
  resubmitSource = null,
  onCreated,
}: Props) {
  const uidCounterRef = useRef(0);
  const nextUid = () => {
    uidCounterRef.current += 1;
    return `node-uid-${uidCounterRef.current}`;
  };

  const toEditorPlan = (plan: CustomPlan): EditorPlan => ({
    ...plan,
    nodes: plan.nodes.map((n) => ({
      ...n,
      _uid: nextUid(),
      _targetFilesText: (n.target_files ?? []).join(", "),
    })),
  });

  const [title, setTitle] = useState("");
  const [goal, setGoal] = useState("");
  const [template, setTemplate] = useState<"multi_step" | "repo_change" | "csv_blank_line" | "none">("multi_step");
  const [preset, setPreset] = useState<PresetKind>("standard");
  const [includeResearch, setIncludeResearch] = useState(false);

  // Shared file selector state (standard mode selected files + dynamic parallel groups)
  const [selectedTargets, setSelectedTargets] = useState<string[]>([]);
  const [manualTargetsInput, setManualTargetsInput] = useState("");
  const [parallelGroups, setParallelGroups] = useState<string[][]>([[], []]);
  const [activeGroupIdx, setActiveGroupIdx] = useState(0);
  const [fileFilter, setFileFilter] = useState("");

  // Advanced settings (collapsed by default)
  const [showAdvancedSettings, setShowAdvancedSettings] = useState(false);
  const [codingEngine, setCodingEngine] = useState("");
  const [codingMode, setCodingMode] = useState<EngineMode>("auto");
  const [reviewEngine, setReviewEngine] = useState("");
  const [reviewMode, setReviewMode] = useState<EngineMode>("auto");
  const [requireFailingBaseline, setRequireFailingBaseline] = useState(defaultRequireFailingBaseline);
  const [useModelForPlan, setUseModelForPlan] = useState(defaultUseModelPlan);

  // Plan preview & preflight state
  const [editablePlan, setEditablePlan] = useState<EditorPlan | null>(null);
  const [advancedDirty, setAdvancedDirty] = useState(false);
  const [pendingRegenerate, setPendingRegenerate] = useState<PresetKind | null>(null);
  const [draftPrefillNotice, setDraftPrefillNotice] = useState(false);
  const [preflight, setPreflight] = useState<PreflightReport | null>(null);
  const [recalledMemories, setRecalledMemories] = useState<MemoryRecord[]>([]);
  const [guardHints, setGuardHints] = useState<GuardHint[]>([]);
  const [showMemories, setShowMemories] = useState(false);
  const [showGuards, setShowGuards] = useState(false);
  const [selectedPreviewNode, setSelectedPreviewNode] = useState("");
  const [showAdvancedNodes, setShowAdvancedNodes] = useState(false);
  const [composerError, setComposerError] = useState("");
  const [busy, setBusy] = useState(false);
  const [autoGenerating, setAutoGenerating] = useState(false);

  // Resubmit context (P1)
  const [resubmitFromId, setResubmitFromId] = useState<string | null>(null);
  const [failureHint, setFailureHint] = useState("");
  const [attachFailureHint, setAttachFailureHint] = useState(true);

  // Saved project plan profiles (P2)
  const [profiles, setProfiles] = useState<PlanProfile[]>([]);
  const [savingProfile, setSavingProfile] = useState(false);
  const [confirmDeleteProfileId, setConfirmDeleteProfileId] = useState<string | null>(null);
  const [profileNameInput, setProfileNameInput] = useState("");
  const [profileMessage, setProfileMessage] = useState("");

  const [directory, setDirectory] = useState("");
  const [expandedScope, setExpandedScope] = useState<{ config: ProjectConfig; files: string[] } | null>(null);
  const [scopeError, setScopeError] = useState("");
  const hasDirectoryRules = Boolean(projectConfig?.allowed_paths.some((path) => path.endsWith("/")));
  const directoryScopeReady = !hasDirectoryRules || expandedScope?.config === projectConfig;
  const allowedPaths = useMemo(() => {
    if (!projectConfig) return [];
    if (!hasDirectoryRules) return projectConfig.allowed_paths;
    return expandedScope?.config === projectConfig ? expandedScope.files : [];
  }, [projectConfig, hasDirectoryRules, expandedScope]);
  const directories = useMemo(() => listParentDirectories(allowedPaths), [allowedPaths]);
  const activeDirectory = directories.includes(directory) ? directory : "";

  useEffect(() => {
    setDirectory("");
    setExpandedScope(null);
    setScopeError("");
    if (!open || !client || !projectConfig || !hasDirectoryRules) return;
    const request = new AbortController();
    void client.getAuthorizedFiles(projectConfig.project_id, request.signal).then((files) => {
      if (!request.signal.aborted) setExpandedScope({ config: projectConfig, files });
    }).catch((error) => {
      if (!request.signal.aborted) setScopeError(error instanceof Error ? error.message : String(error));
    });
    return () => request.abort();
  }, [open, client, projectConfig, hasDirectoryRules]);
  const filteredPaths = useMemo(() => {
    const q = fileFilter.trim().toLowerCase();
    return allowedPaths.filter((path) =>
      path.startsWith(activeDirectory) && path.toLowerCase().includes(q),
    );
  }, [allowedPaths, fileFilter, activeDirectory]);

  const effectiveTargetFiles = useMemo(() => {
    if (allowedPaths.length > 0) return selectedTargets;
    return parseList(manualTargetsInput);
  }, [allowedPaths.length, selectedTargets, manualTargetsInput]);

  const effectiveGoal = useMemo(() => {
    const base = goal.trim();
    if (!base) return "";
    if (attachFailureHint && failureHint.trim()) {
      return `${base}\n\n[上次执行纠偏参考]\n${failureHint.trim()}`;
    }
    return base;
  }, [goal, attachFailureHint, failureHint]);

  const apiPreset: "standard" | "parallel" | "research_standard" =
    preset === "parallel" ? "parallel" : includeResearch ? "research_standard" : "standard";

  const nonDefaultBadges = useMemo(() => {
    const badges: string[] = [];
    if (template !== "multi_step") badges.push(`模板:${template}`);
    if (preset === "standard" && includeResearch) badges.push("先调研");
    if (codingMode !== "auto" && codingEngine) badges.push(`Coding:${codingMode} ${codingEngine}`);
    if (reviewMode !== "auto" && reviewEngine) badges.push(`Review:${reviewMode} ${reviewEngine}`);
    if (!requireFailingBaseline) badges.push("允许基线通过");
    if (modelConfigured && useModelForPlan) badges.push("模型规划");
    return badges;
  }, [template, preset, includeResearch, codingMode, codingEngine, reviewMode, reviewEngine, requireFailingBaseline, modelConfigured, useModelForPlan]);

  useEffect(() => {
    setRequireFailingBaseline(defaultRequireFailingBaseline);
  }, [defaultRequireFailingBaseline]);

  useEffect(() => {
    setUseModelForPlan(defaultUseModelPlan);
  }, [defaultUseModelPlan]);

  // Reset per-project state and load saved plan profiles
  useEffect(() => {
    setEditablePlan(null);
    setAdvancedDirty(false);
    setPendingRegenerate(null);
    setDraftPrefillNotice(false);
    setPreflight(null);
    setRecalledMemories([]);
    setGuardHints([]);
    setComposerError("");
    setSelectedTargets([]);
    setManualTargetsInput("");
    setParallelGroups([[], []]);
    setActiveGroupIdx(0);
    setFileFilter("");
    setResubmitFromId(null);
    setFailureHint("");
    setConfirmDeleteProfileId(null);
    setProfileMessage("");
    if (!client || !projectId) {
      setProfiles([]);
      return;
    }
    let cancelled = false;
    void client
      .listPlanProfiles(projectId)
      .then((list) => {
        if (!cancelled) setProfiles(list);
      })
      .catch(() => {
        if (!cancelled) setProfiles([]);
      });
    return () => {
      cancelled = true;
    };
  }, [client, projectId]);

  // Prefill from Chat draft
  useEffect(() => {
    if (!initialDraft) return;
    setTitle(initialDraft.title.trim());
    setGoal(initialDraft.goal.trim());
    setTemplate("multi_step");
    setPreset("standard");
    setIncludeResearch(false);
    setSelectedTargets([]);
    setManualTargetsInput("");
    setParallelGroups([[], []]);
    setActiveGroupIdx(0);
    setCodingMode("auto");
    setCodingEngine("");
    setReviewMode("auto");
    setReviewEngine("");
    setEditablePlan(null);
    setAdvancedDirty(false);
    setPendingRegenerate(null);
    setPreflight(null);
    setComposerError("");
    setResubmitFromId(null);
    setFailureHint("");
    setDraftPrefillNotice(true);
  }, [initialDraft?.nonce]); // eslint-disable-line react-hooks/exhaustive-deps

  // Prefill from failed/blocked/cancelled task for "Edit & Resubmit" (P1)
  useEffect(() => {
    if (!resubmitSource) return;
    const { task, summary } = resubmitSource;
    const plan = summary?.plan as Record<string, unknown> | null | undefined;
    setTitle(task.title);
    setGoal(task.goal);
    setTemplate("multi_step");
    setResubmitFromId(task.id);
    const hint = extractFailureHint(task, summary);
    setFailureHint(hint);
    setAttachFailureHint(Boolean(hint));
    setDraftPrefillNotice(false);
    setComposerError("");
    setPendingRegenerate(null);

    if (plan && Array.isArray(plan.nodes) && plan.nodes.length > 0) {
      const rawNodes = plan.nodes as PlanNode[];
      const writeCodings = rawNodes.filter((n) => n.role === "Coding" && !n.merge_candidates);
      const hasMerge = rawNodes.some((n) => n.merge_candidates);
      const hasRes = rawNodes.some((n) => n.role === "Research");
      const reqFail = typeof plan.require_failing_baseline === "boolean"
        ? plan.require_failing_baseline
        : defaultRequireFailingBaseline;
      setRequireFailingBaseline(reqFail);

      if (hasMerge && writeCodings.length >= 2) {
        setPreset("parallel");
        setIncludeResearch(false);
        setParallelGroups(writeCodings.map((n) => [...(n.target_files ?? [])]));
        setSelectedTargets([]);
      } else {
        setPreset("standard");
        setIncludeResearch(hasRes);
        const targets = Array.isArray(plan.target_files)
          ? (plan.target_files as string[])
          : (writeCodings[0]?.target_files ?? []);
        setSelectedTargets(targets);
        setManualTargetsInput(targets.join(", "));
        setParallelGroups([[], []]);
      }

      const firstCoding = writeCodings[0];
      const reviewNode = rawNodes.find((n) => n.role === "Review");
      if (firstCoding?.engine_mode && firstCoding.engine_mode !== "auto" && firstCoding.preferred_engine) {
        setCodingMode(firstCoding.engine_mode);
        setCodingEngine(firstCoding.preferred_engine);
      } else {
        setCodingMode("auto");
        setCodingEngine("");
      }
      if (reviewNode?.engine_mode && reviewNode.engine_mode !== "auto" && reviewNode.preferred_engine) {
        setReviewMode(reviewNode.engine_mode);
        setReviewEngine(reviewNode.preferred_engine);
      } else {
        setReviewMode("auto");
        setReviewEngine("");
      }

      if (plan.template === "multi_step") {
        setEditablePlan(
          toEditorPlan({
            project_id: task.project_id,
            template: "multi_step",
            target_files: Array.isArray(plan.target_files) ? (plan.target_files as string[]) : [],
            require_failing_baseline: reqFail,
            nodes: rawNodes,
          }),
        );
        setAdvancedDirty(false);
        setSelectedPreviewNode(rawNodes[0]?.id ?? "");
      } else {
        setEditablePlan(null);
        setAdvancedDirty(false);
      }
    } else {
      setPreset("standard");
      setIncludeResearch(false);
      setSelectedTargets([]);
      setParallelGroups([[], []]);
      setEditablePlan(null);
      setAdvancedDirty(false);
    }
  }, [resubmitSource?.nonce]); // eslint-disable-line react-hooks/exhaustive-deps

  const cleanPlan = useMemo(
    () => (
      editablePlan
        ? { ...stripEditorPlan(editablePlan), require_failing_baseline: requireFailingBaseline }
        : null
    ),
    [editablePlan, requireFailingBaseline],
  );

  // Auto-generate & preflight when parameters change (keeps default UX 1-step without "Generate -> Confirm" dance)
  useEffect(() => {
    setAutoGenerating(false);
    if (!open || !client || !projectId || !projectConfig || template !== "multi_step" || !directoryScopeReady) return;
    if (advancedDirty || (modelConfigured && useModelForPlan)) return;
    const goalText = effectiveGoal;
    if (!goalText) {
      setEditablePlan(null);
      setPreflight(null);
      return;
    }
    if (preset === "parallel") {
      const nonEmpty = parallelGroups.filter((g) => g.length > 0);
      if (parallelGroups.length < 2 || nonEmpty.length < parallelGroups.length) {
        setEditablePlan(null);
        setPreflight(null);
        return;
      }
    }
    if ((codingMode !== "auto" && !codingEngine) || (reviewMode !== "auto" && !reviewEngine)) {
      return;
    }

    let cancelled = false;
    setAutoGenerating(true);
    setEditablePlan(null);
    setPreflight(null);
    const timer = setTimeout(() => {
      void client
        .generatePlan({
          project_id: projectId,
          title: deriveTitle(title, goal),
          goal: goalText,
          target_files: preset === "standard" && effectiveTargetFiles.length > 0 ? effectiveTargetFiles : null,
          require_failing_baseline: requireFailingBaseline,
          use_model: false,
          preset: apiPreset,
          parallel_groups: preset === "parallel" ? parallelGroups : null,
          coding_engine: codingMode === "auto" ? null : codingEngine,
          coding_engine_mode: codingMode,
          review_engine: reviewMode === "auto" ? null : reviewEngine,
          review_engine_mode: reviewMode,
        })
        .then((res) => {
          if (cancelled) return;
          setEditablePlan(toEditorPlan(res.plan));
          setPreflight(res.preflight ?? null);
          setRecalledMemories(res.recalled_memories || []);
          setGuardHints(res.guard_hints || []);
          setComposerError("");
          setSelectedPreviewNode((prev) =>
            prev && res.plan.nodes.some((n) => n.id === prev) ? prev : (res.plan.nodes[0]?.id ?? ""),
          );
        })
        .catch((err) => {
          if (!cancelled) {
            setComposerError(err instanceof Error ? err.message : String(err));
          }
        })
        .finally(() => {
          if (!cancelled) setAutoGenerating(false);
        });
    }, 320);

    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [
    open,
    client,
    projectId,
    projectConfig,
    directoryScopeReady,
    template,
    advancedDirty,
    modelConfigured,
    useModelForPlan,
    title,
    goal,
    effectiveGoal,
    preset,
    apiPreset,
    effectiveTargetFiles,
    parallelGroups,
    requireFailingBaseline,
    codingMode,
    codingEngine,
    reviewMode,
    reviewEngine,
  ]); // eslint-disable-line react-hooks/exhaustive-deps

  // Re-run preflight when manual DAG edits change cleanPlan
  useEffect(() => {
    if (!open || !client || !projectId || template !== "multi_step" || !cleanPlan || !advancedDirty) {
      return;
    }
    let cancelled = false;
    const timer = setTimeout(() => {
      void client
        .preflightPlan(cleanPlan)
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
  }, [open, client, projectId, template, cleanPlan, advancedDirty]);

  // Close modal overlay on Escape
  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  if (!open) return null;

  const runManualGenerate = async (targetPreset: PresetKind) => {
    if (!client || !projectId || !effectiveGoal) {
      setComposerError("请先填写任务目标。");
      return;
    }
    setComposerError("");
    setPendingRegenerate(null);
    if (targetPreset === "parallel") {
      if (parallelGroups.length < 2 || parallelGroups.some((g) => g.length === 0)) {
        setComposerError("并行分组要求每个分组至少分配一个互不重叠的目标文件。");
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
      const nextApiPreset = targetPreset === "parallel"
        ? "parallel"
        : includeResearch
          ? "research_standard"
          : "standard";
      const res = await client.generatePlan({
        project_id: projectId,
        title: deriveTitle(title, goal),
        goal: effectiveGoal,
        target_files: targetPreset === "standard" && effectiveTargetFiles.length > 0 ? effectiveTargetFiles : null,
        require_failing_baseline: requireFailingBaseline,
        use_model: targetPreset === "standard" && modelConfigured && useModelForPlan,
        preset: nextApiPreset,
        parallel_groups: targetPreset === "parallel" ? parallelGroups : null,
        coding_engine: codingMode === "auto" ? null : codingEngine,
        coding_engine_mode: codingMode,
        review_engine: reviewMode === "auto" ? null : reviewEngine,
        review_engine_mode: reviewMode,
      });
      setEditablePlan(toEditorPlan(res.plan));
      setAdvancedDirty(false);
      setDraftPrefillNotice(false);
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

  const requestRegenerate = (targetPreset: PresetKind = preset) => {
    if (advancedDirty && editablePlan) {
      setPendingRegenerate(targetPreset);
      return;
    }
    void runManualGenerate(targetPreset);
  };

  const toggleStandardFile = (path: string) => {
    setSelectedTargets((prev) =>
      prev.includes(path) ? prev.filter((item) => item !== path) : [...prev, path],
    );
  };

  const findGroupOfFile = (path: string): number =>
    parallelGroups.findIndex((grp) => grp.some((p) => p.toLowerCase() === path.toLowerCase()));

  const toggleParallelFile = (path: string) => {
    setParallelGroups((prev) => {
      const targetIdx = Math.min(activeGroupIdx, prev.length - 1);
      const alreadyInTarget = prev[targetIdx]?.some((p) => p.toLowerCase() === path.toLowerCase());
      return prev.map((grp, idx) => {
        const without = grp.filter((p) => p.toLowerCase() !== path.toLowerCase());
        if (idx === targetIdx && !alreadyInTarget) {
          return [...without, path];
        }
        return without;
      });
    });
  };

  const addDirectoryTargets = () => {
    if (!activeDirectory) return;
    if (advancedDirty) {
      setScopeError("当前路线有手动编辑。请先重新生成路线，或在高级编辑中调整目标文件。");
      return;
    }
    const files = allowedPaths.filter((path) => path.startsWith(activeDirectory));
    const pathsInOtherGroups = new Set(parallelGroups
      .filter((_, index) => index !== activeGroupIdx)
      .flat()
      .map((path) => path.toLowerCase()));
    if (preset === "parallel" && files.some((path) => pathsInOtherGroups.has(path.toLowerCase()))) {
      setScopeError("目录包含其他分组已选的文件。请展开目录，逐个选取未分配的文件。");
      return;
    }
    const previouslySelected = preset === "standard" ? selectedTargets : parallelGroups.flat();
    if (new Set([...previouslySelected, ...files]).size > 20) {
      setScopeError("任务最多可指定 20 个目标文件。请选择更小的目录或逐个添加。");
      return;
    }
    setScopeError("");
    setEditablePlan(null);
    setPreflight(null);
    if (preset === "standard") {
      setSelectedTargets((prev) => [...new Set([...prev, ...files])]);
    } else {
      setParallelGroups((prev) => prev.map((group, index) =>
        index === activeGroupIdx ? [...new Set([...group, ...files])] : group,
      ));
    }
  };

  const addParallelGroup = () => {
    if (parallelGroups.length >= 6) return;
    setParallelGroups((prev) => {
      const next = [...prev, []];
      setActiveGroupIdx(next.length - 1);
      return next;
    });
  };

  const removeParallelGroup = (idx: number) => {
    if (parallelGroups.length <= 2) return;
    setParallelGroups((prev) => prev.filter((_, i) => i !== idx));
    setActiveGroupIdx((cur) => Math.max(0, Math.min(cur, parallelGroups.length - 2)));
  };

  const applyProfile = (profile: PlanProfile) => {
    setTemplate("multi_step");
    setPreset(profile.preset);
    setIncludeResearch(profile.include_research);
    setCodingMode(profile.coding_mode);
    setCodingEngine(profile.coding_engine ?? "");
    setReviewMode(profile.review_mode);
    setReviewEngine(profile.review_engine ?? "");
    setRequireFailingBaseline(profile.require_failing_baseline);
    setAdvancedDirty(false);
    if (profile.preset === "parallel") {
      const nextGroups = profile.default_parallel_groups.length >= 2
        ? profile.default_parallel_groups.map((g) => [...g])
        : [[], []];
      setParallelGroups(nextGroups);
      setActiveGroupIdx(0);
    } else {
      setSelectedTargets([...profile.default_target_files]);
      setManualTargetsInput(profile.default_target_files.join(", "));
    }
    setProfileMessage(`已载入方案「${profile.name}」`);
  };

  const handleSaveProfile = async () => {
    if (!client || !projectId || !profileNameInput.trim()) return;
    setComposerError("");
    setProfileMessage("");
    try {
      const saved = await client.savePlanProfile(projectId, {
        name: profileNameInput.trim(),
        preset,
        include_research: preset === "standard" && includeResearch,
        coding_engine: codingMode === "auto" ? null : codingEngine || null,
        coding_mode: codingMode,
        review_engine: reviewMode === "auto" ? null : reviewEngine || null,
        review_mode: reviewMode,
        require_failing_baseline: requireFailingBaseline,
        default_target_files: preset === "standard" ? effectiveTargetFiles : [],
        default_parallel_groups: preset === "parallel" ? parallelGroups.filter((g) => g.length > 0) : [],
      });
      setProfiles((prev) => [saved, ...prev.filter((p) => p.id !== saved.id)]);
      setProfileNameInput("");
      setSavingProfile(false);
      setProfileMessage(`已保存项目方案「${saved.name}」`);
    } catch (err) {
      setComposerError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleDeleteProfile = async (profileId: string) => {
    if (!client || !projectId) return;
    try {
      await client.deletePlanProfile(projectId, profileId);
      setProfiles((prev) => prev.filter((p) => p.id !== profileId));
      setConfirmDeleteProfileId(null);
      setProfileMessage("已删除项目方案。");
    } catch (err) {
      setComposerError(err instanceof Error ? err.message : String(err));
    }
  };

  const updateNode = (uid: string, patch: Partial<EditorPlanNode>) => {
    setAdvancedDirty(true);
    setEditablePlan((prev) => {
      if (!prev) return prev;
      return {
        ...prev,
        nodes: prev.nodes.map((n) => (n._uid === uid ? { ...n, ...patch } : n)),
      };
    });
  };

  const toggleNodeDependency = (uid: string, depId: string) => {
    setAdvancedDirty(true);
    setEditablePlan((prev) => {
      if (!prev) return prev;
      return {
        ...prev,
        nodes: prev.nodes.map((n) => {
          if (n._uid !== uid) return n;
          const exists = n.depends_on.includes(depId);
          const nextDeps = exists ? n.depends_on.filter((d) => d !== depId) : [...n.depends_on, depId];
          return { ...n, depends_on: nextDeps };
        }),
      };
    });
  };

  const renameNodeId = (uid: string, rawNextId: string) => {
    setAdvancedDirty(true);
    setEditablePlan((prev) => {
      if (!prev) return prev;
      const target = prev.nodes.find((n) => n._uid === uid);
      if (!target) return prev;
      const oldId = target.id;
      const nextId = rawNextId;
      const oldIdDuplicated = prev.nodes.filter((n) => n.id === oldId).length > 1;
      const shouldCascade = Boolean(oldId && nextId.trim() && oldId !== nextId && !oldIdDuplicated);
      if (shouldCascade && selectedPreviewNode === oldId) {
        setSelectedPreviewNode(nextId);
      }
      return {
        ...prev,
        nodes: prev.nodes.map((n) => {
          if (n._uid === uid) return { ...n, id: nextId };
          if (shouldCascade && n.depends_on.includes(oldId)) {
            return { ...n, depends_on: n.depends_on.map((dep) => (dep === oldId ? nextId : dep)) };
          }
          return n;
        }),
      };
    });
  };

  const addNodeByIntent = (intent: "research" | "coding" | "merge" | "review") => {
    setAdvancedDirty(true);
    setEditablePlan((prev) => {
      if (!prev) return prev;
      const existingIds = new Set(prev.nodes.map((n) => n.id));
      const nodes = [...prev.nodes];

      if (intent === "research") {
        const newId = nextUniqueId("research", existingIds);
        const newNode: EditorPlanNode = {
          _uid: nextUid(),
          id: newId,
          role: "Research",
          depends_on: [],
          input: "repo_scope",
          artifact: `${newId}_findings`,
          acceptance: "梳理受影响文件与约束条件",
          target_files: [],
          _targetFilesText: "",
        };
        const updated = nodes.map((n) =>
          n.role === "Coding" && !n.merge_candidates && n.depends_on.length === 0
            ? { ...n, depends_on: [newId] }
            : n,
        );
        setSelectedPreviewNode(newId);
        return { ...prev, nodes: [newNode, ...updated] };
      }

      if (intent === "merge") {
        const writeCodings = nodes.filter((n) => n.role === "Coding" && !n.merge_candidates);
        const newId = nextUniqueId("merge_candidates", existingIds);
        const mergeNode: EditorPlanNode = {
          _uid: nextUid(),
          id: newId,
          role: "Coding",
          merge_candidates: true,
          depends_on: writeCodings.map((n) => n.id),
          input: "parallel_candidates",
          artifact: "integrated_candidate",
          acceptance: "宿主合并并行分支候选并通过完整回归测试",
          target_files: [],
          _targetFilesText: "",
        };
        const reviewIdx = nodes.findIndex((n) => n.role === "Review");
        const nextNodes = nodes.map((n) => (n.role === "Review" ? { ...n, depends_on: [newId] } : n));
        if (reviewIdx >= 0) nextNodes.splice(reviewIdx, 0, mergeNode);
        else nextNodes.push(mergeNode);
        setSelectedPreviewNode(newId);
        return { ...prev, nodes: nextNodes };
      }

      if (intent === "review") {
        const mergeNode = nodes.find((n) => n.merge_candidates);
        const lastCoding = [...nodes].reverse().find((n) => n.role === "Coding");
        const deps = mergeNode ? [mergeNode.id] : lastCoding ? [lastCoding.id] : [];
        const newId = nextUniqueId("review", existingIds);
        const reviewNode: EditorPlanNode = {
          _uid: nextUid(),
          id: newId,
          role: "Review",
          depends_on: deps,
          input: "candidate_diff",
          artifact: "review_verdict",
          acceptance: "独立审查变更 diff 与回归证据",
          target_files: [],
          _targetFilesText: "",
        };
        setSelectedPreviewNode(newId);
        return { ...prev, nodes: [...nodes, reviewNode] };
      }

      const researchNodes = nodes.filter((n) => n.role === "Research");
      const deps = researchNodes.length > 0 ? [researchNodes[researchNodes.length - 1].id] : [];
      const newId = nextUniqueId("coding", existingIds);
      const defaultFiles = allowedPaths.slice(0, 1);
      const codingNode: EditorPlanNode = {
        _uid: nextUid(),
        id: newId,
        role: "Coding",
        depends_on: deps,
        input: deps.length > 0 ? "research_findings" : "scope",
        artifact: `${newId}_candidate`,
        acceptance: "完成授权文件修改并通过回归测试",
        target_files: defaultFiles,
        _targetFilesText: defaultFiles.join(", "),
      };
      const mergeIdx = nodes.findIndex((n) => n.merge_candidates);
      const reviewIdx = nodes.findIndex((n) => n.role === "Review");
      const insertIdx = mergeIdx >= 0 ? mergeIdx : reviewIdx >= 0 ? reviewIdx : nodes.length;
      const nextNodes = nodes.map((n) =>
        n.merge_candidates ? { ...n, depends_on: Array.from(new Set([...n.depends_on, newId])) } : n,
      );
      nextNodes.splice(insertIdx, 0, codingNode);
      setSelectedPreviewNode(newId);
      return { ...prev, nodes: nextNodes };
    });
  };

  const removeNode = (uid: string) => {
    setAdvancedDirty(true);
    setEditablePlan((prev) => {
      if (!prev) return prev;
      const target = prev.nodes.find((n) => n._uid === uid);
      if (!target) return prev;
      const removedId = target.id;
      const remaining = prev.nodes
        .filter((n) => n._uid !== uid)
        .map((n) =>
          n.depends_on.includes(removedId)
            ? { ...n, depends_on: n.depends_on.filter((dep) => dep !== removedId) }
            : n,
        );
      if (selectedPreviewNode === removedId) {
        setSelectedPreviewNode(remaining[0]?.id ?? "");
      }
      return { ...prev, nodes: remaining };
    });
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!client || !projectId || !effectiveGoal) {
      setComposerError("请先填写任务目标。");
      return;
    }
    if (template === "multi_step" && (!directoryScopeReady || autoGenerating || !cleanPlan || !preflight || preflight.blocking)) {
      setComposerError("请先确认当前目标文件与预检路线。");
      return;
    }
    setComposerError("");
    setBusy(true);
    try {
      const finalTitle = deriveTitle(title, goal);
      const body: Record<string, unknown> = {
        project_id: projectId,
        submission_key: `ui-${Date.now()}-${Math.random().toString(16).slice(2, 8)}`,
        title: finalTitle,
        goal: effectiveGoal,
      };
      if (template === "multi_step") {
        if (!cleanPlan) return;
        const report = await client.preflightPlan(cleanPlan);
        setPreflight(report);
        if (report.blocking || !report.plan) {
          setComposerError(report.issues.map((i) => i.message).join("；") || "路线预检未通过");
          return;
        }
        body.custom_plan = {
          project_id: report.plan.project_id,
          template: "multi_step",
          target_files: report.plan.target_files,
          require_failing_baseline: report.plan.require_failing_baseline,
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
          target_files: effectiveTargetFiles,
          require_failing_baseline: requireFailingBaseline,
        };
      }
      const created = await client.submitTask(body);
      setEditablePlan(null);
      setAdvancedDirty(false);
      setPreflight(null);
      setResubmitFromId(null);
      setFailureHint("");
      await onCreated(created);
      onClose();
    } catch (err) {
      setComposerError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const previewItems = cleanPlan
    ? buildGraphItemsFromPlan(cleanPlan.nodes, preflight?.node_routes, true)
    : [];

  const selectedRoute = preflight?.node_routes.find((r) => r.node_id === selectedPreviewNode) ?? null;
  const selectedPlanNode = editablePlan?.nodes.find((n) => n.id === selectedPreviewNode) ?? null;
  const selectedNodeIssues = (preflight?.issues ?? []).filter((i) => i.node_ids.includes(selectedPreviewNode));
  const selectedNodeWarnings = (preflight?.warnings ?? []).filter((w) => w.node_ids.includes(selectedPreviewNode));
  const hasMergeNode = Boolean(editablePlan?.nodes.some((n) => n.merge_candidates));
  const hasReviewNode = Boolean(editablePlan?.nodes.some((n) => n.role === "Review"));
  const parallelReady = preset !== "parallel" || (parallelGroups.length >= 2 && parallelGroups.every((g) => g.length > 0));
  const canStart = Boolean(
    !busy
    && !autoGenerating
    && projectId
    && effectiveGoal
    && parallelReady
    && (template !== "multi_step" || (directoryScopeReady && editablePlan && preflight && !preflight.blocking)),
  );

  return (
    <div
      className="composer-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label="新建编排任务"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
    <section className="card composer-drawer">
      <div className="row" style={{ justifyContent: "space-between", marginBottom: 10 }}>
        <div>
          <h2 style={{ margin: 0 }}>
            {resubmitFromId ? `修改后重投（基于 ${resubmitFromId.slice(0, 8)}）` : `新建任务（${projectName || "未选择项目"}）`}
          </h2>
          <div className="muted">填目标 → 选文件 → 自动预检无阻断后一键开始</div>
        </div>
        <button type="button" className="btn sm" onClick={onClose}>
          关闭
        </button>
      </div>

      {composerError && <div className="error-banner">{composerError}</div>}
      {profileMessage && <div className="ok-banner" style={{ marginBottom: 8 }}>{profileMessage}</div>}

      {resubmitFromId && failureHint && (
        <div className="warn-banner" style={{ marginBottom: 10 }}>
          <div className="row" style={{ justifyContent: "space-between", marginBottom: 4 }}>
            <strong>检测到原任务失败/退回上下文（提交将创建新任务，保留原记录）</strong>
            <label className="check-row">
              <input
                type="checkbox"
                checked={attachFailureHint}
                onChange={(e) => setAttachFailureHint(e.target.checked)}
              />
              附加纠偏说明到本次目标
            </label>
          </div>
          <div className="mono" style={{ whiteSpace: "pre-wrap", fontSize: 12 }}>{failureHint}</div>
        </div>
      )}

      {draftPrefillNotice && (
        <div className="ok-banner" style={{ marginBottom: 10 }}>
          已从聊天草稿填充并自动预检；确认右侧路线无误后直接点击「开始执行」。
        </div>
      )}

      {pendingRegenerate && (
        <div className="warn-banner" style={{ marginBottom: 10 }}>
          <div className="row" style={{ justifyContent: "space-between" }}>
            <span>当前包含高级节点手动编辑，重新生成将覆盖这些修改。是否继续？</span>
            <div className="row" style={{ gap: 6 }}>
              <button
                type="button"
                className="btn danger sm"
                onClick={() => void runManualGenerate(pendingRegenerate)}
              >
                确认覆盖并重新生成
              </button>
              <button
                type="button"
                className="btn sm"
                onClick={() => setPendingRegenerate(null)}
              >
                保留手动编辑
              </button>
            </div>
          </div>
        </div>
      )}

      {projectConfig && (
        <div className="profile-bar">
          <span className="muted" style={{ fontSize: 12 }}>项目方案：</span>
          {profiles.map((prof) => (
            <span key={prof.id} className="profile-pill">
              <button
                type="button"
                className="profile-apply"
                title={`载入方案：${prof.preset}${prof.include_research ? " + 先调研" : ""}`}
                onClick={() => {
                  setConfirmDeleteProfileId(null);
                  applyProfile(prof);
                }}
              >
                {prof.name}
              </button>
              {confirmDeleteProfileId === prof.id ? (
                <>
                  <button
                    type="button"
                    className="profile-del profile-del-confirm"
                    onClick={() => void handleDeleteProfile(prof.id)}
                  >
                    确认删
                  </button>
                  <button
                    type="button"
                    className="profile-del"
                    onClick={() => setConfirmDeleteProfileId(null)}
                  >
                    取消
                  </button>
                </>
              ) : (
                <button
                  type="button"
                  className="profile-del"
                  aria-label={`删除方案 ${prof.name}`}
                  onClick={() => setConfirmDeleteProfileId(prof.id)}
                >
                  ×
                </button>
              )}
            </span>
          ))}
          {savingProfile ? (
            <span className="row" style={{ gap: 4 }}>
              <input
                aria-label="方案名称"
                placeholder="输入方案名（如 后端热修）"
                value={profileNameInput}
                onChange={(e) => setProfileNameInput(e.target.value)}
                style={{ width: 170, padding: "4px 8px", fontSize: 12 }}
              />
              <button type="button" className="btn sm primary" onClick={() => void handleSaveProfile()}>
                保存
              </button>
              <button type="button" className="btn sm" onClick={() => setSavingProfile(false)}>
                取消
              </button>
            </span>
          ) : (
            <button
              type="button"
              className="btn sm"
              onClick={() => {
                setSavingProfile(true);
                setProfileMessage("");
              }}
            >
              + 保存为项目方案
            </button>
          )}
        </div>
      )}

      <form onSubmit={handleSubmit}>
        <div className="composer-grid">
          <div>
            <div className="field">
              <label>任务目标（必填）</label>
              <textarea
                rows={3}
                placeholder="描述要修改的功能、修复的缺陷或验收要求..."
                value={goal}
                onChange={(e) => setGoal(e.target.value)}
              />
            </div>

            <div className="field">
              <label>任务标题（可选，留空自动从目标首行生成）</label>
              <input
                placeholder="例如：修复 CSV 空行导入"
                value={title}
                onChange={(e) => setTitle(e.target.value)}
              />
            </div>

            {template === "multi_step" && (
              <>
                <div className="preset-grid" style={{ gridTemplateColumns: "repeat(2, minmax(0, 1fr))" }}>
                  <button
                    type="button"
                    className={`preset-btn ${preset === "standard" ? "selected" : ""}`}
                    onClick={() => {
                      setPreset("standard");
                      setAdvancedDirty(false);
                    }}
                  >
                    <div className="title">标准：编码 → 独立审查</div>
                    <div className="desc">默认直达，沿用项目 CLI 配置</div>
                  </button>
                  <button
                    type="button"
                    className={`preset-btn ${preset === "parallel" ? "selected" : ""}`}
                    onClick={() => {
                      setPreset("parallel");
                      setAdvancedDirty(false);
                    }}
                  >
                    <div className="title">并行分组：多组编码 → 汇聚 → 审查</div>
                    <div className="desc">按互斥文件分组并行，自动汇聚终审</div>
                  </button>
                </div>

                {preset === "parallel" && (
                  <div className="parallel-groups-box">
                    <div className="row" style={{ justifyContent: "space-between", marginBottom: 6 }}>
                      <strong style={{ fontSize: 12 }}>并行文件分组（点击分组后，在下方勾选文件分配）</strong>
                      <button
                        type="button"
                        className="btn sm"
                        disabled={parallelGroups.length >= 6}
                        onClick={addParallelGroup}
                      >
                        + 新增分组
                      </button>
                    </div>
                    <div className="parallel-group-grid">
                      {parallelGroups.map((grp, idx) => (
                        <div
                          key={idx}
                          className={`parallel-group-card ${activeGroupIdx === idx ? "active" : ""}`}
                        >
                          <div className="row row-between mb-xs">
                            <button
                              type="button"
                              className="parallel-group-select"
                              aria-pressed={activeGroupIdx === idx}
                              onClick={() => setActiveGroupIdx(idx)}
                            >
                              分组 {idx + 1} ({grp.length})
                            </button>
                            {parallelGroups.length > 2 && (
                              <button
                                type="button"
                                className="btn danger sm"
                                onClick={() => removeParallelGroup(idx)}
                              >
                                删
                              </button>
                            )}
                          </div>
                          {grp.length === 0 ? (
                            <div className="muted text-xs">选中此分组后，点击下方文件分配</div>
                          ) : (
                            <div className="chip-list mt-0">
                              {grp.map((f) => (
                                <button
                                  key={f}
                                  type="button"
                                  className="chip-btn selected"
                                  title="点击移出该分组"
                                  onClick={() => {
                                    setParallelGroups((prev) =>
                                      prev.map((g, gi) => (gi === idx ? g.filter((p) => p !== f) : g)),
                                    );
                                  }}
                                >
                                  {f} ×
                                </button>
                              ))}
                            </div>
                          )}
                        </div>
                      ))}
                    </div>
                  </div>
                )}

                <div className="file-picker-box">
                  <div className="row" style={{ justifyContent: "space-between", marginBottom: 6 }}>
                    <label style={{ margin: 0, fontSize: 12, fontWeight: 600 }}>
                      {preset === "standard"
                        ? `确认目标文件（已选 ${selectedTargets.length}，不选则按目标自动匹配）`
                        : `从授权白名单点选文件 → 加入「分组 ${Math.min(activeGroupIdx + 1, parallelGroups.length)}」`}
                    </label>
                    {preset === "standard" && selectedTargets.length > 0 && (
                      <button
                        type="button"
                        className="btn sm"
                        onClick={() => setSelectedTargets([])}
                      >
                        清空（自动匹配）
                      </button>
                    )}
                  </div>
                  {scopeError && <p className="muted" role="status">{scopeError}</p>}
                  {!directoryScopeReady ? (
                    !scopeError && <p className="muted">正在读取基线上的授权文件…</p>
                  ) : allowedPaths.length > 0 ? (
                    <>
                      {directories.length > 0 && (
                        <div className="row" style={{ marginBottom: 6 }}>
                          <select
                            aria-label="按目录筛选授权文件"
                            value={activeDirectory}
                            onChange={(event) => {
                              setDirectory(event.target.value);
                              setScopeError("");
                            }}
                          >
                            <option value="">所有目录</option>
                            {directories.map((path) => <option key={path}>{path}</option>)}
                          </select>
                          {activeDirectory && (
                            <button type="button" className="btn sm" onClick={addDirectoryTargets}>
                              添加目录内全部授权文件
                            </button>
                          )}
                        </div>
                      )}
                      <input
                        aria-label="搜索授权文件"
                        placeholder={`搜索 ${allowedPaths.length} 个授权文件...`}
                        value={fileFilter}
                        onChange={(e) => setFileFilter(e.target.value)}
                        style={{ marginBottom: 6, padding: "5px 8px", fontSize: 12 }}
                      />
                      <div className="file-picker-list">
                        {filteredPaths.length === 0 ? (
                          <span className="muted" style={{ fontSize: 12 }}>无匹配授权文件</span>
                        ) : (
                          filteredPaths.map((p) => {
                            if (preset === "standard") {
                              const checked = selectedTargets.includes(p);
                              return (
                                <button
                                  key={p}
                                  type="button"
                                  className={`chip-btn ${checked ? "selected" : ""}`}
                                  onClick={() => toggleStandardFile(p)}
                                >
                                  {checked ? "✓ " : "+ "}
                                  {p}
                                </button>
                              );
                            }
                            const ownerIdx = findGroupOfFile(p);
                            const inActive = ownerIdx === activeGroupIdx;
                            return (
                              <button
                                key={p}
                                type="button"
                                className={`chip-btn ${inActive ? "selected" : ownerIdx >= 0 ? "assigned-other" : ""}`}
                                title={ownerIdx >= 0 && !inActive ? `当前在分组 ${ownerIdx + 1}，点击移入分组 ${activeGroupIdx + 1}` : undefined}
                                onClick={() => toggleParallelFile(p)}
                              >
                                {ownerIdx >= 0 ? `[组${ownerIdx + 1}] ` : "+ "}
                                {p}
                              </button>
                            );
                          })
                        )}
                      </div>
                    </>
                  ) : projectConfig ? (
                    <p className="muted">当前基线没有匹配的授权文件，请检查项目授权配置。</p>
                  ) : (
                    <input
                      placeholder="项目尚未配置 allowed_paths，可先去设置页保存，或在此手填文件（逗号分隔）"
                      value={manualTargetsInput}
                      onChange={(e) => setManualTargetsInput(e.target.value)}
                    />
                  )}
                </div>
              </>
            )}

            {template === "repo_change" && (
              <div className="field">
                <label>目标修改文件（逗号分隔）</label>
                <input
                  placeholder="例如 src/app.py"
                  value={manualTargetsInput}
                  onChange={(e) => setManualTargetsInput(e.target.value)}
                />
              </div>
            )}

            <div className="advanced-toggle-bar">
              <button
                type="button"
                className="btn sm"
                onClick={() => setShowAdvancedSettings((v) => !v)}
              >
                {showAdvancedSettings ? "收起高级设置" : "高级设置"}
                {nonDefaultBadges.length > 0 && ` (${nonDefaultBadges.join(" · ")})`}
              </button>
              {template === "multi_step" && editablePlan && (
                <button
                  type="button"
                  className="btn sm"
                  onClick={() => setShowAdvancedNodes((v) => !v)}
                >
                  {showAdvancedNodes ? "收起节点编辑" : `节点编排 (${editablePlan.nodes.length})`}
                </button>
              )}
            </div>

            {showAdvancedSettings && (
              <div className="advanced-panel">
                <div className="row" style={{ marginBottom: 8 }}>
                  <div className="field" style={{ flex: 1, marginBottom: 0 }}>
                    <label>执行模板</label>
                    <select
                      aria-label="任务模板"
                      value={template}
                      onChange={(e) => {
                        setTemplate(e.target.value as "multi_step" | "repo_change" | "csv_blank_line" | "none");
                        setEditablePlan(null);
                        setAdvancedDirty(false);
                        setPreflight(null);
                      }}
                    >
                      <option value="multi_step">多步骤 DAG 编排（默认）</option>
                      <option value="repo_change">通用仓库模板 (repo_change)</option>
                      <option value="csv_blank_line">CSV 验收模板</option>
                      <option value="none">轻量模拟步骤</option>
                    </select>
                  </div>
                </div>

                {template === "multi_step" && (
                  <div className="row" style={{ marginBottom: 8 }}>
                    <div className="field" style={{ flex: 1, marginBottom: 0 }}>
                      <label>Coding 调度模式</label>
                      <div className="row" style={{ flexWrap: "nowrap" }}>
                        <select
                          value={codingMode}
                          onChange={(e) => setCodingMode(e.target.value as EngineMode)}
                          style={{ width: 92 }}
                        >
                          <option value="auto">自动</option>
                          <option value="prefer">优先</option>
                          <option value="lock">锁定</option>
                        </select>
                        <ExecutionTargetSelect
                          role="coding"
                          disabled={codingMode === "auto"}
                          value={codingEngine}
                          onChange={setCodingEngine}
                          emptyLabel="选择环境与 Coding CLI"
                          executionOptions={executionOptions}
                          fallbackEngines={codingEngines}
                          engineHealth={engineHealth}
                          projectId={projectId}
                          codingCliProjects={codingCliProjects}
                          reviewCliProjects={reviewCliProjects}
                          allowedRuntimes={projectConfig?.allowed_runtimes}
                          ariaLabel="Coding 运行环境与 CLI"
                        />
                      </div>
                    </div>
                    <div className="field" style={{ flex: 1, marginBottom: 0 }}>
                      <label>Review 调度模式</label>
                      <div className="row" style={{ flexWrap: "nowrap" }}>
                        <select
                          value={reviewMode}
                          onChange={(e) => setReviewMode(e.target.value as EngineMode)}
                          style={{ width: 92 }}
                        >
                          <option value="auto">自动</option>
                          <option value="prefer">优先</option>
                          <option value="lock">锁定</option>
                        </select>
                        <ExecutionTargetSelect
                          role="review"
                          disabled={reviewMode === "auto"}
                          value={reviewEngine}
                          onChange={setReviewEngine}
                          emptyLabel="选择环境与 Review CLI"
                          executionOptions={executionOptions}
                          fallbackEngines={reviewEngines}
                          engineHealth={engineHealth}
                          projectId={projectId}
                          codingCliProjects={codingCliProjects}
                          reviewCliProjects={reviewCliProjects}
                          allowedRuntimes={projectConfig?.allowed_runtimes}
                          ariaLabel="Review 运行环境与 CLI"
                        />
                      </div>
                    </div>
                  </div>
                )}

                <div className="row" style={{ gap: 12 }}>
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
                    <>
                      <label className="check-row" title="使用后端 research_standard 预设，先只读分析再编码">
                        <input
                          type="checkbox"
                          checked={includeResearch}
                          onChange={(e) => {
                            setIncludeResearch(e.target.checked);
                            setAdvancedDirty(false);
                          }}
                        />
                        先执行只读调研
                      </label>
                      <label className="check-row">
                        <input
                          type="checkbox"
                          disabled={!modelConfigured}
                          checked={modelConfigured && useModelForPlan}
                          onChange={(e) => setUseModelForPlan(e.target.checked)}
                        />
                        由模型生成计划
                      </label>
                    </>
                  )}
                </div>
              </div>
            )}

            <div className="row" style={{ justifyContent: "flex-end", marginTop: 10 }}>
              {template === "multi_step" && (advancedDirty || (modelConfigured && useModelForPlan)) && (
                <button
                  type="button"
                  className="btn"
                  disabled={busy || !projectId || !effectiveGoal}
                  onClick={() => requestRegenerate(preset)}
                >
                  {modelConfigured && useModelForPlan ? "由模型生成并预检" : "重新生成并预检"}
                </button>
              )}
              <button
                type="submit"
                className="btn primary"
                disabled={!canStart}
              >
                {busy
                  ? "提交中..."
                  : autoGenerating
                    ? "预检中..."
                    : template === "multi_step"
                      ? "开始执行"
                      : "提交任务"}
              </button>
            </div>
          </div>

          <div className="composer-preview">
            <div className="row" style={{ justifyContent: "space-between", marginBottom: 6 }}>
              <strong>实时路线预检与交付预览</strong>
              <div className="row" style={{ gap: 6 }}>
                {autoGenerating && <span className="badge RUNNING">预检中</span>}
                {advancedDirty && <span className="badge WAITING_APPROVAL">已手动编辑节点</span>}
                {preflight && !autoGenerating && (
                  <span className={`badge ${preflight.blocking ? "BLOCKED" : "SUCCEEDED"}`}>
                    {preflight.blocking ? `存在 ${preflight.issues.length} 项阻塞` : "预检通过"}
                  </span>
                )}
              </div>
            </div>

            {!editablePlan ? (
              <p className="muted">
                {preset === "parallel"
                  ? "为每个分组至少点选 1 个文件后，此处自动生成并行汇聚路线并执行预检。"
                  : "输入任务目标后，此处自动生成执行路线并验证 CLI 路由与异构审查可行性。"}
              </p>
            ) : (
              <>
                <OrchestrationGraph
                  items={previewItems}
                  selectedNodeId={selectedPreviewNode}
                  onSelectNode={setSelectedPreviewNode}
                  issues={preflight?.issues ?? []}
                  warnings={preflight?.warnings ?? []}
                />

                {preflight?.delivery_preview?.write_scope.length ? (
                  <details>
                    <summary>本次可写文件（{preflight.delivery_preview.write_scope.length}）</summary>
                    <ul className="mono">
                      {preflight.delivery_preview.write_scope.map((path) => <li key={path}>{path}</li>)}
                    </ul>
                  </details>
                ) : null}

                {selectedPreviewNode && (
                  <div className="preview-route-card">
                    {selectedPreviewNode === HUMAN_APPROVAL_NODE_ID ? (
                      <>
                        <div className="row" style={{ justifyContent: "space-between", marginBottom: 4 }}>
                          <strong>人工审批与分支交付</strong>
                          <span className="badge active">Approval</span>
                        </div>
                        {preflight?.delivery_preview ? (
                          <div className="detail-kv">
                            <div>
                              <span className="muted">最终候选：</span>
                              <span className="mono">{preflight.delivery_preview.final_candidate_node || "-"}</span>
                              {" · "}
                              <span className="muted">终审：</span>
                              <span className="mono">{preflight.delivery_preview.final_review_node || "-"}</span>
                            </div>
                            <div>
                              <span className="muted">基线：</span>
                              <span className="mono">
                                {preflight.delivery_preview.base_ref || "-"}
                                {preflight.delivery_preview.base_commit
                                  ? ` (${preflight.delivery_preview.base_commit.slice(0, 8)})`
                                  : ""}
                              </span>
                              {" · "}
                              <span className="muted">退回上限：</span>
                              {preflight.delivery_preview.review_limit} 轮
                            </div>
                            {preflight.delivery_preview.write_scope.length > 0 && (
                              <div>
                                <span className="muted">写入范围：</span>
                                <span className="mono">{preflight.delivery_preview.write_scope.join(", ")}</span>
                              </div>
                            )}
                          </div>
                        ) : (
                          <div className="muted">请先消除阻塞项以生成交付预览。</div>
                        )}
                      </>
                    ) : selectedRoute || selectedPlanNode ? (
                      <>
                        <div className="row" style={{ justifyContent: "space-between", marginBottom: 4 }}>
                          <strong className="mono">
                            节点：{selectedRoute?.node_id ?? selectedPlanNode?.id}
                          </strong>
                          <span className="dag-role-chip">
                            {selectedRoute?.merge_candidates || selectedPlanNode?.merge_candidates
                              ? "宿主汇聚"
                              : selectedRoute?.role ?? selectedPlanNode?.role}
                          </span>
                        </div>
                        <div className="detail-kv">
                          <div>
                            <span className="muted">计划执行：</span>
                            <span className="mono">
                              {formatExecutionTarget(
                                selectedRoute?.planned_engine ?? selectedPlanNode?.preferred_engine,
                                selectedRoute?.planned_runtime,
                                selectedRoute?.planned_cli,
                              )}
                            </span>
                            {selectedRoute && (
                              <>
                                {" · "}
                                <span className="muted">模式：</span>
                                <span className="mono">{selectedRoute.engine_mode}</span>
                              </>
                            )}
                            {selectedRoute?.regression_runtime && (
                              <>
                                {" · "}
                                <span className="muted">回归环境：</span>
                                <span className="mono">{formatRuntimeName(selectedRoute.regression_runtime)}</span>
                              </>
                            )}
                          </div>
                          {selectedRoute && selectedRoute.candidate_engines.length > 0 && (
                            <div>
                              <span className="muted">候选回退链：</span>
                              <span className="mono">
                                {selectedRoute.candidate_engines.map((eng) => formatExecutionTarget(eng)).join(" → ")}
                              </span>
                            </div>
                          )}
                          {selectedRoute?.model_label && (
                            <div>
                              <span className="muted">模型映射：</span>
                              {selectedRoute.model_label}
                              {selectedRoute.effort_hint ? ` · ${selectedRoute.effort_hint}` : ""}
                            </div>
                          )}
                          {(selectedRoute?.target_files.length || selectedPlanNode?.target_files?.length) ? (
                            <div>
                              <span className="muted">写入范围：</span>
                              <span className="mono">
                                {(selectedRoute?.target_files ?? selectedPlanNode?.target_files ?? []).join(", ")}
                              </span>
                            </div>
                          ) : null}
                          {selectedRoute && selectedRoute.notes.length > 0 && (
                            <div className="muted">路由说明：{selectedRoute.notes.join("；")}</div>
                          )}
                          {selectedNodeIssues.map((issue, idx) => (
                            <div key={`ni-${idx}`} className="error-banner" style={{ marginTop: 4, marginBottom: 0 }}>
                              <strong>[{issue.code}]</strong> {issue.message}
                            </div>
                          ))}
                          {selectedNodeWarnings.map((warn, idx) => (
                            <div key={`nw-${idx}`} className="warn-banner" style={{ marginTop: 4, marginBottom: 0 }}>
                              <strong>[{warn.code}]</strong> {warn.message}
                            </div>
                          ))}
                        </div>
                      </>
                    ) : null}
                  </div>
                )}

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
                    候选={preflight.delivery_preview.final_candidate_node || "-"} ·
                    终审={preflight.delivery_preview.final_review_node || "-"} ·
                    基线={preflight.delivery_preview.base_ref}
                    {preflight.delivery_preview.base_commit
                      ? `(${preflight.delivery_preview.base_commit.slice(0, 8)})`
                      : ""}
                  </div>
                )}
                {(recalledMemories.length > 0 || guardHints.length > 0) && (
                  <div style={{ marginTop: 8 }}>
                    <div className="row" style={{ gap: 6 }}>
                      {recalledMemories.length > 0 && (
                        <button
                          type="button"
                          className="btn sm"
                          onClick={() => setShowMemories((v) => !v)}
                        >
                          {showMemories ? "收起唤起记忆" : `唤起记忆 (${recalledMemories.length})`}
                        </button>
                      )}
                      {guardHints.length > 0 && (
                        <button
                          type="button"
                          className="btn sm"
                          onClick={() => setShowGuards((v) => !v)}
                        >
                          {showGuards ? "收起守卫规则" : `命中守卫 (${guardHints.length})`}
                        </button>
                      )}
                    </div>
                    {showMemories && recalledMemories.length > 0 && (
                      <div className="preview-hint-list">
                        {recalledMemories.map((m) => (
                          <div key={`${m.id}-${m.version}`} className="timeline-row">
                            <strong>{m.title}</strong>{" "}
                            <span className="badge active">v{m.version}</span>{" "}
                            <span className="muted">{m.credibility}</span>
                            <div className="muted" style={{ marginTop: 2 }}>{m.content}</div>
                          </div>
                        ))}
                      </div>
                    )}
                    {showGuards && guardHints.length > 0 && (
                      <div className="preview-hint-list">
                        {guardHints.map((g) => (
                          <div key={`${g.memory_id}-${g.version}`} className="timeline-row">
                            <strong>{g.title}</strong>{" "}
                            <span className="badge RUNNING">宿主守卫 v{g.version}</span>
                            <div className="warn-inline" style={{ marginTop: 2 }}>{g.message}</div>
                            <div className="muted mono" style={{ marginTop: 2 }}>
                              触发路径={g.guard_spec.when_path_matches.join(", ") || "*"}
                              {g.guard_spec.require_test_log_contains?.length
                                ? ` · 必含日志=${g.guard_spec.require_test_log_contains.join(", ")}`
                                : ""}
                              {g.guard_spec.require_diff_path_matches?.length
                                ? ` · 必改路径=${g.guard_spec.require_diff_path_matches.join(", ")}`
                                : ""}
                              {g.guard_spec.require_failing_baseline ? " · 要求基线失败" : ""}
                            </div>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </>
            )}
          </div>
        </div>

        {template === "multi_step" && editablePlan && showAdvancedNodes && (
          <div className="card" style={{ marginTop: 12, marginBottom: 0, background: "var(--panel-alt)" }}>
            <div className="row" style={{ justifyContent: "space-between", marginBottom: 8 }}>
              <strong>高级节点编辑（共 {editablePlan.nodes.length} 步，点击依赖多选）</strong>
              <div className="row" style={{ gap: 6 }}>
                <button type="button" className="btn sm" onClick={() => addNodeByIntent("research")}>
                  + 前置调研
                </button>
                <button type="button" className="btn sm" onClick={() => addNodeByIntent("coding")}>
                  + 编码节点
                </button>
                <button
                  type="button"
                  className="btn sm"
                  disabled={hasMergeNode}
                  onClick={() => addNodeByIntent("merge")}
                >
                  + 宿主汇聚
                </button>
                <button
                  type="button"
                  className="btn sm"
                  disabled={hasReviewNode}
                  onClick={() => addNodeByIntent("review")}
                >
                  + 审查节点
                </button>
              </div>
            </div>
            {editablePlan.nodes.map((node) => {
              const modeVal: EngineMode = node.engine_mode ?? (node.preferred_engine ? "prefer" : "auto");
              const isHighlighted = node.id === selectedPreviewNode;
              const otherNodes = editablePlan.nodes.filter((other) => other._uid !== node._uid);
              return (
                <div
                  key={node._uid}
                  className={`list-item ${isHighlighted ? "selected" : ""}`}
                  style={{ cursor: "default" }}
                  onClick={() => setSelectedPreviewNode(node.id)}
                >
                  <div className="row" style={{ marginBottom: 6 }}>
                    <input
                      value={node.id}
                      onChange={(e) => renameNodeId(node._uid, e.target.value)}
                      placeholder="节点 ID"
                      style={{ width: 150 }}
                    />
                    <select
                      value={node.role}
                      onChange={(e) =>
                        updateNode(node._uid, {
                          role: e.target.value as PlanNode["role"],
                          merge_candidates: undefined,
                        })
                      }
                      style={{ width: 105 }}
                    >
                      <option value="Research">Research</option>
                      <option value="Coding">Coding</option>
                      <option value="Review">Review</option>
                    </select>
                    <div className="dep-picker" style={{ flex: 1 }}>
                      <span className="muted" style={{ fontSize: 11 }}>上游依赖：</span>
                      {otherNodes.length === 0 ? (
                        <span className="muted" style={{ fontSize: 11 }}>无其他节点</span>
                      ) : (
                        otherNodes.map((other) => {
                          const active = node.depends_on.includes(other.id);
                          return (
                            <button
                              key={other._uid}
                              type="button"
                              className={`chip-btn ${active ? "selected" : ""}`}
                              onClick={(e) => {
                                e.stopPropagation();
                                toggleNodeDependency(node._uid, other.id);
                              }}
                            >
                              {active ? "✓ " : "+ "}
                              {other.id}
                            </button>
                          );
                        })
                      )}
                    </div>
                    <button
                      type="button"
                      className="btn danger sm"
                      onClick={(e) => {
                        e.stopPropagation();
                        removeNode(node._uid);
                      }}
                    >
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
                        updateNode(node._uid, {
                          engine_mode: nextMode,
                          preferred_engine: nextMode === "auto"
                            ? undefined
                            : (node.preferred_engine || pool[0] || undefined),
                        });
                      }}
                      style={{ width: 92 }}
                    >
                      <option value="auto">自动</option>
                      <option value="prefer">优先</option>
                      <option value="lock">锁定</option>
                    </select>
                    <ExecutionTargetSelect
                      role={node.role === "Review" ? "review" : "coding"}
                      disabled={node.merge_candidates || node.role === "Research" || modeVal === "auto"}
                      value={node.preferred_engine || ""}
                      onChange={(val) => updateNode(node._uid, { preferred_engine: val || undefined })}
                      emptyLabel="继承默认"
                      executionOptions={node.role === "Research" ? [] : executionOptions}
                      fallbackEngines={node.role === "Coding" ? codingEngines : node.role === "Review" ? reviewEngines : []}
                      engineHealth={engineHealth}
                      projectId={projectId}
                      codingCliProjects={codingCliProjects}
                      reviewCliProjects={reviewCliProjects}
                      allowedRuntimes={projectConfig?.allowed_runtimes}
                      style={{ width: 210 }}
                      ariaLabel={`${node.id} 运行环境与 CLI`}
                    />
                    <select
                      disabled={node.role !== "Coding" || node.merge_candidates}
                      title="仅写入提示词，模型继承 CLI 配置"
                      value={node.effort || ""}
                      onChange={(e) =>
                        updateNode(node._uid, {
                          effort: e.target.value ? (e.target.value as "low" | "medium" | "high") : undefined,
                        })
                      }
                      style={{ width: 120 }}
                    >
                      <option value="">推理提示:默认</option>
                      <option value="low">low (提示)</option>
                      <option value="medium">medium (提示)</option>
                      <option value="high">high (提示)</option>
                    </select>
                    <input
                      value={node.acceptance}
                      onChange={(e) => updateNode(node._uid, { acceptance: e.target.value })}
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
                              node._uid,
                              e.target.checked
                                ? {
                                    merge_candidates: true,
                                    target_files: [],
                                    _targetFilesText: "",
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
                          placeholder="目标文件（逗号分隔）"
                          value={node._targetFilesText}
                          onChange={(e) => {
                            const raw = e.target.value;
                            updateNode(node._uid, {
                              _targetFilesText: raw,
                              target_files: parseList(raw),
                            });
                          }}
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
    </div>
  );
}
