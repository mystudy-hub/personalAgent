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
  ProjectStructure,
  TaskAnalysisResult,
  TaskRecord,
  TaskSummary,
  Workflow,
} from "./api";
import ExecutionTargetSelect, { formatExecutionTarget } from "./ExecutionTargetSelect";
import OrchestrationGraph, { buildGraphItemsFromPlan } from "./OrchestrationGraph";
import { roleDisplayLabel } from "./uiLabels";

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
  regressionRuntimes?: string[];
  windowsTrustedDirect?: boolean;
  modelConfigured: boolean;
  chatModelConfigured?: boolean;
  defaultRequireFailingBaseline: boolean;
  defaultUseModelPlan: boolean;
  initialDraft?: { title: string; goal: string; nonce: number } | null;
  resubmitSource?: ResubmitSource | null;
  onProjectConfigUpdated?: (cfg: ProjectConfig) => void;
  onOpenProjectSettings?: () => void;
  onOpenWorkerSettings?: () => void;
  onCreated: (task: TaskRecord) => Promise<void>;
}

type PresetKind = "standard" | "research_standard" | "parallel" | "research_only";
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

function normalizeScope(raw: string): string {
  const s = raw.trim().replace(/\\/g, "/");
  if (!s) return "";
  if (s === "." || s === "./" || s === "*" || s === "/") return "./";
  const cleaned = s.replace(/^\/+/, "");
  return s.endsWith("/") ? `${cleaned.replace(/\/+$/, "")}/` : cleaned.replace(/\/+$/, "");
}

function scopeLabel(scope: string): string {
  return scope === "./" ? "整仓 (./)" : scope;
}

function scopeCoveredByAllowed(scope: string, allowedPaths: string[]): boolean {
  if (allowedPaths.includes("./")) return true;
  if (scope === "./") return false;
  if (allowedPaths.includes(scope)) return true;
  return allowedPaths.some((rule) => rule.endsWith("/") && scope.startsWith(rule));
}

