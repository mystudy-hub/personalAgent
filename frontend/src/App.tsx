import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ApiClient,
  ApprovalRecord,
  CustomPlan,
  GuardHint,
  MemoryDraft,
  MemoryRecord,
  PlanNode,
  Project,
  ProjectStructure,
  TaskEvent,
  TaskRecord,
  TaskSummary,
} from "./api";

type TabKey = "chat" | "tasks" | "approvals";

interface ChatMessage {
  role: "user" | "assistant";
  text: string;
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

export default function App() {
  const [token, setToken] = useState<string>(() => sessionStorage.getItem("pa_token") || "");
  const [tokenInput, setTokenInput] = useState<string>(token);
  const [connected, setConnected] = useState(false);
  const [authError, setAuthError] = useState("");
  const [tab, setTab] = useState<TabKey>("chat");
  const [bannerError, setBannerError] = useState("");

  const [projects, setProjects] = useState<Project[]>([]);
  const [selectedProjectId, setSelectedProjectId] = useState("");
  const [tasks, setTasks] = useState<TaskRecord[]>([]);
  const [taskProjectId, setTaskProjectId] = useState("");
  const [projectTasks, setProjectTasks] = useState<TaskRecord[]>([]);
  const visibleTasks = taskProjectId ? projectTasks : tasks;
  const [approvals, setApprovals] = useState<ApprovalRecord[]>([]);
  const [memories, setMemories] = useState<MemoryRecord[]>([]);

  // Chat state
  const [chatMode, setChatMode] = useState<"answer" | "task">("answer");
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

  // Task & V1.1 Project Config state
  const [projName, setProjName] = useState("");
  const [projPath, setProjPath] = useState("");
  const [cfgBaseRef, setCfgBaseRef] = useState("refs/heads/main");
  const [cfgTestCmd, setCfgTestCmd] = useState("python3 -B -m unittest -v");
  const [cfgAllowedPaths, setCfgAllowedPaths] = useState("");
  const [projStructure, setProjStructure] = useState<ProjectStructure | null>(null);
  const [taskTemplate, setTaskTemplate] = useState<"multi_step" | "repo_change" | "csv_blank_line" | "none">("multi_step");
  const [targetFilesInput, setTargetFilesInput] = useState("");
  const [taskTitle, setTaskTitle] = useState("通用代码修改任务");
  const [taskGoal, setTaskGoal] = useState("根据目标修改授权文件并运行项目回归测试");
  const [editablePlan, setEditablePlan] = useState<CustomPlan | null>(null);
  const [planRecalledMemories, setPlanRecalledMemories] = useState<MemoryRecord[]>([]);
  const [planGuardHints, setPlanGuardHints] = useState<GuardHint[]>([]);
  const [selectedTaskId, setSelectedTaskId] = useState("");
  const [taskSummary, setTaskSummary] = useState<TaskSummary | null>(null);
  const [memoryDrafts, setMemoryDrafts] = useState<MemoryDraft[]>([]);
  const [taskEvents, setTaskEvents] = useState<TaskEvent[]>([]);
  const [sseStatus, setSseStatus] = useState("idle");
  const sseUnsub = useRef<(() => void) | null>(null);

  // Approval state
  const [selectedApprovalId, setSelectedApprovalId] = useState("");
  const [approvalComment, setApprovalComment] = useState("");

  const client = useMemo(() => (token ? new ApiClient(token) : null), [token]);

  const refreshAll = useCallback(async () => {
    if (!client) return;
    try {
      const [projs, tks, apps] = await Promise.all([
        client.listProjects(),
        client.listTasks(),
        client.listApprovals(),
      ]);
      setProjects(projs);
      setTasks(tks);
      setApprovals(apps);
      if (projs.length > 0 && !selectedProjectId) {
        setSelectedProjectId(projs[0].id);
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
  }, [client, selectedProjectId, selectedTaskId, selectedApprovalId]);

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

  // Subscribe to SSE stream for selected task with automatic Last-Event-ID resume
  useEffect(() => {
    sseUnsub.current?.();
    sseUnsub.current = null;
    if (!connected || !client || !selectedTaskId) {
      setTaskEvents([]);
      setSseStatus("idle");
      return;
    }
    setTaskEvents([]);
    setMemoryDrafts([]);
    void client.getTaskSummary(selectedTaskId).then(setTaskSummary).catch(() => setTaskSummary(null));
    const unsub = client.subscribeTaskEvents(
      selectedTaskId,
      0,
      (ev) => {
        setTaskEvents((prev) => (prev.some((x) => x.sequence === ev.sequence) ? prev : [...prev, ev]));
        void client.getTaskSummary(selectedTaskId).then(setTaskSummary).catch(() => {});
        void refreshAll();
      },
      setSseStatus,
    );
    sseUnsub.current = unsub;
    return () => unsub();
  }, [connected, client, selectedTaskId, refreshAll]);

  const handleSendChat = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!client || !chatInput.trim()) return;
    const msg = chatInput.trim();
    setMessages((prev) => [...prev, { role: "user", text: msg }]);
    setChatInput("");
    setChatBusy(true);
    setBannerError("");
    try {
      const res = await client.chat(msg, chatMode, chatMode === "task" ? selectedProjectId : undefined);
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
      setSelectedProjectId(p.id);
      await refreshAll();
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleSaveProjectConfig = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!client || !selectedProjectId) return;
    try {
      const cmd = cfgTestCmd.trim().split(/\s+/).filter(Boolean);
      const paths = cfgAllowedPaths.split(/[,\n]+/).map((s) => s.trim()).filter(Boolean);
      await client.setProjectConfig(selectedProjectId, {
        base_ref: cfgBaseRef.trim() || "refs/heads/main",
        test_command: cmd,
        allowed_paths: paths,
      });
      setBannerError("");
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleInspectStructure = async () => {
    if (!client || !selectedProjectId) return;
    try {
      const info = await client.getProjectStructure(selectedProjectId);
      setProjStructure(info);
      if (!cfgAllowedPaths.trim() && info.files.length > 0) {
        setCfgAllowedPaths(info.files.slice(0, 20).join(", "));
      }
      setBannerError("");
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleGeneratePlan = async () => {
    if (!client || !selectedProjectId || !taskTitle.trim() || !taskGoal.trim()) return;
    try {
      const targets = targetFilesInput.split(/[,\n]+/).map((s) => s.trim()).filter(Boolean);
      const res = await client.generatePlan({
        project_id: selectedProjectId,
        title: taskTitle.trim(),
        goal: taskGoal.trim(),
        target_files: targets.length > 0 ? targets : null,
      });
      setEditablePlan(res.plan);
      setPlanRecalledMemories(res.recalled_memories || []);
      setPlanGuardHints(res.guard_hints || []);
      setBannerError("");
    } catch (err) {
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
          setBannerError("请先点击“生成可编辑计划”，确认或编辑步骤后再提交");
          return;
        }
        const validated = await client.validatePlan(editablePlan);
        setEditablePlan(validated.plan);
        body.custom_plan = {
          project_id: validated.plan.project_id,
          template: "multi_step",
          target_files: validated.plan.target_files,
          require_failing_baseline: validated.plan.require_failing_baseline,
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
        };
      }
      const created = await client.submitTask(body);
      setSelectedTaskId(created.id);
      if (taskTemplate === "multi_step") {
        setEditablePlan(null);
        setPlanRecalledMemories([]);
        setPlanGuardHints([]);
      }
      await refreshAll();
    } catch (err) {
      setBannerError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleDecision = async (approval: ApprovalRecord, decision: "approve" | "reject" | "return") => {
    if (!client) return;
    try {
      await client.decideApproval(approval.task_id, approval.id, decision, approvalComment);
      setApprovalComment("");
      await refreshAll();
    } catch (err) {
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

  const selectedTask = visibleTasks.find((t) => t.id === selectedTaskId) || null;
  const selectedApproval = approvals.find((a) => a.id === selectedApprovalId) || null;
  const pendingApprovals = approvals.filter((a) => a.decision === null).length;

  return (
    <div className="shell">
      <header className="topbar">
        <div className="brand">
          <span>Personal Agent</span>
          <span className="badge SUCCEEDED">已连接</span>
        </div>
        <nav className="nav-tabs" aria-label="工作台导航">
          <button className={`tab-btn ${tab === "chat" ? "active" : ""}`} onClick={() => setTab("chat")}>
            聊天中心
          </button>
          <button className={`tab-btn ${tab === "tasks" ? "active" : ""}`} onClick={() => setTab("tasks")}>
            任务中心 ({tasks.length})
          </button>
          <button className={`tab-btn ${tab === "approvals" ? "active" : ""}`} onClick={() => setTab("approvals")}>
            审批中心 {pendingApprovals > 0 ? `(${pendingApprovals})` : ""}
          </button>
        </nav>
        <div className="row">
          <select
            aria-label="当前项目"
            value={selectedProjectId}
            onChange={(e) => setSelectedProjectId(e.target.value)}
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

      <main className="main-grid">
        {bannerError && <div className="error-banner">{bannerError}</div>}

        {tab === "chat" && (
          <div className="split">
            <section className="card">
              <h2>聊天中心（Chat Agent）</h2>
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
                    <option value="task">生成任务草稿</option>
                  </select>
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
                          className="btn danger"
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
                <div className="value">
                  {tasks.filter((t) => ["RUNNING", "PLANNING", "REVIEWING"].includes(t.status)).length}
                </div>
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
                  <h2>注册本地 Git 项目</h2>
                  <form className="row" onSubmit={handleRegisterProject}>
                    <input
                      placeholder="项目名"
                      value={projName}
                      onChange={(e) => setProjName(e.target.value)}
                      style={{ width: 140 }}
                    />
                    <input
                      placeholder="本地 Git 仓库绝对路径（如 D:\pa-csv-fixture）"
                      value={projPath}
                      onChange={(e) => setProjPath(e.target.value)}
                      style={{ flex: 1 }}
                    />
                    <button className="btn primary" type="submit">
                      登记项目
                    </button>
                  </form>
                </section>

                <section className="card">
                  <div className="row" style={{ justifyContent: "space-between", marginBottom: 8 }}>
                    <h2 style={{ margin: 0 }}>项目执行配置与结构扫描（V1.1）</h2>
                    <button className="btn" type="button" disabled={!selectedProjectId} onClick={() => void handleInspectStructure()}>
                      扫描项目结构
                    </button>
                  </div>
                  <form onSubmit={handleSaveProjectConfig}>
                    <div className="row" style={{ marginBottom: 8 }}>
                      <input
                        placeholder="基线分支 (如 refs/heads/main)"
                        value={cfgBaseRef}
                        onChange={(e) => setCfgBaseRef(e.target.value)}
                        style={{ width: 190 }}
                      />
                      <input
                        placeholder="回归测试命令 (如 python3 -B -m unittest -v)"
                        value={cfgTestCmd}
                        onChange={(e) => setCfgTestCmd(e.target.value)}
                        style={{ flex: 1 }}
                      />
                    </div>
                    <div className="row">
                      <input
                        placeholder="授权相对路径白名单（逗号分隔，如 src/app.py, tests/test_app.py）"
                        value={cfgAllowedPaths}
                        onChange={(e) => setCfgAllowedPaths(e.target.value)}
                        style={{ flex: 1 }}
                      />
                      <button className="btn primary" type="submit" disabled={!selectedProjectId}>
                        保存配置
                      </button>
                    </div>
                  </form>
                  {projStructure && (
                    <div className="muted" style={{ marginTop: 8 }}>
                      分支 {projStructure.branch} ({projStructure.commit.slice(0, 12)}) · 共 {projStructure.file_count} 个受控文件 ·{" "}
                      {Object.entries(projStructure.extensions).map(([k, v]) => `${k}:${v}`).join(" / ")}
                    </div>
                  )}
                </section>

                <section className="card">
                  <h2>创建任务</h2>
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
                        style={{ width: 220 }}
                      >
                        <option value="multi_step">多步骤 DAG 计划 (V1.2)</option>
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
                          <button className="btn" type="button" onClick={addPlanNode}>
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
                                style={{ width: 150 }}
                              />
                              <select
                                value={node.role}
                                onChange={(e) =>
                                  updatePlanNode(idx, { role: e.target.value as PlanNode["role"], merge_candidates: undefined })
                                }
                                style={{ width: 110 }}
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
                              <button className="btn danger" type="button" onClick={() => removePlanNode(idx)}>
                                删除
                              </button>
                            </div>
                            <div className="row" style={{ marginBottom: 6 }}>
                              <select
                                aria-label="节点引擎"
                                disabled={node.merge_candidates}
                                value={node.preferred_engine || ""}
                                onChange={(e) =>
                                  updatePlanNode(idx, {
                                    preferred_engine: e.target.value ? e.target.value : undefined,
                                  })
                                }
                                style={{ width: 140 }}
                              >
                                <option value="">默认路由</option>
                                <option value="codex">codex</option>
                                <option value="claude_code">claude_code</option>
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
                                <label>
                                  <input
                                    type="checkbox"
                                    checked={node.merge_candidates ?? false}
                                    onChange={(e) => updatePlanNode(idx, e.target.checked
                                      ? { merge_candidates: true, target_files: [], preferred_engine: undefined, effort: undefined }
                                      : { merge_candidates: undefined })}
                                  />
                                  汇聚上游 Coding 候选
                                </label>
                                {!node.merge_candidates && (
                                  <input
                                    key={node.id + (node.target_files || []).join(",")}
                                    aria-label="节点目标文件"
                                    placeholder="节点目标文件（逗号分隔）"
                                    defaultValue={(node.target_files || []).join(", ")}
                                    onBlur={(e) => updatePlanNode(idx, {
                                      target_files: e.target.value.split(",").map((path) => path.trim()).filter(Boolean),
                                    })}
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
                  <h2>任务列表</h2>
                  <select aria-label="按项目筛选任务" value={taskProjectId} onChange={(e) => {
                    setProjectTasks([]);
                    setTaskProjectId(e.target.value);
                  }}>
                    <option value="">全部项目</option>
                    {projects.map((project) => <option key={project.id} value={project.id}>{project.name}</option>)}
                  </select>
                  {visibleTasks.length === 0 ? (
                    <p className="muted">暂无任务。</p>
                  ) : (
                    visibleTasks.map((t) => (
                      <div
                        key={t.id}
                        className={`list-item ${t.id === selectedTaskId ? "selected" : ""}`}
                        onClick={() => setSelectedTaskId(t.id)}
                      >
                        <div className="row" style={{ justifyContent: "space-between" }}>
                          <strong>{t.title}</strong>
                          <span className={`badge ${t.status}`}>{t.status}</span>
                        </div>
                        <div className="muted" style={{ marginTop: 4 }}>
                          ID: {t.id.slice(0, 12)} · checkpoint={t.checkpoint} · v{t.version}
                          {t.blocked_reason ? ` · 阻塞: ${t.blocked_reason}` : ""}
                        </div>
                      </div>
                    ))
                  )}
                </section>
              </div>

              <section className="card">
                <div className="row" style={{ justifyContent: "space-between", marginBottom: 10 }}>
                  <h2 style={{ margin: 0 }}>实时执行时间线</h2>
                  <span className="badge">SSE: {sseStatus}</span>
                </div>
                {selectedTask ? (
                  <>
                    <div className="row" style={{ marginBottom: 12 }}>
                      <span className={`badge ${selectedTask.status}`}>{selectedTask.status}</span>
                      <button
                        className="btn"
                        onClick={async () => {
                          if (!client) return;
                          await client.controlTask(selectedTask.id, "pause");
                          await refreshAll();
                        }}
                      >
                        暂停
                      </button>
                      <button
                        className="btn"
                        onClick={async () => {
                          if (!client) return;
                          await client.controlTask(selectedTask.id, "resume");
                          await refreshAll();
                        }}
                      >
                        继续
                      </button>
                      <button
                        className="btn danger"
                        onClick={async () => {
                          if (!client) return;
                          await client.controlTask(selectedTask.id, "cancel");
                          await refreshAll();
                        }}
                      >
                        取消
                      </button>
                    </div>
                    {taskSummary && (
                      <div className="card" style={{ marginBottom: 12, background: "var(--panel-alt)" }}>
                        <h3 style={{ marginTop: 0 }}>V1.2 开发报告摘要</h3>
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
                                    className="btn primary"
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
                                            setMemoryDrafts((prev) => prev.map((d, i) =>
                                              i === idx && d.guard_spec
                                                ? { ...d, guard_spec: { ...d.guard_spec, [field]: values } }
                                                : d,
                                            ));
                                          }}
                                        />
                                      </label>
                                    ))}
                                    <label>
                                      <input type="checkbox" checked={item.guard_spec.require_failing_baseline ?? false}
                                        onChange={(event) => {
                                          const required = event.target.checked;
                                          setMemoryDrafts((prev) => prev.map((d, i) => i === idx && d.guard_spec
                                            ? { ...d, guard_spec: { ...d.guard_spec, require_failing_baseline: required } }
                                            : d));
                                        }}
                                      />
                                      要求基线测试失败
                                    </label>
                                    <label>
                                      证据不足时的提示
                                      <input value={item.guard_spec.message} onChange={(event) => {
                                        const message = event.target.value;
                                        setMemoryDrafts((prev) => prev.map((d, i) => i === idx && d.guard_spec
                                          ? { ...d, guard_spec: { ...d.guard_spec, message } }
                                          : d));
                                      }} />
                                    </label>
                                  </fieldset>
                                )}
                              </div>
                            ))}
                          </div>
                        )}
                      </div>
                    )}
                    <div className="timeline">
                      {taskEvents.map((ev) => (
                        <div key={ev.sequence} className="timeline-row">
                          <strong>#{ev.sequence}</strong> [{ev.kind}]{" "}
                          <span className="muted">{JSON.stringify(ev.payload)}</span>
                        </div>
                      ))}
                    </div>
                  </>
                ) : (
                  <p className="muted">选择左侧任务查看 SSE 实时事件流。</p>
                )}
              </section>
            </div>
          </>
        )}

        {tab === "approvals" && (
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
                <p className="muted">选择左侧审批项查看候选 diff 与测试证据。</p>
              )}
            </section>
          </div>
        )}
      </main>
    </div>
  );
}
