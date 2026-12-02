import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import ApprovalPanel from "./ApprovalPanel";
import ChatModelSettings from "./ChatModelSettings";
import {
  ApiClient,
  ApprovalListItem,
  ApprovalRecord,
  CustomPlan,
  GuardHint,
  MemoryDraft,
  MemoryRecord,
  PlanNode,
  Project,
  ProjectConfig,
  ProjectStructure,
  SystemCapabilities,
  TaskEvent,
  TaskObserveView,
  TaskRecord,
  TaskSummary,
} from "./api";

type TabKey = "chat" | "tasks" | "approvals" | "settings";
type RailFilter = "all" | "active" | "attention";
type DetailViewMode = "observe" | "sse" | "summary";
type OrchestrationPreset = "codex_claude" | "claude_codex" | "deep_debug" | "parallel_merge";

interface ChatMessage {
  role: "user" | "assistant";
  text: string;
}

function taskExitCode(status: string): number {
  if (status === "SUCCEEDED") return 0;
  if (status === "FAILED") return 3;
  if (status === "CANCELLED") return 4;
  if (status === "WAITING_APPROVAL" || status === "BLOCKED") return 5;
  return 2;
}

function aggregateExitCode(codes: number[]): number {
  if (codes.length === 0) return 0;
  for (const candidate of [3, 5, 2, 4, 0]) {
    if (codes.includes(candidate)) return candidate;
  }
  return codes[0];
}

