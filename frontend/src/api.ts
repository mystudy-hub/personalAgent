import { rememberElapsedSamples } from "./elapsed";

export interface Project {
  id: string;
  name: string;
  path: string;
}

export interface ProjectConfig {
  project_id: string;
  base_ref: string;
  test_command: string[];
  allowed_paths: string[];
  coding_engine: string | null;
  review_engine: string | null;
  allow_cross_runtime_fallback?: boolean;
  allowed_runtimes?: Array<"wsl" | "windows"> | null;
  regression_runtime?: "wsl" | "windows";
  updated_at?: string;
}

export type ExecutionConfig = Omit<ProjectConfig, "project_id" | "updated_at">;

export interface Workflow {
  operations: Array<{ kind: "create" | "delete" | "rename"; path: string; destination?: string | null }>;
  additional_tests: string[][];
  research_rounds: number;
  max_model_calls?: number | null;
  retest_before_delivery?: boolean;
}

export interface TestResult {
  exit: number;
  tests?: number | null;
  skipped?: number;
  executed?: number | null;
  failed_cases?: string[];
}

export interface TestRun {
  command: string;
  baseline: TestResult;
  candidate: TestResult;
}

export interface TestSummary {
  runs?: TestRun[];
  baseline?: TestResult;
  candidate?: TestResult;
}

export interface TaskConstraints {
  readonly: boolean;
  write_limit: string[];
  require_failure: boolean;
}

export interface ProjectStructure {
  branch: string;
  commit: string;
  file_count: number;
  truncated: boolean;
  extensions: Record<string, number>;
  directories?: string[];
  files: string[];
}

export interface PlanNode {
  id: string;
  role: "Research" | "Coding" | "Review";
  depends_on: string[];
  input: string;
  artifact: string;
  acceptance: string;
  target_files?: string[];
  preferred_engine?: string | null;
  engine_mode?: "auto" | "prefer" | "lock" | null;
  effort?: "low" | "medium" | "high" | null;
  merge_candidates?: boolean;
}

export interface PreflightIssue {
  code: string;
  severity: "error" | "warning";
  message: string;
  node_ids: string[];
  edges: Array<{ from: string; to: string }>;
}

export interface PreflightNodeRoute {
  node_id: string;
  role: string;
  merge_candidates: boolean;
  engine_mode: "auto" | "prefer" | "lock";
  planned_engine: string | null;
  planned_runtime?: string | null;
  planned_cli?: string | null;
  regression_runtime?: string | null;
  candidate_engines: string[];
  model_label: string;
  effort_hint: string | null;
  target_files: string[];
  notes: string[];
}

export interface PreflightReport {
  call_plan?: { minimum: number; planned: number; research: number; limit: number | null };
  test_commands?: string[][];
  file_operations?: string[];
  operation_impact?: { scanned: number; unparsed?: number; references: string[] } | null;
  defaults_version?: string;
  base_commit?: string;
  read_files?: string[];
  write_files?: string[];
  additional_read_files?: string[];
  test_command?: string[];
  execution_mode?: string;
  conflicts?: string[];
  valid: boolean;
  blocking: boolean;
  issues: PreflightIssue[];
  warnings: PreflightIssue[];
  plan: CustomPlan | null;
  node_routes: PreflightNodeRoute[];
  delivery_preview: {
    final_candidate_node: string | null;
    final_review_node: string | null;
    write_scope: string[];
    base_ref: string | null;
    base_commit: string | null;
    review_limit: number;
    regression_runtime?: string | null;
  } | null;
}

export interface TaskAnalysisStep {
  id: string;
  role: "Research" | "Coding" | "Review" | "Approval" | string;
  label: string;
  engine: string | null;
  engine_label: string;
  scope: string[];
  description: string;
}

export interface TaskContract {
  objective: string;
  allowed_scope: string[];
  forbidden: string[];
  verification_command: string;
  require_failing_baseline: boolean;
  max_review_rounds: number;
  delivery_policy: string;
}

export interface ReviewDefect {
  id: string;
  severity: "blocker" | "major" | "minor";
  file?: string | null;
  summary: string;
  fix_hint?: string | null;
}

export interface FailureDiagnosis {
  layer: "harness" | "model" | "loop" | "graph";
  label: string;
  hint: string;
  reason: string;
}

