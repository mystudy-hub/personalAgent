import React, { useMemo } from "react";
import { EngineHealth, ExecutionOption } from "./api";

export function formatRuntimeName(runtime?: string | null): string {
  if (!runtime) return "";
  if (runtime === "windows") return "Windows";
  if (runtime === "wsl") return "WSL";
  if (runtime === "host") return "宿主";
  return runtime;
}

export function inferRuntimeFromEngine(engine?: string | null): string | null {
  if (!engine) return null;
  const lower = engine.toLowerCase();
  if (lower === "host_model" || lower === "host_merge") return "host";
  if (lower.startsWith("win-") || lower.startsWith("win_") || lower.startsWith("windows-") || lower.startsWith("windows_")) {
    return "windows";
  }
  if (lower === "auto" || lower === "自动路由" || lower === "默认路由") return null;
  return "wsl";
}

export function inferCliFromEngine(engine?: string | null): string | null {
  if (!engine) return null;
  const lower = engine.toLowerCase();
  if (lower === "host_model" || lower === "host_merge") return lower;
  for (const prefix of ["windows-", "windows_", "win-", "win_", "wsl-", "wsl_"]) {
    if (lower.startsWith(prefix)) {
      const rest = lower.slice(prefix.length);
      return rest === "claude-code" || rest === "claude" ? "claude_code" : rest;
    }
  }
  return lower;
}

const CLI_DISPLAY_NAMES: Record<string, string> = {
  codex: "Codex",
  claude_code: "Claude Code",
  pi: "Pi",
  agy: "Agy",
  host_model: "宿主模型",
  host_merge: "宿主合并",
};

export function formatExecutionMode(mode?: string | null): string {
  switch (mode) {
    case "proposal_coding":
      return "提议编码";
    case "constrained_disk_edit":
      return "受限改盘";
    case "sandboxed_agent":
      return "沙箱代理";
    case "evidence_review":
      return "纯证据审查";
    case "readonly_review":
      return "只读工具审查";
    case "acp_coding":
      return "ACP 编码";
    case "acp_review":
      return "ACP 审查";
    case "trusted_direct_coding":
      return "可信直连编码（非沙箱）";
    case "trusted_direct_review":
      return "可信直连审查（非沙箱）";
    case "trusted_direct_acp_coding":
      return "可信直连 ACP 编码（非沙箱）";
    case "trusted_direct_acp_review":
      return "可信直连 ACP 审查（非沙箱）";
    default:
      return mode || "";
  }
}

export function formatExecutionTarget(
  engine?: string | null,
  runtime?: string | null,
  cli?: string | null,
): string {
  if (!engine) return "自动路由";
  if (engine === "host_merge") return "宿主合并";
  if (engine === "host_model") return "宿主模型";
  if (engine === "auto" || engine === "默认路由" || engine === "自动路由") return engine;
  const rt = runtime || inferRuntimeFromEngine(engine);
  const fam = cli || inferCliFromEngine(engine) || engine;
  const rtLabel = formatRuntimeName(rt);
  const famLabel = CLI_DISPLAY_NAMES[fam] ?? fam;
  return rtLabel ? `${rtLabel} · ${famLabel}` : famLabel;
}

interface Props {
  role: "coding" | "review";
  value: string;
  onChange: (value: string) => void;
  disabled?: boolean;
  emptyLabel: string;
  executionOptions?: ExecutionOption[];
  fallbackEngines?: string[];
  engineHealth?: Record<string, EngineHealth>;
  projectId?: string;
  codingCliProjects?: Record<string, string[]>;
  reviewCliProjects?: Record<string, string[]>;
  allowedRuntimes?: string[] | null;
  style?: React.CSSProperties;
  ariaLabel?: string;
}

