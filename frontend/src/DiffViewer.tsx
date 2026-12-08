import React, { useEffect, useMemo, useState } from "react";

interface DiffLineEntry {
  kind: "add" | "del" | "hdr" | "meta" | "ctx";
  oldLine: number | null;
  newLine: number | null;
  text: string;
}

interface DiffFileSection {
  key: string;
  header: string;
  fileName: string;
  lines: DiffLineEntry[];
  additions: number;
  deletions: number;
}

function parseDiffSections(diffText: string): DiffFileSection[] {
  if (!diffText.trim()) return [];
  const rawLines = diffText.split("\n");
  const sections: DiffFileSection[] = [];
  let current: DiffFileSection | null = null;
  let oldNum: number | null = null;
  let newNum: number | null = null;

  const pushCurrent = () => {
    if (current) sections.push(current);
  };

  for (let i = 0; i < rawLines.length; i += 1) {
    const line = rawLines[i];
    if (line.startsWith("diff --git ")) {
      pushCurrent();
      const match = line.match(/^diff --git a\/(.+?) b\/(.+)$/);
      const fileName = match ? match[2] : line.slice("diff --git ".length);
      oldNum = null;
      newNum = null;
      current = {
        key: `${sections.length}:${fileName}`,
        header: line,
        fileName,
        lines: [{ kind: "meta", oldLine: null, newLine: null, text: line }],
        additions: 0,
        deletions: 0,
      };
      continue;
    }
    if (!current) {
      current = {
        key: "0:patch",
        header: "patch",
        fileName: "变更补丁",
        lines: [],
        additions: 0,
        deletions: 0,
      };
    }

    if (line.startsWith("@@")) {
      const hunkMatch = line.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/);
      if (hunkMatch) {
        oldNum = Number(hunkMatch[1]);
        newNum = Number(hunkMatch[2]);
      }
      current.lines.push({ kind: "hdr", oldLine: null, newLine: null, text: line });
      continue;
    }

    if (
      line.startsWith("index ")
      || line.startsWith("--- ")
      || line.startsWith("+++ ")
      || line.startsWith("new file mode")
      || line.startsWith("deleted file mode")
      || line.startsWith("rename ")
      || line.startsWith("similarity ")
    ) {
      current.lines.push({ kind: "meta", oldLine: null, newLine: null, text: line });
      continue;
    }

    if (line.startsWith("+") && !line.startsWith("+++")) {
      current.additions += 1;
      current.lines.push({ kind: "add", oldLine: null, newLine: newNum, text: line });
      if (newNum !== null) newNum += 1;
    } else if (line.startsWith("-") && !line.startsWith("---")) {
      current.deletions += 1;
      current.lines.push({ kind: "del", oldLine: oldNum, newLine: null, text: line });
      if (oldNum !== null) oldNum += 1;
    } else if (line.startsWith("\\ No newline")) {
      current.lines.push({ kind: "meta", oldLine: null, newLine: null, text: line });
    } else {
      current.lines.push({ kind: "ctx", oldLine: oldNum, newLine: newNum, text: line });
      if (oldNum !== null) oldNum += 1;
      if (newNum !== null) newNum += 1;
    }
  }
  pushCurrent();
  return sections;
}

function renderDiffLines(lines: DiffLineEntry[]) {
  return lines.map((entry, i) => (
    <div key={i} className={`diff-line diff-line-${entry.kind}`}>
      <span className="diff-gutter" aria-hidden="true">
        {entry.oldLine ?? ""}
      </span>
      <span className="diff-gutter" aria-hidden="true">
        {entry.newLine ?? ""}
      </span>
      <span className="diff-code">{entry.text || " "}</span>
    </div>
  ));
}