export interface EngineFailureRecord {
  sequence: number;
  node_id?: string | null;
  engine?: string | null;
  phase?: string | null;
  error_type?: string | null;
  error_summary?: string | null;
  layer: "harness" | "model" | "loop" | "graph";
  layer_label: string;
  hint: string;
  created_at?: string;
}

export interface TaskAnalysisResult {
  conflicts?: string[];
  analysis_source: "model" | "heuristic";
  model_fallback_reason: string | null;
  suggested_title: string;
  task_kind: "bugfix" | "feature" | "refactor" | "parallel_change" | "research";
  task_kind_label: string;
  preset: "standard" | "research_standard" | "parallel" | "research_only";
  ui_preset: "standard" | "parallel" | "research_only";
  preset_label: string;
  include_research: boolean;
  target_files: string[];
  parallel_groups: string[][];
  require_failing_baseline: boolean;
  recommended_coding_engine: string | null;
  recommended_coding_label: string | null;
  recommended_coding_runtime: string | null;
  recommended_review_engine: string | null;
  recommended_review_label: string | null;
  recommended_review_runtime: string | null;
  windows_trusted_direct: boolean;
  summary: string;
  reasons: string[];
  steps: TaskAnalysisStep[];
  contract?: TaskContract;
  config_suggestions: {
    needs_config: boolean;
    test_inputs?: string[];
    additional_tests?: string[][];
    command_source?: string;
    base_ref: string;
    test_command: string[];
    regression_runtime: "wsl" | "windows";
  };
  recalled_memories: MemoryRecord[];
  guard_hints: GuardHint[];
}

export interface CustomPlan {
  project_id: string;
  template: "multi_step";
  target_files: string[];
  require_failing_baseline: boolean;
  execution_order?: string[];
  nodes: PlanNode[];
}

export interface GuardSpec {
  kind: "require_evidence";
  when_path_matches: string[];
  when_diff_contains?: string[];
  require_test_log_contains?: string[];
  require_diff_path_matches?: string[];
  require_failing_baseline?: boolean;
  message: string;
}

export interface GuardHint {
  memory_id: string;
  version: number;
  title: string;
  message: string;
  guard_spec: GuardSpec;
}

export interface MemoryDraft {
  category: "user" | "project" | "technical" | "execution" | "session";
  project_id: string | null;
  memory_key: string;
  title: string;
  content: string;
  source: string;
  credibility: "confirmed_fact" | "current_design" | "hypothesis" | "deprecated";
  task_id: string | null;
  evidence_ref: string | null;
  tags: string[];
  trigger_events: Array<"plan" | "coding" | "review">;
  path_patterns: string[];
  guard_spec: GuardSpec | null;
}

export interface NodeHandoffArtifact {
  node_id: string;
  attempt_id: string;
  kind: string;
  executor?: string | null;
  summary: string;
}

export interface NodeRevisionContext {
  source: string;
  reason: string;
  defects?: ReviewDefect[];
  missing_evidence: string[];
  previous_attempt_id?: string | null;
  rerun_nodes: string[];
  preserved_nodes?: string[];
  previous_diff_excerpt?: string;
  previous_test_excerpt?: string;
}

export interface NodeHandoff {
  node_id: string;
  role: string;
  acceptance: string;
  authorized_write_scope: string[];
  upstream_artifacts: NodeHandoffArtifact[];
  prior_revision: NodeRevisionContext | null;
}

export interface TaskNodeExecution {
  attempt_id: string;
  node_id: string;
  role: string;
  engine_mode: "auto" | "prefer" | "lock" | null;
  planned_engine: string | null;
  actual_engine: string | null;
  planned_runtime?: string | null;
  actual_runtime?: string | null;
  planned_cli?: string | null;
  actual_cli?: string | null;
  regression_runtime?: string | null;
  model_label: string | null;
  effort_hint: string | null;
  fallback_reason: string | null;
  handoff: NodeHandoff | null;
  updated_at: number;
}

export interface TaskNodeAttempt {
  attempt_id: string;
  worker: string;
  started_at: number;
  finished_at: number | null;
  elapsed_seconds: number;
  outcome: string | null;
  execution: TaskNodeExecution | null;
}

