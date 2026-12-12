import { useEffect, useRef, useState } from "react";
import type { ApiClient, CloudDecision, CloudDocument, CloudMode, CloudPreview, CloudScope, CloudStatus, CloudTarget, MemoryRecord } from "./api";

const modes = { off: "未启用", manual: "手动同步", auto: "自动备份" };
const states = {
  local_only: "仅本地有记录", cloud_only: "仅云端有记录", archived: "本地已归档",
  missing: "云端副本缺失", equal: "两端内容相同", cloud_changed: "云端已修改",
  local_changed: "本地已修改", conflict: "两端版本冲突", retry: "连接失败，等待重试",
  synced: "上次核对一致", ineligible: "已暂停，此记忆不符合同步条件",
};

function DocumentView({ label, doc }: { label: string; doc: CloudDocument | null }) {
  return (
    <div className="preview-route-card">
      <strong>{label}</strong>
      {doc ? <>
        <div className="mono muted">{doc.memory_key}</div>
        <div>{doc.title}</div>
        <pre>{doc.content}</pre>
      </> : <div className="muted">无活动记录</div>}
    </div>
  );
}

interface Props {
  client: ApiClient;
  scope: CloudScope;
  configured: boolean;
  projectName?: string;
  memories: MemoryRecord[];
  onChanged: () => Promise<void>;
}