export function formatExpiry(
  expiresAt?: number | null,
  nowMs: number = Date.now(),
): { text: string; deadline: string; expired: boolean } | null {
  if (expiresAt === undefined || expiresAt === null || !Number.isFinite(expiresAt)) return null;
  const ms = expiresAt > 1e12 ? expiresAt : expiresAt * 1000;
  const diffSec = Math.floor((ms - nowMs) / 1000);
  const dateStr = new Date(ms).toLocaleString();
  if (diffSec <= 0) {
    return { text: `已过期 (${dateStr})`, deadline: dateStr, expired: true };
  }
  const mins = Math.floor(diffSec / 60);
  const secs = diffSec % 60;
  const remain = mins >= 60
    ? `${Math.floor(mins / 60)}h${mins % 60}m`
    : mins > 0
      ? `${mins}m${secs}s`
      : `${secs}s`;
  return { text: `剩余 ${remain}（截止 ${dateStr}）`, deadline: dateStr, expired: false };
}

export function ExpiryLabel({
  expiresAt,
  pending,
}: {
  expiresAt?: number | null;
  pending: boolean;
}) {
  const [nowMs, setNowMs] = useState(() => Date.now());
  const info = formatExpiry(expiresAt, nowMs);

  useEffect(() => {
    if (!pending || !info || info.expired) return;
    const timer = setInterval(() => setNowMs(Date.now()), 30_000);
    return () => clearInterval(timer);
  }, [pending, info?.expired, expiresAt]);

  if (!info) return null;
  if (!pending) {
    return <span className="tabular-nums">截止 {info.deadline}</span>;
  }
  return <span className={`tabular-nums ${info.expired ? "warn-inline" : ""}`}>{info.text}</span>;
}

export function formatUsage(usage?: Record<string, number> | null): string | null {
  if (!usage || typeof usage !== "object") return null;
  const entries = Object.entries(usage).filter(([, v]) => typeof v === "number" && Number.isFinite(v));
  if (entries.length === 0) return null;
  return entries.map(([k, v]) => `${k}=${v}`).join(" · ");
}

interface DiffViewerProps {
  diffText: string;
  title?: string;
  emptyText?: string;
  compactMaxHeight?: number;
}