export interface TaskNodeState {
  node_id: string;
  position: number;
  role: string;
  status: string;
  attempt_id: string | null;
  artifact_attempt_id: string | null;
  input_attempts: Record<string, string>;
  depends_on?: string[];
  target_files?: string[];
  acceptance?: string;
  merge_candidates?: boolean;
  engine_mode?: "auto" | "prefer" | "lock" | null;
  preferred_engine?: string | null;
  effort?: "low" | "medium" | "high" | null;
  waiting_reason?: string | null;
  execution?: TaskNodeExecution | null;
  attempts?: TaskNodeAttempt[];
}

export interface EngineHealth {
  roles: string[];
  status: "ready" | "cooling_down";
  coding_cooling_down: boolean;
  coding_cooldown_remaining: number;
  review_cooling_down: boolean;
  review_cooldown_remaining: number;
  runtime?: string;
  cli_family?: string;
  display_name?: string;
}

export interface ExecutionOption {
  id: string;
  runtime: string;
  cli_family: string;
  display_name: string;
  roles: string[];
  version: string | null;
  execution_mode: string;
  available: boolean;
  status: "ready" | "cooling_down" | "unavailable" | "unauthorized";
  unavailable_reason: string | null;
  authorized_projects: string[] | null;
  coding_authorized_projects?: string[] | null;
  review_authorized_projects?: string[] | null;
  coding_cooling_down?: boolean;
  coding_cooldown_remaining?: number;
  review_cooling_down?: boolean;
  review_cooldown_remaining?: number;
}

export interface WorkerProbeEntry {
  engine: string;
  runtime?: string | null;
  cli_family?: string | null;
  ok: boolean;
  uid: number | null;
  version: string | null;
  protocol: string | null;
  error: string | null;
}

export interface WorkerProbeReport {
  worker_configured: boolean;
  results: WorkerProbeEntry[];
}

export interface PlanProfile {
  id: string;
  project_id: string;
  name: string;
  preset: "standard" | "parallel";
  include_research: boolean;
  coding_engine: string | null;
  coding_mode: "auto" | "prefer" | "lock";
  review_engine: string | null;
  review_mode: "auto" | "prefer" | "lock";
  require_failing_baseline: boolean;
  default_target_files: string[];
  default_parallel_groups: string[][];
  updated_at?: string;
}

export interface SystemCapabilities {
  worker_configured: boolean;
  windows_trusted_direct?: boolean;
  available_engines: string[];
  coding_engines: string[];
  review_engines: string[];
  engine_health?: Record<string, EngineHealth>;
  execution_options?: ExecutionOption[];
  supported_runtimes?: string[];
  regression_runtimes?: string[];
  coding_cli_projects?: Record<string, string[]>;
  review_cli_projects?: Record<string, string[]>;
  review_readonly_tools?: boolean;
  review_readonly_engines?: string[];
  default_coding_order: string[];
  default_review_order: string[];
  require_cross_engine_review: boolean;
  review_limit: number;
  model_configured: boolean;
  chat_model_configured: boolean;
  mcp_enabled: boolean;
  cloud_memory_configured: boolean;
  observe_defaults: {
    default_max_bytes: number;
    min_max_bytes: number;
    max_max_bytes: number;
  };
}

export interface ChatModelConfig {
  source: "workbench" | "environment" | "unconfigured";
  base_url: string;
  model_name: string;
  has_api_key: boolean;
}

export interface TaskObserveView {
  task_id: string;
  project_id?: string;
  title?: string;
  status: string;
  exit_code: number;
  needs_attention: boolean;
  progress?: {
    checkpoint: number;
    total_nodes: number;
    current_node: string | null;
    review_round: number;
  };
  blocked_reason?: string | null;
  nodes?: Omit<TaskNodeState, "input_attempts">[];
  artifacts?: Array<{
    attempt_id: string;
    node_id: string;
    kind: string;
    executor?: string;
    baseline_exit?: number;
    candidate_exit?: number;
    diff_bytes?: number;
    excerpt?: string;
    verdict?: string;
  }>;
  latest_delivery?: {
    id: string;
    target: string;
    decision: string | null;
    receipt: string | null;
    coding_executor?: string;
    review_executor?: string;
    baseline_exit?: number;
    candidate_exit?: number;
  } | null;
  recalled_memories_count?: number;
  recent_events?: Array<{ sequence: number; kind: string }>;
  truncated: boolean;
}

