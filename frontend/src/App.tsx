import { listParentDirectories } from "./fileScopes";
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import ApprovalPanel from "./ApprovalPanel";
import TaskUsagePanel from "./TaskUsagePanel";
import ElapsedTime from "./ElapsedTime";
import CloudMemoryPanel from "./CloudMemoryPanel";
import ChatModelSettings from "./ChatModelSettings";
import NodeDetailPanel, { renderArtifactSummary } from "./NodeDetailPanel";
import OrchestrationGraph, {
  HUMAN_APPROVAL_NODE_ID,
  buildGraphItemsFromTask,
} from "./OrchestrationGraph";
import PlanComposerDrawer, { ResubmitSource } from "./PlanComposerDrawer";
import ExecutionTargetSelect, {
  formatExecutionMode,
  formatExecutionTarget,
  formatRuntimeName,
  inferRuntimeFromEngine,
} from "./ExecutionTargetSelect";
import { decisionLabel, formatAuthError, isWorkerConfigReason, sseStatusLabel, statusLabel } from "./uiLabels";
import {
  ApiClient,
  ApprovalListItem,
  ApprovalRecord,
  MemoryDraft,
  MemoryRecord,
  Project,
  ProjectConfig,
  ProjectStructure,
  SystemCapabilities,
  TaskEvent,
  TaskObserveView,
  TaskRecord,
  TaskSummary,
  WorkerProbeReport,
} from "./api";

type TabKey = "chat" | "tasks" | "approvals" | "settings";
type TaskQueueFilter = "all" | "active" | "waiting" | "blocked";
type DetailViewMode = "graph" | "summary" | "sse" | "observe";
type SettingsSubTab = "project" | "runtime" | "prefs";

interface ChatMessage {
  role: "user" | "assistant";
  text: string;
}