function mergeAllowedPaths(existing: string[], needed: string[]): string[] {
  const normalizedNeeded = needed.map(normalizeScope).filter(Boolean);
  if (normalizedNeeded.includes("./")) return ["./"];
  const result = [...existing];
  for (const item of normalizedNeeded) {
    if (!scopeCoveredByAllowed(item, result)) {
      result.push(item);
    }
  }
  return Array.from(new Set(result));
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

function preflightIssueAction(code: string): "project" | "worker" | null {
  if (
    code === "project_config_missing"
    || code === "missing_base_ref"
    || code === "invalid_allowed_paths"
    || code === "missing_test_inputs"
    || code === "incompatible_regression_runtime"
  ) {
    return "project";
  }
  if (
    code === "worker_unconfigured"
    || code === "integration_requires_worker"
    || code === "locked_engine_unavailable"
    || code === "no_coding_engine"
    || code === "no_review_engine"
    || code === "research_model_grant_missing"
    || code === "no_eligible_reviewer"
    || code === "missing_worker_role"
  ) {
    return "worker";
  }
  return null;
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
  regressionRuntimes = [],
  windowsTrustedDirect = false,
  modelConfigured,
  chatModelConfigured = false,
  defaultRequireFailingBaseline,
  defaultUseModelPlan,
  initialDraft = null,
  resubmitSource = null,
  onProjectConfigUpdated,
  onOpenProjectSettings,
  onOpenWorkerSettings,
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

  // Core minimal fields
  const [goal, setGoal] = useState("");
  const [title, setTitle] = useState("");
  const [preset, setPreset] = useState<PresetKind>("standard");
  const [selectedScopes, setSelectedScopes] = useState<string[]>(["./"]);
  const [parallelGroups, setParallelGroups] = useState<string[][]>([[], []]);
  const [activeGroupIdx, setActiveGroupIdx] = useState(0);
  const [scopeTab, setScopeTab] = useState<"dirs" | "files">("dirs");
  const [scopeFilter, setScopeFilter] = useState("");
  const [manualScopeInput, setManualScopeInput] = useState("");

  // Smart pre-dispatch analysis state
  const [scopeChosen, setScopeChosen] = useState(false);
  const [readonlyChosen, setReadonlyChosen] = useState(false);
  const [saveDefaults, setSaveDefaults] = useState(false);
  const [operations, setOperations] = useState<Workflow["operations"]>([]);
  const [extraCommands, setExtraCommands] = useState("");
  const [retest, setRetest] = useState(false);
  const [rounds, setRounds] = useState(1);
  const [callLimit, setCallLimit] = useState("");
  const generated = useRef<{ key: string; plan: EditorPlan } | null>(null);
  const [confirmedKey, setConfirmedKey] = useState("");
  const [readExtras, setReadExtras] = useState("");
  const [prepared, setPrepared] = useState<{ key: string; submissionKey: string } | null>(null);
  const [draftNotice, setDraftNotice] = useState("");
  const [analysis, setAnalysis] = useState<TaskAnalysisResult | null>(null);
  const [analyzedGoal, setAnalyzedGoal] = useState("");
  const [analyzing, setAnalyzing] = useState(false);
  const [manualExpanded, setManualExpanded] = useState(false);
  const [showScopePicker, setShowScopePicker] = useState(false);

  // Direct CLI selection (empty = auto route; picking a CLI uses prefer by default, or lock if toggled)
  const [codingEngine, setCodingEngine] = useState("");
  const [codingLocked, setCodingLocked] = useState(false);
  const [reviewEngine, setReviewEngine] = useState("");
  const [reviewLocked, setReviewLocked] = useState(false);

  // Repository directory & file catalog (independent of stale allowed_paths)
  const [structure, setStructure] = useState<ProjectStructure | null>(null);
  const [structureLoading, setStructureLoading] = useState(false);
  const [structureError, setStructureError] = useState("");

  // Expert / advanced mode (collapsed by default)
  const [showExpert, setShowExpert] = useState(false);
  const [showNodeEditor, setShowNodeEditor] = useState(false);
  const [template, setTemplate] = useState<"multi_step" | "repo_change" | "csv_blank_line" | "none">("multi_step");
  const [requireFailingBaseline, setRequireFailingBaseline] = useState(defaultRequireFailingBaseline);
  const [useModelForPlan, setUseModelForPlan] = useState(defaultUseModelPlan);
  const [quickBaseRef, setQuickBaseRef] = useState("");
  const [quickTestCmd, setQuickTestCmd] = useState("");

  // Expert plan preview & preflight state
  const [editablePlan, setEditablePlan] = useState<EditorPlan | null>(null);
  const [advancedDirty, setAdvancedDirty] = useState(false);
  const [preflight, setPreflight] = useState<PreflightReport | null>(null);
  const [recalledMemories, setRecalledMemories] = useState<MemoryRecord[]>([]);
  const [guardHints, setGuardHints] = useState<GuardHint[]>([]);
  const [selectedPreviewNode, setSelectedPreviewNode] = useState("");

  // Resubmit & profile state
  const [resubmitFromId, setResubmitFromId] = useState<string | null>(null);
  const [failureHint, setFailureHint] = useState("");
  const [attachFailureHint, setAttachFailureHint] = useState(true);
  const [draftPrefillNotice, setDraftPrefillNotice] = useState(false);
  const prevResubmitNonceRef = useRef<number | null>(null);

  const [profiles, setProfiles] = useState<PlanProfile[]>([]);
  const [savingProfile, setSavingProfile] = useState(false);
  const [profileNameInput, setProfileNameInput] = useState("");
  const [profileMessage, setProfileMessage] = useState("");

  // Submission status
  const [composerError, setComposerError] = useState("");
  const [busy, setBusy] = useState(false);
  const [previewBusy, setPreviewBusy] = useState(false);

  const codingMode: EngineMode = codingEngine ? (codingLocked ? "lock" : "prefer") : "auto";
  const reviewMode: EngineMode = reviewEngine ? (reviewLocked ? "lock" : "prefer") : "auto";
  const apiPreset: PresetKind = preset;
  const includeResearch = preset === "research_standard";
  const showOrchestrationPanel = Boolean(analysis || manualExpanded || resubmitFromId);
  const analysisStale = Boolean(analysis && analyzedGoal !== goal.trim());

  const effectiveGoal = useMemo(() => {
    const base = goal.trim();
    if (!base) return "";
    if (attachFailureHint && failureHint.trim()) {
      return `${base}\n\n[上次执行纠偏参考]\n${failureHint.trim()}`;
    }
    return base;
  }, [goal, attachFailureHint, failureHint]);

  const effectiveStandardScopes = useMemo(() => {
    const list = selectedScopes.map(normalizeScope).filter(Boolean);
    return list.length > 0 ? Array.from(new Set(list)) : ["./"];
  }, [selectedScopes]);

  const allRequestedScopes = useMemo(() => {
    if (preset === "parallel") {
      return Array.from(new Set(parallelGroups.flat().map(normalizeScope).filter(Boolean)));
    }
    return effectiveStandardScopes;
  }, [preset, parallelGroups, effectiveStandardScopes]);

  const needsConfigAutoSync = useMemo(() => {
    if (template !== "multi_step" && template !== "repo_change") return false;
    if (!projectConfig) return true;
    const regNeedsFix = projectConfig.regression_runtime === "wsl"
      && !regressionRuntimes.includes("wsl")
      && regressionRuntimes.includes("windows");
    if (regNeedsFix) return true;
    return allRequestedScopes.some((scope) => !scopeCoveredByAllowed(scope, projectConfig.allowed_paths));
  }, [template, projectConfig, regressionRuntimes, allRequestedScopes]);

  const repoDirectories = useMemo(() => {
    if (structure?.directories && structure.directories.length > 0) return structure.directories;
    const dirs = new Set<string>();
    for (const file of structure?.files ?? []) {
      const parts = file.split("/");
      for (let i = 1; i < parts.length; i += 1) {
        dirs.add(`${parts.slice(0, i).join("/")}/`);
      }
    }
    return Array.from(dirs).sort();
  }, [structure]);

  const repoFiles = useMemo(() => structure?.files ?? [], [structure]);

  const filteredDirs = useMemo(() => {
    const q = scopeFilter.trim().toLowerCase();
    return q ? repoDirectories.filter((d) => d.toLowerCase().includes(q)) : repoDirectories;
  }, [repoDirectories, scopeFilter]);

  const filteredFiles = useMemo(() => {
    const q = scopeFilter.trim().toLowerCase();
    return q ? repoFiles.filter((f) => f.toLowerCase().includes(q)) : repoFiles;
  }, [repoFiles, scopeFilter]);

  // Sync defaults when user prefs change
  useEffect(() => {
    setRequireFailingBaseline(defaultRequireFailingBaseline);
  }, [defaultRequireFailingBaseline]);

  useEffect(() => {
    setUseModelForPlan(defaultUseModelPlan);
  }, [defaultUseModelPlan]);

  useEffect(() => {
    setScopeChosen(false);
    setReadonlyChosen(false);
    setSaveDefaults(false);
    setReadExtras("");
    setOperations([]);
    setExtraCommands("");
    setConfirmedKey("");
    setRounds(1);
    setCallLimit("");
    generated.current = null;
    setRetest(false);
    setPrepared(null);
    setDraftNotice("");
  }, [projectId, open]);

  // Reset per-project state and load profiles
  useEffect(() => {
    setEditablePlan(null);
    setAdvancedDirty(false);
    setPreflight(null);
    setRecalledMemories([]);
    setGuardHints([]);
    setComposerError("");
    setSelectedScopes(["./"]);
    setParallelGroups([[], []]);
    setActiveGroupIdx(0);
    setScopeFilter("");
    setManualScopeInput("");
    setResubmitFromId(null);
    setFailureHint("");
    setProfileMessage("");
    setStructure(null);
    setStructureError("");
    setAnalysis(null);
    setAnalyzedGoal("");
    setManualExpanded(false);
    setShowScopePicker(false);
    if (!client || !projectId) {
      setProfiles([]);
      return;
    }
    let cancelled = false;
    void client.listPlanProfiles(projectId)
      .then((list) => { if (!cancelled) setProfiles(list); })
      .catch(() => { if (!cancelled) setProfiles([]); });
    return () => { cancelled = true; };
  }, [client, projectId]);

  // Load repository directory tree whenever composer opens for a project
  useEffect(() => {
    if (!open || !client || !projectId) return;
    let cancelled = false;
    setStructureLoading(true);
    setStructureError("");
    const ref = projectConfig?.base_ref || "HEAD";
    void client.getProjectStructure(projectId, ref)
      .then((info) => {
        if (cancelled) return;
        setStructure(info);
        setQuickBaseRef((cur) => cur || projectConfig?.base_ref || (info.branch && info.branch !== "HEAD" ? info.branch : "refs/heads/main"));
      })
      .catch((err) => {
        if (!cancelled) setStructureError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (!cancelled) setStructureLoading(false);
      });
    return () => { cancelled = true; };
  }, [open, client, projectId, projectConfig?.base_ref]);

  // Sync quick config inputs from projectConfig
  useEffect(() => {
    const preferWin = regressionRuntimes.includes("windows") && !regressionRuntimes.includes("wsl");
    if (projectConfig) {
      setQuickBaseRef(projectConfig.base_ref);
      setQuickTestCmd(projectConfig.test_command.join(" "));
    } else {
      setQuickBaseRef(structure?.branch && structure.branch !== "HEAD" ? structure.branch : "refs/heads/main");
      const discover = structure?.files.some((p) => p.startsWith("tests/") && p.endsWith(".py"));
      setQuickTestCmd([preferWin ? "python" : "python3", "-B -m unittest", discover ? "discover -s tests -v" : "-v"].join(" "));
    }
  }, [projectConfig, regressionRuntimes, structure?.branch, structure?.files]);

  // Prefill from Chat draft
  useEffect(() => {
    if (!initialDraft) return;
    setTitle(initialDraft.title.trim());
    setGoal(initialDraft.goal.trim());
    setTemplate("multi_step");
    setPreset("standard");
    setSelectedScopes(["./"]);
    setParallelGroups([[], []]);
    setCodingEngine("");
    setCodingLocked(false);
    setReviewEngine("");
    setReviewLocked(false);
    setEditablePlan(null);
    setAdvancedDirty(false);
    setPreflight(null);
    setAnalysis(null);
    setAnalyzedGoal("");
    setManualExpanded(false);
    setShowScopePicker(false);
    setComposerError("");
    setResubmitFromId(null);
    setFailureHint("");
    setDraftPrefillNotice(true);
  }, [initialDraft?.nonce]); // eslint-disable-line react-hooks/exhaustive-deps

  // Prefill from failed/blocked/cancelled task for "Edit & Resubmit", and reset cleanly on "+ New Task"
  useEffect(() => {
    if (!resubmitSource) {
      if (prevResubmitNonceRef.current !== null) {
        prevResubmitNonceRef.current = null;
        if (!initialDraft) {
          setTitle("");
          setGoal("");
          setTemplate("multi_step");
          setPreset("standard");
          setSelectedScopes(["./"]);
          setParallelGroups([[], []]);
          setActiveGroupIdx(0);
          setCodingEngine("");
          setCodingLocked(false);
          setReviewEngine("");
          setReviewLocked(false);
          setEditablePlan(null);
          setAdvancedDirty(false);
          setPreflight(null);
          setAnalysis(null);
          setAnalyzedGoal("");
          setManualExpanded(false);
          setShowScopePicker(false);
          setSelectedPreviewNode("");
          setComposerError("");
          setShowExpert(false);
          setShowNodeEditor(false);
        }
        setResubmitFromId(null);
        setFailureHint("");
        setAttachFailureHint(true);
      }
      return;
    }
    if (prevResubmitNonceRef.current === resubmitSource.nonce) return;
    prevResubmitNonceRef.current = resubmitSource.nonce;
    const { task, summary } = resubmitSource;
    const plan = summary?.plan as Record<string, unknown> | null | undefined;
    setTitle(task.title);
    setGoal(task.goal);
    const options = summary?.plan?.workflow;
    setOperations(options?.operations ?? []);
    setExtraCommands(options?.additional_tests.map((args) => args.join(" ")).join("\n") ?? "");
    setRounds(options?.research_rounds ?? 1);
    setCallLimit(options?.max_model_calls?.toString() ?? "");
    setRetest(options?.retest_before_delivery ?? false);
    setTemplate("multi_step");
    setResubmitFromId(task.id);
    const hint = extractFailureHint(task, summary);
    setFailureHint(hint);
    setAttachFailureHint(Boolean(hint));
    setDraftPrefillNotice(false);
    setAnalysis(null);
    setAnalyzedGoal("");
    setManualExpanded(true);
    setComposerError("");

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
        setParallelGroups(writeCodings.map((n) => [...(n.target_files ?? [])]));
        setSelectedScopes(["./"]);
      } else if (writeCodings.length === 0 && hasRes) {
        setPreset("research_only");
        const targets = Array.isArray(plan.target_files) ? (plan.target_files as string[]) : [];
        setSelectedScopes(targets.length > 0 ? targets : ["./"]);
        setParallelGroups([[], []]);
      } else {
        setPreset(hasRes ? "research_standard" : "standard");
        const targets = Array.isArray(plan.target_files)
          ? (plan.target_files as string[])
          : (writeCodings[0]?.target_files ?? []);
        setSelectedScopes(targets.length > 0 ? targets : ["./"]);
        setParallelGroups([[], []]);
      }

      const firstCoding = writeCodings[0];
      const reviewNode = rawNodes.find((n) => n.role === "Review");
      if (firstCoding?.engine_mode && firstCoding.engine_mode !== "auto" && firstCoding.preferred_engine) {
        setCodingEngine(firstCoding.preferred_engine);
        setCodingLocked(firstCoding.engine_mode === "lock");
      } else {
        setCodingEngine("");
        setCodingLocked(false);
      }
      if (reviewNode?.engine_mode && reviewNode.engine_mode !== "auto" && reviewNode.preferred_engine) {
        setReviewEngine(reviewNode.preferred_engine);
        setReviewLocked(reviewNode.engine_mode === "lock");
      } else {
        setReviewEngine("");
        setReviewLocked(false);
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
        setAdvancedDirty(true);
        setPreflight(null);
        setSelectedPreviewNode(rawNodes[0]?.id ?? "");
      }
    }
  }, [resubmitSource?.nonce]); // eslint-disable-line react-hooks/exhaustive-deps

  // Close on Escape
  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  if (!open) return null;

  const isRepoTask = template === "multi_step" || template === "repo_change";
  const isReadonly = preset === "research_only";
  const workflow: Workflow = {
    operations: isReadonly ? [] : operations,
    additional_tests: isReadonly ? [] : extraCommands.split(/\r?\n/).map((s) => s.trim()).filter(Boolean).map((s) => s.split(/\s+/)),
    research_rounds: isReadonly || includeResearch ? rounds : 1,
    max_model_calls: callLimit ? Number(callLimit) : null,
    retest_before_delivery: !isReadonly && retest,
  };
  const structural = workflow.operations.length > 0;
  const needsConfirmation = workflow.operations.some((op) => op.kind !== "create");
  const newPaths = workflow.operations.flatMap((op) => op.kind === "delete" ? [] : [op.destination || op.path]);
  const sources = workflow.operations.filter((op) => op.kind !== "create").map((op) => op.path);
  const targets = structural
    ? Array.from(new Set([...allRequestedScopes.filter((p) => !p.endsWith("/")), ...sources, ...newPaths]))
    : allRequestedScopes;
  const taskConstraints = {
    readonly: isReadonly,
    write_limit: isReadonly ? [] : targets,
    require_failure: requireFailingBaseline,
  };
  const useWindows = regressionRuntimes.includes("windows") && !regressionRuntimes.includes("wsl");
  const runtime = useWindows ? "windows" : (projectConfig?.regression_runtime ?? "wsl");
  // The initial "./" selects all previously authorized files. Explicit selection can request more.
  const requestedReads = structural ? targets.filter((path) => !newPaths.includes(path))
    : projectConfig && !scopeChosen && allRequestedScopes.includes("./") ? [] : allRequestedScopes;
  const originalCommand = projectConfig?.test_command;
  const command = originalCommand && originalCommand.join(" ") === quickTestCmd.trim()
    ? originalCommand
    : quickTestCmd.trim().split(/\s+/).filter(Boolean);
  const executionConfig = {
    base_ref: quickBaseRef.trim() || projectConfig?.base_ref || "refs/heads/main",
    test_command: command,
    allowed_paths: mergeAllowedPaths(projectConfig?.allowed_paths ?? [], [...requestedReads, ...parseList(readExtras)]),
    coding_engine: projectConfig?.coding_engine ?? null,
    review_engine: projectConfig?.review_engine ?? null,
    allow_cross_runtime_fallback: projectConfig?.allow_cross_runtime_fallback ?? false,
    allowed_runtimes: projectConfig?.allowed_runtimes ?? null,
    regression_runtime: runtime as "windows" | "wsl",
  };
  const draftKey = "pa:composer:" + projectId;
  const saveDraft = () => {
    try {
      sessionStorage.setItem(draftKey, JSON.stringify({
        goal, title, preset, selectedScopes, parallelGroups, requireFailingBaseline,
        quickBaseRef, quickTestCmd, readExtras, operations, extraCommands, rounds, callLimit, retest, template, codingEngine, reviewEngine, codingLocked, reviewLocked,
        edited: advancedDirty && editablePlan ? stripEditorPlan(editablePlan) : null,
      }));
      setDraftNotice("草稿已保存到当前标签页");
    } catch {
      setComposerError("浏览器无法保存草稿，请检查会话存储。");
    }
  };
  const restoreDraft = () => {
    try {
      const saved = sessionStorage.getItem(draftKey);
      if (!saved) {
        setDraftNotice("当前项目没有已保存的草稿");
        return;
      }
      const draft = JSON.parse(saved);
      setGoal(draft.goal);
      setTitle(draft.title);
      setPreset(draft.preset);
      setScopeChosen(true);
      setReadonlyChosen(draft.preset === "research_only");
      setSelectedScopes(draft.selectedScopes);
      setParallelGroups(draft.parallelGroups);
      setRequireFailingBaseline(draft.requireFailingBaseline);
      setQuickBaseRef(draft.quickBaseRef);
      setQuickTestCmd(draft.quickTestCmd);
      setReadExtras(draft.readExtras);
      setOperations(draft.operations ?? []);
      setExtraCommands(draft.extraCommands ?? "");
      setRounds(draft.rounds ?? 1);
      setCallLimit(String(draft.callLimit ?? ""));
      setRetest(draft.retest === true);
      setConfirmedKey("");
      setTemplate(draft.template);
      setCodingEngine(draft.codingEngine);
      setReviewEngine(draft.reviewEngine);
      setCodingLocked(draft.codingLocked);
      setReviewLocked(draft.reviewLocked);
      setSaveDefaults(false);
      setAnalysis(null);
      setAdvancedDirty(Boolean(draft.edited));
      setEditablePlan(draft.edited ? toEditorPlan(draft.edited) : null);
      setManualExpanded(true);
      setPreflight(null);
      setPrepared(null);
      setDraftNotice("草稿已恢复，请重新预检");
    } catch {
      setComposerError("草稿读取失败。");
    }
  };

  const toggleStandardScope = (rawScope: string) => {
    const scope = normalizeScope(rawScope);
    if (!scope) return;
    setScopeChosen(true);
    setAdvancedDirty(false);
    setPreflight(null);
    if (scope === "./") {
      setSelectedScopes(["./"]);
      return;
    }
    setSelectedScopes((prev) => {
      const withoutRepo = prev.filter((item) => item !== "./");
      if (withoutRepo.includes(scope)) {
        const next = withoutRepo.filter((item) => item !== scope);
        return next.length > 0 ? next : ["./"];
      }
      return [...withoutRepo, scope];
    });
  };

  const findGroupOfScope = (scope: string): number =>
    parallelGroups.findIndex((grp) => grp.some((p) => p.toLowerCase() === scope.toLowerCase()));

  const toggleParallelScope = (rawScope: string) => {
    const scope = normalizeScope(rawScope);
    if (!scope || scope === "./") return;
    setScopeChosen(true);
    setAdvancedDirty(false);
    setPreflight(null);
    setParallelGroups((prev) => {
      const targetIdx = Math.min(activeGroupIdx, prev.length - 1);
      const alreadyInTarget = prev[targetIdx]?.some((p) => p.toLowerCase() === scope.toLowerCase());
      return prev.map((grp, idx) => {
        const without = grp.filter((p) => p.toLowerCase() !== scope.toLowerCase());
        if (idx === targetIdx && !alreadyInTarget) {
          return [...without, scope];
        }
        return without;
      });
    });
  };

  const addManualScopes = () => {
    const items = parseList(manualScopeInput).map(normalizeScope).filter(Boolean);
    if (items.length === 0) return;
    setManualScopeInput("");
    if (preset !== "parallel") {
      for (const item of items) toggleStandardScope(item);
    } else {
      for (const item of items) toggleParallelScope(item);
    }
  };

  const runAnalyzeTask = async () => {
    if (!client || !projectId || !effectiveGoal) {
      setComposerError("请先填写任务需求。");
      return;
    }
    setComposerError("");
    setAnalyzing(true);
    try {
      const result = await client.analyzeTask({
        project_id: projectId,
        goal: effectiveGoal,
        title: title.trim() || null,
        use_model: modelConfigured || chatModelConfigured,
        constraints: {
          readonly: readonlyChosen,
          write_limit: scopeChosen ? allRequestedScopes : undefined,
          require_failure: requireFailingBaseline,
        },
      });
      setAnalysis(result);
      setAnalyzedGoal(goal.trim());
      setTemplate("multi_step");
      setPreset(result.preset);
      if (!title.trim() && result.suggested_title) {
        setTitle(result.suggested_title);
      }
      if (result.preset === "parallel" && result.parallel_groups.length >= 2) {
        setParallelGroups(result.parallel_groups.map((g) => [...g]));
        setActiveGroupIdx(0);
        setSelectedScopes(["./"]);
      } else {
        setSelectedScopes(result.target_files.length > 0 ? [...result.target_files] : ["./"]);
        setParallelGroups([[], []]);
      }
      setCodingEngine(result.recommended_coding_engine || "");
      setCodingLocked(false);
      setReviewEngine(result.recommended_review_engine || "");
      setReviewLocked(false);
      setRequireFailingBaseline((value) => value || result.require_failing_baseline);
      if (!projectConfig && result.config_suggestions) {
        setQuickBaseRef(result.config_suggestions.base_ref);
        setQuickTestCmd(result.config_suggestions.test_command.join(" "));
      }
      setRecalledMemories(result.recalled_memories || []);
      setGuardHints(result.guard_hints || []);
      setEditablePlan(null);
      setAdvancedDirty(false);
      setPreflight(null);
      setShowScopePicker(false);
    } catch (err) {
      setComposerError(err instanceof Error ? err.message : String(err));
    } finally {
      setAnalyzing(false);
    }
  };

  const planKey = JSON.stringify({
    projectId, title, effectiveGoal, preset, apiPreset, template, parallelGroups, taskConstraints, executionConfig,
    operations: workflow.operations, codingMode, codingEngine, reviewMode, reviewEngine, useModelForPlan, modelConfigured,
  });
  const formKey = JSON.stringify({
    planKey, workflow, callLimit, saveDefaults,
    edited: advancedDirty && editablePlan ? stripEditorPlan(editablePlan) : null,
  });
  const readyToDispatch = prepared?.key === formKey && preflight?.plan && !preflight.blocking;
  const generateAndPreview = async () => {
    if (!client || !projectId || !effectiveGoal) {
      setComposerError("请先填写任务需求。");
      return;
    }
    if (preset === "parallel" && (parallelGroups.length < 2 || parallelGroups.some((g) => g.length === 0))) {
      setComposerError("并行模式请为每个分组至少选择一个互不重叠的目录或文件。");
      return;
    }
    setComposerError("");
    setPreviewBusy(true);
    try {
      setPrepared(null);
      setManualExpanded(true);
      setConfirmedKey("");
      if (structural && (preset !== "standard" || template !== "multi_step")) {
        throw new Error("文件操作请使用标准单路编码计划。");
      }
      if (!executionConfig.allowed_paths.length) throw new Error("请填写基线可读文件或测试目录。");
      if (!command.length) throw new Error("请输入回归命令。");
      if (callLimit && !/^(?:[1-9][0-9]?|100)$/.test(callLimit)) {
        throw new Error("模型调用上限请填写 1 至 100 的整数，或留空。");
      }
      // A changed budget or regression option requires fresh checks, but the DAG can stay intact.
      const reusable = generated.current?.key === planKey && generated.current.plan === editablePlan
        && preflight?.base_commit && !preflight.conflicts?.length;
      if (editablePlan && ((advancedDirty && template === "multi_step") || reusable)) {
        const plan = stripEditorPlan(editablePlan);
        if (advancedDirty) plan.require_failing_baseline = requireFailingBaseline;
        const report = await client.preflightPlan(plan, {
          goal: effectiveGoal, constraints: taskConstraints, execution_config: executionConfig, workflow,
        });
        if (advancedDirty || (report.base_commit === preflight?.base_commit
            && report.defaults_version === preflight?.defaults_version)) {
          setPreflight(report);
          if (report.blocking) setShowExpert(true);
          else setPrepared({ key: formKey, submissionKey: crypto.randomUUID() });
          return;
        }
      }
      const res = await client.generatePlan({
        workflow,
        execution_config: executionConfig,
        project_id: projectId,
        title: deriveTitle(title, goal),
        goal: effectiveGoal,
        target_files: preset !== "parallel" ? targets : null,
        require_failing_baseline: requireFailingBaseline,
        use_model: (preset === "standard" || preset === "research_standard") && modelConfigured && useModelForPlan,
        preset: template === "repo_change" && !isReadonly ? "research_standard" : apiPreset,
        parallel_groups: preset === "parallel" ? parallelGroups : null,
        coding_engine: codingMode === "auto" ? null : codingEngine,
        coding_engine_mode: codingMode,
        review_engine: reviewMode === "auto" ? null : reviewEngine,
        review_engine_mode: reviewMode,
      });
      const plan = toEditorPlan(res.plan);
      generated.current = { key: planKey, plan };
      setEditablePlan(plan);
      setAdvancedDirty(false);
      setPreflight(res.preflight ?? null);
      if (res.preflight?.blocking) setShowExpert(true);
      else if (res.preflight?.plan) setPrepared({ key: formKey, submissionKey: crypto.randomUUID() });
      setRecalledMemories(res.recalled_memories || []);
      setGuardHints(res.guard_hints || []);
      setSelectedPreviewNode(res.plan.nodes[0]?.id ?? "");
    } catch (err) {
      setComposerError(err instanceof Error ? err.message : String(err));
    } finally {
      setPreviewBusy(false);
    }
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!client || !projectId || !effectiveGoal) {
      setComposerError("请先填写任务需求。");
      return;
    }
    if (isRepoTask && !readyToDispatch) {
      await generateAndPreview();
      return;
    }
    setComposerError("");
    setBusy(true);
    try {
      const body: Record<string, unknown> = {
        project_id: projectId,
        submission_key: prepared?.submissionKey ?? crypto.randomUUID(),
        title: deriveTitle(title, goal),
        goal: effectiveGoal,
        constraints: taskConstraints,
      };
      if (isRepoTask && preflight?.plan) {
        const { project_id, target_files, require_failing_baseline, nodes } = preflight.plan;
        body.custom_plan = { project_id, template: "multi_step", target_files, require_failing_baseline, nodes };
        body.execution_config = executionConfig;
        body.workflow = workflow;
        body.confirm_removals = needsConfirmation && confirmedKey === formKey;
        body.save_as_default = saveDefaults;
        body.expected_base = preflight.base_commit;
        body.expected_defaults = preflight.defaults_version;
      } else if (template === "csv_blank_line") {
        body.plan_parameters = {
          project_id: projectId,
          template: "csv_blank_line",
          source_file: "csv_import.py",
          test: "unittest",
        };
      }

      const created = await client.submitTask(body);
      if (saveDefaults && isRepoTask) {
        onProjectConfigUpdated?.({ ...executionConfig, project_id: projectId });
      }
      setPrepared(null);
      setGoal("");
      setTitle("");
      setEditablePlan(null);
      setAdvancedDirty(false);
      setPreflight(null);
      setAnalysis(null);
      setAnalyzedGoal("");
      setManualExpanded(false);
      setShowScopePicker(false);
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

  // Expert node editor helpers
  const updateNode = (uid: string, patch: Partial<EditorPlanNode>) => {
    setAdvancedDirty(true);
    setEditablePlan((prev) => (prev ? { ...prev, nodes: prev.nodes.map((n) => (n._uid === uid ? { ...n, ...patch } : n)) } : prev));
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
          return { ...n, depends_on: exists ? n.depends_on.filter((d) => d !== depId) : [...n.depends_on, depId] };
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
          _uid: nextUid(), id: newId, role: "Research", depends_on: [],
          input: "repo_scope", artifact: `${newId}_findings`, acceptance: "梳理受影响目录与约束条件",
          target_files: ["./"], _targetFilesText: "./",
        };
        const updated = nodes.map((n) => (n.role === "Coding" && !n.merge_candidates && n.depends_on.length === 0 ? { ...n, depends_on: [newId] } : n));
        return { ...prev, nodes: [newNode, ...updated] };
      }
      if (intent === "merge") {
        const writeCodings = nodes.filter((n) => n.role === "Coding" && !n.merge_candidates);
        const newId = nextUniqueId("merge_candidates", existingIds);
        const mergeNode: EditorPlanNode = {
          _uid: nextUid(), id: newId, role: "Coding", merge_candidates: true,
          depends_on: writeCodings.map((n) => n.id), input: "parallel_candidates",
          artifact: "integrated_candidate", acceptance: "宿主合并并行分支候选并通过完整回归测试",
          target_files: [], _targetFilesText: "",
        };
        const reviewIdx = nodes.findIndex((n) => n.role === "Review");
        const nextNodes = nodes.map((n) => (n.role === "Review" ? { ...n, depends_on: [newId] } : n));
        if (reviewIdx >= 0) nextNodes.splice(reviewIdx, 0, mergeNode);
        else nextNodes.push(mergeNode);
        return { ...prev, nodes: nextNodes };
      }
      if (intent === "review") {
        const mergeNode = nodes.find((n) => n.merge_candidates);
        const lastCoding = [...nodes].reverse().find((n) => n.role === "Coding");
        const newId = nextUniqueId("review", existingIds);
        return {
          ...prev,
          nodes: [
            ...nodes,
            {
              _uid: nextUid(), id: newId, role: "Review",
              depends_on: mergeNode ? [mergeNode.id] : lastCoding ? [lastCoding.id] : [],
              input: "candidate_diff", artifact: "review_verdict",
              acceptance: "独立审查变更 diff 与回归证据", target_files: [], _targetFilesText: "",
            },
          ],
        };
      }
      const researchNodes = nodes.filter((n) => n.role === "Research");
      const newId = nextUniqueId("coding", existingIds);
      const codingNode: EditorPlanNode = {
        _uid: nextUid(), id: newId, role: "Coding",
        depends_on: researchNodes.length > 0 ? [researchNodes[researchNodes.length - 1].id] : [],
        input: "repo_scope", artifact: `${newId}_candidate`,
        acceptance: "按目标范围完成修改并通过测试", target_files: ["./"], _targetFilesText: "./",
      };
      const insertIdx = nodes.findIndex((n) => n.merge_candidates || n.role === "Review");
      const nextNodes = nodes.map((n) => (n.merge_candidates ? { ...n, depends_on: Array.from(new Set([...n.depends_on, newId])) } : n));
      if (insertIdx >= 0) nextNodes.splice(insertIdx, 0, codingNode);
      else nextNodes.push(codingNode);
      return { ...prev, nodes: nextNodes };
    });
  };

  const removeNode = (uid: string) => {
    setAdvancedDirty(true);
    setEditablePlan((prev) => {
      if (!prev) return prev;
      const target = prev.nodes.find((n) => n._uid === uid);
      if (!target) return prev;
      return {
        ...prev,
        nodes: prev.nodes
          .filter((n) => n._uid !== uid)
          .map((n) => ({ ...n, depends_on: n.depends_on.filter((dep) => dep !== target.id) })),
      };
    });
  };

  const applyProfile = (profile: PlanProfile) => {
    setTemplate("multi_step");
    setScopeChosen(true);
    setReadonlyChosen(false);
    setPreset(
      profile.preset === "parallel"
        ? "parallel"
        : profile.include_research
          ? "research_standard"
          : "standard",
    );
    setCodingEngine(profile.coding_engine ?? "");
    setCodingLocked(profile.coding_mode === "lock");
    setReviewEngine(profile.review_engine ?? "");
    setReviewLocked(profile.review_mode === "lock");
    setRequireFailingBaseline(profile.require_failing_baseline);
    setAdvancedDirty(false);
    setManualExpanded(true);
    if (profile.preset === "parallel") {
      setParallelGroups(profile.default_parallel_groups.length >= 2 ? profile.default_parallel_groups.map((g) => [...g]) : [[], []]);
      setActiveGroupIdx(0);
    } else {
      setSelectedScopes(profile.default_target_files.length > 0 ? [...profile.default_target_files] : ["./"]);
    }
    setProfileMessage(`已载入方案「${profile.name}」`);
  };

  const handleSaveProfile = async () => {
    if (!client || !projectId || !profileNameInput.trim()) return;
    try {
      const saved = await client.savePlanProfile(projectId, {
        name: profileNameInput.trim(),
        preset: preset === "parallel" ? "parallel" : "standard",
        include_research: preset === "research_standard",
        coding_engine: codingMode === "auto" ? null : codingEngine || null,
        coding_mode: codingMode,
        review_engine: reviewMode === "auto" ? null : reviewEngine || null,
        review_mode: reviewMode,
        require_failing_baseline: requireFailingBaseline,
        default_target_files: preset !== "parallel" ? effectiveStandardScopes : [],
        default_parallel_groups: preset === "parallel" ? parallelGroups.filter((g) => g.length > 0) : [],
      });
      setProfiles((prev) => [saved, ...prev.filter((p) => p.id !== saved.id)]);
      setProfileNameInput("");
      setSavingProfile(false);
      setProfileMessage(`已保存方案「${saved.name}」`);
    } catch (err) {
      setComposerError(err instanceof Error ? err.message : String(err));
    }
  };

  const previewItems = editablePlan
    ? buildGraphItemsFromPlan(stripEditorPlan(editablePlan).nodes, preflight?.node_routes, true)
    : [];
  const hasMergeNode = Boolean(editablePlan?.nodes.some((n) => n.merge_candidates));
  const hasReviewNode = Boolean(editablePlan?.nodes.some((n) => n.role === "Review"));
  const parallelReady = preset !== "parallel" || advancedDirty || (parallelGroups.length >= 2 && parallelGroups.every((g) => g.length > 0));
  const canSubmit = Boolean(!busy && !previewBusy && !analyzing && projectId && effectiveGoal && parallelReady);

  const codingSummary = codingEngine
    ? `${formatExecutionTarget(codingEngine)}${codingLocked ? "·锁定" : ""}`
    : "自动路由";
  const reviewSummary = reviewEngine
    ? `${formatExecutionTarget(reviewEngine)}${reviewLocked ? "·锁定" : ""}`
    : "自动异构";

  const liveSteps = (() => {
    const scopeText = effectiveStandardScopes.map(scopeLabel).join(", ");
    if (preset === "research_only") {
      return [
        { id: "research_analysis", title: "只读调研分析", meta: `不改代码 · ${scopeText}` },
      ];
    }
    const items: Array<{ id: string; title: string; meta: string }> = [];
    if (preset === "research_standard") {
      items.push({ id: "research_scope", title: "只读调研", meta: scopeText });
    }
    if (preset === "parallel") {
      items.push({ id: "coding_parallel", title: `并行编码 ×${parallelGroups.length}`, meta: codingSummary });
      items.push({ id: "coding_merge", title: "宿主汇聚回归", meta: "合并 + 全量测试" });
    } else {
      items.push({ id: "coding_apply", title: "编码与回归", meta: `${codingSummary} · ${scopeText}` });
    }
    items.push({ id: "review_diff", title: "独立审查", meta: reviewSummary });
    items.push({ id: "human_approval", title: "人工审批交付", meta: "新建本地分支" });
    return items;
  })();

  return (
    <div
      className="composer-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label="新建任务"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <section className={`card composer-drawer ${showExpert ? "composer-drawer-wide" : "composer-drawer-compact"}`}>
        <div className="composer-header">
          <div className="min-w-0 flex-1">
            <h2 style={{ margin: 0 }}>
              {resubmitFromId ? `修改后重投（基于 ${resubmitFromId.slice(0, 8)}）` : `新建任务 · ${projectName || "未选择项目"}`}
            </h2>
            <div className="muted">
              写需求 → 智能分析建议 → 确认并派发
              {windowsTrustedDirect && (
                <span className="pill" style={{ marginLeft: 8, fontSize: 11 }}>
                  Windows 本机直连（非沙箱）
                </span>
              )}
            </div>
          </div>
          <button type="button" className="btn sm composer-close-btn" onClick={onClose}>
            关闭
          </button>
        </div>

        {composerError && <div className="error-banner">{composerError}</div>}
        {profileMessage && <div className="ok-banner mb-sm">{profileMessage}</div>}
        {draftPrefillNotice && (
          <div className="ok-banner mb-sm">已从聊天草稿填充，可进行智能分析或预检。</div>
        )}

        {resubmitFromId && failureHint && (
          <div className="warn-banner mb-sm">
            <div className="row row-between mb-xs">
              <strong>上次执行失败/退回参考</strong>
              <label className="check-row">
                <input
                  type="checkbox"
                  checked={attachFailureHint}
                  onChange={(e) => setAttachFailureHint(e.target.checked)}
                />
                附加到本次需求
              </label>
            </div>
            <div className="mono text-xs" style={{ whiteSpace: "pre-wrap" }}>{failureHint}</div>
          </div>
        )}

        <form onSubmit={handleSubmit}>
          {/* Step 1: Describe the task & run smart analysis */}
          <div className="field">
            <label htmlFor="composer-goal">1. 描述任务目标</label>
            <textarea
              id="composer-goal"
              rows={3}
              autoFocus
              placeholder="描述要修复的问题、开发的功能或需要调研的内容（如：修复 csv_import.py 空行产生多余记录的问题）..."
              value={goal}
              onChange={(e) => setGoal(e.target.value)}
              onKeyDown={(e) => {
                if ((e.ctrlKey || e.metaKey) && e.key === "Enter" && effectiveGoal && !analyzing) {
                  e.preventDefault();
                  void runAnalyzeTask();
                }
              }}
            />
            <div className="composer-analyze-bar">
              <div className="row row-tight">
                <button
                  type="button"
                  className={showOrchestrationPanel && !analysisStale ? "btn sm" : "btn primary sm"}
                  disabled={analyzing || !effectiveGoal || !projectId}
                  onClick={() => void runAnalyzeTask()}
                >
                  {analyzing ? "正在分析仓库与任务..." : analysis ? (analysisStale ? "重新智能分析" : "刷新智能分析") : "智能分析任务"}
                </button>
                {!showOrchestrationPanel && (
                  <button
                    type="button"
                    className="btn sm"
                    onClick={() => setManualExpanded(true)}
                  >
                    跳过分析，手动编排
                  </button>
                )}
              </div>
              <span className="muted text-xs">Ctrl + Enter 快速分析</span>
            </div>
          </div>

          {/* Step 2: Smart recommendation card + concise adjustments */}
          {template === "multi_step" && showOrchestrationPanel && (
            <>
              {analysis && (
                <div className="analysis-card mb-sm">
                  <div className="analysis-header">
                    <div className="row row-tight">
                      <span className="pill">{analysis.task_kind_label}</span>
                      <span className="pill">
                        {analysis.analysis_source === "model" ? "模型智能分析" : "仓库智能分析"}
                      </span>
                      {analysisStale && <span className="muted text-xs">需求已变更，可点「重新智能分析」</span>}
                    </div>
                    {(recalledMemories.length > 0 || guardHints.length > 0) && (
                      <span className="muted text-xs">
                        记忆 {recalledMemories.length} · 守卫 {guardHints.length}
                      </span>
                    )}
                  </div>
                  <p className="analysis-summary">{analysis.summary}</p>
                  {analysis.conflicts?.map((message) => <div className="warn-banner" key={message}>{message}</div>)}
                  <div className="analysis-flow" aria-label="推荐执行流">
                    {liveSteps.map((step, idx) => (
                      <React.Fragment key={step.id}>
                        {idx > 0 && <span className="analysis-arrow">→</span>}
                        <span className="analysis-step">
                          <span className="analysis-step-title">{idx + 1}. {step.title}</span>
                          <span className="analysis-step-meta">{step.meta}</span>
                        </span>
                      </React.Fragment>
                    ))}
                  </div>
                  {analysis.reasons.length > 0 && (
                    <ul className="analysis-reasons">
                      {analysis.reasons.slice(0, 4).map((reason, idx) => (
                        <li key={idx}>{reason}</li>
                      ))}
                    </ul>
                  )}
                  {analysis.contract && (
                    <div className="contract-strip mt-xs">
                      <span className="contract-chip">
                        <strong>验证：</strong>
                        <span className="mono">{analysis.contract.verification_command}</span>
                      </span>
                      {analysis.contract.max_review_rounds > 0 && (
                        <span className="contract-chip">
                          <strong>审查上限：</strong>{analysis.contract.max_review_rounds} 轮
                        </span>
                      )}
                      <span className="contract-chip">
                        <strong>交付：</strong>{analysis.contract.delivery_policy}
                      </span>
                    </div>
                  )}
                  {analysis.model_fallback_reason && (
                    <div className="muted text-xs mt-xs">{analysis.model_fallback_reason}</div>
                  )}
                </div>
              )}

              <div className="composer-step-box mb-sm">
                <div className="row row-between mb-xs">
                  <span className="composer-step-label">2. 确认编排方案（可快速微调）</span>
                  <div className="sub-tabs" role="tablist" aria-label="编排模式">
                    <button
                      type="button"
                      role="tab"
                      aria-selected={preset === "standard"}
                      className={`sub-tab ${preset === "standard" ? "active" : ""}`}
                      onClick={() => { setReadonlyChosen(false); setPreset("standard"); setAdvancedDirty(false); }}
                    >
                      单路编码
                    </button>
                    <button
                      type="button"
                      role="tab"
                      aria-selected={preset === "research_standard"}
                      className={`sub-tab ${preset === "research_standard" ? "active" : ""}`}
                      onClick={() => { setReadonlyChosen(false); setPreset("research_standard"); setAdvancedDirty(false); }}
                    >
                      先调研再编码
                    </button>
                    <button
                      type="button"
                      role="tab"
                      aria-selected={preset === "parallel"}
                      className={`sub-tab ${preset === "parallel" ? "active" : ""}`}
                      onClick={() => {
                        setReadonlyChosen(false);
                        setPreset("parallel");
                        setAdvancedDirty(false);
                        if (parallelGroups.every((g) => g.length === 0)) setShowScopePicker(true);
                      }}
                    >
                      并行多目录
                    </button>
                    <button
                      type="button"
                      role="tab"
                      aria-selected={preset === "research_only"}
                      className={`sub-tab ${preset === "research_only" ? "active" : ""}`}
                      onClick={() => { setReadonlyChosen(true); setPreset("research_only"); setAdvancedDirty(false); }}
                    >
                      仅只读调研
                    </button>
                  </div>
                </div>

                {/* Compact Scope Summary + Collapsible Picker */}
                {preset !== "parallel" ? (
                  <div className="composer-scope-row mb-xs">
                    <div className="row row-tight">
                      <span className="muted text-xs">作用范围：</span>
                      <button
                        type="button"
                        className={`chip-btn ${effectiveStandardScopes.includes("./") ? "selected" : ""}`}
                        onClick={() => toggleStandardScope("./")}
                      >
                        {effectiveStandardScopes.includes("./") ? "✓ " : ""}整仓 (./)
                      </button>
                      {effectiveStandardScopes.filter((s) => s !== "./").map((scope) => (
                        <button
                          key={scope}
                          type="button"
                          className="chip-btn selected mono"
                          title="点击移出"
                          onClick={() => toggleStandardScope(scope)}
                        >
                          {scope} ×
                        </button>
                      ))}
                    </div>
                    <button
                      type="button"
                      className="btn sm"
                      onClick={() => setShowScopePicker((v) => !v)}
                    >
                      {showScopePicker ? "收起目录选择" : "调整目录/文件"}
                    </button>
                  </div>
                ) : (
                  <div className="parallel-groups-box mb-xs">
                    <div className="row row-between mb-xs">
                      <span className="muted text-xs">为每个并行分支选择互不重叠的目录或文件</span>
                      <div className="row row-tight">
                        <button
                          type="button"
                          className="btn sm"
                          onClick={() => setShowScopePicker((v) => !v)}
                        >
                          {showScopePicker ? "收起目录选择" : "选择目录/文件"}
                        </button>
                        <button
                          type="button"
                          className="btn sm"
                          disabled={parallelGroups.length >= 6}
                          onClick={() => setParallelGroups((prev) => {
                            const next = [...prev, []];
                            setActiveGroupIdx(next.length - 1);
                            return next;
                          })}
                        >
                          + 分组
                        </button>
                      </div>
                    </div>
                    <div className="parallel-group-grid">
                      {parallelGroups.map((grp, idx) => (
                        <div key={idx} className={`parallel-group-card ${activeGroupIdx === idx ? "active" : ""}`}>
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
                                onClick={() => {
                                  setParallelGroups((prev) => prev.filter((_, i) => i !== idx));
                                  setActiveGroupIdx((cur) => Math.max(0, Math.min(cur, parallelGroups.length - 2)));
                                }}
                              >
                                删
                              </button>
                            )}
                          </div>
                          {grp.length === 0 ? (
                            <div className="muted text-xs">点选下方目录加入分组 {idx + 1}</div>
                          ) : (
                            <div className="chip-list mt-0">
                              {grp.map((item) => (
                                <button
                                  key={item}
                                  type="button"
                                  className="chip-btn selected mono"
                                  onClick={() => setParallelGroups((prev) => prev.map((g, gi) => (gi === idx ? g.filter((p) => p !== item) : g)))}
                                >
                                  {item} ×
                                </button>
                              ))}
                            </div>
                          )}
                        </div>
                      ))}
                    </div>
                  </div>
                )}

                {showScopePicker && (
                  <div className="mt-xs mb-xs">
                    <div className="row row-between mb-xs">
                      <div className="sub-tabs" role="tablist" aria-label="浏览仓库范围">
                        <button
                          type="button"
                          role="tab"
                          aria-selected={scopeTab === "dirs"}
                          className={`sub-tab ${scopeTab === "dirs" ? "active" : ""}`}
                          onClick={() => setScopeTab("dirs")}
                        >
                          仓库目录 ({repoDirectories.length})
                        </button>
                        <button
                          type="button"
                          role="tab"
                          aria-selected={scopeTab === "files"}
                          className={`sub-tab ${scopeTab === "files" ? "active" : ""}`}
                          onClick={() => setScopeTab("files")}
                        >
                          具体文件 ({repoFiles.length}{structure?.truncated ? "+" : ""})
                        </button>
                      </div>
                      <input
                        aria-label="筛选目录或文件"
                        placeholder={scopeTab === "dirs" ? "筛选目录..." : "筛选文件名..."}
                        value={scopeFilter}
                        onChange={(e) => setScopeFilter(e.target.value)}
                        style={{ width: 200, padding: "4px 8px", fontSize: 12 }}
                      />
                    </div>

                    {structureLoading ? (
                      <p className="muted mb-xs">正在读取仓库目录…</p>
                    ) : structureError ? (
                      <p className="warn-inline mb-xs">目录读取失败：{structureError}（可手动输入）</p>
                    ) : (
                      <div className="file-picker-list mb-xs">
                        {(scopeTab === "dirs" ? filteredDirs : filteredFiles).length === 0 ? (
                          <span className="muted text-xs">无匹配项</span>
                        ) : (
                          (scopeTab === "dirs" ? filteredDirs : filteredFiles).map((item) => {
                            if (preset !== "parallel") {
                              const active = effectiveStandardScopes.includes(item);
                              return (
                                <button
                                  key={item}
                                  type="button"
                                  className={`chip-btn mono ${active ? "selected" : ""}`}
                                  onClick={() => toggleStandardScope(item)}
                                >
                                  {active ? "✓ " : "+ "}{item}
                                </button>
                              );
                            }
                            const ownerIdx = findGroupOfScope(item);
                            const inActive = ownerIdx === activeGroupIdx;
                            return (
                              <button
                                key={item}
                                type="button"
                                className={`chip-btn mono ${inActive ? "selected" : ownerIdx >= 0 ? "assigned-other" : ""}`}
                                onClick={() => toggleParallelScope(item)}
                              >
                                {ownerIdx >= 0 ? `[组${ownerIdx + 1}] ` : "+ "}{item}
                              </button>
                            );
                          })
                        )}
                      </div>
                    )}

                    <div className="row row-nowrap">
                      <input
                        aria-label="手动输入目录或文件路径"
                        placeholder="手动输入目录或文件（以 / 结尾表示目录，逗号分隔）"
                        value={manualScopeInput}
                        onChange={(e) => setManualScopeInput(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === "Enter") {
                            e.preventDefault();
                            addManualScopes();
                          }
                        }}
                        className="flex-1"
                        style={{ padding: "5px 8px", fontSize: 12 }}
                      />
                      <button type="button" className="btn sm" onClick={addManualScopes}>
                        添加
                      </button>
                    </div>
                  </div>
                )}

                {/* Compact CLI pair selector (hidden for read-only research) */}
                {preset !== "research_only" && (
                  <div className="project-config-pair" style={{ marginTop: 8, marginBottom: 4 }}>
                    <div className="field mb-0">
                      <label>编码 CLI</label>
                      <ExecutionTargetSelect
                        role="coding"
                        ariaLabel="任务编码 CLI"
                        value={codingEngine}
                        onChange={(val) => {
                          setCodingEngine(val);
                          if (!val) setCodingLocked(false);
                          setAdvancedDirty(false);
                        }}
                        emptyLabel="自动选择可用 Coding CLI"
                        executionOptions={executionOptions}
                        fallbackEngines={codingEngines}
                        engineHealth={engineHealth}
                        projectId={projectId}
                        codingCliProjects={codingCliProjects}
                        reviewCliProjects={reviewCliProjects}
                        allowedRuntimes={projectConfig?.allowed_runtimes}
                      />
                    </div>
                    <div className="field mb-0">
                      <label>独立审查 CLI</label>
                      <ExecutionTargetSelect
                        role="review"
                        ariaLabel="任务审查 CLI"
                        value={reviewEngine}
                        onChange={(val) => {
                          setReviewEngine(val);
                          if (!val) setReviewLocked(false);
                          setAdvancedDirty(false);
                        }}
                        emptyLabel="自动异构 Review CLI"
                        executionOptions={executionOptions}
                        fallbackEngines={reviewEngines}
                        engineHealth={engineHealth}
                        projectId={projectId}
                        codingCliProjects={codingCliProjects}
                        reviewCliProjects={reviewCliProjects}
                        allowedRuntimes={projectConfig?.allowed_runtimes}
                      />
                    </div>
                  </div>
                )}

                {!analysis && (
                  <div className="composer-pipeline-strip muted mt-xs">
                    <span>
                      执行流：{liveSteps.map((s) => s.title).join(" → ")}
                    </span>
                    <span className="mono text-xs">
                      {preset === "research_only" ? "只读不改码" : `${codingSummary} / ${reviewSummary}`}
                    </span>
                  </div>
                )}

                {needsConfigAutoSync && <div className="muted text-xs">请在预检中核对本次新增的读取授权。</div>}
              </div>
            </>
          )}

          {isRepoTask && (
            <div className="analysis-card mb-sm">
              <div className="field mb-sm">
                <label htmlFor="readonly-extras">额外只读依赖（测试、配置或源码，以逗号分隔）</label>
                <input id="readonly-extras" value={readExtras} onChange={(e) => setReadExtras(e.target.value)}
                  placeholder="例如 tests/, pyproject.toml" />
                {analysis?.config_suggestions.test_inputs?.length ? (
                  <button type="button" className="btn sm" onClick={() => setReadExtras(
                    mergeAllowedPaths(parseList(readExtras), analysis.config_suggestions.test_inputs ?? []).join(", ")
                  )}>添加建议依赖 {analysis.config_suggestions.test_inputs.join(", ")}</button>
                ) : null}
              </div>
              <div className="row row-tight">
                <label className="check-row"><input type="radio" name="grant-duration" checked={!saveDefaults}
                  onChange={() => setSaveDefaults(false)} />仅本次</label>
                <label className="check-row"><input type="radio" name="grant-duration" checked={saveDefaults}
                  onChange={() => setSaveDefaults(true)} />派发成功后保存为项目默认</label>
              </div>
              <div className="row mt-sm">
                <label htmlFor="model-call-limit">模型调用上限</label>
                <input id="model-call-limit" style={{ width: 110 }} inputMode="numeric" placeholder="可选 1–100"
                  value={callLimit} onChange={(e) => setCallLimit(e.target.value.trim())} />
                <span className="muted text-xs">仅限本次派发，含重试和引擎切换。留空沿用各引擎原有限制。</span>
              </div>
              {(isReadonly || includeResearch) && (
                <label className="row mt-sm">调研轮数
                  <select value={rounds} onChange={(e) => setRounds(Number(e.target.value))}>
                    {[1, 2, 3].map((n) => <option key={n} value={n}>{n} 轮</option>)}
                  </select>
                  <span className="muted text-xs">按模块分组，每轮占用一次模型调用额度。</span>
                </label>
              )}
              {!isReadonly && (
                <details className="mt-sm" open={structural || !!extraCommands || retest || undefined}>
                  <summary>文件操作与联合验证 · 仅本次</summary>
                  <p className="muted text-xs">标准单路支持增删和原样重命名。启用后只写下列路径及明确选中的文件，目录选择不会扩大可写范围。</p>
                  {structural && (preset !== "standard" || template !== "multi_step") &&
                    <button className="btn sm" type="button" onClick={() => {
                      setPreset("standard"); setTemplate("multi_step"); setAdvancedDirty(false);
                    }}>切换到标准单路并重新生成计划</button>}
                  {operations.map((op, i) => (
                    <div key={i} className="row mb-sm">
                      <select aria-label="操作类型" value={op.kind} onChange={(e) => setOperations(operations.map((v, j) =>
                        i === j ? { kind: e.target.value as typeof op.kind, path: v.path } : v))}>
                        <option value="create">新增</option><option value="rename">重命名</option><option value="delete">删除</option>
                      </select>
                      <input aria-label="文件相对路径" placeholder="src/example.py" value={op.path}
                        onChange={(e) => setOperations(operations.map((v, j) => i === j ? { ...v, path: e.target.value } : v))} />
                      {op.kind === "rename" && <input aria-label="重命名目标" placeholder="新路径" value={op.destination ?? ""}
                        onChange={(e) => setOperations(operations.map((v, j) => i === j ? { ...v, destination: e.target.value } : v))} />}
                      <button type="button" className="btn sm" onClick={() => setOperations(operations.filter((_, j) => j !== i))}>移除</button>
                    </div>
                  ))}
                  <button type="button" className="btn sm" disabled={operations.length >= 12}
                    onClick={() => {
                      setOperations([...operations, { kind: "create", path: "" }]);
                      setConfirmedKey("");
                    }}>添加文件操作</button>
                  <div className="field mt-sm">
                    <label htmlFor="extra-tests">额外验证命令（每行一条，最多四条，按空格分隔参数）</label>
                    <textarea id="extra-tests" rows={2} placeholder="npm --prefix frontend run build"
                      value={extraCommands} onChange={(e) => setExtraCommands(e.target.value)} />
                    <span className="muted text-xs">每条命令都会在基线和候选副本执行。只有主命令承担基线失败要求。</span>
                    {analysis?.config_suggestions.additional_tests?.filter((args) =>
                      !args.includes("frontend") && args.join(" ") !== command.join(" ") &&
                      !extraCommands.includes(args.join(" "))).map((args) =>
                      <button type="button" key={args.join(" ")} className="btn sm" onClick={() => {
                        setExtraCommands([extraCommands, args.join(" ")].filter(Boolean).join("\n"));
                        if (repoFiles.some((path) => path.startsWith("tests/")))
                          setReadExtras(mergeAllowedPaths(parseList(readExtras), ["tests/"]).join(", "));
                      }}>加入 {args.join(" ")} 及测试目录</button>)}
                    {repoFiles.includes("frontend/package.json") && !command.includes("frontend") && !extraCommands.includes("frontend") &&
                      <button type="button" className="btn sm" onClick={() => {
                        setExtraCommands([extraCommands, "npm --prefix frontend run build"].filter(Boolean).join("\n"));
                        setReadExtras(mergeAllowedPaths(parseList(readExtras), ["frontend/"]).join(", "));
                      }}>加入前端构建和只读依赖</button>}
                  </div>
                  <label className="check-row mt-sm">
                    <input type="checkbox" checked={retest} onChange={(e) => setRetest(e.target.checked)} />
                    批准后复测交付提交
                  </label>
                  <p className="muted text-xs">在独立副本中再执行全部验证命令，成功后才创建分支。只对可以重复执行的命令启用。</p>
                </details>
              )}
              {preflight && (prepared?.key === formKey || preflight.blocking) && (
                <div className="mt-sm">
                  {preflight.issues.map((issue, index) => <div key={index} className="error-banner">{issue.message}</div>)}
                  <strong>{preflight.blocking ? "需要补充配置" : "派发前确认"}</strong>
                  <div>基线 {executionConfig.base_ref} · {preflight.base_commit?.slice(0, 12)}</div>
                  {preflight.call_plan && <div>
                    首次执行预计调用 {preflight.call_plan.minimum === preflight.call_plan.planned
                      ? preflight.call_plan.planned : preflight.call_plan.minimum + "–" + preflight.call_plan.planned} 次
                    {preflight.call_plan.limit != null && " · 任务上限 " + preflight.call_plan.limit + " 次"}
                    <div className="muted text-xs">一次宿主请求或一次 CLI 执行计一次。预览、测试和宿主文件操作不计入。</div>
                    {preflight.warnings.filter((w) => w.code === "model_call_budget").map((w) => (
                      <div className="warn-inline" key={w.code}>{w.message}</div>
                    ))}
                  </div>}
                  <div>可写 {preflight.delivery_preview?.write_scope.join("、") || "无（只读）"}</div>
                  {!!preflight.write_files?.length && <details>
                    <summary>展开可写清单（{preflight.write_files.length} 个文件）</summary>
                    <div className="mono artifact-text">{preflight.write_files.join("、")}</div>
                  </details>}
                  <details><summary>可读 {preflight.read_files?.length ?? 0} 个文件 · 新增授权 {preflight.additional_read_files?.length ?? 0} 个</summary>
                    <div className="mono artifact-text">本次可读 {preflight.read_files?.join("、")}</div>
                    {!!preflight.additional_read_files?.length && <div className="mono artifact-text">新增 {preflight.additional_read_files.join("、")}</div>}
                  </details>
                  {preflight.file_operations?.map((op) => <div className="mono" key={op}>{op}</div>)}
                  {preflight.operation_impact && <div className="muted text-xs">
                    已检查 {preflight.operation_impact.scanned} 个可读源码文件，{preflight.operation_impact.unparsed ?? 0} 个未能解析。可能引用旧路径的文件 ·
                    {preflight.operation_impact.references.join("、") || "暂未发现"}。抽样检查可能遗漏动态引用，请人工核对。
                  </div>}
                  {needsConfirmation && !preflight.blocking && (
                    <label className="check-row warn-banner">
                      <input type="checkbox" checked={confirmedKey === formKey} onChange={(e) => setConfirmedKey(e.target.checked ? formKey : "")} />
                      已核对原路径，确认从候选分支删除或移动上述文件
                    </label>
                  )}
                  {preflight.node_routes.map((route) => (
                    <div key={route.node_id} className="muted">{route.node_id} · {route.planned_engine || route.model_label} · {route.planned_runtime || "待配置"}</div>
                  ))}
                  {preflight.test_command?.length ? (
                    <>
                      <div className="muted text-xs">命令来源 · {originalCommand === command ? "项目配置"
                        : analysis?.config_suggestions.test_command.join(" ") === quickTestCmd.trim()
                          ? analysis.config_suggestions.command_source : "当前任务"} ·
                        {command.includes("unittest") ? " Python 测试" : command.includes("build") ? " 构建检查" : " 自定义验证"}</div>
                      <div>验证（{preflight.execution_mode}） <code>{preflight.test_command.join(" ")}</code></div>
                      {preflight.test_commands?.slice(1).map((args, i) => <div key={i}>额外验证 <code>{args.join(" ")}</code></div>)}
                      {workflow.retest_before_delivery && <div>批准后将对交付提交再次运行以上命令。</div>}
                      {preflight.execution_mode === "trusted_direct" && (
                        <div className="warn-banner">本机可信直连会在临时副本中以当前用户权限执行命令，未经沙箱隔离。人工审批控制最终分支交付。</div>
                      )}
                    </>
                  ) : null}
                  {preflight.conflicts?.map((message) => <div key={message} className="warn-banner">{message}</div>)}
                </div>
              )}
            </div>
          )}
          <div className="row row-tight mb-sm">
            <button type="button" className="btn sm" onClick={saveDraft} disabled={!projectId}>保存草稿</button>
            <button type="button" className="btn sm" onClick={restoreDraft} disabled={!projectId}>恢复草稿</button>
            {draftNotice && <span className="muted">{draftNotice}</span>}
          </div>

          {/* Footer actions + Expert toggle */}
          <div className="row row-between">
            <button
              type="button"
              className="btn sm"
              onClick={() => {
                setShowExpert((v) => !v);
                setManualExpanded(true);
              }}
            >
              {showExpert ? "收起高级选项" : "高级选项 / DAG 节点"}
            </button>
            <div className="row row-tight">
              <button type="button" className="btn" onClick={onClose}>
                取消
              </button>
              <button
                type="submit"
                className={showOrchestrationPanel ? "btn primary" : "btn"}
                disabled={!canSubmit || Boolean(readyToDispatch && needsConfirmation && confirmedKey !== formKey)}
              >
                {busy ? "正在派发..." : previewBusy ? "预检中..." : isRepoTask && !readyToDispatch ? "预检并确认范围" : "确认派发"}
              </button>
            </div>
          </div>

          {/* Collapsed Expert / Advanced section */}
          {showExpert && (
            <div className="advanced-panel mt-sm">
              <div className="project-config-pair">
                <div className="field mb-0">
                  <label>自定义任务标题（留空自动生成）</label>
                  <input
                    placeholder="可选标题"
                    value={title}
                    onChange={(e) => setTitle(e.target.value)}
                  />
                </div>
                <div className="field mb-0">
                  <label>执行模板</label>
                  <select
                    aria-label="任务模板"
                    value={template}
                    onChange={(e) => {
                      setTemplate(e.target.value as typeof template);
                      setEditablePlan(null);
                      setAdvancedDirty(false);
                      setPreflight(null);
                    }}
                  >
                    <option value="multi_step">多步骤 DAG 编排（默认）</option>
                    <option value="repo_change">单步仓库模板 (repo_change)</option>
                    <option value="csv_blank_line">CSV 验收模板</option>
                    <option value="none">轻量模拟步骤</option>
                  </select>
                </div>
              </div>

              {(template === "multi_step" || template === "repo_change") && (
                <div className="project-config-pair">
                  <div className="field mb-0">
                    <label>基线分支（base_ref）</label>
                    <input
                      value={quickBaseRef}
                      onChange={(e) => setQuickBaseRef(e.target.value)}
                      placeholder="refs/heads/main"
                    />
                  </div>
                  <div className="field mb-0">
                    <label>回归测试命令（test_command）</label>
                    <input
                      value={quickTestCmd}
                      onChange={(e) => setQuickTestCmd(e.target.value)}
                      placeholder="python -B -m unittest -v"
                    />
                  </div>
                </div>
              )}

              <div className="row mb-sm" style={{ gap: 12 }}>
                {codingEngine && preset !== "research_only" && (
                  <label className="check-row">
                    <input type="checkbox" checked={codingLocked} onChange={(e) => setCodingLocked(e.target.checked)} />
                    锁定编码 CLI（不降级）
                  </label>
                )}
                {reviewEngine && preset !== "research_only" && (
                  <label className="check-row">
                    <input type="checkbox" checked={reviewLocked} onChange={(e) => setReviewLocked(e.target.checked)} />
                    锁定审查 CLI（不降级）
                  </label>
                )}
                {(template === "multi_step" || template === "repo_change") && preset !== "research_only" && (
                  <label className="check-row">
                    <input
                      type="checkbox"
                      checked={requireFailingBaseline}
                      onChange={(e) => setRequireFailingBaseline(e.target.checked)}
                    />
                    要求基线测试先失败
                  </label>
                )}
                {template === "multi_step" && (preset === "standard" || preset === "research_standard") && (
                  <label className="check-row">
                    <input
                      type="checkbox"
                      disabled={!modelConfigured}
                      checked={modelConfigured && useModelForPlan}
                      onChange={(e) => setUseModelForPlan(e.target.checked)}
                    />
                    由宿主模型生成 DAG 节点
                  </label>
                )}
              </div>

              {projectConfig && (
                <div className="profile-bar mb-sm">
                  <span className="muted text-xs">已存方案：</span>
                  {profiles.map((prof) => (
                    <span key={prof.id} className="profile-pill">
                      <button type="button" className="profile-apply" onClick={() => applyProfile(prof)}>
                        {prof.name}
                      </button>
                      <button
                        type="button"
                        className="profile-del"
                        aria-label={`删除方案 ${prof.name}`}
                        onClick={async () => {
                          if (!client) return;
                          await client.deletePlanProfile(projectId, prof.id);
                          setProfiles((prev) => prev.filter((p) => p.id !== prof.id));
                        }}
                      >
                        ×
                      </button>
                    </span>
                  ))}
                  {savingProfile ? (
                    <span className="row row-tight">
                      <input
                        aria-label="方案名称"
                        placeholder="方案名"
                        value={profileNameInput}
                        onChange={(e) => setProfileNameInput(e.target.value)}
                        style={{ width: 140, padding: "4px 8px", fontSize: 12 }}
                      />
                      <button type="button" className="btn sm primary" onClick={() => void handleSaveProfile()}>
                        保存
                      </button>
                      <button type="button" className="btn sm" onClick={() => setSavingProfile(false)}>
                        取消
                      </button>
                    </span>
                  ) : (
                    <button type="button" className="btn sm" onClick={() => setSavingProfile(true)}>
                      + 存为方案
                    </button>
                  )}
                </div>
              )}

              {template === "multi_step" && (
                <>
                  <div className="row row-between mb-xs">
                    <strong>编排路线预检与节点编辑</strong>
                    <div className="row row-tight">
                      <button
                        type="button"
                        className="btn sm"
                        disabled={previewBusy || !effectiveGoal}
                        onClick={() => void generateAndPreview()}
                      >
                        {previewBusy ? "预检中..." : editablePlan ? "刷新预检图" : "生成预览与预检"}
                      </button>
                      {editablePlan && (
                        <button
                          type="button"
                          className="btn sm"
                          onClick={() => setShowNodeEditor((v) => !v)}
                        >
                          {showNodeEditor ? "收起节点编辑" : `手动编辑节点 (${editablePlan.nodes.length})`}
                        </button>
                      )}
                    </div>
                  </div>

                  {editablePlan && (
                    <OrchestrationGraph
                      items={previewItems}
                      selectedNodeId={selectedPreviewNode}
                      onSelectNode={setSelectedPreviewNode}
                      issues={preflight?.issues ?? []}
                      warnings={preflight?.warnings ?? []}
                    />
                  )}

                  {preflight?.issues.map((issue, idx) => {
                    const action = preflightIssueAction(issue.code);
                    return (
                      <div key={`issue-${idx}`} className="error-banner banner-with-action mt-xs mb-xs">
                        <div className="min-w-0 flex-1">
                          <strong>[{issue.code}]</strong> {issue.message}
                        </div>
                        {action === "project" && onOpenProjectSettings && (
                          <button type="button" className="btn sm" onClick={() => { onClose(); onOpenProjectSettings(); }}>
                            项目配置
                          </button>
                        )}
                        {action === "worker" && onOpenWorkerSettings && (
                          <button type="button" className="btn sm" onClick={() => { onClose(); onOpenWorkerSettings(); }}>
                            Worker 设置
                          </button>
                        )}
                      </div>
                    );
                  })}

                  {preflight?.warnings.map((warn, idx) => (
                    <div key={`warn-${idx}`} className="warn-banner mt-xs mb-xs">
                      <strong>[{warn.code}]</strong> {warn.message}
                    </div>
                  ))}

                  {(recalledMemories.length > 0 || guardHints.length > 0) && (
                    <div className="muted text-xs mt-xs">
                      已唤起 {recalledMemories.length} 条记忆 · 命中 {guardHints.length} 条交付守卫
                    </div>
                  )}

                  {editablePlan && showNodeEditor && (
                    <div className="mt-sm">
                      <div className="row row-between mb-xs">
                        <span className="muted text-xs">自定义节点（修改后将保留手动拓扑直接提交）</span>
                        <div className="row row-tight">
                          <button type="button" className="btn sm" onClick={() => addNodeByIntent("research")}>+ 调研</button>
                          <button type="button" className="btn sm" onClick={() => addNodeByIntent("coding")}>+ 编码</button>
                          <button type="button" className="btn sm" disabled={hasMergeNode} onClick={() => addNodeByIntent("merge")}>+ 汇聚</button>
                          <button type="button" className="btn sm" disabled={hasReviewNode} onClick={() => addNodeByIntent("review")}>+ 审查</button>
                        </div>
                      </div>
                      {editablePlan.nodes.map((node) => {
                        const modeVal: EngineMode = node.engine_mode ?? (node.preferred_engine ? "prefer" : "auto");
                        const otherNodes = editablePlan.nodes.filter((other) => other._uid !== node._uid);
                        return (
                          <div key={node._uid} className="list-item list-item-static">
                            <div className="row mb-xs">
                              <strong className="mono">{node.id}</strong>
                              <span className="dag-role-chip">
                                {node.merge_candidates ? "宿主汇聚" : roleDisplayLabel(node.role)}
                              </span>
                              <div className="dep-picker flex-1">
                                <span className="muted text-xs">依赖：</span>
                                {otherNodes.map((other) => {
                                  const active = node.depends_on.includes(other.id);
                                  return (
                                    <button
                                      key={other._uid}
                                      type="button"
                                      className={`chip-btn ${active ? "selected" : ""}`}
                                      onClick={() => toggleNodeDependency(node._uid, other.id)}
                                    >
                                      {active ? "✓ " : "+ "}{other.id}
                                    </button>
                                  );
                                })}
                              </div>
                              <button type="button" className="btn danger sm" onClick={() => removeNode(node._uid)}>
                                删除
                              </button>
                            </div>
                            <div className="row mb-xs">
                              <select
                                disabled={node.merge_candidates || node.role === "Research"}
                                value={modeVal}
                                onChange={(e) => {
                                  const nextMode = e.target.value as EngineMode;
                                  const pool = node.role === "Coding" ? codingEngines : reviewEngines;
                                  updateNode(node._uid, {
                                    engine_mode: nextMode,
                                    preferred_engine: nextMode === "auto" ? undefined : (node.preferred_engine || pool[0] || undefined),
                                  });
                                }}
                                style={{ width: 84 }}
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
                                style={{ width: 200 }}
                              />
                              {!node.merge_candidates && node.role !== "Review" && (
                                <input
                                  placeholder="目录或文件（如 frontend/src/，逗号分隔）"
                                  value={node._targetFilesText}
                                  onChange={(e) => {
                                    const raw = e.target.value;
                                    updateNode(node._uid, {
                                      _targetFilesText: raw,
                                      target_files: parseList(raw).map(normalizeScope).filter(Boolean),
                                    });
                                  }}
                                  className="flex-1"
                                />
                              )}
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  )}
                </>
              )}
            </div>
          )}
        </form>
      </section>
    </div>
  );
}