export interface BatchObserveView {
  tasks: Array<{
    task_id: string;
    status: string;
    exit_code: number;
    needs_attention: boolean;
    checkpoint: number;
    blocked_reason: string | null;
  }>;
  all_settled: boolean;
  all_terminal: boolean;
  any_attention: boolean;
  aggregate_exit_code: number;
  truncated: boolean;
  next_offset: number | null;
}

export interface UsageTotals {
  calls: number;
  input_tokens: number | null;
  input_tokens_calls: number;
  output_tokens: number | null;
  output_tokens_calls: number;
  cached_input_tokens: number | null;
  cached_input_tokens_calls: number;
  estimated_usd: number | null;
  priced_calls: number;
}

export interface TaskUsage extends UsageTotals {
  limit: number | null;
  legacy: boolean;
  breakdown: Array<UsageTotals & { role: string; engine: string }>;
}

export interface TaskSummary {
  usage?: TaskUsage;
  retry_nodes?: string[];
  retry_remaining?: number;
  retry_limit?: number;
  verified_runs?: Array<TestResult & { command: string }>;
  execution_snapshot?: { base_commit: string; read_files: string[]; write_files: string[]; config: ExecutionConfig };
  id: string;
  status: string;
  checkpoint: number;
  review_round: number;
  blocked_reason: string | null;
  model_calls: number;
  plan: {
    workflow?: Workflow;
    template?: string;
    target_files?: string[];
    execution_order?: string[];
    nodes?: PlanNode[];
  } | null;
  artifacts: Array<{ attempt_id: string; node_id: string; payload: Record<string, unknown> }>;
  deliveries: Array<{
    id: string;
    base: string;
    candidate: string;
    target: string;
    diff_digest: string;
    decision: string | null;
    receipt: string | null;
    evidence: {
      command?: string;
      baseline_exit?: number;
      candidate_exit?: number;
      coding_executor?: string;
      review_executor?: string;
      coding_attempt?: string;
      review_attempt?: string;
      sources?: Array<{ node_id: string; attempt_id: string; executor: string; candidate: string }>;
      review?: { verdict?: string; reason?: string; checks?: Array<{ id: string; status: string; evidence: string }> };
      contract?: { goal: string; requirements: Array<{ id: string; text: string }>; write_files: string[] };
      test_summary?: TestSummary;
      retest_before_delivery?: boolean;
    };
  }>;
  recalled_memories?: Array<{
    sequence: number;
    stage: string;
    memories: Array<{ id: string; version: number; title: string; memory_key?: string }>;
    created_at: string;
  }>;
  nodes?: TaskNodeState[];
  latest_revision?: NodeRevisionContext | null;
  final_approval_id?: string | null;
  elapsed_seconds?: number | null;
  current_stage?: string;
  waiting_reason?: string | null;
  failure_diagnosis?: FailureDiagnosis | null;
  recent_engine_failures?: EngineFailureRecord[];
}

export interface TaskRecord {
  id: string;
  project_id: string;
  submission_key: string;
  title: string;
  goal: string;
  status: string;
  version: number;
  checkpoint: number;
  pending_action: string | null;
  blocked_reason: string | null;
  review_round: number;
  model_calls: number;
  created_at?: string | null;
  updated_at?: string | null;
  elapsed_seconds?: number | null;
  current_stage?: string;
  waiting_reason?: string | null;
  needs_attention?: boolean;
  pending_approval_id?: string | null;
  engines_used?: string[];
}

export interface TaskEvent {
  sequence: number;
  task_id: string;
  kind: string;
  payload: Record<string, unknown>;
  created_at: string;
}

export interface ApprovalRecord {
  id: string;
  task_id: string;
  task_title?: string;
  task_status?: string;
  project_id: string;
  executor: string;
  base_ref: string;
  base: string;
  target: string;
  candidate: string;
  diff_digest: string;
  expires_at: number;
  decision: string | null;
  decided_at: number | null;
  comment: string | null;
  receipt: string | null;
  evidence: {
    command?: string;
    diff?: string;
    baseline_exit?: number;
    candidate_exit?: number;
    coding_executor?: string;
    review_executor?: string;
    review?: { verdict?: string; reason?: string; checks?: Array<{ id: string; status: string; evidence: string }> };
    contract?: { goal: string; requirements: Array<{ id: string; text: string }>; write_files: string[] };
    test_summary?: TestSummary;
    retest_before_delivery?: boolean;
    usage?: Record<string, number>;
  };
}