export default function ExecutionTargetSelect({
  role,
  value,
  onChange,
  disabled = false,
  emptyLabel,
  executionOptions,
  fallbackEngines = [],
  engineHealth,
  projectId,
  codingCliProjects,
  reviewCliProjects,
  allowedRuntimes,
  style,
  ariaLabel,
}: Props) {
  const { winOptions, wslOptions, hasKnownValue } = useMemo(() => {
    const items: ExecutionOption[] = (executionOptions && executionOptions.length > 0)
      ? executionOptions.filter((opt) => opt.roles.includes(role))
      : fallbackEngines.map((eng) => {
          const rt = inferRuntimeFromEngine(eng) || "wsl";
          const fam = inferCliFromEngine(eng) || eng;
          const h = engineHealth?.[eng];
          return {
            id: eng,
            runtime: rt,
            cli_family: fam,
            display_name: `${formatRuntimeName(rt)} · ${CLI_DISPLAY_NAMES[fam] ?? fam}`,
            roles: [role],
            version: null,
            execution_mode: role === "coding" ? "sandboxed_agent" : "evidence_review",
            available: true,
            status: h?.status ?? "ready",
            unavailable_reason: null,
            authorized_projects: (role === "coding" ? codingCliProjects?.[eng] : reviewCliProjects?.[eng]) ?? null,
            coding_authorized_projects: codingCliProjects?.[eng] ?? null,
            review_authorized_projects: reviewCliProjects?.[eng] ?? null,
            coding_cooling_down: h?.coding_cooling_down,
            coding_cooldown_remaining: h?.coding_cooldown_remaining,
            review_cooling_down: h?.review_cooling_down,
            review_cooldown_remaining: h?.review_cooldown_remaining,
          };
        });

    const decorated = items.map((opt) => {
      let optDisabled = !opt.available;
      let suffix = "";
      const h = engineHealth?.[opt.id];
      const cooling = role === "coding"
        ? (opt.coding_cooling_down ?? h?.coding_cooling_down)
        : (opt.review_cooling_down ?? h?.review_cooling_down);
      const rem = role === "coding"
        ? (opt.coding_cooldown_remaining ?? h?.coding_cooldown_remaining ?? 0)
        : (opt.review_cooldown_remaining ?? h?.review_cooldown_remaining ?? 0);

      const authList = role === "coding"
        ? (opt.coding_authorized_projects ?? codingCliProjects?.[opt.id] ?? (opt.roles.length === 1 ? opt.authorized_projects : null))
        : (opt.review_authorized_projects ?? reviewCliProjects?.[opt.id] ?? (opt.roles.length === 1 ? opt.authorized_projects : null));
      if (!optDisabled && projectId && authList && !authList.includes(projectId)) {
        optDisabled = true;
        suffix = "（不可用：项目未授权）";
      } else if (!optDisabled && allowedRuntimes && allowedRuntimes.length > 0 && !allowedRuntimes.includes(opt.runtime)) {
        optDisabled = true;
        suffix = "（不可用：项目未允许该环境）";
      } else if (optDisabled) {
        suffix = `（不可用：${opt.unavailable_reason || "未就绪"}）`;
      } else if (cooling && rem > 0) {
        suffix = `（冷却中 ${Math.ceil(rem)}s）`;
      } else {
        suffix = opt.version ? `（就绪 · ${opt.version}）` : "（就绪）";
      }
      return {
        opt,
        disabled: optDisabled,
        label: `${opt.display_name}${suffix}`,
      };
    });

    const win = decorated.filter((item) => item.opt.runtime === "windows");
    const wsl = decorated.filter((item) => item.opt.runtime !== "windows");
    const known = decorated.some((item) => item.opt.id === value);
    return { winOptions: win, wslOptions: wsl, hasKnownValue: known };
  }, [executionOptions, fallbackEngines, engineHealth, role, projectId, codingCliProjects, reviewCliProjects, allowedRuntimes, value]);

  return (
    <select
      aria-label={ariaLabel}
      disabled={disabled}
      value={value}
      onChange={(e) => onChange(e.target.value)}
      style={style}
    >
      <option value="">{emptyLabel}</option>
      {value && !hasKnownValue && (
        <option value={value} disabled>
          {formatExecutionTarget(value)}（不在当前路由中）
        </option>
      )}
      {winOptions.length > 0 && (
        <optgroup label="Windows">
          {winOptions.map(({ opt, disabled: optDisabled, label }) => (
            <option key={opt.id} value={opt.id} disabled={optDisabled}>
              {label}
            </option>
          ))}
        </optgroup>
      )}
      {wslOptions.length > 0 && (
        <optgroup label="WSL">
          {wslOptions.map(({ opt, disabled: optDisabled, label }) => (
            <option key={opt.id} value={opt.id} disabled={optDisabled}>
              {label}
            </option>
          ))}
        </optgroup>
      )}
    </select>
  );
}