export function DiffViewer({
  diffText,
  title = "候选变更 Diff",
  emptyText = "暂无 Diff 文本",
  compactMaxHeight = 320,
}: DiffViewerProps) {
  const [modalOpen, setModalOpen] = useState(false);
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const [copyState, setCopyState] = useState<"idle" | "copied" | "failed">("idle");

  const sections = useMemo(() => parseDiffSections(diffText), [diffText]);
  const totals = useMemo(
    () =>
      sections.reduce(
        (acc, sec) => ({
          additions: acc.additions + sec.additions,
          deletions: acc.deletions + sec.deletions,
        }),
        { additions: 0, deletions: 0 },
      ),
    [sections],
  );

  useEffect(() => {
    if (!modalOpen) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") setModalOpen(false);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [modalOpen]);

  const handleCopy = async () => {
    if (!diffText) return;
    try {
      await navigator.clipboard.writeText(diffText);
      setCopyState("copied");
    } catch {
      setCopyState("failed");
    }
    setTimeout(() => setCopyState("idle"), 1600);
  };

  if (!diffText.trim()) {
    return <div className="diff-view">{emptyText}</div>;
  }

  const toggleFile = (key: string) => {
    setCollapsed((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const renderBody = (maxHeight?: number) => (
    <div className="diff-sections" style={maxHeight ? { maxHeight } : undefined}>
      {sections.map((sec) => {
        const isCollapsed = Boolean(collapsed[sec.key]);
        return (
          <div key={sec.key} className="diff-file-block">
            <button
              type="button"
              className="diff-file-header"
              aria-expanded={!isCollapsed}
              onClick={() => toggleFile(sec.key)}
            >
              <span className="mono diff-file-name">
                <span className="diff-chevron" aria-hidden="true">{isCollapsed ? "▸" : "▾"}</span>
                {sec.fileName}
              </span>
              <span className="mono diff-stat tabular-nums">
                <span className="diff-add">+{sec.additions}</span>{" "}
                <span className="diff-del">-{sec.deletions}</span>
              </span>
            </button>
            {!isCollapsed && (
              <div className="diff-file-body">{renderDiffLines(sec.lines)}</div>
            )}
          </div>
        );
      })}
    </div>
  );

  const copyLabel = copyState === "copied" ? "已复制" : copyState === "failed" ? "复制失败" : "复制 Diff";

  return (
    <div className="diff-shell">
      <div className="diff-toolbar">
        <span className="muted mono tabular-nums">
          {sections.length} 个文件 ·{" "}
          <span className="diff-add">+{totals.additions}</span>{" "}
          <span className="diff-del">-{totals.deletions}</span>
        </span>
        <div className="row row-tight">
          {sections.length > 1 && (
            <button
              type="button"
              className="btn sm"
              onClick={() => {
                const allCollapsed = sections.every((s) => collapsed[s.key]);
                const next: Record<string, boolean> = {};
                for (const s of sections) next[s.key] = !allCollapsed;
                setCollapsed(next);
              }}
            >
              {sections.every((s) => collapsed[s.key]) ? "全部展开" : "全部折叠"}
            </button>
          )}
          <button type="button" className="btn sm" onClick={() => void handleCopy()}>
            {copyLabel}
          </button>
          <button type="button" className="btn sm" onClick={() => setModalOpen(true)}>
            宽屏查看
          </button>
        </div>
      </div>

      {renderBody(compactMaxHeight)}

      {modalOpen && (
        <div
          className="evidence-modal-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label={title}
          onClick={() => setModalOpen(false)}
        >
          <div className="evidence-modal" onClick={(e) => e.stopPropagation()}>
            <div className="evidence-modal-header">
              <div className="row">
                <strong>{title}</strong>
                <span className="muted mono tabular-nums">
                  {sections.length} 个文件 ·{" "}
                  <span className="diff-add">+{totals.additions}</span>{" "}
                  <span className="diff-del">-{totals.deletions}</span>
                </span>
              </div>
              <div className="row row-tight">
                <button type="button" className="btn sm" onClick={() => void handleCopy()}>
                  {copyLabel}
                </button>
                <button type="button" className="btn sm" onClick={() => setModalOpen(false)}>
                  关闭 (Esc)
                </button>
              </div>
            </div>
            <div className="evidence-modal-body">{renderBody()}</div>
          </div>
        </div>
      )}
    </div>
  );
}

interface EvidenceLogViewerProps {
  baselineLog: string;
  candidateLog: string;
  title?: string;
}

export function EvidenceLogViewer({
  baselineLog,
  candidateLog,
  title = "宿主回归测试日志",
}: EvidenceLogViewerProps) {
  const [modalOpen, setModalOpen] = useState(false);

  useEffect(() => {
    if (!modalOpen) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") setModalOpen(false);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [modalOpen]);

  if (!baselineLog && !candidateLog) {
    return <p className="muted">暂无测试日志。</p>;
  }

  const renderLogs = (limit: number | null) => (
    <div className="detail-log-box">
      {baselineLog && (
        <>
          <div className="muted tabular-nums">基线测试日志（{baselineLog.length} 字符）</div>
          <pre className="mono">{limit ? baselineLog.slice(0, limit) : baselineLog}</pre>
        </>
      )}
      {candidateLog && (
        <>
          <div className="muted tabular-nums mt-xs">候选测试日志（{candidateLog.length} 字符）</div>
          <pre className="mono">{limit ? candidateLog.slice(0, limit) : candidateLog}</pre>
        </>
      )}
    </div>
  );

  return (
    <div className="diff-shell mt-sm">
      <div className="diff-toolbar">
        <span className="muted">测试日志摘要</span>
        <button type="button" className="btn sm" onClick={() => setModalOpen(true)}>
          宽屏查看完整日志
        </button>
      </div>
      <div className="diff-log-pad">{renderLogs(4000)}</div>

      {modalOpen && (
        <div
          className="evidence-modal-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label={title}
          onClick={() => setModalOpen(false)}
        >
          <div className="evidence-modal" onClick={(e) => e.stopPropagation()}>
            <div className="evidence-modal-header">
              <strong>{title}</strong>
              <button type="button" className="btn sm" onClick={() => setModalOpen(false)}>
                关闭 (Esc)
              </button>
            </div>
            <div className="evidence-modal-body diff-modal-log-pad">
              {renderLogs(null)}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