export type ApprovalListItem = Pick<ApprovalRecord,
  "id" | "task_id" | "task_title" | "task_status" | "project_id" | "target" | "candidate" | "decision" | "receipt" | "executor">;

export interface MemoryRecord {
  id: string;
  memory_key: string;
  category: "user" | "project" | "technical" | "execution" | "session";
  project_id: string | null;
  title: string;
  content: string;
  tags: string[];
  source: string;
  credibility: "confirmed_fact" | "current_design" | "hypothesis" | "deprecated";
  version: number;
  status: "active" | "superseded" | "archived";
  task_id: string | null;
  evidence_ref: string | null;
  trigger_events?: Array<"plan" | "coding" | "review">;
  path_patterns?: string[];
  guard_spec?: GuardSpec | null;
  created_at: string;
  updated_at: string;
}

export type CloudScope = { category: "user" | "project"; project_id: string | null };
export type CloudTarget = { memory_id: string } | { remote_ref: string };
export type CloudMode = "off" | "manual" | "auto";
export type CloudDecision = "push" | "pull" | "link";
export type CloudDocument = Pick<MemoryRecord, "memory_key" | "title" | "content">;

export interface CloudStatus {
  mode: CloudMode;
  revision: string | null;
  links: Array<{
    memory_key: string;
    remote_ref: string;
    state: "synced" | "local_changed" | "cloud_changed" | "conflict" | "missing" | "retry" | "ineligible";
    synced_at: number;
    next_check: number;
    retries: number;
  }>;
}

export interface CloudPreview {
  state: "archived" | "cloud_only" | "missing" | "local_only" | "equal" | "cloud_changed" | "local_changed" | "conflict";
  remote_ref: string;
  local: CloudDocument | null;
  remote: CloudDocument | null;
  local_version: number | null;
  snapshot: string;
}

export class ApiClient {
  constructor(private token = "") {}

  private async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const headers: Record<string, string> = {
      ...(this.token ? { Authorization: `Bearer ${this.token}` } : {}),
      ...(init.headers as Record<string, string> | undefined),
    };
    if (init.body !== undefined && !headers["Content-Type"]) {
      headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(path, { ...init, headers });
    const text = await resp.text();
    const data = text ? JSON.parse(text) : null;
    if (!resp.ok) {
      const detail = data?.detail;
      const msg = typeof detail === "string"
        ? detail
        : Array.isArray(detail)
          ? detail.map((item) => item?.msg || JSON.stringify(item)).join("; ")
          : detail
            ? JSON.stringify(detail)
            : `HTTP ${resp.status}`;
      throw new Error(msg);
    }
    rememberElapsedSamples(data);
    return data as T;
  }

  health() {
    return this.request<{ status: string; auth_required?: boolean }>("/health");
  }

  getCapabilities() {
    return this.request<SystemCapabilities>("/system/capabilities");
  }

  probeWorkers() {
    return this.request<WorkerProbeReport>("/system/workers/probe", { method: "POST" });
  }

  listPlanProfiles(projectId: string) {
    return this.request<PlanProfile[]>(`/projects/${projectId}/plan-profiles`);
  }

  savePlanProfile(
    projectId: string,
    body: {
      name: string;
      preset: "standard" | "parallel";
      include_research: boolean;
      coding_engine: string | null;
      coding_mode: "auto" | "prefer" | "lock";
      review_engine: string | null;
      review_mode: "auto" | "prefer" | "lock";
      require_failing_baseline: boolean;
      default_target_files: string[];
      default_parallel_groups: string[][];
    },
  ) {
    return this.request<PlanProfile>(`/projects/${projectId}/plan-profiles`, {
      method: "POST",
      body: JSON.stringify(body),
    });
  }

  deletePlanProfile(projectId: string, profileId: string) {
    return this.request<{ deleted: boolean; id: string }>(
      `/projects/${projectId}/plan-profiles/${profileId}`,
      { method: "DELETE" },
    );
  }

  getWindowsCliModels(engine: "codex" | "claude_code" | "agy", signal?: AbortSignal) {
    return this.request<{ status: string; models: string[] }>(
      `/system/windows-cli/${engine}/models`,
      { signal },
    );
  }