function dotClassForStatus(status: string): string {
  if (status === "RUNNING" || status === "PLANNING" || status === "REVIEWING") return "running";
  if (status === "WAITING_APPROVAL") return "attention";
  if (status === "BLOCKED" || status === "FAILED") return "failed";
  if (status === "SUCCEEDED") return "succeeded";
  return "idle";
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
  const [authError, setAuthError] = useState("");
  const [tab, setTab] = useState<TabKey>("chat");
  const [bannerError, setBannerError] = useState("");
  const [bannerOk, setBannerOk] = useState("");

  const [capabilities, setCapabilities] = useState<SystemCapabilities | null>(null);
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
  const [railFilter, setRailFilter] = useState<RailFilter>("all");

  const [approvals, setApprovals] = useState<ApprovalListItem[]>([]);
  const [memories, setMemories] = useState<MemoryRecord[]>([]);

  // Chat state
  const [chatMode, setChatMode] = useState<"answer" | "task">("answer");
  const [chatModelOverride, setChatModelOverride] = useState("");
  const [chatModels, setChatModels] = useState<string[]>([]);
  const [chatModelsLoading, setChatModelsLoading] = useState(false);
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
  const [projStructure, setProjStructure] = useState<ProjectStructure | null>(null);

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
  const [taskTemplate, setTaskTemplate] = useState<"multi_step" | "repo_change" | "csv_blank_line" | "none">("multi_step");
  const [targetFilesInput, setTargetFilesInput] = useState("");
  const [taskTitle, setTaskTitle] = useState("通用代码修改任务");
  const [taskGoal, setTaskGoal] = useState("根据目标修改授权文件并运行项目回归测试");
  const [requireFailingBaseline, setRequireFailingBaseline] = useState<boolean>(defaultRequireFailingBaseline);
  const [useModelForPlan, setUseModelForPlan] = useState<boolean>(defaultUseModelPlan);
  const [editablePlan, setEditablePlan] = useState<CustomPlan | null>(null);
  const [planRecalledMemories, setPlanRecalledMemories] = useState<MemoryRecord[]>([]);
  const [planGuardHints, setPlanGuardHints] = useState<GuardHint[]>([]);

  // Task inspection & Observe/SSE view
  const [selectedTaskId, setSelectedTaskId] = useState("");
  const [detailView, setDetailView] = useState<DetailViewMode>("observe");
  const [observeViewBytes, setObserveViewBytes] = useState<number>(observeMaxBytes);
  const [observedTask, setTaskObserve] = useState<{ snapshot: TaskObserveView; maxBytes: number } | null>(null);
  const [summarizedTask, setTaskSummary] = useState<TaskSummary | null>(null);
  const [detailError, setDetailError] = useState("");
  const [memoryDrafts, setMemoryDrafts] = useState<MemoryDraft[]>([]);
  const [taskEvents, setTaskEvents] = useState<TaskEvent[]>([]);
  const [sseStatus, setSseStatus] = useState("idle");
  const latestTaskEvent = taskEvents[taskEvents.length - 1]?.sequence;
  const taskObserve = observedTask?.snapshot.task_id === selectedTaskId
    && observedTask.maxBytes === observeViewBytes ? observedTask.snapshot : null;
  const taskSummary = summarizedTask?.id === selectedTaskId ? summarizedTask : null;
  const nodesInView = detailView === "summary" ? taskSummary?.nodes
    : detailView === "observe" ? taskObserve?.nodes : undefined;

  // Approval state
  const [selectedApprovalId, setSelectedApprovalId] = useState("");
  const [approvalDetails, setApprovalDetails] = useState<ApprovalRecord | null>(null);
  const [approvalError, setApprovalError] = useState("");
  const [approvalComment, setApprovalComment] = useState("");
  const approvalRow = approvals.find((item) => item.id === selectedApprovalId);
  const approvalTaskId = approvalRow?.task_id;
  const selectedApproval = approvalRow && approvalDetails?.id === approvalRow.id
    ? { ...approvalDetails, decision: approvalRow.decision, receipt: approvalRow.receipt } : null;

  const client = useMemo(() => (token ? new ApiClient(token) : null), [token]);
  const configReady = configScope !== null && configScope === projectScope.current;
  const codingEngines = capabilities?.coding_engines ?? [];
  const reviewEngines = capabilities?.review_engines ?? [];
  const presetAvailable = (preset: OrchestrationPreset) => {
    const reverse = preset === "claude_codex";
    return configReady && projectConfig !== null
      && codingEngines.includes(reverse ? "claude_code" : "codex")
      && reviewEngines.includes(reverse ? "codex" : "claude_code");
  };

  const selectProject = useCallback((id: string) => {
    if (projectScope.current.id === id) return;
    projectScope.current = { id };
    setSelectedProjectId(id);
    setConfigScope(null);
    setProjectConfig(null);
    setConfigMissing(false);
    setProjStructure(null);
    setEditablePlan(null);
    setPlanRecalledMemories([]);
    setPlanGuardHints([]);
  }, []);

  useEffect(() => {
    localStorage.setItem("pa_observe_max_bytes", String(observeMaxBytes));
    setObserveViewBytes(observeMaxBytes);
  }, [observeMaxBytes]);

  useEffect(() => {
    localStorage.setItem("pa_default_require_failing_baseline", String(defaultRequireFailingBaseline));
    setRequireFailingBaseline(defaultRequireFailingBaseline);
  }, [defaultRequireFailingBaseline]);

  useEffect(() => {
    localStorage.setItem("pa_default_use_model", String(defaultUseModelPlan));
    setUseModelForPlan(defaultUseModelPlan);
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
      if (tks.length > 0 && !selectedTaskId) {
        setSelectedTaskId(tks[0].id);
      }
      if (apps.length > 0 && !selectedApprovalId) {
        setSelectedApprovalId(apps[0].id);
      }
      setBannerError("");
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    }
  }, [client, selectProject, selectedTaskId, selectedApprovalId]);
  const refreshAllRef = useRef(refreshAll);
  useEffect(() => {
    refreshAllRef.current = refreshAll;
  }, [refreshAll]);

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
      setConfigScope(scope);
    } catch (err) {
      if (signal.aborted || scope !== projectScope.current) return;
      const msg = err instanceof Error ? err.message : String(err);
      if (msg.includes("Project execution config not set") || msg.includes("404")) {
        setProjectConfig(null);
        setConfigMissing(true);
        setCfgBaseRef("refs/heads/main");
        setCfgTestCmd("python3 -B -m unittest -v");
        setCfgAllowedPaths("");
        setCfgCodingEngine("");
        setCfgReviewEngine("");
        setConfigScope(scope);
      } else {
        setBannerError(msg);
      }
    }
  }, [client]);

  const refreshMemories = useCallback(async () => {
    if (!client) return;
    try {
      const list = await client.searchMemory(
        memScope === "user"
          ? { category: "user", query: memQuery }
          : {
              category: "project",
              project_id: selectedProjectId || null,
              authorized_project_id: selectedProjectId || null,
              query: memQuery,
            },
      );
      setMemories(list);
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    }
  }, [client, memScope, memQuery, selectedProjectId]);

  const handleConnect = async (e: React.FormEvent) => {
    e.preventDefault();
    setAuthError("");
    const trimmed = tokenInput.trim();
    if (!trimmed) {
      setAuthError("请输入 PA_SESSION_TOKEN");
      return;
    }
    const testClient = new ApiClient(trimmed);
    try {
      await testClient.health();
      sessionStorage.setItem("pa_token", trimmed);
      setToken(trimmed);
      setConnected(true);
    } catch (err) {
      setAuthError(err instanceof Error ? err.message : "会话令牌无效或服务不可达");
    }
  };

  useEffect(() => {
    if (!token) return;
    const c = new ApiClient(token);
    c.health()
      .then(() => setConnected(true))
      .catch(() => {
        setConnected(false);
        sessionStorage.removeItem("pa_token");
        setToken("");
      });
  }, [token]);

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

  useEffect(() => {
    if (!connected || !client || !selectedTaskId || detailView !== "summary") return;
    const request = new AbortController();
    setDetailError("");
    void client.getTaskSummary(selectedTaskId, request.signal).then((summary) => {
      if (!request.signal.aborted) setTaskSummary(summary);
    }).catch((err) => {
      if (!request.signal.aborted) setDetailError(String(err));
    });
    return () => request.abort();
  }, [connected, client, selectedTaskId, detailView]);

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

  const handleSaveMemory = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!client || !prefContent.trim()) return;
    try {
      const body: Record<string, unknown> =
        memScope === "user"
          ? {
              category: "user",
              memory_key: prefKey.trim() || prefTitle.trim(),
              title: prefTitle.trim() || "用户偏好",
              content: prefContent.trim(),
              source: "workbench_chat",
              tags: ["偏好"],
            }
          : {
              category: "project",
              project_id: selectedProjectId,
              memory_key: prefKey.trim() || prefTitle.trim(),
              title: prefTitle.trim() || "项目结论",
              content: prefContent.trim(),
              source: "workbench",
              credibility: "confirmed_fact",
              tags: ["项目"],
            };
      await client.writeMemory(body);
      setPrefContent("");
      setBannerOk("已写入记忆版本。");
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
      const info = await client.getProjectStructure(scope.id);
      if (scope !== projectScope.current) return;
      setProjStructure(info);
      if (info.files.length > 0) {
        setCfgAllowedPaths((current) => current.trim() ? current : info.files.slice(0, 20).join(", "));
      }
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

  const handleGeneratePlan = async () => {
    if (!client || !selectedProjectId || !taskTitle.trim() || !taskGoal.trim()) return;
    const scope = projectScope.current;
    try {
      const targets = targetFilesInput.split(/[,\n]+/).map((s) => s.trim()).filter(Boolean);
      const res = await client.generatePlan({
        project_id: selectedProjectId,
        title: taskTitle.trim(),
        goal: taskGoal.trim(),
        target_files: targets.length > 0 ? targets : null,
        require_failing_baseline: requireFailingBaseline,
        use_model: Boolean(capabilities?.model_configured) && useModelForPlan,
      });
      if (scope !== projectScope.current) return;
      setEditablePlan(res.plan);
      setPlanRecalledMemories(res.recalled_memories || []);
      setPlanGuardHints(res.guard_hints || []);
      setBannerError("");
      setBannerOk("");
    } catch (err) {
      if (scope !== projectScope.current) return;
      setBannerError(err instanceof Error ? err.message : String(err));
    }
  };

  const applyOrchestrationPreset = async (preset: OrchestrationPreset) => {
    if (!client || !presetAvailable(preset)) return;
    const scope = projectScope.current;
    try {
      const targets = targetFilesInput.split(/[,\n]+/).map((s) => s.trim()).filter(Boolean);
      const wantFailing = preset === "deep_debug" ? true : requireFailingBaseline;
      if (preset === "deep_debug") {
        setRequireFailingBaseline(true);
      }
      const res = await client.generatePlan({
        project_id: selectedProjectId,
        title: taskTitle.trim() || "多 Agent 编排任务",
        goal: taskGoal.trim() || "完成授权目录修改并通过回归测试",
        target_files: targets.length > 0 ? targets : null,
        require_failing_baseline: wantFailing,
        use_model: false,
      });
      if (scope !== projectScope.current) return;
      setTaskTemplate("multi_step");
      setPlanRecalledMemories(res.recalled_memories || []);
      setPlanGuardHints(res.guard_hints || []);

      if (preset === "parallel_merge") {
        const pool = targets.length > 0 ? targets : (projectConfig?.allowed_paths || res.plan.target_files);
        const nonTests = pool.filter((p) => !p.toLowerCase().includes("test"));
        const chosen = (nonTests.length >= 2 ? nonTests : pool).slice(0, 2);
        if (chosen.length < 2) {
          setBannerOk("");
          setBannerError("“并行双模块 + 宿主汇聚”预设至少需要 2 个已授权目标文件（请先在白名单或目标文件中配置 2 个文件）。");
          return;
        }
        const splitNodes: PlanNode[] = [
          {
            id: "research_scope",
            role: "Research",
            depends_on: [],
            input: chosen.join(", "),
            artifact: "scope_findings",
            acceptance: `调研 ${chosen.join(" 与 ")} 的改动边界`,
            target_files: chosen,
          },
          {
            id: "coding_part_a",
            role: "Coding",
            depends_on: ["research_scope"],
            input: "scope_findings",
            artifact: "candidate_a",
            acceptance: `仅修改 ${chosen[0]}`,
            target_files: [chosen[0]],
            preferred_engine: "codex",
          },
          {
            id: "coding_part_b",
            role: "Coding",
            depends_on: ["research_scope"],
            input: "scope_findings",
            artifact: "candidate_b",
            acceptance: `仅修改 ${chosen[1]}`,
            target_files: [chosen[1]],
            preferred_engine: "codex",
          },
          {
            id: "coding_merge",
            role: "Coding",
            depends_on: ["coding_part_a", "coding_part_b"],
            input: "candidate_a, candidate_b",
            artifact: "merged_candidate",
            acceptance: "宿主合并并行候选并运行全量回归测试",
            merge_candidates: true,
            target_files: [],
          },
          {
            id: "review_verify",
            role: "Review",
            depends_on: ["coding_merge"],
            input: "merged_candidate",
            artifact: "review",
            acceptance: "审查合并后的 diff 与完整测试证据",
            preferred_engine: "claude_code",
          },
        ];
        setEditablePlan({
          ...res.plan,
          target_files: chosen,
          nodes: splitNodes,
        });
        setBannerError("");
        setBannerOk("已生成并行双模块 + 宿主汇聚 DAG 计划，可直接确认执行或继续微调节点。");
        return;
      }

      const codingEngine = preset === "claude_codex" ? "claude_code" : "codex";
      const reviewEngine = preset === "claude_codex" ? "codex" : "claude_code";
      const codingEffort: PlanNode["effort"] = preset === "deep_debug" ? "high" : undefined;
      const nextNodes = res.plan.nodes.map((node) => {
        if (node.role === "Coding" && !node.merge_candidates) {
          return { ...node, preferred_engine: codingEngine, effort: codingEffort };
        }
        if (node.role === "Review") {
          return { ...node, preferred_engine: reviewEngine };
        }
        return node;
      });
      setEditablePlan({ ...res.plan, nodes: nextNodes });
      setBannerError("");
      setBannerOk("已应用 Model × Harness 编排预设。");
    } catch (err) {
      if (scope !== projectScope.current) return;
      setBannerOk("");
      setBannerError(err instanceof Error ? err.message : String(err));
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
      await client.writeMemory({ ...draftItem, guard_spec });
      setMemoryDrafts((prev) => prev.filter((_, i) => i !== index));
      await refreshMemories();
      setBannerError("");
      setBannerOk("已确认写入统一记忆网关。");
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    }
  };

  const updatePlanNode = (index: number, patch: Partial<PlanNode>) => {
    setEditablePlan((prev) => {
      if (!prev) return prev;
      const nextNodes = prev.nodes.map((node, i) => (i === index ? { ...node, ...patch } : node));
      return { ...prev, nodes: nextNodes };
    });
  };

  const addPlanNode = () => {
    setEditablePlan((prev) => {
      if (!prev) return prev;
      const idx = prev.nodes.length + 1;
      return {
        ...prev,
        nodes: [
          ...prev.nodes,
          {
            id: `step_${idx}`,
            role: "Research",
            depends_on: prev.nodes.length > 0 ? [prev.nodes[prev.nodes.length - 1].id] : [],
            input: "findings",
            artifact: `artifact_${idx}`,
            acceptance: "完成本步骤分析或验证",
            target_files: [],
          },
        ],
      };
    });
  };

  const removePlanNode = (index: number) => {
    setEditablePlan((prev) => {
      if (!prev) return prev;
      return { ...prev, nodes: prev.nodes.filter((_, i) => i !== index) };
    });
  };

  const handleCreateTask = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!client || !selectedProjectId || !taskTitle.trim() || !taskGoal.trim()) return;
    try {
      const body: Record<string, unknown> = {
        project_id: selectedProjectId,
        submission_key: `ui-${Date.now()}-${Math.random().toString(16).slice(2, 8)}`,
        title: taskTitle.trim(),
        goal: taskGoal.trim(),
      };
      if (taskTemplate === "multi_step") {
        if (!editablePlan) {
          setBannerError("请先点击“生成可编辑计划”或选用上方编排预设，确认后再提交");
          return;
        }
        const validated = await client.validatePlan(editablePlan);
        setEditablePlan(validated.plan);
        body.custom_plan = {
          project_id: validated.plan.project_id,
          template: "multi_step",
          target_files: validated.plan.target_files,
          require_failing_baseline: requireFailingBaseline,
          nodes: validated.plan.nodes,
        };
      } else if (taskTemplate === "csv_blank_line") {
        body.plan_parameters = {
          project_id: selectedProjectId,
          template: "csv_blank_line",
          source_file: "csv_import.py",
          test: "unittest",
        };
      } else if (taskTemplate === "repo_change") {
        const targets = targetFilesInput.split(/[,\n]+/).map((s) => s.trim()).filter(Boolean);
        body.plan_parameters = {
          project_id: selectedProjectId,
          template: "repo_change",
          target_files: targets,
          require_failing_baseline: requireFailingBaseline,
        };
      }
      const created = await client.submitTask(body);
      setSelectedTaskId(created.id);
      if (taskTemplate === "multi_step") {
        setEditablePlan(null);
        setPlanRecalledMemories([]);
        setPlanGuardHints([]);
      }
      setBannerError("");
      setBannerOk(`任务 ${created.title} 已提交（${created.id.slice(0, 12)}）。`);
      await refreshAll();
    } catch (err) {
      setBannerOk("");
      setBannerError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleDecision = async (approval: ApprovalRecord, decision: "approve" | "reject" | "return") => {
    if (!client) return;
    try {
      await client.decideApproval(approval.task_id, approval.id, decision, approvalComment);
      setApprovalComment("");
      setBannerError("");
      setBannerOk(`审批决定已提交：${decision}`);
      await refreshAll();
    } catch (err) {
      setBannerOk("");
      setBannerError(err instanceof Error ? err.message : String(err));
    }
  };

  if (!connected) {
    return (
      <div className="auth-screen">
        <form className="auth-card" onSubmit={handleConnect}>
          <h1>Personal Agent 工作台</h1>
          <p className="muted">本地优先多 CLI 智能体控制台（127.0.0.1 回环认证）</p>
          {authError && <div className="error-banner">{authError}</div>}
          <div className="field">
            <label htmlFor="pa-token">会话令牌（PA_SESSION_TOKEN）</label>
            <input
              id="pa-token"
              type="password"
              placeholder="输入启动服务时生成的 PA_SESSION_TOKEN"
              value={tokenInput}
              onChange={(e) => setTokenInput(e.target.value)}
            />
          </div>
          <button className="btn primary" type="submit">
            连接本地服务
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
  const attentionTaskCount = tasks.filter((t) =>
    ["WAITING_APPROVAL", "BLOCKED"].includes(t.status),
  ).length;
  const globalAggregateExit = aggregateExitCode(tasks.map((t) => taskExitCode(t.status)));
  const railTasks = tasks.filter((t) => {
    if (railFilter === "active") return ["CREATED", "PLANNING", "READY", "RUNNING", "REVIEWING"].includes(t.status);
    if (railFilter === "attention") return ["WAITING_APPROVAL", "BLOCKED", "FAILED"].includes(t.status);
    return true;
  });
  const selectedProject = projects.find((p) => p.id === selectedProjectId) || null;

  return (
    <div className="shell">
      <header className="topbar">
        <div className="brand">
          <span>Personal Agent</span>
          <span className="badge SUCCEEDED">已连接</span>
          {capabilities && (
            <span className="muted mono">
              {capabilities.available_engines.join("+") || "模拟模式"}
            </span>
          )}
        </div>
        <nav className="nav-tabs" aria-label="工作台导航">
          <button className={`tab-btn ${tab === "chat" ? "active" : ""}`} onClick={() => setTab("chat")}>
            聊天中心
          </button>
          <button className={`tab-btn ${tab === "tasks" ? "active" : ""}`} onClick={() => setTab("tasks")}>
            任务与编排 ({tasks.length})
          </button>
          <button className={`tab-btn ${tab === "approvals" ? "active" : ""}`} onClick={() => setTab("approvals")}>
            审批中心 {pendingApprovals > 0 ? `(${pendingApprovals})` : ""}
          </button>
          <button className={`tab-btn ${tab === "settings" ? "active" : ""}`} onClick={() => setTab("settings")}>
            参数设置
          </button>
        </nav>
        <div className="row">
          <select
            aria-label="当前项目"
            value={selectedProjectId}
            onChange={(e) => selectProject(e.target.value)}
            style={{ width: 180 }}
          >
            <option value="">未选择项目</option>
            {projects.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
          <button className="btn" onClick={() => void refreshAll()}>
            刷新
          </button>
          <button
            className="btn"
            onClick={() => {
              sessionStorage.removeItem("pa_token");
              setToken("");
              setConnected(false);
            }}
          >
            退出
          </button>
        </div>
      </header>

      <div className="workspace-body">
        <aside className="jobs-rail" aria-label="实时任务侧边栏">
          <div className="rail-header">
            <h2>Live Jobs Rail</h2>
            <span className={`exit-pill exit-${globalAggregateExit}`}>
              exit {globalAggregateExit}
            </span>
          </div>
          <div className="rail-summary">
            <div className="rail-metric">
              <div className="num">{activeTaskCount}</div>
              <div className="lbl">运行中</div>
            </div>
            <div className="rail-metric">
              <div className="num">{attentionTaskCount}</div>
              <div className="lbl">需关注</div>
            </div>
            <div className="rail-metric">
              <div className="num">{pendingApprovals}</div>
              <div className="lbl">待审批</div>
            </div>
          </div>
          <div className="sub-tabs" style={{ width: "100%", justifyContent: "space-between" }}>
            <button
              className={`sub-tab ${railFilter === "all" ? "active" : ""}`}
              style={{ flex: 1 }}
              onClick={() => setRailFilter("all")}
            >
              全部
            </button>
            <button
              className={`sub-tab ${railFilter === "active" ? "active" : ""}`}
              style={{ flex: 1 }}
              onClick={() => setRailFilter("active")}
            >
              活跃
            </button>
            <button
              className={`sub-tab ${railFilter === "attention" ? "active" : ""}`}
              style={{ flex: 1 }}
              onClick={() => setRailFilter("attention")}
            >
              需关注
            </button>
          </div>
          {railTasks.length === 0 ? (
            <p className="muted" style={{ margin: "6px 2px" }}>当前筛选条件下无任务。</p>
          ) : (
            railTasks.slice(0, 30).map((t) => {
              const code = taskExitCode(t.status);
              const pendingApp = approvals.find((a) => a.task_id === t.id && a.decision === null);
              return (
                <div
                  key={t.id}
                  className={`rail-item ${t.id === selectedTaskId ? "selected" : ""}`}
                  onClick={() => {
                    setSelectedTaskId(t.id);
                    setTab("tasks");
                  }}
                >
                  <div className="row" style={{ justifyContent: "space-between", flexWrap: "nowrap" }}>
                    <div className="row" style={{ gap: 6, flexWrap: "nowrap", minWidth: 0 }}>
                      <span className={`pulse-dot ${dotClassForStatus(t.status)}`} />
                      <strong
                        style={{
                          fontSize: 12,
                          overflow: "hidden",
                          textOverflow: "ellipsis",
                          whiteSpace: "nowrap",
                        }}
                      >
                        {t.title}
                      </strong>
                    </div>
                    <span className={`exit-pill exit-${code}`}>exit {code}</span>
                  </div>
                  <div className="row" style={{ justifyContent: "space-between", marginTop: 4 }}>
                    <span className="muted mono" style={{ fontSize: 11 }}>
                      {t.status} · cp={t.checkpoint}
                    </span>
                    {pendingApp && (
                      <button
                        type="button"
                        className="btn sm ok"
                        onClick={(e) => {
                          e.stopPropagation();
                          setSelectedApprovalId(pendingApp.id);
                          setTab("approvals");
                        }}
                      >
                        去审批
                      </button>
                    )}
                  </div>
                </div>
              );
            })
          )}
        </aside>

        <main className="main-grid">
          {bannerError && <div className="error-banner">{bannerError}</div>}
          {bannerOk && <div className="ok-banner">{bannerOk}</div>}

          {tab === "chat" && (
            <div className="split">
              <section className="card">
                <h2>聊天中心（Chat Agent）</h2>
                {capabilities?.chat_model_configured === false && (
                  <div className="row">
                    <p className="muted">请先配置对话模型。</p>
                    <button type="button" className="btn" onClick={() => setTab("settings")}>配置对话模型</button>
                  </div>
                )}
                <div style={{ minHeight: 240, maxHeight: 380, overflowY: "auto", marginBottom: 12 }}>
                  {messages.length === 0 ? (
                    <p className="muted">输入问题进行日常问答，或切换到“任务草稿”模式生成可编辑任务单。</p>
                  ) : (
                    messages.map((m, idx) => (
                      <div key={idx} className="list-item" style={{ cursor: "default" }}>
                        <strong>{m.role === "user" ? "你" : "Chat Agent"}</strong>
                        <div style={{ marginTop: 4, whiteSpace: "pre-wrap" }}>{m.text}</div>
                      </div>
                    ))
                  )}
                </div>
                <form onSubmit={handleSendChat}>
                  <div className="row" style={{ marginBottom: 8 }}>
                    <label className="muted">模式：</label>
                    <select
                      value={chatMode}
                      onChange={(e) => setChatMode(e.target.value as "answer" | "task")}
                      style={{ width: 160 }}
                    >
                      <option value="answer">普通问答</option>
                      <option value="task" disabled={capabilities?.model_configured === false}>生成任务草稿</option>
                    </select>
                  </div>
                  <div className="row" style={{ marginBottom: 8 }}>
                    <input aria-label="当前聊天模型" placeholder="留空使用默认模型" list="chat-session-model-list"
                      maxLength={200} value={chatModelOverride} onChange={(e) => setChatModelOverride(e.target.value)} />
                    <datalist id="chat-session-model-list">
                      {chatModels.map((name) => <option key={name} value={name} />)}
                    </datalist>
                    <button className="btn" type="button" disabled={!client || chatModelsLoading || capabilities?.chat_model_configured === false}
                      onClick={async () => {
                        if (!client) return;
                        setChatModelsLoading(true);
                        try {
                          const config = await client.getChatModel();
                          setChatModels((await client.discoverChatModels(config.base_url)).models);
                          setBannerError("");
                        } catch (err) {
                          setBannerError(err instanceof Error ? err.message : String(err));
                        } finally {
                          setChatModelsLoading(false);
                        }
                      }}>获取模型列表</button>
                  </div>
                  <div className="row">
                    <input
                      placeholder="输入消息..."
                      value={chatInput}
                      onChange={(e) => setChatInput(e.target.value)}
                      style={{ flex: 1 }}
                    />
                    <button className="btn primary" type="submit" disabled={chatBusy}>
                      {chatBusy ? "发送中..." : "发送"}
                    </button>
                  </div>
                </form>

                {draft && (
                  <div className="card" style={{ marginTop: 14, background: "var(--panel-alt)" }}>
                    <h3>可编辑任务草稿</h3>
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
                    <div className="row">
                      <button className="btn primary" onClick={() => void handleSubmitDraft()}>
                        确认提交为任务
                      </button>
                      <button className="btn" onClick={() => setDraft(null)}>
                        取消草稿
                      </button>
                    </div>
                  </div>
                )}
              </section>

              <section className="card">
                <h2>统一记忆网关（偏好与项目记忆）</h2>
                <div className="row" style={{ marginBottom: 10 }}>
                  <select
                    aria-label="记忆作用域"
                    value={memScope}
                    onChange={(e) => setMemScope(e.target.value as "user" | "project")}
                    style={{ width: 130 }}
                  >
                    <option value="user">用户偏好</option>
                    <option value="project">项目记忆</option>
                  </select>
                  <input
                    placeholder="关键词检索（支持中文子串）"
                    value={memQuery}
                    onChange={(e) => setMemQuery(e.target.value)}
                    style={{ flex: 1 }}
                  />
                  <button className="btn" onClick={() => void refreshMemories()}>
                    搜索
                  </button>
                </div>

                <form onSubmit={handleSaveMemory} style={{ marginBottom: 12 }}>
                  <div className="row" style={{ marginBottom: 6 }}>
                    <input
                      placeholder="主题键（如 reply_language）"
                      value={prefKey}
                      onChange={(e) => setPrefKey(e.target.value)}
                      style={{ flex: 1 }}
                    />
                    <input
                      placeholder="标题"
                      value={prefTitle}
                      onChange={(e) => setPrefTitle(e.target.value)}
                      style={{ flex: 1 }}
                    />
                  </div>
                  <div className="row">
                    <input
                      placeholder={memScope === "user" ? "例如：以后用中文回复" : "输入已验证的项目结论"}
                      value={prefContent}
                      onChange={(e) => setPrefContent(e.target.value)}
                      style={{ flex: 1 }}
                    />
                    <button className="btn primary" type="submit">
                      保存/更新版本
                    </button>
                  </div>
                </form>

                <div>
                  {memories.length === 0 ? (
                    <p className="muted">当前作用域暂无活跃记忆记录。</p>
                  ) : (
                    memories.map((m) => (
                      <div key={m.id} className="list-item" style={{ cursor: "default" }}>
                        <div className="row" style={{ justifyContent: "space-between" }}>
                          <strong>
                            {m.title} <span className="badge active">v{m.version}</span>
                            {m.guard_spec && (
                              <span className="badge RUNNING" style={{ marginLeft: 6 }}>
                                宿主守卫
                              </span>
                            )}
                          </strong>
                          <button
                            className="btn danger sm"
                            onClick={async () => {
                              if (!client) return;
                              await client.archiveMemory(m.id);
                              await refreshMemories();
                            }}
                          >
                            归档
                          </button>
                        </div>
                        <div style={{ marginTop: 4 }}>{m.content}</div>
                        <div className="muted" style={{ marginTop: 4 }}>
                          key={m.memory_key} · {m.credibility} · source={m.source}
                        </div>
                      </div>
                    ))
                  )}
                </div>
              </section>
            </div>
          )}

          {tab === "tasks" && (
            <>
              <div className="stats-row">
                <div className="stat-box">
                  <div className="label">总任务数</div>
                  <div className="value">{tasks.length}</div>
                </div>
                <div className="stat-box">
                  <div className="label">运行中</div>
                  <div className="value">{activeTaskCount}</div>
                </div>
                <div className="stat-box">
                  <div className="label">待审批</div>
                  <div className="value">{tasks.filter((t) => t.status === "WAITING_APPROVAL").length}</div>
                </div>
                <div className="stat-box">
                  <div className="label">已完成</div>
                  <div className="value">{tasks.filter((t) => t.status === "SUCCEEDED").length}</div>
                </div>
                <div className="stat-box">
                  <div className="label">阻塞/失败</div>
                  <div className="value">
                    {tasks.filter((t) => ["BLOCKED", "FAILED"].includes(t.status)).length}
                  </div>
                </div>
              </div>

              <div className="split">
                <div>
                  <section className="card">
                    <div className="row" style={{ justifyContent: "space-between", marginBottom: 6 }}>
                      <h2 style={{ margin: 0 }}>
                        当前项目配置摘要{selectedProject ? `：${selectedProject.name}` : ""}
                      </h2>
                      <button className="btn sm" type="button" onClick={() => setTab("settings")}>
                        前往参数设置
                      </button>
                    </div>
                    {!selectedProjectId ? (
                      <p className="muted" style={{ margin: 0 }}>
                        尚未选择项目，请先在“参数设置”中登记本地 Git 项目。
                      </p>
                    ) : configMissing || !projectConfig ? (
                      <p className="muted" style={{ margin: 0 }}>
                        当前项目尚未配置基线与回归命令，点击右上角“前往参数设置”完成配置后即可使用多步骤与通用仓库模板。
                      </p>
                    ) : (
                      <div className="muted mono" style={{ lineHeight: 1.7 }}>
                        <div>
                          基线={projectConfig.base_ref} · 引擎偏好 Coding=
                          {projectConfig.coding_engine || "默认路由"} / Review=
                          {projectConfig.review_engine || "默认路由"}
                        </div>
                        <div>
                          测试={projectConfig.test_command.join(" ")} · 授权路径={projectConfig.allowed_paths.length} 个
                        </div>
                      </div>
                    )}
                  </section>

                  <section className="card">
                    <h2>创建任务与多 Agent 编排</h2>
                    <div className="muted" style={{ marginBottom: 6 }}>
                      Model × Harness 快速预设（点击生成对应拓扑与引擎画像）：
                    </div>
                    <div className="preset-grid">
                      <button
                        type="button"
                        className="preset-btn"
                        disabled={!presetAvailable("codex_claude")}
                        onClick={() => void applyOrchestrationPreset("codex_claude")}
                      >
                        <div className="title">Codex 编码 + Claude 审查</div>
                        <div className="desc">标准异构交叉验证组合</div>
                      </button>
                      <button
                        type="button"
                        className="preset-btn"
                        disabled={!presetAvailable("claude_codex")}
                        onClick={() => void applyOrchestrationPreset("claude_codex")}
                      >
                        <div className="title">Claude 实现 + Codex 审查</div>
                        <div className="desc">需要服务端支持 Codex CLI 审查</div>
                      </button>
                      <button
                        type="button"
                        className="preset-btn"
                        disabled={!presetAvailable("deep_debug")}
                        onClick={() => void applyOrchestrationPreset("deep_debug")}
                      >
                        <div className="title">深度排错 (High Effort)</div>
                        <div className="desc">Codex 高强度 + 要求失败基线</div>
                      </button>
                      <button
                        type="button"
                        className="preset-btn"
                        disabled={!presetAvailable("parallel_merge")}
                        onClick={() => void applyOrchestrationPreset("parallel_merge")}
                      >
                        <div className="title">并行双模块 + 宿主汇聚</div>
                        <div className="desc">双 Codex Coding 并发，Claude 审查汇聚结果</div>
                      </button>
                    </div>

                    <form onSubmit={handleCreateTask}>
                      <div className="field">
                        <label>任务标题</label>
                        <input value={taskTitle} onChange={(e) => setTaskTitle(e.target.value)} />
                      </div>
                      <div className="field">
                        <label>任务目标</label>
                        <textarea rows={2} value={taskGoal} onChange={(e) => setTaskGoal(e.target.value)} />
                      </div>
                      <div className="row" style={{ marginBottom: 8 }}>
                        <select
                          aria-label="任务模板"
                          value={taskTemplate}
                          onChange={(e) => {
                            setTaskTemplate(e.target.value as "multi_step" | "repo_change" | "csv_blank_line" | "none");
                            setEditablePlan(null);
                          }}
                          style={{ width: 215 }}
                        >
                          <option value="multi_step">多步骤 DAG 计划 (V1.2+)</option>
                          <option value="repo_change">通用本地仓库开发 (repo_change)</option>
                          <option value="csv_blank_line">CSV 验收模板 (csv_blank_line)</option>
                          <option value="none">轻量模拟步骤</option>
                        </select>
                        {(taskTemplate === "repo_change" || taskTemplate === "multi_step") && (
                          <input
                            placeholder="目标修改文件（逗号分隔，留空则自动匹配白名单）"
                            value={targetFilesInput}
                            onChange={(e) => setTargetFilesInput(e.target.value)}
                            style={{ flex: 1 }}
                          />
                        )}
                      </div>

                      <div className="row" style={{ marginBottom: 10, justifyContent: "space-between" }}>
                        <div className="row">
                          {(taskTemplate === "multi_step" || taskTemplate === "repo_change") && (
                            <label className="check-row">
                              <input
                                type="checkbox"
                                checked={requireFailingBaseline}
                                onChange={(e) => setRequireFailingBaseline(e.target.checked)}
                              />
                              要求基线测试先失败
                            </label>
                          )}
                          {taskTemplate === "multi_step" && (
                            <label
                              className="check-row"
                              title={capabilities?.model_configured ? "调用 Main Responses API 生成初始计划" : "未配置宿主 Responses 模型"}
                            >
                              <input
                                type="checkbox"
                                disabled={!capabilities?.model_configured}
                                checked={Boolean(capabilities?.model_configured) && useModelForPlan}
                                onChange={(e) => setUseModelForPlan(e.target.checked)}
                              />
                              由模型生成计划
                            </label>
                          )}
                        </div>
                        <div className="row">
                          {taskTemplate === "multi_step" && (
                            <button
                              className="btn"
                              type="button"
                              disabled={!selectedProjectId}
                              onClick={() => void handleGeneratePlan()}
                            >
                              生成可编辑计划
                            </button>
                          )}
                          <button className="btn primary" type="submit" disabled={!selectedProjectId}>
                            {taskTemplate === "multi_step" ? "确认并按依赖执行" : "提交任务"}
                          </button>
                        </div>
                      </div>

                      {taskTemplate === "multi_step" && editablePlan && (
                        <div className="card" style={{ marginTop: 10, background: "var(--panel-alt)" }}>
                          {(planRecalledMemories.length > 0 || planGuardHints.length > 0) && (
                            <div className="list-item" style={{ cursor: "default", marginBottom: 10 }}>
                              {planRecalledMemories.length > 0 && (
                                <div style={{ marginBottom: planGuardHints.length > 0 ? 6 : 0 }}>
                                  <strong>自动唤起项目经验（V1.3）：</strong>
                                  {planRecalledMemories.map((mem) => (
                                    <div key={mem.id} className="muted" style={{ marginTop: 2 }}>
                                      · {mem.title} (v{mem.version}, source={mem.source})：{mem.content}
                                    </div>
                                  ))}
                                </div>
                              )}
                              {planGuardHints.length > 0 && (
                                <div>
                                  <strong>命中宿主规则提示：</strong>
                                  {planGuardHints.map((hint) => (
                                    <div key={hint.memory_id} className="muted" style={{ marginTop: 2 }}>
                                      · {hint.title}：{hint.message}
                                    </div>
                                  ))}
                                </div>
                              )}
                            </div>
                          )}
                          <div className="row" style={{ justifyContent: "space-between", marginBottom: 8 }}>
                            <strong>可编辑多步骤计划（共 {editablePlan.nodes.length} 步）</strong>
                            <button className="btn sm" type="button" onClick={addPlanNode}>
                              + 添加步骤
                            </button>
                          </div>
                          {editablePlan.nodes.map((node, idx) => (
                            <div key={idx} className="list-item" style={{ cursor: "default", marginBottom: 8 }}>
                              <div className="row" style={{ marginBottom: 6 }}>
                                <input
                                  value={node.id}
                                  onChange={(e) => updatePlanNode(idx, { id: e.target.value })}
                                  placeholder="节点 ID"
                                  style={{ width: 145 }}
                                />
                                <select
                                  value={node.role}
                                  onChange={(e) =>
                                    updatePlanNode(idx, {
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
                                <input
                                  value={node.depends_on.join(", ")}
                                  onChange={(e) =>
                                    updatePlanNode(idx, {
                                      depends_on: e.target.value
                                        .split(",")
                                        .map((s) => s.trim())
                                        .filter(Boolean),
                                    })
                                  }
                                  placeholder="依赖节点 ID（逗号分隔）"
                                  style={{ flex: 1 }}
                                />
                                <button className="btn danger sm" type="button" onClick={() => removePlanNode(idx)}>
                                  删除
                                </button>
                              </div>
                              <div className="row" style={{ marginBottom: 6 }}>
                                <select
                                  aria-label="节点引擎"
                                  disabled={node.merge_candidates || node.role === "Research"}
                                  value={node.preferred_engine || ""}
                                  onChange={(e) =>
                                    updatePlanNode(idx, {
                                      preferred_engine: e.target.value ? e.target.value : undefined,
                                    })
                                  }
                                  style={{ width: 140 }}
                                >
                                  <option value="">默认路由</option>
                                  {(node.role === "Coding" ? codingEngines : node.role === "Review" ? reviewEngines : []).map((eng) => (
                                    <option key={eng} value={eng}>
                                      {eng}
                                    </option>
                                  ))}
                                </select>
                                <select
                                  aria-label="推理强度提示（仅 Coding）"
                                  disabled={node.role !== "Coding" || node.merge_candidates}
                                  title="仅作为 Coding 提示，不改变模型的推理参数"
                                  value={node.effort || ""}
                                  onChange={(e) =>
                                    updatePlanNode(idx, {
                                      effort: e.target.value
                                        ? (e.target.value as "low" | "medium" | "high")
                                        : undefined,
                                    })
                                  }
                                  style={{ width: 120 }}
                                >
                                  <option value="">默认提示</option>
                                  <option value="low">low</option>
                                  <option value="medium">medium</option>
                                  <option value="high">high</option>
                                </select>
                                <input
                                  value={node.acceptance}
                                  onChange={(e) => updatePlanNode(idx, { acceptance: e.target.value })}
                                  placeholder="验收标准"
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
                                        updatePlanNode(
                                          idx,
                                          e.target.checked
                                            ? {
                                                merge_candidates: true,
                                                target_files: [],
                                                preferred_engine: undefined,
                                                effort: undefined,
                                              }
                                            : { merge_candidates: undefined },
                                        )
                                      }
                                    />
                                    汇聚上游 Coding 候选
                                  </label>
                                  {!node.merge_candidates && (
                                    <input
                                      key={node.id + (node.target_files || []).join(",")}
                                      aria-label="节点目标文件"
                                      placeholder="节点目标文件（逗号分隔）"
                                      defaultValue={(node.target_files || []).join(", ")}
                                      style={{ flex: 1 }}
                                      onBlur={(e) =>
                                        updatePlanNode(idx, {
                                          target_files: e.target.value
                                            .split(",")
                                            .map((path) => path.trim())
                                            .filter(Boolean),
                                        })
                                      }
                                    />
                                  )}
                                </div>
                              )}
                            </div>
                          ))}
                        </div>
                      )}
                    </form>
                  </section>

                  <section className="card">
                    <div className="row" style={{ justifyContent: "space-between", marginBottom: 8 }}>
                      <h2 style={{ margin: 0 }}>任务队列</h2>
                      <select
                        aria-label="按项目筛选任务"
                        value={taskProjectId}
                        style={{ width: 165 }}
                        onChange={(e) => {
                          setProjectTasks([]);
                          setTaskProjectId(e.target.value);
                        }}
                      >
                        <option value="">全部项目</option>
                        {projects.map((project) => (
                          <option key={project.id} value={project.id}>
                            {project.name}
                          </option>
                        ))}
                      </select>
                    </div>
                    {visibleTasks.length === 0 ? (
                      <p className="muted">暂无任务。</p>
                    ) : (
                      visibleTasks.map((t) => {
                        const code = taskExitCode(t.status);
                        return (
                          <div
                            key={t.id}
                            className={`list-item ${t.id === selectedTaskId ? "selected" : ""}`}
                            onClick={() => setSelectedTaskId(t.id)}
                          >
                            <div className="row" style={{ justifyContent: "space-between" }}>
                              <strong>{t.title}</strong>
                              <div className="row" style={{ gap: 6 }}>
                                <span className={`exit-pill exit-${code}`}>exit {code}</span>
                                <span className={`badge ${t.status}`}>{t.status}</span>
                              </div>
                            </div>
                            <div className="muted" style={{ marginTop: 4 }}>
                              ID: {t.id.slice(0, 12)} · checkpoint={t.checkpoint} · v{t.version}
                              {t.blocked_reason ? ` · 阻塞: ${t.blocked_reason}` : ""}
                            </div>
                          </div>
                        );
                      })
                    )}
                  </section>
                </div>

                <section className="card">
                  <div className="row" style={{ justifyContent: "space-between", marginBottom: 10 }}>
                    <h2 style={{ margin: 0 }}>执行视图与 DAG 管线</h2>
                    <div className="row" style={{ gap: 6 }}>
                      <div className="sub-tabs" role="tablist" aria-label="详情视图模式">
                        <button
                          type="button"
                          className={`sub-tab ${detailView === "observe" ? "active" : ""}`}
                          onClick={() => setDetailView("observe")}
                        >
                          Observe 摘要
                        </button>
                        <button
                          type="button"
                          className={`sub-tab ${detailView === "sse" ? "active" : ""}`}
                          onClick={() => setDetailView("sse")}
                        >
                          SSE 事件流
                        </button>
                        <button
                          type="button"
                          className={`sub-tab ${detailView === "summary" ? "active" : ""}`}
                          onClick={() => setDetailView("summary")}
                        >
                          任务报告
                        </button>
                      </div>
                      <span className="badge">SSE: {sseStatus}</span>
                    </div>
                  </div>
                  {selectedTask ? (
                    <>
                      <div className="row" style={{ marginBottom: 12, justifyContent: "space-between" }}>
                        <div className="row" style={{ gap: 6 }}>
                          <span className={`badge ${selectedTask.status}`}>{selectedTask.status}</span>
                          <span className={`exit-pill exit-${taskExitCode(selectedTask.status)}`}>
                            exit {taskExitCode(selectedTask.status)}
                          </span>
                        </div>
                        <div className="row">
                          <button
                            className="btn sm"
                            onClick={async () => {
                              if (!client) return;
                              await client.controlTask(selectedTask.id, "pause");
                              await refreshAll();
                            }}
                          >
                            暂停
                          </button>
                          <button
                            className="btn sm"
                            onClick={async () => {
                              if (!client) return;
                              await client.controlTask(selectedTask.id, "resume");
                              await refreshAll();
                            }}
                          >
                            继续
                          </button>
                          <button
                            className="btn danger sm"
                            onClick={async () => {
                              if (!client) return;
                              await client.controlTask(selectedTask.id, "cancel");
                              await refreshAll();
                            }}
                          >
                            取消
                          </button>
                        </div>
                      </div>

                      {detailView !== "sse" && detailError && <div className="error-banner">{detailError}</div>}

                      {nodesInView && nodesInView.length > 0 && (
                        <div className="dag-pipeline" aria-label="DAG 节点状态">
                          {nodesInView.map((node) => (
                            <div key={node.node_id} className={`dag-node-card ${node.status}`}>
                              <div className="row" style={{ justifyContent: "space-between" }}>
                                <strong className="mono" style={{ fontSize: 12 }}>
                                  #{node.position + 1} {node.node_id}
                                </strong>
                                <span className={`badge ${node.status}`}>{node.status}</span>
                              </div>
                              <div className="muted" style={{ marginTop: 4 }}>
                                角色={node.role}
                                {node.attempt_id ? ` · attempt=${node.attempt_id.slice(0, 8)}` : ""}
                              </div>
                              {node.artifact_attempt_id && (
                                <div className="muted mono" style={{ fontSize: 11 }}>
                                  artifact={node.artifact_attempt_id.slice(0, 8)}
                                </div>
                              )}
                            </div>
                          ))}
                        </div>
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
                              {taskObserve.blocked_reason && (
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

                      {detailView === "sse" && (
                        <div className="timeline" style={{ marginBottom: 12 }}>
                          {taskEvents.length === 0 ? (
                            <p className="muted">暂无事件记录。</p>
                          ) : (
                            taskEvents.map((ev) => (
                              <div key={ev.sequence} className="timeline-row">
                                <strong>#{ev.sequence}</strong> [{ev.kind}]{" "}
                                <span className="muted">{JSON.stringify(ev.payload)}</span>
                              </div>
                            ))
                          )}
                        </div>
                      )}

                      {detailView === "summary" && !taskSummary && !detailError && (
                        <p className="muted">正在读取任务报告…</p>
                      )}
                      {detailView === "summary" && taskSummary && (
                        <div className="card" style={{ marginBottom: 0, background: "var(--panel-alt)" }}>
                          <h3 style={{ marginTop: 0 }}>开发报告摘要</h3>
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
                                提取经验/规则草稿 (V1.3)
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
                                    <fieldset>
                                      <legend>交付规则</legend>
                                      {([
                                        ["when_path_matches", "触发路径模式"],
                                        ["when_diff_contains", "触发 diff 关键词"],
                                        ["require_test_log_contains", "必需的测试日志关键词"],
                                        ["require_diff_path_matches", "必需变更的路径模式"],
                                      ] as const).map(([field, label]) => (
                                        <label key={field}>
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
                                      <label className="check-row" style={{ flexDirection: "row", color: "var(--text)" }}>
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
                                      <label>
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
                  ) : (
                    <p className="muted">选择左侧实时侧边栏或队列中的任务查看 DAG 管线与 Observe 摘要。</p>
                  )}
                </section>
              </div>
            </>
          )}

          {tab === "approvals" && (
            <ApprovalPanel approvals={approvals} selectedApprovalId={selectedApprovalId}
              selectedApproval={selectedApproval} approvalRow={approvalRow} approvalError={approvalError}
              approvalComment={approvalComment} setApprovalComment={setApprovalComment}
              setSelectedApprovalId={setSelectedApprovalId} handleDecision={handleDecision} />
          )}

          {tab === "settings" && (
            <div className="settings-grid">
              <section className="card">
                <h2>项目执行参数配置（{selectedProject ? selectedProject.name : "未选择项目"}）</h2>
                {selectedProjectId && configMissing && (
                  <div className="muted" style={{ marginBottom: 10 }}>
                    当前项目尚未保存执行配置，请填写以下参数并保存。
                  </div>
                )}
                {selectedProjectId && !configReady && (
                  <p className="muted">等待当前项目的配置加载完成。</p>
                )}
                <form onSubmit={handleSaveProjectConfig}>
                  <fieldset disabled={!configReady} style={{ border: 0, padding: 0, margin: 0, minWidth: 0 }}>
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
                  <div className="row" style={{ marginBottom: 10 }}>
                    <div className="field" style={{ flex: 1, marginBottom: 0 }}>
                      <label>项目默认 Coding 引擎</label>
                      <select
                        aria-label="项目默认 Coding 引擎"
                        value={cfgCodingEngine}
                        onChange={(e) => setCfgCodingEngine(e.target.value)}
                      >
                        <option value="">默认路由（跟随全局）</option>
                        {cfgCodingEngine && !codingEngines.includes(cfgCodingEngine) && (
                          <option value={cfgCodingEngine} disabled>{cfgCodingEngine}（不在当前路由中）</option>
                        )}
                        {codingEngines.map((eng) => (
                          <option key={eng} value={eng}>
                            {eng}
                          </option>
                        ))}
                      </select>
                    </div>
                    <div className="field" style={{ flex: 1, marginBottom: 0 }}>
                      <label>项目默认 Review 引擎</label>
                      <select
                        aria-label="项目默认 Review 引擎"
                        value={cfgReviewEngine}
                        onChange={(e) => setCfgReviewEngine(e.target.value)}
                      >
                        <option value="">默认路由（异构优先）</option>
                        {cfgReviewEngine && !reviewEngines.includes(cfgReviewEngine) && (
                          <option value={cfgReviewEngine} disabled>{cfgReviewEngine}（不在当前路由中）</option>
                        )}
                        {reviewEngines.map((eng) => (
                          <option key={eng} value={eng}>
                            {eng}
                          </option>
                        ))}
                      </select>
                    </div>
                  </div>
                  <div className="field">
                    <label>授权相对路径白名单（allowed_paths，逗号或换行分隔）</label>
                    <textarea
                      rows={3}
                      placeholder="如 src/app.py, tests/test_app.py"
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
                      分支 {projStructure.branch} ({projStructure.commit.slice(0, 12)}) · 共 {projStructure.file_count} 个受控文件（点击文件加入白名单）：
                    </div>
                    <div className="chip-list">
                      {projStructure.files.slice(0, 24).map((f) => (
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

              <div>
                {client && <ChatModelSettings client={client} onChanged={() => {
                  setChatModelOverride("");
                  setChatModels([]);
                  void refreshAll();
                }} />}
                <section className="card">
                  <h2>注册本地 Git 项目</h2>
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

                <section className="card">
                  <h2>工作台与默认编排参数（本地持久化）</h2>
                  <div className="field">
                    <label>默认 Observe 有界字节预算（max_bytes）</label>
                    <select
                      aria-label="默认 Observe 有界字节预算"
                      value={observeMaxBytes}
                      onChange={(e) => setObserveMaxBytes(Number(e.target.value))}
                    >
                      <option value={512}>512 Bytes（极简状态）</option>
                      <option value={2048}>2048 Bytes（紧凑摘录）</option>
                      <option value={8192}>8192 Bytes（8 KiB Cospan 标准）</option>
                      <option value={32768}>32768 Bytes（32 KiB 扩展细节）</option>
                    </select>
                  </div>
                  <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                    <label className="check-row">
                      <input
                        type="checkbox"
                        checked={defaultRequireFailingBaseline}
                        onChange={(e) => setDefaultRequireFailingBaseline(e.target.checked)}
                      />
                      新建任务默认要求基线测试失败（Bug 修复推荐）
                    </label>
                    <label className="check-row">
                      <input
                        type="checkbox"
                        disabled={!capabilities?.model_configured}
                        checked={Boolean(capabilities?.model_configured) && defaultUseModelPlan}
                        onChange={(e) => setDefaultUseModelPlan(e.target.checked)}
                      />
                      生成多步骤计划默认启用宿主模型（{capabilities?.model_configured ? "已配置" : "未配置 Responses 模型"}）
                    </label>
                  </div>
                </section>

                <section className="card">
                  <h2>服务端运行态能力只读视图</h2>
                  {capabilities ? (
                    <div className="muted mono" style={{ lineHeight: 1.8 }}>
                      <div>WSL2 Worker：{capabilities.worker_configured ? "已接入" : "未配置（模拟模式）"}</div>
                      <div>已配置的 Coding CLI：{codingEngines.join(" → ") || "无"}</div>
                      <div>已配置的 Review CLI：{reviewEngines.join(" → ") || "无"}（异构审查={String(capabilities.require_cross_engine_review)}）</div>
                      <div>审查退回上限：{capabilities.review_limit} 轮</div>
                      <div>对话模型：{capabilities.chat_model_configured ? "已配置" : "未配置"} · 宿主 Main 模型：{capabilities.model_configured ? "已配置" : "未配置"}</div>
                      <div>MCP 独立令牌：{capabilities.mcp_enabled ? "已启用" : "未启用"}</div>
                      <div>云端记忆（AISoulKeeper）：{capabilities.cloud_memory_configured ? "已配置" : "未配置"}</div>
                    </div>
                  ) : (
                    <p className="muted">正在读取服务端能力配置...</p>
                  )}
                </section>
              </div>
            </div>
          )}
        </main>
      </div>
    </div>
  );
}