export default function CloudMemoryPanel({ client, configured, scope, projectName, memories, onChanged }: Props) {
  const [status, setStatus] = useState<CloudStatus | null>(null);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [startup, setStartup] = useState<string | null>(null);
  const [selected, setSelected] = useState("");
  const [refs, setRefs] = useState<string[]>([]);
  const [ref, setRef] = useState("");
  const [preview, setPreview] = useState<(CloudPreview & { target: CloudTarget }) | null>(null);
  const valid = scope.category === "user" || !!scope.project_id;
  const enabled = status && status.mode !== "off";
  const automatic = status?.mode === "auto";
  const candidates = memories.filter((m) => m.status === "active" && !m.guard_spec
    && (m.credibility === "confirmed_fact" || m.credibility === "current_design"));
  const current = candidates.find((m) => m.memory_key === selected) ?? candidates[0];
  const linked = status?.links.find((l) => l.memory_key === current?.memory_key);
  const request = useRef(0);

  // Opening the panel reads only local metadata. All provider calls require an explicit action or auto mode.
  useEffect(() => {
    if (!open || !configured || !valid || busy) return;
    const id = ++request.current;
    client.cloudStatus(scope).then(
      (result) => { if (request.current === id) setStatus(result); },
      (err) => { if (request.current === id) setError(String(err)); },
    );
    return () => { request.current++; };
  }, [open, configured, valid, client, scope, memories, busy]);

  useEffect(() => { setPreview(null); }, [memories]);

  async function run(action: () => Promise<void>) {
    request.current++;
    setBusy(true);
    setError("");
    setNotice("");
    setPreview(null);
    try {
      await action();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  function configure(mode: CloudMode) {
    if (!status) return;
    void run(async () => {
      setStatus(await client.setCloudMode(scope, mode, status.revision));
      setRefs([]);
      setStartup(null);
      setNotice(mode === "off" ? "已关闭此范围的同步，关联和云端副本已保留。" : "已启用" + modes[mode] + "。");
    });
  }

  function compare(target: CloudTarget) {
    void run(async () => setPreview({ ...await client.previewCloudMemory(scope, target), target }));
  }

  function apply(decision: CloudDecision) {
    if (!preview) return;
    void run(async () => {
      const saved = await client.applyCloudMemory(scope, preview.target, preview.snapshot, decision);
      const document = preview.local ?? preview.remote;
      if (document) setSelected(document.memory_key);
      setNotice("已核对并关联本地 v" + saved.version + "。");
      setRefs([]);
      await onChanged();
    });
  }

  const summary = !configured ? "未配置" : !valid ? "请选择项目" : status ? modes[status.mode] : "查看设置";
  return (
    <details className="advanced-panel cloud-memory" onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary>云端记忆 · AISoulKeeper · {summary}</summary>
      {!configured ? <p className="muted">在服务主机设置 PA_AISOULKEEPER_API_KEY 并重启服务，即可按范围启用同步。</p>
        : !valid ? <p>请先选择要同步的项目。</p> : <>
          <p>当前范围 · {scope.category === "user" ? "用户偏好" : projectName || scope.project_id}</p>
          <div className="row">
            <button className="btn sm" disabled={busy} onClick={() => void run(async () => {
              setStatus(await client.cloudStatus(scope));
            })}>刷新状态</button>
            {!enabled ? <button className="btn primary sm" disabled={busy || !status} onClick={() => configure("manual")}>
              启用手动同步
            </button> : <>
              <button className="btn sm" disabled={busy} onClick={() => configure(automatic ? "manual" : "auto")}>
                {automatic ? "切换手动同步" : "开启自动备份"}
              </button>
              <button className="btn sm" disabled={busy} onClick={() => configure("off")}>关闭云端同步</button>
            </>}
          </div>
          <p className="muted">首次关联需逐条确认。仅上传主题键、标题和正文，请先检查敏感内容。守卫规则和未确认记忆不参与同步。云端操作可能产生费用。</p>
          {enabled && <>
            <p className="muted">自动备份约每 15 分钟检查本范围全部已关联条目，仅上传本地单方改动。云端改动需手动确认。解除关联和本地归档都会保留云端副本。</p>
            {!!status.links.length && <details>
              <summary>已关联 {status.links.length} 条</summary>
              {status.links.map((l) => <div className="row row-between" key={l.remote_ref}>
                <span>{l.memory_key} · {states[l.state]}</span>
                <button className="btn sm" disabled={busy} onClick={() => void run(async () => {
                  setStatus(await client.unlinkCloudMemory(scope, l.remote_ref));
                  setNotice("已解除关联，云端副本已保留。");
                })}>解除关联</button>
              </div>)}
            </details>}
            {current ? <>
              <div className="row">
                <select className="flex-1" aria-label="选择本地记忆" disabled={busy} value={current.memory_key}
                  onChange={(e) => { setSelected(e.target.value); setPreview(null); }}>
                  {candidates.map((m) => <option key={m.id} value={m.memory_key}>{m.title} · {m.memory_key} · v{m.version}</option>)}
                </select>
                <button className="btn sm" disabled={busy} onClick={() => compare({ memory_id: current.id })}>对比云端</button>
              </div>
              {linked && <div className="muted">
                {states[linked.state]} · 上次一致于 {new Date(linked.synced_at * 1000).toLocaleString()}
                {automatic && linked.retries > 0 && " · 下次重试 " + new Date(linked.next_check * 1000).toLocaleString()}
              </div>}
            </> : <p className="muted">当前列表中没有可同步的记忆。可以从云端目录预览和恢复。</p>}
            <div className="row">
              <button className="btn sm" disabled={busy} onClick={() => void run(async () => {
                setRefs([]);
                const { refs } = await client.cloudCatalog(scope);
                setRefs(refs);
                setRef(refs[0] ?? "");
                if (!refs.length) setNotice("此范围暂无云端副本。");
              })}>查看云端目录</button>
              {!!refs.length && <>
                <select className="flex-1" aria-label="选择云端条目" disabled={busy} value={ref}
                  onChange={(e) => { setRef(e.target.value); setPreview(null); }}>
                  {refs.map((id) => <option key={id} value={id}>
                    {status.links.find((l) => l.remote_ref === id)?.memory_key ?? "未关联"} · {id.slice(0, 12)}
                  </option>)}
                </select>
                <button className="btn sm" disabled={busy} onClick={() => compare({ remote_ref: ref })}>预览云端条目</button>
              </>}
            </div>
            {preview && <div className="preview-hint-list">
              <strong>{states[preview.state]}</strong>
              <div className="memory-form-grid">
                <DocumentView label={"本地" + (preview.local_version ? " v" + preview.local_version : "")} doc={preview.local} />
                <DocumentView label="云端" doc={preview.remote} />
              </div>
              {preview.remote && preview.state !== "equal" && <p>导入后会创建本地活动版本，后续任务可召回这条记忆。请核实内容可信。</p>}
              <div className="row">
                {preview.state === "equal"
                  ? <button className="btn primary sm" onClick={() => apply("link")}>关联相同版本</button>
                  : <>
                    {preview.local && <button className="btn sm" onClick={() => apply("push")}>
                      {preview.remote ? "用本地覆盖云端" : "确认上传到云端"}
                    </button>}
                    {preview.remote && <button className="btn sm" onClick={() => apply("pull")}>确认导入本地</button>}
                  </>}
                <button className="btn sm" onClick={() => setPreview(null)}>取消对比</button>
              </div>
            </div>}
          </>}
          <details>
            <summary>账户启动记忆 · 仅供查看</summary>
            <p className="muted">此内容来自整个 AISoulKeeper 账户，不会自动导入或发给模型。</p>
            <button className="btn sm" disabled={busy} onClick={() => void run(async () => {
              setStartup(null);
              setStartup((await client.readCloudStartup()).output || "暂无启动记忆。");
            })}>读取启动记忆</button>
            {startup && <pre>{startup}</pre>}
          </details>
          {busy && <div role="status">正在核对…</div>}
          {notice && <div role="status">{notice}</div>}
          {error && <div className="warn-inline" role="alert">{error}</div>}
        </>}
    </details>
  );
}