  getChatModel(signal?: AbortSignal) {
    return this.request<ChatModelConfig>("/system/chat-model", { signal });
  }

  saveChatModel(baseUrl: string, modelName: string, apiKey: string | null) {
    return this.request<ChatModelConfig>("/system/chat-model", {
      method: "PUT", body: JSON.stringify({ base_url: baseUrl, model_name: modelName, api_key: apiKey }),
    });
  }

  clearChatModel() {
    return this.request<ChatModelConfig>("/system/chat-model", { method: "DELETE" });
  }

  testChatModel() {
    return this.request<{ status: string }>("/system/chat-model/test", { method: "POST" });
  }

  discoverChatModels(baseUrl: string, apiKey: string | null = null) {
    return this.request<{ models: string[] }>("/system/chat-model/models", {
      method: "POST", body: JSON.stringify({ base_url: baseUrl, api_key: apiKey }),
    });
  }

  listProjects() {
    return this.request<Project[]>("/projects");
  }

  registerProject(name: string, path: string) {
    return this.request<Project>("/projects", {
      method: "POST",
      body: JSON.stringify({ name, path }),
    });
  }

  getProjectConfig(projectId: string, signal?: AbortSignal) {
    return this.request<ProjectConfig>(`/projects/${projectId}/config`, { signal });
  }

  setProjectConfig(projectId: string, body: {
    base_ref: string;
    test_command: string[];
    allowed_paths: string[];
    coding_engine?: string | null;
    review_engine?: string | null;
    allow_cross_runtime_fallback?: boolean;
    allowed_runtimes?: Array<"wsl" | "windows"> | null;
    regression_runtime?: "wsl" | "windows";
  }) {
    return this.request<ProjectConfig>(`/projects/${projectId}/config`, {
      method: "PUT",
      body: JSON.stringify(body),
    });
  }

  getProjectStructure(projectId: string, ref: string) {
    const query = new URLSearchParams({ ref });
    return this.request<ProjectStructure>(`/projects/${projectId}/structure?${query}`);
  }

  getAuthorizedFiles(projectId: string, signal: AbortSignal) {
    return this.request<string[]>(`/projects/${projectId}/authorized-files`, { signal });
  }

  listTasks(projectId = "") {
    const query = new URLSearchParams({ limit: "100" });
    if (projectId) query.set("project_id", projectId);
    return this.request<TaskRecord[]>(`/tasks?${query}`);
  }

  getTaskSummary(taskId: string, signal?: AbortSignal) {
    return this.request<TaskSummary>(`/tasks/${taskId}/summary?include_evidence=false`, { signal });
  }

  getTaskArtifact(taskId: string, attemptId: string, signal?: AbortSignal) {
    return this.request<TaskSummary["artifacts"][number]>(`/tasks/${taskId}/artifacts/${attemptId}`, { signal });
  }

  observeTask(taskId: string, maxBytes = 8192, signal?: AbortSignal) {
    return this.request<TaskObserveView>(`/tasks/${taskId}/observe?max_bytes=${maxBytes}`, { signal });
  }

  observeBatch(taskIds: string[], maxBytes = 8192, offset = 0) {
    return this.request<BatchObserveView>("/tasks/observe-batch", {
      method: "POST",
      body: JSON.stringify({ task_ids: taskIds, max_bytes: maxBytes, offset }),
    });
  }

  analyzeTask(body: {
    constraints?: Partial<TaskConstraints>;
    project_id: string;
    goal: string;
    title?: string | null;
    use_model?: boolean;
  }) {
    return this.request<TaskAnalysisResult>("/plans/analyze", {
      method: "POST",
      body: JSON.stringify(body),
    });
  }

  generatePlan(body: {
    workflow?: Workflow;
    execution_config?: ExecutionConfig;
    project_id: string;
    title: string;
    goal: string;
    target_files?: string[] | null;
    require_failing_baseline?: boolean;
    use_model?: boolean;
    preset?: "standard" | "parallel" | "research_standard" | "research_only";
    parallel_groups?: string[][] | null;
    coding_engine?: string | null;
    coding_engine_mode?: "auto" | "prefer" | "lock" | null;
    review_engine?: string | null;
    review_engine_mode?: "auto" | "prefer" | "lock" | null;
  }) {
    return this.request<{
      draft: Record<string, unknown>;
      plan: CustomPlan;
      preflight?: PreflightReport;
      recalled_memories?: MemoryRecord[];
      guard_hints?: GuardHint[];
    }>("/plans/generate", {
      method: "POST",
      body: JSON.stringify(body),
    });
  }