function renderInlineCode(text: string): React.ReactNode {
  const parts = text.split(/(`[^`\n]+`)/g);
  return parts.map((part, idx) => {
    if (part.length >= 2 && part.startsWith("`") && part.endsWith("`")) {
      return (
        <code key={idx} className="chat-inline-code mono">
          {part.slice(1, -1)}
        </code>
      );
    }
    return <React.Fragment key={idx}>{part}</React.Fragment>;
  });
}

function renderChatText(text: string): React.ReactNode {
  const blocks = text.split(/(```[\w-]*\n[\s\S]*?```)/g);
  return blocks.map((block, idx) => {
    const match = block.match(/^```([\w-]*)\n([\s\S]*?)```$/);
    if (match) {
      const lang = match[1];
      const code = match[2].replace(/\n$/, "");
      return (
        <div key={idx} className="chat-code-block">
          {lang && <div className="chat-code-lang mono">{lang}</div>}
          <pre className="mono">{code}</pre>
        </div>
      );
    }
    if (!block) return null;
    return (
      <div key={idx} className="chat-prose">
        {renderInlineCode(block)}
      </div>
    );
  });
}

function dotClassForStatus(status: string): string {
  if (status === "RUNNING" || status === "PLANNING" || status === "REVIEWING") return "running";
  if (status === "WAITING_APPROVAL") return "attention";
  if (status === "BLOCKED" || status === "FAILED") return "failed";
  if (status === "SUCCEEDED") return "succeeded";
  return "idle";
}

const TASK_TERMINAL_STATUSES = new Set(["SUCCEEDED", "FAILED", "CANCELLED"]);
const TASK_DELETABLE_STATUSES = new Set(["SUCCEEDED", "FAILED", "CANCELLED", "BLOCKED"]);
const TASK_PAUSABLE_STATUSES = new Set([
  "CREATED",
  "PLANNING",
  "READY",
  "RUNNING",
  "REVIEWING",
  "WAITING_APPROVAL",
]);

function formatEventTime(iso?: string): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString([], { hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function summarizeEventPayload(payload: Record<string, unknown>): string {
  const parts: string[] = [];
  if (typeof payload.node_id === "string" && payload.node_id) parts.push(`节点=${payload.node_id}`);
  if (typeof payload.role === "string" && payload.role) parts.push(`角色=${payload.role}`);
  if (typeof payload.status === "string" && payload.status) parts.push(`状态=${payload.status}`);
  if (typeof payload.outcome === "string" && payload.outcome) parts.push(`结果=${payload.outcome}`);
  const engine = payload.actual_engine ?? payload.engine ?? payload.executor;
  if (typeof engine === "string" && engine) parts.push(`引擎=${engine}`);
  if (typeof payload.verdict === "string" && payload.verdict) parts.push(`审查=${payload.verdict}`);
  if (typeof payload.decision === "string" && payload.decision) parts.push(`审批=${payload.decision}`);
  if (typeof payload.attempt_id === "string" && payload.attempt_id) {
    parts.push(`attempt=${payload.attempt_id.slice(0, 8)}`);
  }
  const reason = payload.reason ?? payload.blocked_reason ?? payload.error ?? payload.message;
  if (typeof reason === "string" && reason.trim()) {
    const text = reason.trim();
    parts.push(text.length > 140 ? `${text.slice(0, 137)}...` : text);
  }
  return parts.join(" · ");
}

function utf8ByteLength(value: unknown): number {
  return new TextEncoder().encode(JSON.stringify(value)).length;
}

function readStoredNumber(key: string, fallback: number): number {
  const raw = localStorage.getItem(key);
  const parsed = raw ? Number(raw) : NaN;
  return Number.isFinite(parsed) && parsed >= 512 && parsed <= 65536 ? parsed : fallback;
}

function readStoredBool(key: string, fallback: boolean): boolean {
  const raw = localStorage.getItem(key);
  if (raw === "true") return true;
  if (raw === "false") return false;
  return fallback;
}

export default function App() {
  const [token, setToken] = useState<string>(() => sessionStorage.getItem("pa_token") || "");
  const [tokenInput, setTokenInput] = useState<string>(token);
  const [connected, setConnected] = useState(false);
  const [authRequired, setAuthRequired] = useState(false);
  const [checkingConnection, setCheckingConnection] = useState(true);
  const [authError, setAuthError] = useState("");
  const [tab, setTab] = useState<TabKey>("chat");
  const [bannerError, setBannerError] = useState("");
  const [bannerOk, setBannerOk] = useState("");

  const [capabilities, setCapabilities] = useState<SystemCapabilities | null>(null);
  const capabilitiesRef = useRef<SystemCapabilities | null>(null);
  capabilitiesRef.current = capabilities;
  const [windowsCli, setWindowsCli] = useState<"codex" | "claude_code" | "agy">("codex");
  const [windowsModelsByCli, setWindowsModelsByCli] = useState<
    Record<string, { status: string; models: string[] }>
  >({});
  const windowsCliAbortRef = useRef<AbortController | null>(null);
  const verifiedTokenRef = useRef<string | null>(null);
  const windowsModels = windowsModelsByCli[windowsCli] ?? null;
  const [projects, setProjects] = useState<Project[]>([]);
  const [selectedProjectId, setSelectedProjectId] = useState("");
  const projectScope = useRef({ id: "" });
  const [configScope, setConfigScope] = useState<{ id: string } | null>(null);
  const [projectConfig, setProjectConfig] = useState<ProjectConfig | null>(null);
  const [configMissing, setConfigMissing] = useState(false);

  const [tasks, setTasks] = useState<TaskRecord[]>([]);
  const [taskProjectId, setTaskProjectId] = useState("");
  const [projectTasks, setProjectTasks] = useState<TaskRecord[]>([]);
  const visibleTasks = taskProjectId ? projectTasks : tasks;
  const [taskFilter, setTaskFilter] = useState<TaskQueueFilter>("all");
  const [showMemoryDrawer, setShowMemoryDrawer] = useState(false);
  const [showAddMemory, setShowAddMemory] = useState(false);
  const [confirmArchiveMemoryId, setConfirmArchiveMemoryId] = useState<string | null>(null);
  const [settingsSubTab, setSettingsSubTab] = useState<SettingsSubTab>("project");
  const [inspectorOpen, setInspectorOpen] = useState(true);
  const [eventsNewestFirst, setEventsNewestFirst] = useState(true);
  const chatEndRef = useRef<HTMLDivElement | null>(null);

  const [approvals, setApprovals] = useState<ApprovalListItem[]>([]);
  const [memoryResults, setMemories] = useState<MemoryRecord[]>([]);
  const memoryRequest = useRef(0);

  // Chat state
  const [chatMode, setChatMode] = useState<"answer" | "task">("answer");
  const [chatModelOverride, setChatModelOverride] = useState("");
  const [chatModels, setChatModels] = useState<string[]>([]);
  const [chatModelsLoading, setChatModelsLoading] = useState(false);
  const [chatModelsNotice, setChatModelsNotice] = useState("");
  const [chatInput, setChatInput] = useState("");
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [draft, setDraft] = useState<Record<string, unknown> | null>(null);
  const [chatBusy, setChatBusy] = useState(false);

  // Memory state
  const [prefKey, setPrefKey] = useState("reply_language");
  const [prefTitle, setPrefTitle] = useState("回复语言偏好");
  const [prefContent, setPrefContent] = useState("");
  const [memQuery, setMemQuery] = useState("");
  const [memScope, setMemScope] = useState<"user" | "project">("user");

  // Settings & Project Config state
  const [projName, setProjName] = useState("");
  const [projPath, setProjPath] = useState("");
  const [cfgBaseRef, setCfgBaseRef] = useState("refs/heads/main");
  const [cfgTestCmd, setCfgTestCmd] = useState("python3 -B -m unittest -v");
  const [cfgAllowedPaths, setCfgAllowedPaths] = useState("");
  const [cfgCodingEngine, setCfgCodingEngine] = useState("");
  const [cfgReviewEngine, setCfgReviewEngine] = useState("");
  const [cfgAllowCrossRuntimeFallback, setCfgAllowCrossRuntimeFallback] = useState(false);
  const [cfgAllowedRuntimes, setCfgAllowedRuntimes] = useState<Array<"wsl" | "windows"> | null>(null);
  const [cfgRegressionRuntime, setCfgRegressionRuntime] = useState<"wsl" | "windows">("wsl");
  const [projStructure, setProjStructure] = useState<ProjectStructure | null>(null);
  const [structureFilter, setStructureFilter] = useState("");

  // Workbench preferences (persisted in localStorage)
  const [observeMaxBytes, setObserveMaxBytes] = useState<number>(() =>
    readStoredNumber("pa_observe_max_bytes", 8192),
  );
  const [defaultRequireFailingBaseline, setDefaultRequireFailingBaseline] = useState<boolean>(() =>
    readStoredBool("pa_default_require_failing_baseline", false),
  );
  const [defaultUseModelPlan, setDefaultUseModelPlan] = useState<boolean>(() =>
    readStoredBool("pa_default_use_model", false),
  );

  // Task creation & DAG plan state
  const [composerOpen, setComposerOpen] = useState(false);
  const [composerDraft, setComposerDraft] = useState<{ title: string; goal: string; nonce: number } | null>(null);
  const [resubmitSource, setResubmitSource] = useState<ResubmitSource | null>(null);
  const [workerProbeBusy, setWorkerProbeBusy] = useState(false);
  const [workerProbeReport, setWorkerProbeReport] = useState<WorkerProbeReport | null>(null);
  const [workerProbeError, setWorkerProbeError] = useState("");

  // Task inspection & Observe/SSE view
  const [selectedTaskId, setSelectedTaskId] = useState("");
  const [selectedNodeId, setSelectedNodeId] = useState("");
  const [detailView, setDetailView] = useState<DetailViewMode>("summary");
  const [observeViewBytes, setObserveViewBytes] = useState<number>(observeMaxBytes);
  const [observedTask, setTaskObserve] = useState<{ snapshot: TaskObserveView; maxBytes: number } | null>(null);
  const [summarizedTask, setTaskSummary] = useState<TaskSummary | null>(null);
  const [taskApprovalDetails, setTaskApprovalDetails] = useState<ApprovalRecord | null>(null);
  const [taskApprovalLoading, setTaskApprovalLoading] = useState(false);
  const [taskApprovalReloadNonce, setTaskApprovalReloadNonce] = useState(0);
  const [taskApprovalError, setTaskApprovalError] = useState("");
  const [taskControlBusy, setTaskControlBusy] = useState<"pause" | "resume" | "cancel" | "retry" | null>(null);
  const [confirmCancelTaskId, setConfirmCancelTaskId] = useState<string | null>(null);
  const [confirmDeleteTaskId, setConfirmDeleteTaskId] = useState<string | null>(null);
  const [taskDeleteBusy, setTaskDeleteBusy] = useState(false);
  const [confirmPruneTasks, setConfirmPruneTasks] = useState(false);
  const [taskPruneBusy, setTaskPruneBusy] = useState(false);
  const [eventKindFilter, setEventKindFilter] = useState("");
  const [eventSearch, setEventSearch] = useState("");
  const [detailError, setDetailError] = useState("");
  const [memoryDrafts, setMemoryDrafts] = useState<MemoryDraft[]>([]);
  const [taskEvents, setTaskEvents] = useState<TaskEvent[]>([]);
  const [sseStatus, setSseStatus] = useState("idle");
  const latestTaskEvent = taskEvents[taskEvents.length - 1]?.sequence;
  const taskObserve = observedTask?.snapshot.task_id === selectedTaskId
    && observedTask.maxBytes === observeViewBytes ? observedTask.snapshot : null;
  const taskSummary = summarizedTask?.id === selectedTaskId ? summarizedTask : null;

  // Approval state
  const [selectedApprovalId, setSelectedApprovalId] = useState("");
  const [approvalDetails, setApprovalDetails] = useState<ApprovalRecord | null>(null);
  const [approvalError, setApprovalError] = useState("");
  const [approvalComment, setApprovalComment] = useState("");
  const [approvalBusy, setApprovalBusy] = useState<"approve" | "return" | "reject" | null>(null);
  const approvalRow = approvals.find((item) => item.id === selectedApprovalId);
  const approvalTaskId = approvalRow?.task_id;
  const selectedApproval = approvalRow && approvalDetails?.id === approvalRow.id
    ? { ...approvalDetails, decision: approvalRow.decision, receipt: approvalRow.receipt } : null;

  const client = useMemo(() => (connected || token ? new ApiClient(token) : null), [connected, token]);
  const configReady = configScope !== null && configScope === projectScope.current;
  const codingEngines = (capabilities?.coding_engines ?? []).filter((engine) => {
    const authorized = capabilities?.coding_cli_projects?.[engine];
    return !authorized || authorized.includes(selectedProjectId);
  });
  const reviewEngines = (capabilities?.review_engines ?? []).filter((engine) => {
    const authorized = capabilities?.review_cli_projects?.[engine];
    return !authorized || authorized.includes(selectedProjectId);
  });

  const selectProject = useCallback((id: string) => {
    if (projectScope.current.id === id) return;
    projectScope.current = { id };
    setSelectedProjectId(id);
    setConfigScope(null);
    setProjectConfig(null);
    setConfigMissing(false);
    setProjStructure(null);
  }, []);

  useEffect(() => {
    localStorage.setItem("pa_observe_max_bytes", String(observeMaxBytes));
    setObserveViewBytes(observeMaxBytes);
  }, [observeMaxBytes]);

  useEffect(() => {
    localStorage.setItem("pa_default_require_failing_baseline", String(defaultRequireFailingBaseline));
  }, [defaultRequireFailingBaseline]);

  useEffect(() => {
    localStorage.setItem("pa_default_use_model", String(defaultUseModelPlan));
  }, [defaultUseModelPlan]);

  const refreshAll = useCallback(async () => {
    if (!client) return;
    try {
      const [projs, tks, apps, caps] = await Promise.all([
        client.listProjects(),
        client.listTasks(),
        client.listApprovals(),
        client.getCapabilities().catch(() => null),
      ]);
      setProjects(projs);
      setTasks(tks);
      setApprovals(apps);
      if (caps) setCapabilities(caps);
      if (projs.length > 0 && !projectScope.current.id) {
        selectProject(projs[0].id);
      }
      if (tks.length > 0) {
        setSelectedTaskId((cur) => cur || tks[0].id);
      }
      if (apps.length > 0) {
        setSelectedApprovalId((cur) => cur || apps[0].id);
      }
      setBannerError("");
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    }
  }, [client, selectProject]);
  const refreshAllRef = useRef(refreshAll);
  useEffect(() => {
    refreshAllRef.current = refreshAll;
  }, [refreshAll]);

  useEffect(() => () => {
    windowsCliAbortRef.current?.abort();
  }, []);

  const loadWindowsCliModels = useCallback(async (engine: "codex" | "claude_code" | "agy") => {
    if (!client) return;
    windowsCliAbortRef.current?.abort();
    const controller = new AbortController();
    windowsCliAbortRef.current = controller;
    let timedOut = false;
    const timeoutId = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, 18000);
    setWindowsModelsByCli((prev) => ({ ...prev, [engine]: { status: "loading", models: [] } }));
    try {
      const result = await client.getWindowsCliModels(engine, controller.signal);
      if (!controller.signal.aborted) {
        setWindowsModelsByCli((prev) => ({ ...prev, [engine]: result }));
      }
    } catch {
      if (timedOut) {
        setWindowsModelsByCli((prev) => ({ ...prev, [engine]: { status: "timeout", models: [] } }));
      } else if (!controller.signal.aborted) {
        setWindowsModelsByCli((prev) => ({ ...prev, [engine]: { status: "failed", models: [] } }));
      }
    } finally {
      clearTimeout(timeoutId);
      if (windowsCliAbortRef.current === controller) {
        windowsCliAbortRef.current = null;
      }
    }
  }, [client]);

  const refreshProjectConfig = useCallback(async (scope: { id: string }, signal: AbortSignal) => {
    if (!client) return;
    try {
      const cfg = await client.getProjectConfig(scope.id, signal);
      if (signal.aborted || scope !== projectScope.current) return;
      setProjectConfig(cfg);
      setConfigMissing(false);
      setCfgBaseRef(cfg.base_ref);
      setCfgTestCmd(cfg.test_command.join(" "));
      setCfgAllowedPaths(cfg.allowed_paths.join(", "));
      setCfgCodingEngine(cfg.coding_engine || "");
      setCfgReviewEngine(cfg.review_engine || "");
      setCfgAllowCrossRuntimeFallback(Boolean(cfg.allow_cross_runtime_fallback));
      setCfgAllowedRuntimes(cfg.allowed_runtimes && cfg.allowed_runtimes.length > 0 ? cfg.allowed_runtimes : null);
      setCfgRegressionRuntime(cfg.regression_runtime === "windows" ? "windows" : "wsl");
      setConfigScope(scope);
    } catch (err) {
      if (signal.aborted || scope !== projectScope.current) return;
      const msg = err instanceof Error ? err.message : String(err);
      if (msg.includes("Project execution config not set") || msg.includes("404")) {
        const regRuntimes = capabilitiesRef.current?.regression_runtimes ?? [];
        const preferWindowsReg = regRuntimes.includes("windows") && !regRuntimes.includes("wsl");
        setProjectConfig(null);
        setConfigMissing(true);
        setCfgBaseRef("refs/heads/main");
        setCfgTestCmd(preferWindowsReg ? "python -B -m unittest -v" : "python3 -B -m unittest -v");
        setCfgAllowedPaths("");
        setCfgCodingEngine("");
        setCfgReviewEngine("");
        setCfgAllowCrossRuntimeFallback(false);
        setCfgAllowedRuntimes(null);
        setCfgRegressionRuntime(preferWindowsReg ? "windows" : "wsl");
        setConfigScope(scope);
      } else {
        setBannerError(msg);
      }
    }
  }, [client]);

  // If capabilities arrive after a 404 project config load, align new-project default regression runtime
  useEffect(() => {
    if (!configMissing || !capabilities) return;
    const regRuntimes = capabilities.regression_runtimes ?? [];
    if (regRuntimes.includes("windows") && !regRuntimes.includes("wsl") && cfgRegressionRuntime === "wsl") {
      setCfgRegressionRuntime("windows");
      setCfgTestCmd((cur) => (cur === "python3 -B -m unittest -v" ? "python -B -m unittest -v" : cur));
    }
  }, [configMissing, capabilities, cfgRegressionRuntime]);

  const memoryScope = useMemo(() => ({
    category: memScope,
    project_id: memScope === "user" ? null : selectedProjectId,
  }), [memScope, selectedProjectId]);
  const memories = useMemo(() => memoryResults.filter((m) => m.category === memoryScope.category
    && m.project_id === memoryScope.project_id), [memoryResults, memoryScope]);
  const memorySearch = useMemo(() => ({ ...memoryScope, query: memQuery,
    authorized_project_id: memoryScope.project_id }), [memoryScope, memQuery]);
  const latestSearch = useRef(memorySearch);
  latestSearch.current = memorySearch;
  const refreshMemories = useCallback(async () => {
    if (!client || latestSearch.current !== memorySearch) return;
    const request = ++memoryRequest.current;
    if (memorySearch.category === "project" && !memorySearch.project_id) {
      setMemories([]);
      return;
    }
    try {
      const list = await client.searchMemory(memorySearch);
      if (request === memoryRequest.current) setMemories(list);
    } catch (err) {
      if (request === memoryRequest.current) setBannerError(err instanceof Error ? err.message : String(err));
    }
  }, [client, memorySearch]);

  const handleConnect = async (e: React.FormEvent) => {
    e.preventDefault();
    setAuthError("");
    const trimmed = tokenInput.trim();
    if (!trimmed && authRequired) {
      setAuthError("请输入 PA_SESSION_TOKEN");
      return;
    }
    const testClient = new ApiClient(trimmed);
    try {
      const res = await testClient.health();
      if (trimmed) {
        sessionStorage.setItem("pa_token", trimmed);
      } else {
        sessionStorage.removeItem("pa_token");
      }
      verifiedTokenRef.current = trimmed;
      setAuthRequired(Boolean(res.auth_required));
      setToken(trimmed);
      setConnected(true);
      setCheckingConnection(false);
    } catch (err) {
      const raw = err instanceof Error ? err.message : String(err ?? "");
      if (raw.toLowerCase().includes("invalid session token") || raw.includes("401")) {
        setAuthRequired(true);
      }
      setAuthError(formatAuthError(err));
    }
  };

  useEffect(() => {
    if (verifiedTokenRef.current === token) {
      setConnected(true);
      setCheckingConnection(false);
      return;
    }
    if (!token && authRequired) {
      setCheckingConnection(false);
      return;
    }
    let cancelled = false;
    setCheckingConnection(true);
    const c = new ApiClient(token);
    c.health()
      .then((res) => {
        if (cancelled) return;
        verifiedTokenRef.current = token;
        setAuthRequired(Boolean(res.auth_required));
        setAuthError("");
        setConnected(true);
        setCheckingConnection(false);
      })
      .catch((err) => {
        if (cancelled) return;
        verifiedTokenRef.current = null;
        setConnected(false);
        if (token) {
          sessionStorage.removeItem("pa_token");
          setToken("");
          return;
        }
        const raw = err instanceof Error ? err.message : String(err ?? "");
        const lower = raw.toLowerCase();
        if (lower.includes("invalid session token") || lower.includes("401")) {
          setAuthRequired(true);
          setAuthError("");
        } else {
          setAuthError(formatAuthError(err));
        }
        setCheckingConnection(false);
      });
    return () => {
      cancelled = true;
    };
  }, [token, authRequired]);

  useEffect(() => {
    if (connected) {
      void refreshAll();
    }
  }, [connected, refreshAll]);

  useEffect(() => {
    setConfigScope(null);
    if (!connected || !selectedProjectId) return;
    const request = new AbortController();
    void refreshProjectConfig(projectScope.current, request.signal);
    return () => request.abort();
  }, [connected, selectedProjectId, refreshProjectConfig]);

  useEffect(() => {
    if (connected) {
      void refreshMemories();
    }
  }, [connected, refreshMemories]);

  useEffect(() => {
    if (!connected || !client || !taskProjectId) return;
    let disposed = false;
    let stopStream: (() => void) | undefined;
    let refreshTimer: ReturnType<typeof setTimeout> | undefined;
    let requestNumber = 0;
    const refresh = async () => {
      const current = ++requestNumber;
      try {
        const list = await client.listTasks(taskProjectId);
        if (!disposed && current === requestNumber) setProjectTasks(list);
      } catch (err) {
        if (!disposed && current === requestNumber) setBannerError(String(err));
      }
    };
    void client.latestProjectEvents(taskProjectId).then(([latest]) => {
      if (disposed) return;
      stopStream = client.subscribeProjectEvents(taskProjectId, latest?.sequence ?? 0, () => {
        if (refreshTimer !== undefined) return;
        refreshTimer = setTimeout(() => {
          refreshTimer = undefined;
          void refresh();
        }, 100);
      });
      void refresh();
    }).catch((err) => {
      if (!disposed) setBannerError(String(err));
    });
    return () => {
      disposed = true;
      clearTimeout(refreshTimer);
      stopStream?.();
    };
  }, [client, connected, taskProjectId]);

  useEffect(() => {
    setTaskEvents([]);
    setMemoryDrafts([]);
    if (!connected || !client || !selectedTaskId) {
      setSseStatus("idle");
      return;
    }
    let disposed = false;
    let refreshTimer: ReturnType<typeof setTimeout> | undefined;
    const unsub = client.subscribeTaskEvents(
      selectedTaskId,
      0,
      (ev) => {
        if (disposed) return;
        setTaskEvents((prev) => (prev.some((x) => x.sequence === ev.sequence) ? prev : [...prev, ev]));
        if (refreshTimer === undefined) {
          refreshTimer = setTimeout(() => {
            refreshTimer = undefined;
            void refreshAllRef.current();
          }, 100);
        }
      },
      (status) => { if (!disposed) setSseStatus(status); },
    );
    return () => {
      disposed = true;
      clearTimeout(refreshTimer);
      unsub();
    };
  }, [connected, client, selectedTaskId]);

  useEffect(() => {
    if (!connected || !client || !selectedTaskId || detailView !== "observe") return;
    const request = new AbortController();
    setDetailError("");
    const timer = setTimeout(() => {
      void client.observeTask(selectedTaskId, observeViewBytes, request.signal).then((snapshot) => {
        if (!request.signal.aborted) setTaskObserve({ snapshot, maxBytes: observeViewBytes });
      }).catch((err) => {
        if (!request.signal.aborted) setDetailError(String(err));
      });
    }, 80);
    return () => {
      clearTimeout(timer);
      request.abort();
    };
  }, [connected, client, selectedTaskId, observeViewBytes, latestTaskEvent, detailView]);

  const shouldLoadTaskSummary = Boolean(
    connected && client && selectedTaskId && (tab === "tasks" || detailView === "summary"),
  );
  useEffect(() => {
    if (!shouldLoadTaskSummary || !client || !selectedTaskId) return;
    const request = new AbortController();
    setDetailError("");
    const timer = setTimeout(() => {
      void client.getTaskSummary(selectedTaskId, request.signal).then((summary) => {
        if (!request.signal.aborted) setTaskSummary(summary);
      }).catch((err) => {
        if (!request.signal.aborted) setDetailError(String(err));
      });
    }, 60);
    return () => {
      clearTimeout(timer);
      request.abort();
    };
  }, [shouldLoadTaskSummary, client, selectedTaskId, latestTaskEvent]);

  const currentTaskApprovalId = taskSummary?.final_approval_id
    || tasks.find((t) => t.id === selectedTaskId)?.pending_approval_id;
  useEffect(() => {
    setConfirmCancelTaskId(null);
    setConfirmDeleteTaskId(null);
    setEventKindFilter("");
    setEventSearch("");
    setApprovalComment("");
  }, [selectedTaskId]);

  useEffect(() => {
    setApprovalComment("");
  }, [selectedApprovalId]);

  useEffect(() => {
    setBannerOk("");
    setBannerError("");
  }, [tab]);

  useEffect(() => {
    if (tab !== "chat") return;
    chatEndRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [messages.length, chatBusy, tab]);

  useEffect(() => {
    setTaskApprovalDetails(null);
    setTaskApprovalError("");
    setTaskApprovalLoading(false);
    if (
      !connected
      || !client
      || !selectedTaskId
      || tab !== "tasks"
      || selectedNodeId !== HUMAN_APPROVAL_NODE_ID
      || !currentTaskApprovalId
    ) {
      return;
    }
    const request = new AbortController();
    setTaskApprovalLoading(true);
    void client.getApproval(selectedTaskId, currentTaskApprovalId, request.signal).then((details) => {
      if (!request.signal.aborted) {
        setTaskApprovalDetails(details);
        setTaskApprovalLoading(false);
      }
    }).catch((error) => {
      if (!request.signal.aborted) {
        setTaskApprovalError(error instanceof Error ? error.message : String(error));
        setTaskApprovalLoading(false);
      }
    });
    return () => request.abort();
  }, [connected, client, tab, selectedTaskId, selectedNodeId, currentTaskApprovalId, taskApprovalReloadNonce]);

  useEffect(() => {
    if (!taskSummary) return;
    const nodeIds = (taskSummary.nodes ?? []).map((n) => n.node_id);
    const hasCoding = (taskSummary.plan?.nodes ?? []).some((n) => n.role === "Coding")
      || (taskSummary.nodes ?? []).some((n) => n.role.toLowerCase() === "coding");
    const validIds = new Set([...nodeIds, ...(hasCoding ? [HUMAN_APPROVAL_NODE_ID] : [])]);
    if (selectedNodeId && validIds.has(selectedNodeId)) return;
    let nextId = nodeIds[0] ?? "";
    if (taskSummary.status === "WAITING_APPROVAL" && hasCoding) {
      nextId = HUMAN_APPROVAL_NODE_ID;
    } else {
      const active = (taskSummary.nodes ?? []).find((n) => ["RUNNING", "BLOCKED", "READY"].includes(n.status));
      if (active) nextId = active.node_id;
    }
    if (nextId !== selectedNodeId) {
      setSelectedNodeId(nextId);
    }
  }, [taskSummary, selectedNodeId]);

  useEffect(() => {
    if (!connected || !client || tab !== "approvals" || !approvalTaskId || !selectedApprovalId) return;
    const request = new AbortController();
    setApprovalError("");
    void client.getApproval(approvalTaskId, selectedApprovalId, request.signal).then((details) => {
      if (!request.signal.aborted) setApprovalDetails(details);
    }).catch((err) => {
      if (!request.signal.aborted) setApprovalError(String(err));
    });
    return () => request.abort();
  }, [connected, client, tab, approvalTaskId, selectedApprovalId]);

  const handleSendChat = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!client || !chatInput.trim()) return;
    const msg = chatInput.trim();
    setMessages((prev) => [...prev, { role: "user", text: msg }]);
    setChatInput("");
    setChatBusy(true);
    setBannerError("");
    setBannerOk("");
    try {
      const res = await client.chat(msg, chatMode, chatMode === "task" ? selectedProjectId : undefined,
        chatModelOverride.trim() || undefined);
      if (res.kind === "answer") {
        setMessages((prev) => [...prev, { role: "assistant", text: res.answer || "" }]);
      } else if (res.draft) {
        setDraft(res.draft);
        setMessages((prev) => [
          ...prev,
          { role: "assistant", text: "已生成可编辑任务草稿，请在下方确认并提交至任务中心。" },
        ]);
      }
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    } finally {
      setChatBusy(false);
    }
  };

  const handleOpenDraftInComposer = () => {
    if (!draft) return;
    const title = String(draft.title || "").trim() || "通用代码修改任务";
    const goal = String(draft.goal || "").trim();
    if (!goal) {
      setBannerError("任务草稿目标不能为空。");
      return;
    }
    setComposerDraft({ title, goal, nonce: Date.now() });
    setDraft(null);
    setTab("tasks");
    setComposerOpen(true);
  };

  const handleSubmitDraft = async () => {
    if (!client || !draft) return;
    try {
      const created = await client.submitTask(draft);
      setDraft(null);
      setSelectedTaskId(created.id);
      setTab("tasks");
      await refreshAll();
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    }
  };

  const memoryKey = prefKey.trim() || prefTitle.trim();
  const currentMemory = memories.find((m) => m.status === "active" && m.category === memScope
    && m.memory_key === memoryKey && m.project_id === (memScope === "user" ? null : selectedProjectId));

  const handleSaveMemory = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!client || !prefContent.trim()) return;
    setBannerOk("");
    if (!memoryKey) {
      setBannerError("请填写主题键或标题。");
      return;
    }
    try {
      const body: Record<string, unknown> =
        memScope === "user"
          ? {
              category: "user",
              memory_key: memoryKey,
              title: prefTitle.trim() || "用户偏好",
              content: prefContent.trim(),
              source: "workbench_chat",
              tags: ["偏好"],
            }
          : {
              category: "project",
              project_id: selectedProjectId,
              memory_key: memoryKey,
              title: prefTitle.trim() || "项目结论",
              content: prefContent.trim(),
              source: "workbench",
              credibility: "confirmed_fact",
              tags: ["项目"],
            };
      const saved = await client.writeMemory({ ...body, expected_version: currentMemory?.version ?? 0 });
      setPrefContent("");
      setBannerError("");
      setBannerOk(saved.id === currentMemory?.id ? "记忆未变化，已保留原版本。" : "已保存记忆 v" + saved.version + "。");
      await refreshMemories();
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleRegisterProject = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!client || !projName.trim() || !projPath.trim()) return;
    try {
      const p = await client.registerProject(projName.trim(), projPath.trim());
      setProjName("");
      setProjPath("");
      selectProject(p.id);
      setBannerError("");
      setBannerOk(`项目 ${p.name} 已登记。`);
      await refreshAll();
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleSaveProjectConfig = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!client || !configScope || configScope !== projectScope.current) return;
    const scope = configScope;
    try {
      const cmd = projectConfig && cfgTestCmd === projectConfig.test_command.join(" ")
        ? projectConfig.test_command : cfgTestCmd.trim().split(/\s+/).filter(Boolean);
      const paths = cfgAllowedPaths.split(/[,\n]+/).map((s) => s.trim()).filter(Boolean);
      const saved = await client.setProjectConfig(scope.id, {
        base_ref: cfgBaseRef.trim() || "refs/heads/main",
        test_command: cmd,
        allowed_paths: paths,
        coding_engine: cfgCodingEngine || null,
        review_engine: cfgReviewEngine || null,
        allow_cross_runtime_fallback: cfgAllowCrossRuntimeFallback,
        allowed_runtimes: cfgAllowedRuntimes && cfgAllowedRuntimes.length > 0 ? cfgAllowedRuntimes : null,
        regression_runtime: cfgRegressionRuntime,
      });
      if (scope !== projectScope.current) return;
      setProjectConfig(saved);
      setConfigMissing(false);
      setBannerError("");
      setBannerOk("项目执行配置已保存。");
    } catch (err) {
      if (scope !== projectScope.current) return;
      setBannerOk("");
      setBannerError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleInspectStructure = async () => {
    if (!client || !configScope || configScope !== projectScope.current) return;
    const scope = configScope;
    try {
      const info = await client.getProjectStructure(scope.id, cfgBaseRef.trim() || "refs/heads/main");
      if (scope !== projectScope.current) return;
      setProjStructure(info);
      setStructureFilter("");
      setBannerError("");
    } catch (err) {
      if (scope !== projectScope.current) return;
      setBannerError(err instanceof Error ? err.message : String(err));
    }
  };

  const appendAllowedPath = (relPath: string) => {
    const existing = cfgAllowedPaths.split(/[,\n]+/).map((s) => s.trim()).filter(Boolean);
    if (!existing.includes(relPath)) {
      setCfgAllowedPaths([...existing, relPath].join(", "));
    }
  };

  const handleExtractMemoryDrafts = async () => {
    if (!client || !selectedTaskId) return;
    try {
      const res = await client.extractTaskMemoryDrafts(selectedTaskId);
      setMemoryDrafts(res.drafts || []);
      setBannerError("");
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleConfirmMemoryDraft = async (draftItem: MemoryDraft, index: number) => {
    if (!client) return;
    try {
      const guard = draftItem.guard_spec;
      const guard_spec = guard && {
        ...guard,
        when_path_matches: guard.when_path_matches.filter((item) => item.trim()),
        when_diff_contains: guard.when_diff_contains?.filter((item) => item.trim()),
        require_test_log_contains: guard.require_test_log_contains?.filter((item) => item.trim()),
        require_diff_path_matches: guard.require_diff_path_matches?.filter((item) => item.trim()),
      };
      await client.writeMemory({ ...draftItem, guard_spec, expected_version: 0 });
      setMemoryDrafts((prev) => prev.filter((_, i) => i !== index));
      await refreshMemories();
      setBannerError("");
      setBannerOk("已确认写入统一记忆网关。");
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleControlTask = async (taskId: string, action: "pause" | "resume" | "cancel" | "retry") => {
    if (!client) return;
    setTaskControlBusy(action);
    setBannerError("");
    try {
      const updated = await client.controlTask(taskId, action);
      setConfirmCancelTaskId(null);
      if (action === "pause") {
        setBannerOk(
          updated.pending_action === "pause"
            ? "已提交暂停请求，将在当前步骤完成后生效。"
            : "任务已暂停。",
        );
      } else if (action === "resume") {
        setBannerOk("任务已恢复执行。");
      } else {
        setBannerOk(
          updated.pending_action === "cancel"
            ? "已提交取消请求，将在当前步骤收敛后终止。"
            : "任务已取消。",
        );
      }
      await refreshAll();
    } catch (err) {
      setBannerOk("");
      setBannerError(err instanceof Error ? err.message : String(err));
    } finally {
      setTaskControlBusy(null);
    }
  };

  const handleDeleteTask = async (taskId: string) => {
    if (!client || taskDeleteBusy) return;
    setTaskDeleteBusy(true);
    setBannerError("");
    try {
      await client.deleteTask(taskId);
      setConfirmDeleteTaskId(null);
      setTasks((prev) => prev.filter((t) => t.id !== taskId));
      setProjectTasks((prev) => prev.filter((t) => t.id !== taskId));
      setSelectedTaskId((cur) => {
        if (cur !== taskId) return cur;
        const remaining = visibleTasks.filter((t) => t.id !== taskId);
        return remaining[0]?.id ?? "";
      });
      setSelectedNodeId("");
      setBannerOk("历史任务已删除。");
      await refreshAll();
    } catch (err) {
      setBannerOk("");
      setBannerError(err instanceof Error ? err.message : String(err));
    } finally {
      setTaskDeleteBusy(false);
    }
  };

  const handlePruneTasks = async () => {
    if (!client || taskPruneBusy) return;
    setTaskPruneBusy(true);
    setBannerError("");
    try {
      const res = await client.pruneTasks({
        project_id: taskProjectId || null,
        statuses: ["FAILED", "CANCELLED", "BLOCKED"],
      });
      setConfirmPruneTasks(false);
      const removed = new Set(res.deleted_ids);
      setTasks((prev) => prev.filter((t) => !removed.has(t.id)));
      setProjectTasks((prev) => prev.filter((t) => !removed.has(t.id)));
      setSelectedTaskId((cur) => {
        if (!removed.has(cur)) return cur;
        const remaining = visibleTasks.filter((t) => !removed.has(t.id));
        return remaining[0]?.id ?? "";
      });
      setSelectedNodeId("");
      setBannerOk(res.deleted_count > 0 ? `已清理 ${res.deleted_count} 条历史失败/阻塞/已取消任务。` : "当前没有可清理的历史任务。");
      await refreshAll();
    } catch (err) {
      setBannerOk("");
      setBannerError(err instanceof Error ? err.message : String(err));
    } finally {
      setTaskPruneBusy(false);
    }
  };

  const handleDecision = async (approval: ApprovalRecord, decision: "approve" | "reject" | "return") => {
    if (!client || approvalBusy !== null) return;
    if (decision === "return" && !approvalComment.trim()) {
      setBannerOk("");
      setBannerError("退回修改时必须填写审批意见。");
      return;
    }
    setApprovalBusy(decision);
    setBannerError("");
    try {
      await client.decideApproval(approval.task_id, approval.id, decision, approvalComment.trim());
      setApprovalComment("");
      setBannerOk(`审批已处理：${decisionLabel(decision)}`);
      await refreshAll();
    } catch (err) {
      setBannerOk("");
      setBannerError(err instanceof Error ? err.message : String(err));
    } finally {
      setApprovalBusy(null);
    }
  };

  if (!connected) {
    if (checkingConnection) {
      return (
        <div className="auth-screen">
          <div className="auth-card">
            <div className="auth-brand-row">
              <span className="brand-mark" aria-hidden="true" />
              <span className="mono muted text-xs">{window.location.host || "127.0.0.1:8000"}</span>
            </div>
            <h1>Personal Agent 工作台</h1>
            <p className="muted">正在连接本地服务…</p>
          </div>
        </div>
      );
    }
    return (
      <div className="auth-screen">
        <form className="auth-card" onSubmit={handleConnect}>
          <div className="auth-brand-row">
            <span className="brand-mark" aria-hidden="true" />
            <span className="mono muted text-xs">{window.location.host || "127.0.0.1:8000"}</span>
          </div>
          <h1>Personal Agent 工作台</h1>
          <p className="muted">本地多 CLI 编排与受控 Git 交付控制台</p>
          {authError && <div className="error-banner" role="alert">{authError}</div>}
          {authRequired && (
            <div className="field">
              <label htmlFor="pa-token">会话令牌（PA_SESSION_TOKEN）</label>
              <input
                id="pa-token"
                type="password"
                autoFocus
                placeholder="输入启动服务时配置的 PA_SESSION_TOKEN"
                value={tokenInput}
                onChange={(e) => setTokenInput(e.target.value)}
              />
            </div>
          )}
          <button className="btn primary auth-submit" type="submit">
            {authRequired ? "连接本地服务" : "重新连接本地服务"}
          </button>
        </form>
      </div>
    );
  }

  const selectedTask = visibleTasks.find((t) => t.id === selectedTaskId)
    || tasks.find((t) => t.id === selectedTaskId)
    || null;
  const pendingApprovals = approvals.filter((a) => a.decision === null).length;
  const activeTaskCount = tasks.filter((t) =>
    ["CREATED", "PLANNING", "READY", "RUNNING", "REVIEWING"].includes(t.status),
  ).length;
  const selectedProject = projects.find((p) => p.id === selectedProjectId) || null;
  const sseDisplay = sseStatusLabel(sseStatus);

  return (
    <div className="shell">
      <header className="topbar">
        <div className="brand">
          <span className="brand-mark" aria-hidden="true" />
          <span className="brand-name">Personal Agent</span>
          <span className="badge SUCCEEDED">已连接</span>
          {capabilities && (
            <>
              {capabilities.windows_trusted_direct && (
                <button
                  type="button"
                  className="brand-trusted-badge"
                  title="当前为 Windows 本机可信直连模式（默认开启，非沙箱；可设 PA_WIN_TRUSTED_DIRECT=0 切回沙箱隔离）。点击查看 Worker 状态"
                  onClick={() => {
                    setSettingsSubTab("runtime");
                    setTab("settings");
                  }}
                >
                  可信直连 · 非沙箱
                </button>
              )}
              {capabilities.available_engines.length > 0 ? (
                <button
                  type="button"
                  className="brand-engine-list-btn mono"
                  title="点击前往「设置 -> Worker 与模型」查看 CLI 能力矩阵与探针"
                  onClick={() => {
                    setSettingsSubTab("runtime");
                    setTab("settings");
                  }}
                >
                  {capabilities.available_engines.map((eng) => formatExecutionTarget(eng)).join(" + ")}
                </button>
              ) : (
                <button
                  type="button"
                  className="brand-engine-btn"
                  title="点击前往「设置 -> Worker 与模型」查看配置指引"
                  onClick={() => {
                    setSettingsSubTab("runtime");
                    setTab("settings");
                  }}
                >
                  未配置 Worker · 前往设置
                </button>
              )}
            </>
          )}
        </div>
        <nav className="nav-tabs" aria-label="工作台导航">
          <button type="button" className={`tab-btn ${tab === "chat" ? "active" : ""}`} onClick={() => setTab("chat")}>
            聊天
          </button>
          <button type="button" className={`tab-btn ${tab === "tasks" ? "active" : ""}`} onClick={() => setTab("tasks")}>
            任务与编排
            {tasks.length > 0 ? <span className="nav-meta tabular-nums">({tasks.length})</span> : null}
            {activeTaskCount > 0 && <span className="nav-dot running" title={`${activeTaskCount} 个运行中`} />}
          </button>
          <button type="button" className={`tab-btn ${tab === "approvals" ? "active" : ""}`} onClick={() => setTab("approvals")}>
            审批中心
            {pendingApprovals > 0 && <span className="nav-count nav-count-approval tabular-nums">{pendingApprovals}</span>}
          </button>
          <button type="button" className={`tab-btn ${tab === "settings" ? "active" : ""}`} onClick={() => setTab("settings")}>
            设置
          </button>
        </nav>
        <div className="row">
          <select
            aria-label="当前项目"
            value={selectedProjectId}
            onChange={(e) => {
              const nextId = e.target.value;
              selectProject(nextId);
              if (taskProjectId) {
                setProjectTasks([]);
                setTaskProjectId(nextId);
              }
            }}
            style={{ width: 170 }}
          >
            <option value="">未选择项目</option>
            {projects.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
          <button className="btn sm" onClick={() => void refreshAll()}>
            刷新
          </button>
          {authRequired && (
            <button
              className="btn sm"
              onClick={() => {
                sessionStorage.removeItem("pa_token");
                verifiedTokenRef.current = null;
                setToken("");
                setConnected(false);
              }}
            >
              退出
            </button>
          )}
        </div>
      </header>

      <div className="workspace-body full-width">
        <main className="main-grid">
          {bannerError && (
            <div className="error-banner banner-dismissible" role="alert">
              <span>{bannerError}</span>
              <button
                type="button"
                className="banner-close"
                aria-label="关闭错误提示"
                onClick={() => setBannerError("")}
              >
                ×
              </button>
            </div>
          )}
          {bannerOk && (
            <div className="ok-banner banner-dismissible" role="status">
              <span>{bannerOk}</span>
              <button
                type="button"
                className="banner-close"
                aria-label="关闭成功提示"
                onClick={() => setBannerOk("")}
              >
                ×
              </button>
            </div>
          )}

          {tab === "chat" && (
            <div className={`chat-layout ${showMemoryDrawer ? "with-memory" : ""}`}>
              <section className="card chat-main-card">
                <div className="row" style={{ justifyContent: "space-between", marginBottom: 10 }}>
                  <h2 style={{ margin: 0 }}>聊天中心</h2>
                  <button
                    type="button"
                    className={`btn sm ${showMemoryDrawer ? "primary" : ""}`}
                    onClick={() => setShowMemoryDrawer((v) => !v)}
                  >
                    {showMemoryDrawer ? "收起记忆库" : `记忆库 (${memories.length})`}
                  </button>
                </div>

                {capabilities?.chat_model_configured === false && (
                  <div className="warn-banner" style={{ marginBottom: 10 }}>
                    <div className="row" style={{ justifyContent: "space-between" }}>
                      <span>尚未配置对话模型。</span>
                      <button
                        type="button"
                        className="btn sm primary"
                        onClick={() => {
                          setSettingsSubTab("runtime");
                          setTab("settings");
                        }}
                      >
                        前往配置
                      </button>
                    </div>
                  </div>
                )}

                <div className="chat-messages">
                  {messages.length === 0 ? (
                    <div className="chat-empty muted">
                      <p className="chat-empty-title">
                        {capabilities?.model_configured === false
                          ? "开始对话；如需发起开发任务，可前往「任务与编排」新建，或在启动服务时配置宿主模型"
                          : "开始对话，或切换到「任务草稿」直接起草开发任务"}
                      </p>
                      <p className="text-xs mb-0">
                        Enter 发送 · Shift+Enter 换行
                      </p>
                    </div>
                  ) : (
                    <>
                      {messages.map((m, idx) => (
                        <div key={idx} className={`chat-bubble ${m.role}`}>
                          <div className="chat-bubble-role">{m.role === "user" ? "你" : "助手"}</div>
                          <div className="chat-bubble-body">
                            {m.role === "assistant" ? renderChatText(m.text) : (
                              <div className="chat-prose">{m.text}</div>
                            )}
                          </div>
                        </div>
                      ))}
                      {chatBusy && (
                        <div className="chat-bubble assistant chat-thinking" role="status">
                          <div className="chat-bubble-role">助手</div>
                          <div className="row row-tight muted">
                            <span className="pulse-dot running" aria-hidden="true" />
                            <span>正在生成回复…</span>
                          </div>
                        </div>
                      )}
                      <div ref={chatEndRef} />
                    </>
                  )}
                </div>

                <form onSubmit={handleSendChat} className="chat-composer">
                  <textarea
                    rows={3}
                    placeholder={chatMode === "task" ? "描述你想完成的开发任务..." : "输入消息（Enter 发送，Shift+Enter 换行）..."}
                    value={chatInput}
                    onChange={(e) => setChatInput(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                        e.preventDefault();
                        if (!chatBusy && chatInput.trim()) {
                          void handleSendChat(e as unknown as React.FormEvent);
                        }
                      }
                    }}
                  />
                  <div className="chat-composer-bar">
                    <div className="chat-composer-controls">
                      <div className="sub-tabs" role="tablist" aria-label="聊天模式">
                        <button
                          type="button"
                          role="tab"
                          aria-selected={chatMode === "answer"}
                          className={`sub-tab ${chatMode === "answer" ? "active" : ""}`}
                          onClick={() => setChatMode("answer")}
                        >
                          普通问答
                        </button>
                        <button
                          type="button"
                          role="tab"
                          aria-selected={chatMode === "task"}
                          className={`sub-tab ${chatMode === "task" ? "active" : ""}`}
                          disabled={capabilities?.model_configured === false}
                          title={capabilities?.model_configured === false ? "需在服务启动时配置宿主模型（PA_MODEL_BASE_URL）" : undefined}
                          onClick={() => setChatMode("task")}
                        >
                          任务草稿
                        </button>
                      </div>
                      {capabilities?.model_configured === false && (
                        <span className="muted text-xs">
                          （任务草稿需启动时配置宿主模型）
                        </span>
                      )}
                      <div className="row row-tight row-nowrap chat-model-picker">
                        <input
                          aria-label="当前聊天模型"
                          placeholder="默认模型"
                          list="chat-session-model-list"
                          maxLength={200}
                          value={chatModelOverride}
                          onChange={(e) => setChatModelOverride(e.target.value)}
                          className="chat-model-input"
                        />
                        <datalist id="chat-session-model-list">
                          {chatModels.map((name) => <option key={name} value={name} />)}
                        </datalist>
                        <button
                          className="btn sm"
                          type="button"
                          disabled={!client || chatModelsLoading || capabilities?.chat_model_configured === false}
                          onClick={async () => {
                            if (!client) return;
                            setChatModelsLoading(true);
                            setChatModelsNotice("");
                            try {
                              const config = await client.getChatModel();
                              const fetched = (await client.discoverChatModels(config.base_url)).models;
                              setChatModels(fetched);
                              setChatModelsNotice(
                                fetched.length > 0
                                  ? `已拉取 ${fetched.length} 个模型，可在输入框下拉选择`
                                  : "当前接口未返回可用模型",
                              );
                              setBannerError("");
                            } catch (err) {
                              setChatModelsNotice("");
                              setBannerError(err instanceof Error ? err.message : String(err));
                            } finally {
                              setChatModelsLoading(false);
                            }
                          }}
                        >
                          {chatModelsLoading ? "拉取中..." : "拉取模型"}
                        </button>
                      </div>
                      {chatModelsNotice && (
                        <span className="muted text-xs" role="status">
                          {chatModelsNotice}
                        </span>
                      )}
                    </div>
                    <button className="btn primary chat-send-btn" type="submit" disabled={chatBusy || !chatInput.trim()}>
                      {chatBusy ? "发送中..." : "发送"}
                    </button>
                  </div>
                </form>

                {draft && (
                  <div className="card" style={{ marginTop: 12, marginBottom: 0, background: "var(--panel-alt)" }}>
                    <h3 style={{ marginTop: 0 }}>可编辑任务草稿</h3>
                    <div className="field">
                      <label>标题</label>
                      <input
                        value={String(draft.title || "")}
                        onChange={(e) => setDraft({ ...draft, title: e.target.value })}
                      />
                    </div>
                    <div className="field">
                      <label>目标</label>
                      <textarea
                        rows={3}
                        value={String(draft.goal || "")}
                        onChange={(e) => setDraft({ ...draft, goal: e.target.value })}
                      />
                    </div>
                    {!projectConfig && (
                      <div className="muted" style={{ fontSize: 12, marginBottom: 8 }}>
                        当前项目尚未配置执行参数，建议先完成配置再发起通用任务。
                      </div>
                    )}
                    <div className="row">
                      {projectConfig ? (
                        <button className="btn primary" onClick={handleOpenDraftInComposer}>
                          在任务面板预检并开始
                        </button>
                      ) : (
                        <>
                          <button
                            className="btn primary"
                            onClick={() => {
                              setSettingsSubTab("project");
                              setTab("settings");
                            }}
                          >
                            前往项目配置
                          </button>
                          <button className="btn" onClick={() => void handleSubmitDraft()}>
                            旧版模板直接提交
                          </button>
                        </>
                      )}
                      <button className="btn" onClick={() => setDraft(null)}>
                        取消
                      </button>
                    </div>
                  </div>
                )}
              </section>

              {showMemoryDrawer && (
                <section className="card">
                  <div className="row" style={{ justifyContent: "space-between", marginBottom: 10 }}>
                    <h2 style={{ margin: 0 }}>记忆库</h2>
                    <button
                      type="button"
                      className="btn sm"
                      onClick={() => setShowAddMemory((v) => !v)}
                    >
                      {showAddMemory ? "收起表单" : "+ 新增记忆"}
                    </button>
                  </div>
                  <div className="row" style={{ marginBottom: 10 }}>
                    <select
                      aria-label="记忆作用域"
                      value={memScope}
                      onChange={(e) => setMemScope(e.target.value as "user" | "project")}
                      style={{ width: 110 }}
                    >
                      <option value="user">用户偏好</option>
                      <option value="project">项目记忆</option>
                    </select>
                    <input
                      placeholder="搜索关键词..."
                      value={memQuery}
                      onChange={(e) => setMemQuery(e.target.value)}
                      style={{ flex: 1 }}
                    />
                    <button className="btn sm" onClick={() => void refreshMemories()}>
                      搜索
                    </button>
                  </div>

                  {client && (
                    <CloudMemoryPanel
                      key={memScope + "/" + memoryScope.project_id}
                      client={client}
                      configured={!!capabilities?.cloud_memory_configured}
                      scope={memoryScope}
                      projectName={selectedProject?.name}
                      memories={memories}
                      onChanged={refreshMemories}
                    />
                  )}

                  {showAddMemory && (
                    <form onSubmit={handleSaveMemory} className="advanced-panel" style={{ marginBottom: 10 }}>
                      <div className="memory-form-grid">
                        <div className="field mb-0">
                          <label htmlFor="memory-key-input">主题键</label>
                          <input
                            id="memory-key-input"
                            placeholder="如 reply_language"
                            value={prefKey}
                            onChange={(e) => setPrefKey(e.target.value)}
                          />
                        </div>
                        <div className="field mb-0">
                          <label htmlFor="memory-title-input">标题</label>
                          <input
                            id="memory-title-input"
                            placeholder="简短标题"
                            value={prefTitle}
                            onChange={(e) => setPrefTitle(e.target.value)}
                          />
                        </div>
                      </div>
                      <div className="field mt-xs mb-0">
                        <label htmlFor="memory-content-input">记忆内容</label>
                        {currentMemory && <div className="muted text-xs">
                          当前为 v{currentMemory.version}。{currentMemory.guard_spec
                            ? "同键守卫受保护，请另选主题键。" : "保存更改会保留历史版本。"}
                        </div>}
                        <div className="row row-nowrap">
                          <input
                            id="memory-content-input"
                            placeholder={memScope === "user" ? "例如：以后用中文回复" : "输入已验证的项目结论"}
                            value={prefContent}
                            onChange={(e) => setPrefContent(e.target.value)}
                            className="flex-1"
                          />
                          <button className="btn primary sm" type="submit">
                            保存
                          </button>
                        </div>
                      </div>
                    </form>
                  )}

                  <div>
                    {memories.length === 0 ? (
                      <p className="muted">当前作用域暂无记忆记录。</p>
                    ) : (
                      memories.map((m) => (
                        <div key={m.id} className="list-item list-item-static">
                          <div className="row row-between">
                            <strong>
                              {m.title} <span className="badge active">v{m.version}</span>
                              {m.guard_spec && (
                                <span className="badge RUNNING ml-xs">
                                  规则守卫
                                </span>
                              )}
                            </strong>
                            {confirmArchiveMemoryId === m.id ? (
                              <div className="row row-tight">
                                <button
                                  type="button"
                                  className="btn danger sm"
                                  onClick={async () => {
                                    if (!client) return;
                                    try {
                                      await client.archiveMemory(m.id);
                                      setConfirmArchiveMemoryId(null);
                                      setBannerError("");
                                      setBannerOk(`已归档记忆「${m.title}」。`);
                                      await refreshMemories();
                                    } catch (err) {
                                      setBannerOk("");
                                      setBannerError(err instanceof Error ? err.message : String(err));
                                    }
                                  }}
                                >
                                  确认归档
                                </button>
                                <button
                                  type="button"
                                  className="btn sm"
                                  onClick={() => setConfirmArchiveMemoryId(null)}
                                >
                                  取消
                                </button>
                              </div>
                            ) : (
                              <button
                                type="button"
                                className="btn danger sm"
                                onClick={() => setConfirmArchiveMemoryId(m.id)}
                              >
                                归档
                              </button>
                            )}
                          </div>
                          <div className="mt-2xs">{m.content}</div>
                        </div>
                      ))
                    )}
                  </div>
                </section>
              )}
            </div>
          )}

          {tab === "tasks" && (() => {
            const filteredVisibleTasks = visibleTasks.filter((t) => {
              if (taskFilter === "active") {
                return ["CREATED", "PLANNING", "READY", "RUNNING", "REVIEWING"].includes(t.status);
              }
              if (taskFilter === "waiting") return t.status === "WAITING_APPROVAL";
              if (taskFilter === "blocked") return ["BLOCKED", "FAILED"].includes(t.status);
              return true;
            });
            const attentionQueue = filteredVisibleTasks
              .filter((t) => Boolean(t.needs_attention) || ["WAITING_APPROVAL", "BLOCKED", "FAILED"].includes(t.status))
              .sort((a, b) => (a.status === "WAITING_APPROVAL" ? -1 : b.status === "WAITING_APPROVAL" ? 1 : 0));
            const attentionSet = new Set(attentionQueue.map((t) => t.id));
            const projectGroupMap = new Map<string, TaskRecord[]>();
            for (const t of filteredVisibleTasks) {
              if (attentionSet.has(t.id)) continue;
              const list = projectGroupMap.get(t.project_id) ?? [];
              list.push(t);
              projectGroupMap.set(t.project_id, list);
            }
            const projectGroups = Array.from(projectGroupMap.entries()).map(([pid, list]) => ({
              projectId: pid,
              projectName: projects.find((p) => p.id === pid)?.name || pid.slice(0, 8),
              tasks: list,
            }));
            const renderQueueRow = (t: TaskRecord) => (
              <button
                key={t.id}
                type="button"
                aria-current={t.id === selectedTaskId ? "true" : undefined}
                className={`rail-item ${t.id === selectedTaskId ? "selected" : ""}`}
                onClick={() => {
                  setSelectedTaskId(t.id);
                  setSelectedNodeId("");
                }}
              >
                <div className="row row-between row-nowrap">
                  <span className="row row-tight row-nowrap min-w-0">
                    <span className={`pulse-dot ${dotClassForStatus(t.status)}`} aria-hidden="true" />
                    <strong className="truncate queue-item-title">
                      {t.title}
                    </strong>
                  </span>
                  <span className={`badge badge-xs ${t.status}`}>
                    {statusLabel(t.status)}
                  </span>
                </div>
                <div className="row row-between mt-2xs">
                  <span className="muted text-xs truncate">
                    {t.current_stage || statusLabel(t.status)}
                  </span>
                  <span className="muted mono text-xs tabular-nums">
                    <ElapsedTime sample={t} />
                  </span>
                </div>
                {t.waiting_reason && (
                  <div className="muted text-xs mt-2xs truncate">
                    {t.waiting_reason}
                  </div>
                )}
              </button>
            );
            const summaryHasCoding = (taskSummary?.plan?.nodes ?? []).some((n) => n.role === "Coding")
              || (taskSummary?.nodes ?? []).some((n) => n.role.toLowerCase() === "coding");
            const latestDelivery = taskSummary?.deliveries && taskSummary.deliveries.length > 0
              ? taskSummary.deliveries[taskSummary.deliveries.length - 1]
              : null;
            const graphItems = buildGraphItemsFromTask(
              taskSummary?.status ?? selectedTask?.status ?? "",
              taskSummary?.nodes,
              taskSummary?.plan?.nodes,
              summaryHasCoding,
              latestDelivery?.decision,
              latestDelivery?.receipt,
            );
            const waitingCount = visibleTasks.filter((t) => t.status === "WAITING_APPROVAL").length;
            const blockedCount = visibleTasks.filter((t) => ["BLOCKED", "FAILED"].includes(t.status)).length;
            const runningCount = visibleTasks.filter((t) =>
              ["CREATED", "PLANNING", "READY", "RUNNING", "REVIEWING"].includes(t.status),
            ).length;
            const showInspector = detailView === "graph" && inspectorOpen;
            return (
              <>
                <div className="row row-between mb-sm">
                  <div className="sub-tabs" role="tablist" aria-label="按状态快速筛选任务">
                    <button
                      type="button"
                      role="tab"
                      aria-selected={taskFilter === "all"}
                      className={`sub-tab ${taskFilter === "all" ? "active" : ""}`}
                      onClick={() => setTaskFilter("all")}
                    >
                      全部 ({visibleTasks.length})
                    </button>
                    <button
                      type="button"
                      role="tab"
                      aria-selected={taskFilter === "active"}
                      className={`sub-tab ${taskFilter === "active" ? "active" : ""}`}
                      onClick={() => setTaskFilter("active")}
                    >
                      运行中 ({runningCount})
                    </button>
                    <button
                      type="button"
                      role="tab"
                      aria-selected={taskFilter === "waiting"}
                      className={`sub-tab ${taskFilter === "waiting" ? "active" : ""}`}
                      onClick={() => setTaskFilter("waiting")}
                    >
                      待审批 ({waitingCount})
                    </button>
                    <button
                      type="button"
                      role="tab"
                      aria-selected={taskFilter === "blocked"}
                      className={`sub-tab ${taskFilter === "blocked" ? "active" : ""}`}
                      onClick={() => setTaskFilter("blocked")}
                    >
                      阻塞/失败 ({blockedCount})
                    </button>
                  </div>
                  <div className="row">
                    {!selectedProjectId && (
                      <button
                        className="btn sm"
                        type="button"
                        onClick={() => {
                          setSettingsSubTab("project");
                          setTab("settings");
                        }}
                      >
                        去登记项目
                      </button>
                    )}
                    {(() => {
                      const prunableCount = visibleTasks.filter((t) => ["FAILED", "CANCELLED", "BLOCKED"].includes(t.status)).length;
                      if (prunableCount === 0) return null;
                      return confirmPruneTasks ? (
                        <div className="row row-tight">
                          <button
                            type="button"
                            className="btn danger sm"
                            disabled={taskPruneBusy}
                            onClick={() => void handlePruneTasks()}
                          >
                            {taskPruneBusy ? "清理中..." : `确认清理 ${prunableCount} 条`}
                          </button>
                          <button
                            type="button"
                            className="btn sm"
                            disabled={taskPruneBusy}
                            onClick={() => setConfirmPruneTasks(false)}
                          >
                            取消
                          </button>
                        </div>
                      ) : (
                        <button
                          type="button"
                          className="btn sm"
                          title="批量删除所有失败、阻塞和已取消的历史任务"
                          onClick={() => setConfirmPruneTasks(true)}
                        >
                          清理历史 ({prunableCount})
                        </button>
                      );
                    })()}
                    <button
                      type="button"
                      className="btn primary"
                      disabled={!selectedProjectId}
                      onClick={() => {
                        setResubmitSource(null);
                        setComposerOpen(true);
                      }}
                    >
                      + 新建任务
                    </button>
                  </div>
                </div>

                <PlanComposerDrawer
                  open={composerOpen}
                  onClose={() => setComposerOpen(false)}
                  client={client}
                  projectId={selectedProjectId}
                  projectName={selectedProject?.name ?? ""}
                  projectConfig={projectConfig}
                  codingEngines={codingEngines}
                  reviewEngines={reviewEngines}
                  engineHealth={capabilities?.engine_health}
                  executionOptions={capabilities?.execution_options}
                  codingCliProjects={capabilities?.coding_cli_projects}
                  reviewCliProjects={capabilities?.review_cli_projects}
                  regressionRuntimes={capabilities?.regression_runtimes}
                  windowsTrustedDirect={Boolean(capabilities?.windows_trusted_direct)}
                  modelConfigured={Boolean(capabilities?.model_configured)}
                  chatModelConfigured={Boolean(capabilities?.chat_model_configured)}
                  defaultRequireFailingBaseline={defaultRequireFailingBaseline}
                  defaultUseModelPlan={defaultUseModelPlan}
                  initialDraft={composerDraft}
                  resubmitSource={resubmitSource}
                  onProjectConfigUpdated={(saved) => {
                    setProjectConfig(saved);
                    setConfigMissing(false);
                    setCfgBaseRef(saved.base_ref);
                    setCfgTestCmd(saved.test_command.join(" "));
                    setCfgAllowedPaths(saved.allowed_paths.join(", "));
                    setCfgCodingEngine(saved.coding_engine || "");
                    setCfgReviewEngine(saved.review_engine || "");
                    setCfgAllowCrossRuntimeFallback(Boolean(saved.allow_cross_runtime_fallback));
                    setCfgAllowedRuntimes(saved.allowed_runtimes && saved.allowed_runtimes.length > 0 ? saved.allowed_runtimes : null);
                    setCfgRegressionRuntime(saved.regression_runtime === "windows" ? "windows" : "wsl");
                  }}
                  onOpenProjectSettings={() => {
                    setSettingsSubTab("project");
                    setTab("settings");
                  }}
                  onOpenWorkerSettings={() => {
                    setSettingsSubTab("runtime");
                    setTab("settings");
                  }}
                  onCreated={async (created) => {
                    setSelectedTaskId(created.id);
                    setSelectedNodeId("");
                    setResubmitSource(null);
                    setBannerError("");
                    setBannerOk(`任务 ${created.title} 已提交（${created.id.slice(0, 12)}）。`);
                    await refreshAll();
                  }}
                />

                <div className={`task-center-grid ${showInspector ? "with-inspector" : "wide-stage"}`}>
                  <aside className="card task-queue-pane" aria-label="任务队列">
                    <div className="row" style={{ justifyContent: "space-between", marginBottom: 8 }}>
                      <h2 style={{ margin: 0 }}>任务队列</h2>
                      {selectedProjectId && (
                        <button
                          type="button"
                          className={`btn sm ${taskProjectId ? "primary" : ""}`}
                          title="切换查看全部项目或仅当前项目"
                          onClick={() => {
                            setProjectTasks([]);
                            setTaskProjectId((cur) => (cur ? "" : selectedProjectId));
                          }}
                        >
                          {taskProjectId ? "仅当前项目" : "全部项目"}
                        </button>
                      )}
                    </div>
                    {filteredVisibleTasks.length === 0 ? (
                      <p className="muted">
                        {visibleTasks.length === 0
                          ? "暂无任务，点击右上角「+ 新建任务」发起。"
                          : "当前筛选条件下无匹配任务。"}
                      </p>
                    ) : (
                      <div className="queue-scroll">
                        {attentionQueue.length > 0 && (
                          <div className="queue-group">
                            <div className="queue-group-title attention">
                              待处理 ({attentionQueue.length})
                            </div>
                            <div className="queue-group-list">
                              {attentionQueue.map(renderQueueRow)}
                            </div>
                          </div>
                        )}
                        {projectGroups.map((group) => (
                          <div key={group.projectId} className="queue-group">
                            <div className="queue-group-title">
                              {group.projectName} ({group.tasks.length})
                            </div>
                            <div className="queue-group-list">
                              {group.tasks.map(renderQueueRow)}
                            </div>
                          </div>
                        ))}
                      </div>
                    )}
                  </aside>

                  <section className="card task-graph-pane" aria-label="编排图工作区">
                    <div className="row" style={{ justifyContent: "space-between", marginBottom: 10 }}>
                      <div>
                        <h2 style={{ margin: 0 }}>
                          {selectedTask ? selectedTask.title : "编排拓扑与执行流"}
                        </h2>
                        {selectedTask && (
                          <div className="row muted" style={{ gap: 8, marginTop: 2, fontSize: 12 }}>
                            <span>{selectedTask.current_stage || statusLabel(selectedTask.status)}</span>
                            <span className="mono">耗时 <ElapsedTime sample={taskSummary ?? selectedTask} /></span>
                            <span className="row" style={{ gap: 4 }}>
                              <span className={`pulse-dot ${sseDisplay.tone === "ok" ? "succeeded" : sseDisplay.tone === "warn" ? "attention" : "idle"}`} />
                              {sseDisplay.text}
                            </span>
                          </div>
                        )}
                      </div>
                      <div className="row row-tight">
                        <div className="sub-tabs" role="tablist" aria-label="详情视图模式">
                          <button
                            type="button"
                            role="tab"
                            aria-selected={detailView === "graph"}
                            className={`sub-tab ${detailView === "graph" ? "active" : ""}`}
                            onClick={() => setDetailView("graph")}
                          >
                            编排图
                          </button>
                          <button
                            type="button"
                            role="tab"
                            aria-selected={detailView === "summary"}
                            className={`sub-tab ${detailView === "summary" ? "active" : ""}`}
                            onClick={() => setDetailView("summary")}
                          >
                            报告
                          </button>
                          <button
                            type="button"
                            role="tab"
                            aria-selected={detailView === "sse"}
                            className={`sub-tab ${detailView === "sse" ? "active" : ""}`}
                            onClick={() => setDetailView("sse")}
                          >
                            事件流
                          </button>
                          <button
                            type="button"
                            role="tab"
                            aria-selected={detailView === "observe"}
                            className={`sub-tab ${detailView === "observe" ? "active" : ""}`}
                            onClick={() => setDetailView("observe")}
                          >
                            调试快照
                          </button>
                        </div>
                        {detailView === "graph" && selectedTask && (
                          <button
                            type="button"
                            className={`btn sm ${inspectorOpen ? "active-toggle" : ""}`}
                            onClick={() => setInspectorOpen((v) => !v)}
                          >
                            {inspectorOpen ? "收起检视" : "节点检视"}
                          </button>
                        )}
                      </div>
                    </div>

                    {selectedTask ? (() => {
                      const isTerminal = TASK_TERMINAL_STATUSES.has(selectedTask.status);
                      const pendingAction = selectedTask.pending_action;
                      const canPause = TASK_PAUSABLE_STATUSES.has(selectedTask.status)
                        && pendingAction !== "pause"
                        && pendingAction !== "cancel";
                      const canResume = selectedTask.status === "PAUSED";
                      const canCancel = !isTerminal && pendingAction !== "cancel";
                      const eventKinds = Array.from(new Set(taskEvents.map((ev) => ev.kind)));
                      const searchNeedle = eventSearch.trim().toLowerCase();
                      const filteredEvents = taskEvents.filter((ev) => {
                        if (eventKindFilter && ev.kind !== eventKindFilter) return false;
                        if (!searchNeedle) return true;
                        const summary = summarizeEventPayload(ev.payload).toLowerCase();
                        return ev.kind.toLowerCase().includes(searchNeedle)
                          || summary.includes(searchNeedle)
                          || JSON.stringify(ev.payload).toLowerCase().includes(searchNeedle);
                      });
                      return (
                      <>
                        <div className="row" style={{ marginBottom: 10, justifyContent: "space-between" }}>
                          <div className="row" style={{ gap: 6 }}>
                            <span className={`badge ${selectedTask.status}`}>{statusLabel(selectedTask.status)}</span>
                            {pendingAction && (
                              <span className="badge WAITING_APPROVAL">
                                {pendingAction === "pause" ? "暂停中" : "取消中"}
                              </span>
                            )}
                            {selectedTask.waiting_reason
                              && selectedTask.waiting_reason.trim() !== (selectedTask.blocked_reason ?? "").trim() && (
                              <span className="muted">{selectedTask.waiting_reason}</span>
                            )}
                          </div>
                          <div className="row">
                            {selectedTask.status === "BLOCKED" && !!taskSummary?.retry_nodes?.length && (
                              <button type="button" className="btn sm" disabled={taskControlBusy !== null}
                                title={taskSummary.retry_nodes.join(", ")}
                                onClick={() => void handleControlTask(selectedTask.id, "retry")}>
                                重试阻塞节点（{taskSummary.retry_nodes.length}）
                              </button>
                            )}
                            {(selectedTask.status === "BLOCKED"
                              || selectedTask.status === "FAILED"
                              || selectedTask.status === "CANCELLED") && (
                              <button
                                type="button"
                                className="btn primary sm"
                                title="按原计划复制到新建面板，可附加上次失败/退回原因并作为新任务重投"
                                onClick={() => {
                                  if (selectedTask.project_id && selectedTask.project_id !== selectedProjectId) {
                                    selectProject(selectedTask.project_id);
                                  }
                                  setResubmitSource({
                                    task: selectedTask,
                                    summary: taskSummary,
                                    nonce: Date.now(),
                                  });
                                  setComposerOpen(true);
                                }}
                              >
                                修改后重投
                              </button>
                            )}
                            {canPause && (
                              <button
                                type="button"
                                className="btn sm"
                                disabled={taskControlBusy !== null}
                                title={
                                  pendingAction === "pause"
                                    ? "已提交暂停请求，等待当前步骤完成"
                                    : "请求暂停（运行中将在当前步骤完成后生效）"
                                }
                                onClick={() => void handleControlTask(selectedTask.id, "pause")}
                              >
                                {taskControlBusy === "pause" ? "暂停中..." : "暂停"}
                              </button>
                            )}
                            {canResume && (
                              <button
                                type="button"
                                className="btn sm primary"
                                disabled={taskControlBusy !== null}
                                title="恢复已暂停的任务"
                                onClick={() => void handleControlTask(selectedTask.id, "resume")}
                              >
                                {taskControlBusy === "resume" ? "恢复中..." : "继续"}
                              </button>
                            )}
                            {canCancel && (
                              confirmCancelTaskId === selectedTask.id ? (
                                <>
                                  <button
                                    type="button"
                                    className="btn danger sm"
                                    disabled={taskControlBusy !== null}
                                    onClick={() => void handleControlTask(selectedTask.id, "cancel")}
                                  >
                                    {taskControlBusy === "cancel" ? "取消中..." : "确认取消"}
                                  </button>
                                  <button
                                    type="button"
                                    className="btn sm"
                                    disabled={taskControlBusy !== null}
                                    onClick={() => setConfirmCancelTaskId(null)}
                                  >
                                    返回
                                  </button>
                                </>
                              ) : (
                                <button
                                  type="button"
                                  className="btn danger sm"
                                  disabled={taskControlBusy !== null}
                                  title="请求取消任务"
                                  onClick={() => setConfirmCancelTaskId(selectedTask.id)}
                                >
                                  取消
                                </button>
                              )
                            )}
                            {TASK_DELETABLE_STATUSES.has(selectedTask.status) && (
                              confirmDeleteTaskId === selectedTask.id ? (
                                <>
                                  <button
                                    type="button"
                                    className="btn danger sm"
                                    disabled={taskDeleteBusy}
                                    onClick={() => void handleDeleteTask(selectedTask.id)}
                                  >
                                    {taskDeleteBusy ? "删除中..." : "确认删除"}
                                  </button>
                                  <button
                                    type="button"
                                    className="btn sm"
                                    disabled={taskDeleteBusy}
                                    onClick={() => setConfirmDeleteTaskId(null)}
                                  >
                                    返回
                                  </button>
                                </>
                              ) : (
                                <button
                                  type="button"
                                  className="btn danger sm"
                                  disabled={taskDeleteBusy}
                                  title="删除该历史任务及其日志记录（保留已提取记忆）"
                                  onClick={() => setConfirmDeleteTaskId(selectedTask.id)}
                                >
                                  删除
                                </button>
                              )
                            )}
                          </div>
                        </div>

                        {pendingAction && (
                          <div className="warn-banner" style={{ marginBottom: 10 }}>
                            {pendingAction === "pause"
                              ? "已请求暂停：当前节点执行完成后任务将进入 PAUSED 状态。"
                              : "已请求取消：当前步骤将在下次心跳收敛并终止任务。"}
                          </div>
                        )}

                        {detailView !== "sse" && detailError && <div className="error-banner">{detailError}</div>}

                        {selectedTask.blocked_reason && (
                          <div className="error-banner banner-with-action" style={{ marginBottom: 10 }}>
                            <span className="min-w-0 flex-1">
                              <strong>阻塞原因：</strong>
                              {selectedTask.blocked_reason}
                              {taskSummary?.failure_diagnosis && <div>建议 · {taskSummary.failure_diagnosis.hint}</div>}
                              {!!taskSummary?.retry_nodes?.length && <div>还可重试 {taskSummary.retry_remaining} 次。仅重跑 {taskSummary.retry_nodes.join("、")}，保留已完成节点，已用额度不重置。</div>}
                              {taskSummary?.retry_remaining === 0 && <div>本任务已无重试次数。请核对原因后重新预检。</div>}
                            </span>
                            {isWorkerConfigReason(selectedTask.blocked_reason) && (
                              <button
                                type="button"
                                className="btn sm"
                                onClick={() => {
                                  setSettingsSubTab("runtime");
                                  setTab("settings");
                                }}
                              >
                                前往 Worker 设置
                              </button>
                            )}
                          </div>
                        )}

                        {taskSummary?.latest_revision && selectedTask.status !== "SUCCEEDED" && (
                          <div className="warn-banner" style={{ marginBottom: 10 }}>
                            <strong>退回续作（第 {taskSummary.review_round} 轮）：</strong>
                            {taskSummary.latest_revision.reason}
                          </div>
                        )}

                        {detailView === "graph" && (
                          taskSummary ? (
                            <OrchestrationGraph
                              items={graphItems}
                              selectedNodeId={selectedNodeId}
                              onSelectNode={(nodeId) => {
                                setSelectedNodeId(nodeId);
                                setInspectorOpen(true);
                              }}
                              reviewRound={taskSummary.review_round}
                              rerunNodeIds={taskSummary.latest_revision?.rerun_nodes}
                            />
                          ) : (
                            <p className="muted">正在加载编排图与节点执行状态…</p>
                          )
                        )}

                        {detailView === "observe" && (
                          <div className="card" style={{ marginBottom: 12, background: "var(--panel-alt)" }}>
                            <div className="row" style={{ justifyContent: "space-between", marginBottom: 8 }}>
                              <div className="row" style={{ gap: 6 }}>
                                <strong>有界观察快照</strong>
                                {taskObserve && (
                                  <span className={`badge ${taskObserve.truncated ? "BLOCKED" : "SUCCEEDED"}`}>
                                    {taskObserve.truncated ? "已截断" : "完整"} · {utf8ByteLength(taskObserve)} B
                                  </span>
                                )}
                              </div>
                              <div className="sub-tabs" aria-label="Observe 字节预算">
                                {[512, 2048, 8192, 32768].map((bytes) => (
                                  <button
                                    key={bytes}
                                    type="button"
                                    className={`sub-tab ${observeViewBytes === bytes ? "active" : ""}`}
                                    onClick={() => setObserveViewBytes(bytes)}
                                  >
                                    {bytes >= 1024 ? `${bytes / 1024}KB` : `${bytes}B`}
                                  </button>
                                ))}
                              </div>
                            </div>
                          {taskObserve ? (
                            <>
                              {taskObserve.progress && (
                                <div className="muted" style={{ marginBottom: 6 }}>
                                  进度：checkpoint={taskObserve.progress.checkpoint}/{taskObserve.progress.total_nodes} ·
                                  当前节点={taskObserve.progress.current_node || "-"} · 退回轮数=
                                  {taskObserve.progress.review_round} · 引用记忆={taskObserve.recalled_memories_count ?? 0}
                                </div>
                              )}
                              {taskObserve.blocked_reason
                                && taskObserve.blocked_reason.trim() !== (selectedTask.blocked_reason ?? "").trim() && (
                                <div className="error-banner" style={{ marginBottom: 8 }}>
                                  阻塞原因：{taskObserve.blocked_reason}
                                </div>
                              )}
                              {taskObserve.artifacts && taskObserve.artifacts.length > 0 && (
                                <div style={{ marginBottom: 8 }}>
                                  {taskObserve.artifacts.map((art) => (
                                    <div key={art.attempt_id} className="timeline-row">
                                      <strong className="mono">
                                        {art.node_id} ({art.kind})
                                      </strong>
                                      {art.executor && <span className="muted"> · {art.executor}</span>}
                                      {art.diff_bytes !== undefined && (
                                        <span className="muted"> · diff={art.diff_bytes}B</span>
                                      )}
                                      {art.excerpt && (
                                        <div className="muted mono" style={{ marginTop: 3, whiteSpace: "pre-wrap" }}>
                                          {art.excerpt}
                                        </div>
                                      )}
                                    </div>
                                  ))}
                                </div>
                              )}
                              {taskObserve.recent_events && taskObserve.recent_events.length > 0 && (
                                <div className="muted mono" style={{ fontSize: 11 }}>
                                  最近事件：
                                  {taskObserve.recent_events.map((e) => `#${e.sequence}:${e.kind}`).join(" → ")}
                                </div>
                              )}
                            </>
                          ) : (
                            <p className="muted" style={{ margin: 0 }}>正在加载有界观察摘要...</p>
                          )}
                        </div>
                      )}

                      {detailView === "sse" && (() => {
                        const orderedEvents = eventsNewestFirst
                          ? [...filteredEvents].reverse()
                          : filteredEvents;
                        return (
                        <div className="mb-sm">
                          <div className="row mb-xs">
                            <select
                              aria-label="按事件类型筛选"
                              value={eventKindFilter}
                              onChange={(e) => setEventKindFilter(e.target.value)}
                              className="select-sm-w"
                            >
                              <option value="">全部事件类型 ({taskEvents.length})</option>
                              {eventKinds.map((kind) => (
                                <option key={kind} value={kind}>{kind}</option>
                              ))}
                            </select>
                            <input
                              aria-label="搜索事件节点或关键词"
                              placeholder="按节点 ID、引擎或关键词过滤..."
                              value={eventSearch}
                              onChange={(e) => setEventSearch(e.target.value)}
                              className="flex-1"
                            />
                            <button
                              type="button"
                              className="btn sm"
                              onClick={() => setEventsNewestFirst((v) => !v)}
                            >
                              {eventsNewestFirst ? "最新在前" : "按时间正序"}
                            </button>
                            <span className="muted mono tabular-nums">
                              {orderedEvents.length}/{taskEvents.length}
                            </span>
                          </div>
                          <div className="timeline">
                            {orderedEvents.length === 0 ? (
                              <p className="muted">
                                {taskEvents.length === 0 ? "暂无事件记录。" : "当前筛选条件下无匹配事件。"}
                              </p>
                            ) : (
                              orderedEvents.map((ev) => {
                                const summary = summarizeEventPayload(ev.payload);
                                const hasPayload = Object.keys(ev.payload || {}).length > 0;
                                return (
                                  <div key={ev.sequence} className="timeline-row event-row">
                                    <div className="row row-between row-tight">
                                      <div className="row row-tight">
                                        <strong className="tabular-nums">#{ev.sequence}</strong>
                                        <span className="badge">{ev.kind}</span>
                                        {summary && <span className="event-summary">{summary}</span>}
                                      </div>
                                      {ev.created_at && (
                                        <span className="muted mono text-xs tabular-nums">
                                          {formatEventTime(ev.created_at)}
                                        </span>
                                      )}
                                    </div>
                                    {hasPayload && (
                                      <details className="event-raw-details">
                                        <summary className="muted">原始载荷</summary>
                                        <pre className="mono">{JSON.stringify(ev.payload, null, 2)}</pre>
                                      </details>
                                    )}
                                  </div>
                                );
                              })
                            )}
                          </div>
                        </div>
                        );
                      })()}

                      {detailView === "summary" && !taskSummary && !detailError && (
                        <p className="muted">正在读取任务报告…</p>
                      )}
                      {detailView === "summary" && taskSummary && (
                        <div className="card" style={{ marginBottom: 0, background: "var(--panel-alt)" }}>
                          <h3 style={{ marginTop: 0 }}>任务报告</h3>
                          <p className="artifact-text">{selectedTask.goal}</p>
                          {taskSummary.usage && <TaskUsagePanel usage={taskSummary.usage} />}
                          {taskSummary.execution_snapshot && (
                            <div className="artifact-summary-box mb-sm">
                              <strong>基线 {taskSummary.execution_snapshot.base_commit.slice(0, 12)}</strong>
                              <details><summary>可读 {taskSummary.execution_snapshot.read_files.length} 个文件 · 可写 {taskSummary.execution_snapshot.write_files.length} 个文件</summary>
                                <div className="artifact-text">可写 {taskSummary.execution_snapshot.write_files.join("、") || "无"}</div>
                                <div className="artifact-text">可读 {taskSummary.execution_snapshot.read_files.join("、")}</div>
                              </details>
                              {summaryHasCoding && <div>主验证 <code>{taskSummary.execution_snapshot.config.test_command.join(" ")}</code></div>}
                              {taskSummary.plan?.workflow?.retest_before_delivery &&
                                <div>交付前复测 · {taskSummary.verified_runs?.length ? "通过" : selectedTask.status === "SUCCEEDED" ? "已交付，未记录明细" : "已启用"}</div>}
                              {taskSummary.verified_runs?.map((run, i) => <div key={i}>
                                <code>{run.command}</code> · 退出码 {run.exit}
                                {run.executed != null && <span> · 实际执行 {run.executed} 项</span>}
                              </div>)}
                              {taskSummary.plan?.workflow?.additional_tests.map((cmd, i) => <div key={i}>额外验证 <code>{cmd.join(" ")}</code></div>)}
                            </div>
                          )}
                          {taskSummary.artifacts.filter((artifact, i, all) =>
                            !all.slice(i + 1).some((a) => a.node_id === artifact.node_id) &&
                            ["findings", "tested_git_candidate", "review"].includes(String(artifact.payload.kind))
                          ).map((a) => <div className="mb-sm" key={a.attempt_id}>{renderArtifactSummary(a.payload)}</div>)}

                          {taskSummary.plan?.nodes && (
                            <div className="muted" style={{ marginBottom: 6 }}>
                              执行计划（{taskSummary.plan.template || "plan"}）：
                              {taskSummary.plan.nodes
                                .map((n) => `${n.id}[${n.role}]${n.depends_on?.length ? `←(${n.depends_on.join(",")})` : ""}`)
                                .join(" → ")}
                            </div>
                          )}
                          <div className="muted" style={{ marginBottom: 6 }}>
                            已完成节点产物：{taskSummary.artifacts.length} 个（
                            {taskSummary.artifacts.map((a) => a.node_id).join(", ") || "暂无"}） · 审查退回轮数：
                            {taskSummary.review_round}
                          </div>
                          {taskSummary.deliveries.map((d) => (
                            <div key={d.id} className="muted" style={{ marginTop: 4 }}>
                              交付记录：{d.target} · 决定={d.decision || "待审批"} · Coding=
                              {d.evidence.coding_executor || "-"} / Review={d.evidence.review_executor || "-"} ·
                              测试 exit={d.evidence.baseline_exit ?? "-"}→{d.evidence.candidate_exit ?? "-"}
                              {d.receipt ? ` · 回执=${d.receipt.slice(0, 12)}` : ""}
                            </div>
                          ))}
                          {taskSummary.recalled_memories && taskSummary.recalled_memories.length > 0 && (
                            <div className="muted" style={{ marginTop: 6 }}>
                              已引用项目记忆：
                              {taskSummary.recalled_memories
                                .map(
                                  (r) =>
                                    `[${r.stage}] ` +
                                    r.memories.map((m) => `${m.title}(v${m.version})`).join(", "),
                                )
                                .join(" | ")}
                            </div>
                          )}
                          {selectedTask.status === "SUCCEEDED" && (
                            <div style={{ marginTop: 8 }}>
                              <button className="btn" type="button" onClick={() => void handleExtractMemoryDrafts()}>
                                提取经验与规则草稿
                              </button>
                            </div>
                          )}
                          {memoryDrafts.length > 0 && (
                            <div style={{ marginTop: 10 }}>
                              <strong>待确认记忆与守卫草稿</strong>
                              {memoryDrafts.map((item, idx) => (
                                <div key={idx} className="list-item" style={{ cursor: "default", marginTop: 6 }}>
                                  <div className="row" style={{ marginBottom: 4 }}>
                                    <input
                                      value={item.title}
                                      onChange={(e) =>
                                        setMemoryDrafts((prev) =>
                                          prev.map((d, i) => (i === idx ? { ...d, title: e.target.value } : d)),
                                        )
                                      }
                                      style={{ flex: 1 }}
                                    />
                                    {item.guard_spec && <span className="badge RUNNING">含宿主守卫</span>}
                                    <button
                                      className="btn primary sm"
                                      type="button"
                                      onClick={() => void handleConfirmMemoryDraft(item, idx)}
                                    >
                                      确认写入记忆网关
                                    </button>
                                  </div>
                                  <textarea
                                    rows={2}
                                    value={item.content}
                                    onChange={(e) =>
                                      setMemoryDrafts((prev) =>
                                        prev.map((d, i) => (i === idx ? { ...d, content: e.target.value } : d)),
                                      )
                                    }
                                    style={{ width: "100%" }}
                                  />
                                  {item.guard_spec && (
                                    <fieldset className="guard-fieldset">
                                      <legend>交付规则</legend>
                                      {([
                                        ["when_path_matches", "触发路径模式"],
                                        ["when_diff_contains", "触发 diff 关键词"],
                                        ["require_test_log_contains", "必需的测试日志关键词"],
                                        ["require_diff_path_matches", "必需变更的路径模式"],
                                      ] as const).map(([field, label]) => (
                                        <label key={field} className="guard-field">
                                          {label}（每行一项）
                                          <textarea
                                            rows={2}
                                            value={(item.guard_spec?.[field] ?? []).join("\n")}
                                            onChange={(event) => {
                                              const values = event.target.value.split("\n");
                                              setMemoryDrafts((prev) =>
                                                prev.map((d, i) =>
                                                  i === idx && d.guard_spec
                                                    ? { ...d, guard_spec: { ...d.guard_spec, [field]: values } }
                                                    : d,
                                                ),
                                              );
                                            }}
                                          />
                                        </label>
                                      ))}
                                      <label className="check-row">
                                        <input
                                          type="checkbox"
                                          checked={item.guard_spec.require_failing_baseline ?? false}
                                          onChange={(event) => {
                                            const required = event.target.checked;
                                            setMemoryDrafts((prev) =>
                                              prev.map((d, i) =>
                                                i === idx && d.guard_spec
                                                  ? {
                                                      ...d,
                                                      guard_spec: { ...d.guard_spec, require_failing_baseline: required },
                                                    }
                                                  : d,
                                              ),
                                            );
                                          }}
                                        />
                                        要求基线测试失败
                                      </label>
                                      <label className="guard-field">
                                        证据不足时的提示
                                        <input
                                          value={item.guard_spec.message}
                                          onChange={(event) => {
                                            const message = event.target.value;
                                            setMemoryDrafts((prev) =>
                                              prev.map((d, i) =>
                                                i === idx && d.guard_spec
                                                  ? { ...d, guard_spec: { ...d.guard_spec, message } }
                                                  : d,
                                              ),
                                            );
                                          }}
                                        />
                                      </label>
                                    </fieldset>
                                  )}
                                </div>
                              ))}
                            </div>
                          )}
                        </div>
                      )}
                    </>
                      );
                    })() : (
                    <p className="muted">
                      {visibleTasks.length === 0
                        ? "当前暂无任务，点击上方「+ 新建任务」开始。"
                        : "从列表中选择任务查看编排图、调试快照与节点详情。"}
                    </p>
                  )}
                  </section>

                  {showInspector && (
                    <NodeDetailPanel
                      key={selectedTaskId}
                      client={client}
                      taskSummary={taskSummary}
                      selectedNodeId={selectedNodeId}
                      taskEvents={taskEvents}
                      approvalDetails={taskApprovalDetails?.id === currentTaskApprovalId ? taskApprovalDetails : null}
                      approvalLoading={taskApprovalLoading}
                      approvalError={taskApprovalError}
                      approvalBusy={approvalBusy}
                      onLoadApproval={() => setTaskApprovalReloadNonce((n) => n + 1)}
                      approvalComment={approvalComment}
                      setApprovalComment={setApprovalComment}
                      onDecision={handleDecision}
                      onJumpToApprovalsTab={(approvalId) => {
                        setSelectedApprovalId(approvalId);
                        setTab("approvals");
                      }}
                      onClose={() => setInspectorOpen(false)}
                    />
                  )}
                </div>
              </>
            );
          })()}

          {tab === "approvals" && (
            <ApprovalPanel
              approvals={approvals}
              selectedApprovalId={selectedApprovalId}
              selectedApproval={selectedApproval}
              approvalRow={approvalRow}
              approvalError={approvalError}
              approvalBusy={approvalBusy}
              approvalComment={approvalComment}
              setApprovalComment={setApprovalComment}
              setSelectedApprovalId={setSelectedApprovalId}
              handleDecision={handleDecision}
              onOpenTask={(taskId) => {
                setSelectedTaskId(taskId);
                setSelectedNodeId("");
                setTab("tasks");
              }}
            />
          )}

          {tab === "settings" && (
            <div className="settings-shell">
              <div className="row row-between mb-sm">
                <div className="sub-tabs" role="tablist" aria-label="设置分组">
                  <button
                    type="button"
                    role="tab"
                    aria-selected={settingsSubTab === "project"}
                    className={`sub-tab ${settingsSubTab === "project" ? "active" : ""}`}
                    onClick={() => setSettingsSubTab("project")}
                  >
                    项目配置
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={settingsSubTab === "runtime"}
                    className={`sub-tab ${settingsSubTab === "runtime" ? "active" : ""}`}
                    onClick={() => setSettingsSubTab("runtime")}
                  >
                    Worker 与模型
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={settingsSubTab === "prefs"}
                    className={`sub-tab ${settingsSubTab === "prefs" ? "active" : ""}`}
                    onClick={() => setSettingsSubTab("prefs")}
                  >
                    工作台与运行态
                  </button>
                </div>
                {(!selectedProjectId || configMissing) && (
                  <span className="muted text-xs">
                    快速上手：① 登记项目 → ② 保存执行配置 → ③ 确认 Worker/模型就绪
                  </span>
                )}
              </div>

              {settingsSubTab === "project" && (
                <div className="settings-grid">
                  <section className="card">
                    <h2>当前项目配置（{selectedProject ? selectedProject.name : "未选择项目"}）</h2>
                    {selectedProjectId && configMissing && (
                      <div className="muted mb-sm">
                        当前项目尚未保存执行配置，请填写以下参数并保存。
                      </div>
                    )}
                    {selectedProjectId && !configReady && (
                      <p className="muted">正在加载项目配置…</p>
                    )}
                    <form onSubmit={handleSaveProjectConfig}>
                      <fieldset disabled={!configReady} className="form-fieldset-plain">
                      <div className="field">
                        <label>基线分支（base_ref）</label>
                        <input
                          placeholder="refs/heads/main"
                          value={cfgBaseRef}
                          onChange={(e) => setCfgBaseRef(e.target.value)}
                        />
                      </div>
                      <div className="field">
                        <label>断网回归测试命令（test_command）</label>
                        <input
                          placeholder="python3 -B -m unittest -v"
                          value={cfgTestCmd}
                          onChange={(e) => setCfgTestCmd(e.target.value)}
                        />
                      </div>
                      <div className="project-config-pair">
                        <div className="field mb-0">
                          <label>默认 Coding 环境与 CLI</label>
                          <ExecutionTargetSelect
                            role="coding"
                            ariaLabel="项目默认 Coding 引擎"
                            value={cfgCodingEngine}
                            onChange={setCfgCodingEngine}
                            emptyLabel="默认路由（跟随全局）"
                            executionOptions={capabilities?.execution_options}
                            fallbackEngines={codingEngines}
                            engineHealth={capabilities?.engine_health}
                            projectId={selectedProjectId}
                            codingCliProjects={capabilities?.coding_cli_projects}
                            reviewCliProjects={capabilities?.review_cli_projects}
                            allowedRuntimes={cfgAllowedRuntimes}
                          />
                        </div>
                        <div className="field mb-0">
                          <label>默认 Review 环境与 CLI</label>
                          <ExecutionTargetSelect
                            role="review"
                            ariaLabel="项目默认 Review 引擎"
                            value={cfgReviewEngine}
                            onChange={setCfgReviewEngine}
                            emptyLabel="默认路由（异构优先）"
                            executionOptions={capabilities?.execution_options}
                            fallbackEngines={reviewEngines}
                            engineHealth={capabilities?.engine_health}
                            projectId={selectedProjectId}
                            codingCliProjects={capabilities?.coding_cli_projects}
                            reviewCliProjects={capabilities?.review_cli_projects}
                            allowedRuntimes={cfgAllowedRuntimes}
                          />
                        </div>
                      </div>
                      <div className="project-config-runtime-row">
                        <div className="field mb-0">
                          <label>允许的执行环境</label>
                          <select
                            aria-label="允许的执行环境"
                            value={
                              !cfgAllowedRuntimes || cfgAllowedRuntimes.length >= 2
                                ? "both"
                                : cfgAllowedRuntimes[0]
                            }
                            onChange={(e) => {
                              const v = e.target.value;
                              if (v === "both") setCfgAllowedRuntimes(null);
                              else setCfgAllowedRuntimes([v as "wsl" | "windows"]);
                            }}
                          >
                            <option value="both">全部环境（WSL + Windows）</option>
                            <option value="windows">仅 Windows 原生</option>
                            <option value="wsl">仅 WSL2</option>
                          </select>
                        </div>
                        <div className="field mb-0">
                          <label>回归测试环境</label>
                          <select
                            aria-label="回归测试环境"
                            value={cfgRegressionRuntime}
                            onChange={(e) => setCfgRegressionRuntime(e.target.value as "wsl" | "windows")}
                          >
                            <option
                              value="wsl"
                              disabled={
                                cfgRegressionRuntime !== "wsl"
                                && !(capabilities?.regression_runtimes ?? []).includes("wsl")
                              }
                            >
                              WSL（bwrap 断网回归{(capabilities?.regression_runtimes ?? []).includes("wsl") ? "" : " · 未配置 WSL2"}）
                            </option>
                            <option
                              value="windows"
                              disabled={!(capabilities?.regression_runtimes ?? []).includes("windows")}
                            >
                              Windows（{capabilities?.windows_trusted_direct
                                ? "本机可信直连 · 支持任意测试命令"
                                : `AppContainer 回归${(capabilities?.regression_runtimes ?? []).includes("windows") ? "" : " · 需配置 PA_WIN_PYTHON_ROOT"}`}）
                            </option>
                          </select>
                        </div>
                      </div>
                      <div className="mb-sm">
                        <label className="check-row">
                          <input
                            type="checkbox"
                            checked={cfgAllowCrossRuntimeFallback}
                            onChange={(e) => setCfgAllowCrossRuntimeFallback(e.target.checked)}
                          />
                          优先模式允许跨运行环境降级（如 WSL ↔ Windows）
                        </label>
                      </div>
                      {(() => {
                        const codingRt = cfgCodingEngine ? inferRuntimeFromEngine(cfgCodingEngine) : null;
                        const reviewRt = cfgReviewEngine ? inferRuntimeFromEngine(cfgReviewEngine) : null;
                        const codingConflict = Boolean(
                          cfgAllowedRuntimes && cfgAllowedRuntimes.length > 0 && codingRt && !cfgAllowedRuntimes.includes(codingRt as "wsl" | "windows"),
                        );
                        const reviewConflict = Boolean(
                          cfgAllowedRuntimes && cfgAllowedRuntimes.length > 0 && reviewRt && !cfgAllowedRuntimes.includes(reviewRt as "wsl" | "windows"),
                        );
                        const firstCmdToken = (cfgTestCmd.trim().split(/\s+/)[0] || "").toLowerCase();
                        const regRuntimes = capabilities?.regression_runtimes ?? [];
                        const wslUnavailable = Boolean(
                          capabilities && cfgRegressionRuntime === "wsl" && !regRuntimes.includes("wsl") && regRuntimes.includes("windows"),
                        );
                        const winNonPythonWarn = Boolean(
                          capabilities
                          && cfgRegressionRuntime === "windows"
                          && !capabilities.windows_trusted_direct
                          && firstCmdToken
                          && !["python", "python3", "python.exe", "python3.exe"].includes(firstCmdToken),
                        );
                        return (
                          <>
                            {(codingConflict || reviewConflict) && (
                              <div className="warn-banner banner-with-action mb-sm">
                                <span className="min-w-0 flex-1">
                                  已选默认{codingConflict && reviewConflict ? " Coding 与 Review " : codingConflict ? " Coding " : " Review "}
                                  CLI 所属环境不在当前「允许的执行环境」范围内，保存后新建任务预检将被阻塞。
                                </span>
                                <button
                                  type="button"
                                  className="btn sm"
                                  onClick={() => {
                                    if (codingConflict) setCfgCodingEngine("");
                                    if (reviewConflict) setCfgReviewEngine("");
                                  }}
                                >
                                  清除冲突引擎
                                </button>
                              </div>
                            )}
                            {wslUnavailable && (
                              <div className="warn-banner banner-with-action mb-sm">
                                <span className="min-w-0 flex-1">
                                  当前服务未配置 WSL2 回归环境，但 Windows 回归可用；建议切换为 Windows 以避免预检阻塞。
                                </span>
                                <button
                                  type="button"
                                  className="btn sm"
                                  onClick={() => {
                                    setCfgRegressionRuntime("windows");
                                    if (cfgTestCmd.trim() === "python3 -B -m unittest -v") {
                                      setCfgTestCmd("python -B -m unittest -v");
                                    }
                                  }}
                                >
                                  切换为 Windows
                                </button>
                              </div>
                            )}
                            {winNonPythonWarn && (
                              <div className="warn-banner mb-sm">
                                当前为 Windows AppContainer 沙箱回归模式（<code className="mono">PA_WIN_TRUSTED_DIRECT=0</code>），测试命令需以 <code className="mono">python</code> 或 <code className="mono">python3</code> 开头（默认可信直连模式或 WSL 下支持任意测试命令）。
                              </div>
                            )}
                          </>
                        );
                      })()}
                      <div className="field">
                        <div className="row row-between mb-2xs">
                          <label style={{ margin: 0 }}>授权文件和目录（`./` 表示整仓，目录以 `/` 结尾，逗号或换行分隔）</label>
                          <button
                            type="button"
                            className="btn sm"
                            disabled={!configReady}
                            onClick={() => setCfgAllowedPaths("./")}
                          >
                            一键授权整仓 (./)
                          </button>
                        </div>
                        <textarea
                          rows={3}
                          placeholder="如 ./ 或 frontend/src/, core/"
                          value={cfgAllowedPaths}
                          onChange={(e) => setCfgAllowedPaths(e.target.value)}
                        />
                      </div>
                      <div className="row" style={{ justifyContent: "space-between" }}>
                        <button
                          className="btn"
                          type="button"
                          disabled={!configReady}
                          onClick={() => void handleInspectStructure()}
                        >
                          扫描项目结构
                        </button>
                        <button className="btn primary" type="submit" disabled={!configReady}>
                          保存项目配置
                        </button>
                      </div>
                      </fieldset>
                    </form>

                    {projStructure && (
                      <div style={{ marginTop: 12 }}>
                        <div className="muted">
                          分支 {projStructure.branch} ({projStructure.commit.slice(0, 12)}) · 共 {projStructure.file_count} 个 Git 基线文件
                          {projStructure.truncated && ` · 已载入前 ${projStructure.files.length} 个，可手填其他授权路径`}
                        </div>
                        <input
                          aria-label="搜索基线文件和目录"
                          placeholder="搜索目录或文件，点击加入授权"
                          value={structureFilter}
                          onChange={(e) => setStructureFilter(e.target.value)}
                        />
                        <div className="chip-list file-picker-list">
                          {[...listParentDirectories(projStructure.files), ...projStructure.files]
                            .filter((path) => path.toLowerCase().includes(structureFilter.trim().toLowerCase()))
                            .map((f) => (
                            <button
                              key={f}
                              type="button"
                              className="chip-btn"
                              onClick={() => appendAllowedPath(f)}
                            >
                              + {f}
                            </button>
                          ))}
                        </div>
                      </div>
                    )}
                  </section>

                  <section className="card">
                    <h2>登记本地 Git 项目</h2>
                    <form onSubmit={handleRegisterProject}>
                      <div className="field">
                        <label>项目名称</label>
                        <input
                          placeholder="项目名"
                          value={projName}
                          onChange={(e) => setProjName(e.target.value)}
                        />
                      </div>
                      <div className="field">
                        <label>本地 Git 仓库绝对路径</label>
                        <input
                          placeholder="例如 D:\pa-csv-fixture"
                          value={projPath}
                          onChange={(e) => setProjPath(e.target.value)}
                        />
                      </div>
                      <button className="btn primary" type="submit">
                        登记项目
                      </button>
                    </form>
                  </section>
                </div>
              )}

              {settingsSubTab === "runtime" && (
                <div className="settings-grid">
                  <div>
                    <section className="card">
                      <div className="row" style={{ justifyContent: "space-between", marginBottom: 8 }}>
                        <h2 style={{ margin: 0 }}>CLI Worker 状态与探测</h2>
                        <button
                          type="button"
                          className="btn sm primary"
                          disabled={!client || workerProbeBusy || !capabilities?.worker_configured}
                          onClick={() => {
                            if (!client) return;
                            setWorkerProbeBusy(true);
                            setWorkerProbeError("");
                            void client
                              .probeWorkers()
                              .then((rep) => {
                                setWorkerProbeReport(rep);
                                void refreshAll();
                              })
                              .catch((err) => {
                                setWorkerProbeError(err instanceof Error ? err.message : String(err));
                              })
                              .finally(() => setWorkerProbeBusy(false));
                          }}
                        >
                          {workerProbeBusy ? "探测中..." : "探测 Worker"}
                        </button>
                      </div>
                      {capabilities?.windows_trusted_direct && (
                        <div className="warn-banner mb-sm">
                          当前处于 Windows 本机可信直连模式（默认开启 · 非沙箱，仅 Job Object 进程回收 + 独立临时副本 + 审批交付；如需沙箱隔离可设置 <code className="mono">PA_WIN_TRUSTED_DIRECT=0</code>）。
                        </div>
                      )}
                      {!capabilities?.worker_configured ? (
                        <div className="warn-banner mb-sm">
                          {capabilities?.windows_trusted_direct ? (
                            <>当前未在本机自动发现可用的 CLI（Codex / Claude Code / Pi / Agy），请确认已安装并在 <code className="mono">PATH</code> 中，或通过 <code className="mono">PA_WIN_*_EXE</code> 显式指定路径。</>
                          ) : (
                            <>当前服务未配置可用的 CLI Worker（Windows 默认可信直连模式会自动发现本机 CLI；隔离模式下可配置 <code className="mono">PA_WIN_CODEX_*</code> / <code className="mono">PA_WIN_CLAUDE_*</code> / <code className="mono">PA_WIN_PI_*</code> / <code className="mono">PA_WIN_AGY_*</code> 或 WSL2 <code className="mono">PA_WSL_WORKER_DISTRO</code>）。</>
                          )}
                        </div>
                      ) : null}
                      {workerProbeError && <div className="error-banner">{workerProbeError}</div>}
                      {(() => {
                        const probeMap = new Map((workerProbeReport?.results ?? []).map((item) => [item.engine, item]));
                        const options = capabilities?.execution_options ?? [];
                        const repoProbe = probeMap.get("repo");
                        const extraProbes = (workerProbeReport?.results ?? []).filter(
                          (item) => item.engine !== "repo" && !options.some((opt) => opt.id === item.engine),
                        );
                        if (options.length > 0) {
                          return (
                            <div className="cli-matrix-list">
                              {options.map((opt) => {
                                const probe = probeMap.get(opt.id);
                                const isCooling = opt.available && opt.status === "cooling_down";
                                const cooldownSec = Math.ceil(Math.max(
                                  opt.coding_cooldown_remaining ?? 0,
                                  opt.review_cooldown_remaining ?? 0,
                                ));
                                const isTrustedMode = opt.execution_mode.startsWith("trusted_direct");
                                const statusClass = !opt.available
                                  ? "BLOCKED"
                                  : isCooling
                                    ? "WAITING_APPROVAL"
                                    : "SUCCEEDED";
                                const statusText = !opt.available
                                  ? "不可用"
                                  : isCooling
                                    ? `冷却 ${cooldownSec}s`
                                    : "就绪";
                                const roleLabels = opt.roles.map((r) => (r === "coding" ? "编码" : r === "review" ? "审查" : r)).join(" / ");
                                const authProjects = opt.authorized_projects;
                                return (
                                  <div key={opt.id} className={`cli-matrix-row ${!opt.available ? "unavailable" : ""}`}>
                                    <div className="row row-between row-tight">
                                      <div className="row row-tight min-w-0">
                                        <strong className="mono">{opt.display_name}</strong>
                                        <span className="dag-role-chip">{roleLabels}</span>
                                        {opt.execution_mode && (
                                          <span className={`badge ${isTrustedMode ? "WAITING_APPROVAL" : ""}`}>
                                            {formatExecutionMode(opt.execution_mode)}
                                          </span>
                                        )}
                                      </div>
                                      <span className={`badge ${statusClass}`}>{statusText}</span>
                                    </div>
                                    <div className="muted mono text-xs mt-2xs">
                                      <span>ID={opt.id}</span>
                                      {opt.version && <span> · {opt.version}</span>}
                                      <span>
                                        {" · "}
                                        {authProjects === null
                                          ? "授权范围：全部项目"
                                          : authProjects.length > 0
                                            ? `授权范围：${authProjects.length} 个项目`
                                            : "授权范围：未授权任何项目"}
                                      </span>
                                    </div>
                                    {!opt.available && opt.unavailable_reason && (
                                      <div className="warn-inline mt-2xs">原因：{opt.unavailable_reason}</div>
                                    )}
                                    {probe && (
                                      <div className="row row-between row-tight mt-2xs">
                                        <span className="muted mono text-xs">
                                          探针
                                          {probe.protocol ? ` · ${probe.protocol}` : ""}
                                          {probe.version ? ` · ${probe.version}` : ""}
                                          {probe.uid !== null ? ` · uid=${probe.uid}` : ""}
                                        </span>
                                        <span className={`badge ${probe.ok ? "SUCCEEDED" : "BLOCKED"}`}>
                                          {probe.ok ? "探针通过" : `失败: ${probe.error || "unavailable"}`}
                                        </span>
                                      </div>
                                    )}
                                  </div>
                                );
                              })}
                              {repoProbe && (
                                <div className="cli-matrix-row">
                                  <div className="row row-between row-tight">
                                    <span className="mono">
                                      <strong>WSL 回归执行器 (repo)</strong>
                                      {repoProbe.protocol ? ` · ${repoProbe.protocol}` : ""}
                                      {repoProbe.uid !== null ? ` · uid=${repoProbe.uid}` : ""}
                                    </span>
                                    <span className={`badge ${repoProbe.ok ? "SUCCEEDED" : "BLOCKED"}`}>
                                      {repoProbe.ok ? "探针通过" : `失败: ${repoProbe.error || "unavailable"}`}
                                    </span>
                                  </div>
                                </div>
                              )}
                              {extraProbes.map((item) => (
                                <div key={item.engine} className="cli-matrix-row">
                                  <div className="row row-between row-tight">
                                    <span className="mono">
                                      <strong>{formatExecutionTarget(item.engine)}</strong>
                                      {item.protocol ? ` · ${item.protocol}` : ""}
                                      {item.version ? ` · ${item.version}` : ""}
                                    </span>
                                    <span className={`badge ${item.ok ? "SUCCEEDED" : "BLOCKED"}`}>
                                      {item.ok ? "探针通过" : `失败: ${item.error || "unavailable"}`}
                                    </span>
                                  </div>
                                </div>
                              ))}
                            </div>
                          );
                        }
                        if (capabilities?.worker_configured) {
                          return (
                            <>
                              <div className="chip-list" style={{ marginTop: 0, marginBottom: 8 }}>
                                {Object.entries(capabilities.engine_health ?? {}).map(([eng, info]) => (
                                  <span
                                    key={eng}
                                    className={`badge ${info.status === "cooling_down" ? "WAITING_APPROVAL" : "SUCCEEDED"}`}
                                  >
                                    ● {formatExecutionTarget(eng)} ({info.roles.join("/")}) ·{" "}
                                    {info.status === "cooling_down"
                                      ? `冷却 ${Math.ceil(Math.max(info.coding_cooldown_remaining, info.review_cooldown_remaining))}s`
                                      : "就绪"}
                                  </span>
                                ))}
                              </div>
                              {workerProbeReport && (
                                <div className="detail-kv" style={{ marginTop: 6 }}>
                                  {workerProbeReport.results.map((item) => (
                                    <div key={item.engine} className="row" style={{ justifyContent: "space-between", gap: 6 }}>
                                      <span className="mono">
                                        <strong>{item.engine}</strong>
                                        {item.protocol ? ` · ${item.protocol}` : ""}
                                        {item.version ? ` · ${item.version}` : ""}
                                        {item.uid !== null ? ` · uid=${item.uid}` : ""}
                                      </span>
                                      <span className={`badge ${item.ok ? "SUCCEEDED" : "BLOCKED"}`}>
                                        {item.ok ? "探针通过" : `失败: ${item.error || "unavailable"}`}
                                      </span>
                                    </div>
                                  ))}
                                </div>
                              )}
                            </>
                          );
                        }
                        return null;
                      })()}
                      <p className="muted text-xs mt-xs mb-0">
                        CLI Worker 路径、隔离模式与项目授权白名单属于服务启动期安全边界配置，仅支持通过启动环境变量修改。
                      </p>
                    </section>

                    <section className="card">
                      <h2>本机 Windows CLI 模型目录</h2>
                      <p className="muted mt-0 mb-sm">
                        仅用于只读探查本机已安装 CLI 的可用模型；任务编排中的 Coding / Review 节点默认继承各 CLI 自身的模型配置。
                      </p>
                      <div className="row">
                        <select
                          aria-label="Windows CLI"
                          value={windowsCli}
                          disabled={windowsModels?.status === "loading"}
                          style={{ flex: 1, minWidth: 150 }}
                          onChange={(e) => {
                            setWindowsCli(e.target.value as typeof windowsCli);
                          }}
                        >
                          <option value="codex">Codex</option>
                          <option value="claude_code">Claude Code</option>
                          <option value="agy">Agy</option>
                        </select>
                        <button
                          className="btn"
                          type="button"
                          disabled={!client || windowsModels?.status === "loading"}
                          onClick={() => void loadWindowsCliModels(windowsCli)}
                        >
                          {windowsModels?.status === "loading" ? "正在读取…" : "读取模型目录"}
                        </button>
                      </div>
                      {windowsModels?.status === "ready" ? (
                        <>
                          <p className="muted">发现 {windowsModels.models.length} 个模型。</p>
                          <ul>{windowsModels.models.map((model) => <li className="mono" key={model}>{model}</li>)}</ul>
                        </>
                      ) : windowsModels && (
                        <div className="row row-between mt-xs" role="status">
                          <span className="muted">{({
                            loading: "正在读取本机 CLI 模型目录（最多等待约 15 秒）…",
                            busy: "该 CLI 正在读取中，请稍候重试。",
                            provider_required: "请在 Claude Code 中用 /model 查看账户可用模型。",
                            unsupported: "当前服务未运行在 Windows。",
                            unavailable: "当前服务账户找不到该 CLI。",
                            empty: "CLI 未返回模型。",
                            timeout: "读取超时，请确认该 CLI 在命令行可正常响应后重试。",
                            failed: "模型目录读取失败，请检查 CLI 登录状态或稍后重试。",
                          } as Record<string, string>)[windowsModels.status] ?? "模型目录读取失败。"}</span>
                          {(windowsModels.status === "failed" || windowsModels.status === "timeout" || windowsModels.status === "busy") && (
                            <button
                              type="button"
                              className="btn sm"
                              disabled={!client}
                              onClick={() => void loadWindowsCliModels(windowsCli)}
                            >
                              重试
                            </button>
                          )}
                        </div>
                      )}
                    </section>
                  </div>

                  <div>
                    {client && <ChatModelSettings client={client} onChanged={() => {
                      setChatModelOverride("");
                      setChatModels([]);
                      setChatModelsNotice("");
                      void refreshAll();
                    }} />}
                  </div>
                </div>
              )}

              {settingsSubTab === "prefs" && (
                <div className="settings-grid">
                  <section className="card">
                    <h2>默认编排偏好（本地保存）</h2>
                    <div className="field">
                      <label>调试快照默认字节上限</label>
                      <select
                        aria-label="默认 Observe 有界字节预算"
                        value={observeMaxBytes}
                        onChange={(e) => setObserveMaxBytes(Number(e.target.value))}
                      >
                        <option value={512}>512 B（极简）</option>
                        <option value={2048}>2 KB（紧凑）</option>
                        <option value={8192}>8 KB（推荐）</option>
                        <option value={32768}>32 KB（详细）</option>
                      </select>
                    </div>
                    <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                      <label className="check-row">
                        <input
                          type="checkbox"
                          checked={defaultRequireFailingBaseline}
                          onChange={(e) => setDefaultRequireFailingBaseline(e.target.checked)}
                        />
                        新建任务默认要求基线测试先失败（Bug 修复推荐）
                      </label>
                      <label className="check-row">
                        <input
                          type="checkbox"
                          disabled={!capabilities?.model_configured}
                          checked={Boolean(capabilities?.model_configured) && defaultUseModelPlan}
                          onChange={(e) => setDefaultUseModelPlan(e.target.checked)}
                        />
                        默认启用宿主模型规划（{capabilities?.model_configured ? "已配置" : "未配置"}）
                      </label>
                    </div>
                  </section>

                  <section className="card">
                    <h2>服务端运行态概览（只读）</h2>
                    {capabilities ? (
                      <div className="muted mono" style={{ lineHeight: 1.8 }}>
                        {capabilities.windows_trusted_direct && (
                          <div className="warn-banner" style={{ marginBottom: 8 }}>
                            当前处于 Windows 本机可信直连模式（默认开启 · 非沙箱，仅 Job Object 进程回收 + 独立临时副本 + 审批交付；设 PA_WIN_TRUSTED_DIRECT=0 可切回沙箱隔离）。
                          </div>
                        )}
                        <div>CLI Worker：{capabilities.worker_configured ? "已接入" : "未配置"} · 启用环境：{(capabilities.supported_runtimes ?? []).map((rt) => formatRuntimeName(rt)).join(" / ") || "无"} · 回归环境：{(capabilities.regression_runtimes ?? []).map((rt) => formatRuntimeName(rt)).join(" / ") || "无"}</div>
                        <div>Coding 引擎：{codingEngines.join(" → ") || "无"}</div>
                        <div>Review 引擎：{reviewEngines.join(" → ") || "无"}（异构审查={capabilities.require_cross_engine_review ? "开" : "关"}）</div>
                        {(capabilities.execution_options ?? []).length > 0 && (
                          <div style={{ marginTop: 4 }}>
                            <div>已登记执行组合（环境 · CLI）：</div>
                            {(capabilities.execution_options ?? []).map((opt) => (
                              <div key={opt.id} style={{ paddingLeft: 10 }}>
                                • {opt.display_name} [{opt.roles.join("/")}]
                                {opt.version ? ` · ${opt.version}` : ""}
                                {" · "}
                                {opt.available ? (opt.status === "cooling_down" ? "冷却中" : "就绪") : `不可用 (${opt.unavailable_reason || "未就绪"})`}
                              </div>
                            ))}
                          </div>
                        )}
                        <div>
                          审查模式：
                          {capabilities.review_readonly_tools
                            ? `受限只读工具 (${capabilities.review_readonly_engines?.join(", ") || "无"})`
                            : "纯证据无工具（默认）"}
                        </div>
                        <div>退回轮数上限：{capabilities.review_limit} 轮</div>
                        <div>对话模型：{capabilities.chat_model_configured ? "已配置" : "未配置"} · 宿主模型：{capabilities.model_configured ? "已配置" : "未配置"}</div>
                        <div>MCP 令牌：{capabilities.mcp_enabled ? "已启用" : "未启用"} · 云端记忆：{capabilities.cloud_memory_configured ? "已配置" : "未配置"}</div>
                      </div>
                    ) : (
                      <p className="muted">正在读取服务端能力配置...</p>
                    )}
                  </section>
                </div>
              )}
            </div>
          )}
        </main>
      </div>
    </div>
  );
}