  preflightPlan(plan: CustomPlan, options?: {
    workflow?: Workflow;
    goal: string;
    execution_config: ExecutionConfig;
    constraints: TaskConstraints;
  }) {
    return this.request<PreflightReport>("/plans/preflight", {
      method: "POST",
      body: JSON.stringify({
        ...options,
        project_id: plan.project_id,
        template: "multi_step",
        target_files: plan.target_files,
        require_failing_baseline: plan.require_failing_baseline,
        nodes: plan.nodes,
      }),
    });
  }

  extractTaskMemoryDrafts(taskId: string) {
    return this.request<{ drafts: MemoryDraft[] }>(`/tasks/${taskId}/memory-drafts`, {
      method: "POST",
    });
  }

  validatePlan(plan: CustomPlan) {
    return this.request<{ plan: CustomPlan; preflight?: PreflightReport }>("/plans/validate", {
      method: "POST",
      body: JSON.stringify({
        project_id: plan.project_id,
        template: "multi_step",
        target_files: plan.target_files,
        require_failing_baseline: plan.require_failing_baseline,
        nodes: plan.nodes,
      }),
    });
  }

  submitTask(body: Record<string, unknown>) {
    return this.request<TaskRecord>("/tasks", {
      method: "POST",
      body: JSON.stringify(body),
    });
  }

  controlTask(taskId: string, action: "pause" | "resume" | "cancel" | "retry") {
    return this.request<TaskRecord>(`/tasks/${taskId}/${action}`, { method: "POST" });
  }

  deleteTask(taskId: string) {
    return this.request<{ deleted: boolean; id: string }>(`/tasks/${taskId}`, { method: "DELETE" });
  }

  pruneTasks(body: {
    project_id?: string | null;
    statuses?: Array<"SUCCEEDED" | "FAILED" | "CANCELLED" | "BLOCKED">;
  } = {}) {
    return this.request<{ deleted_ids: string[]; deleted_count: number }>("/tasks/prune", {
      method: "POST",
      body: JSON.stringify(body),
    });
  }

  getEvents(taskId: string, after = 0) {
    return this.request<TaskEvent[]>(`/tasks/${taskId}/events?after=${after}&limit=200`);
  }

  chat(message: string, mode: "answer" | "task", projectId?: string, modelName?: string) {
    return this.request<{
      kind: string;
      plan_mode?: "editable_dag" | "legacy_model_plan";
      answer?: string;
      draft?: Record<string, unknown>;
    }>("/chat", {
      method: "POST",
      body: JSON.stringify({ message, mode, project_id: projectId || null, model_name: modelName || null }),
    });
  }

  listApprovals() {
    return this.request<ApprovalListItem[]>("/approvals?limit=100&include_evidence=false");
  }

  getApproval(taskId: string, approvalId: string, signal?: AbortSignal) {
    const query = new URLSearchParams({ approval_id: approvalId });
    return this.request<ApprovalRecord>(`/tasks/${taskId}/approval?${query}`, { signal });
  }

  decideApproval(taskId: string, approvalId: string, decision: "approve" | "reject" | "return", comment: string) {
    return this.request<TaskRecord>(`/tasks/${taskId}/approvals/${approvalId}`, {
      method: "POST",
      body: JSON.stringify({ decision, comment }),
    });
  }

  searchMemory(body: {
    query?: string;
    category?: string | null;
    project_id?: string | null;
    authorized_project_id?: string | null;
    tags?: string[];
    include_archived?: boolean;
  }) {
    return this.request<MemoryRecord[]>("/api/memory/search", {
      method: "POST",
      body: JSON.stringify(body),
    });
  }

  private cloudRequest<T>(action: string, body: object) {
    return this.request<T>("/api/memory/cloud/" + action, { method: "POST", body: JSON.stringify(body) });
  }

  readCloudStartup() {
    return this.cloudRequest<{ output: string }>("login", {});
  }

  cloudStatus(scope: CloudScope) {
    return this.cloudRequest<CloudStatus>("status", scope);
  }

  setCloudMode(scope: CloudScope, mode: CloudMode, revision: string | null) {
    return this.cloudRequest<CloudStatus>("settings", { ...scope, mode, revision });
  }

  cloudCatalog(scope: CloudScope) {
    return this.cloudRequest<{ refs: string[] }>("catalog", scope);
  }

  previewCloudMemory(scope: CloudScope, target: CloudTarget) {
    return this.cloudRequest<CloudPreview>("preview", { ...scope, ...target });
  }

  applyCloudMemory(scope: CloudScope, target: CloudTarget, snapshot: string, decision: CloudDecision) {
    return this.cloudRequest<{ version: number; memory_id: string }>("apply", { ...scope, ...target, snapshot, decision });
  }

  unlinkCloudMemory(scope: CloudScope, remote_ref: string) {
    return this.cloudRequest<CloudStatus>("unlink", { ...scope, remote_ref });
  }

  writeMemory(body: Record<string, unknown>) {
    return this.request<MemoryRecord>("/api/memory/write", {
      method: "POST",
      body: JSON.stringify(body),
    });
  }

  updateMemory(id: string, body: Record<string, unknown>) {
    return this.request<MemoryRecord>("/api/memory/update", {
      method: "POST",
      body: JSON.stringify({ id, ...body }),
    });
  }

  archiveMemory(id: string) {
    return this.request<MemoryRecord>("/api/memory/archive", {
      method: "POST",
      body: JSON.stringify({ id }),
    });
  }

  /** Fetch-based SSE subscriber that carries Authorization + Last-Event-ID for lossless reconnect. */
  subscribeTaskEvents(
    taskId: string,
    lastSeq: number,
    onEvent: (ev: TaskEvent) => void,
    onStatus: (state: string) => void,
  ): () => void {
    return this.subscribeEvents(`/tasks/${taskId}/events/stream`, lastSeq, onEvent, onStatus);
  }

  latestProjectEvents(projectId: string) {
    return this.request<TaskEvent[]>(`/projects/${projectId}/events?limit=1&latest=true`);
  }

  subscribeProjectEvents(projectId: string, lastSeq: number, onEvent: (ev: TaskEvent) => void) {
    return this.subscribeEvents(`/projects/${projectId}/events/stream`, lastSeq, onEvent, () => {});
  }

  private subscribeEvents(
    path: string, lastSeq: number, onEvent: (ev: TaskEvent) => void,
    onStatus: (state: string) => void,
  ): () => void {
    const controller = new AbortController();
    let cursor = lastSeq;

    const connect = async () => {
      while (!controller.signal.aborted) {
        try {
          onStatus("connecting");
          const resp = await fetch(`${path}?after=${cursor}`, {
            headers: {
              ...(this.token ? { Authorization: `Bearer ${this.token}` } : {}),
              "Last-Event-ID": String(cursor),
            },
            signal: controller.signal,
          });
          if (!resp.ok || !resp.body) {
            if (resp.status >= 500 || resp.status === 429) {
              await resp.body?.cancel();
              throw new Error(`SSE HTTP ${resp.status}`);
            }
            onStatus(`error:${resp.status}`);
            return;
          }
          onStatus("live");
          const reader = resp.body.getReader();
          const decoder = new TextDecoder();
          let buffer = "";
          let terminal = false;
          while (true) {
            const { value, done } = await reader.read();
            if (done) break;
            buffer += decoder.decode(value, { stream: true });
            const blocks = buffer.split("\n\n");
            buffer = blocks.pop() || "";
            for (const block of blocks) {
              if (block === ": terminal") terminal = true;
              const dataLines = block
                .split("\n")
                .filter((line) => line.startsWith("data:"))
                .map((line) => line.slice(5).trim());
              if (dataLines.length > 0) {
                const ev = JSON.parse(dataLines.join("\n")) as TaskEvent;
                if (ev.sequence > cursor) {
                  cursor = ev.sequence;
                  onEvent(ev);
                }
              }
            }
          }
          onStatus("closed");
          if (terminal) return;
          await new Promise((r) => setTimeout(r, 1200));
        } catch {
          if (controller.signal.aborted) return;
          onStatus("reconnecting");
          await new Promise((r) => setTimeout(r, 1200));
        }
      }
    };

    void connect();
    return () => controller.abort();
  }
}
