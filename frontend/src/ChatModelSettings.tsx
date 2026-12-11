import React, { useEffect, useState } from "react";
import { ApiClient, ChatModelConfig } from "./api";

export default function ChatModelSettings({ client, onChanged }: {
  client: ApiClient;
  onChanged: () => void;
}) {
  const [config, setConfig] = useState<ChatModelConfig | null>(null);
  const [baseUrl, setBaseUrl] = useState("");
  const [modelName, setModelName] = useState("");
  const [models, setModels] = useState<string[]>([]);
  const [apiKey, setApiKey] = useState("");
  const [removeKey, setRemoveKey] = useState(false);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");
  const [status, setStatus] = useState("");

  function showConfig(value: ChatModelConfig) {
    setConfig(value);
    setBaseUrl(value.base_url);
    setModelName(value.model_name);
    setApiKey("");
    setRemoveKey(false);
    setModels([]);
  }

  useEffect(() => {
    const request = new AbortController();
    void client.getChatModel(request.signal).then(showConfig).catch((err) => {
      if (!request.signal.aborted) setError(String(err));
    }).finally(() => {
      if (!request.signal.aborted) setBusy(false);
    });
    return () => request.abort();
  }, [client]);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError("");
    setStatus("");
    try {
      await action();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function save(event: React.FormEvent) {
    event.preventDefault();
    await run(async () => {
      const result = await client.saveChatModel(baseUrl.trim(), modelName.trim(), removeKey ? "" : apiKey || null);
      showConfig(result);
      setStatus("对话模型已保存，下一条消息将使用此配置。");
      onChanged();
    });
  }

  return (
    <section className="card">
      <h2>对话模型</h2>
      <p className="muted">
        支持流式 Responses API，仅用于聊天中心普通问答（DPAPI 本地加密保存）；任务草稿、模型规划与调研节点使用服务启动时配置的宿主模型（<code className="mono">PA_MODEL_*</code>）。
      </p>
      {config?.source === "environment" && (
        <p className="muted">当前使用启动环境配置。若要在此保存独立配置，请填写该提供商的 API Key。</p>
      )}
      {config?.source === "workbench" && <p className="muted">当前使用工作台配置（DPAPI 本地加密保存）。</p>}
      {error && <div className="error-banner" role="alert">{error}</div>}
      {status && <div className="ok-banner" role="status">{status}</div>}
      <form onSubmit={save}>
        <fieldset disabled={busy} className="form-fieldset-plain">
          <div className="field">
            <label htmlFor="chat-model-base-url">API 基础地址</label>
            <input
              id="chat-model-base-url"
              type="url"
              required
              maxLength={2048}
              value={baseUrl}
              placeholder="https://你的提供商/v1"
              onChange={(e) => {
                setBaseUrl(e.target.value);
                setApiKey("");
                setModels([]);
              }}
            />
            <small className="muted">服务会自动追加 /responses。</small>
          </div>
          <div className="field">
            <label htmlFor="chat-model-name">模型名称</label>
            <input
              id="chat-model-name"
              list="chat-settings-model-list"
              required
              maxLength={200}
              value={modelName}
              onChange={(e) => setModelName(e.target.value)}
            />
            <datalist id="chat-settings-model-list">
              {models.map((name) => <option key={name} value={name} />)}
            </datalist>
          </div>
          <div className="field">
            <label htmlFor="chat-model-api-key">API Key</label>
            <input
              id="chat-model-api-key"
              type="password"
              autoComplete="new-password"
              maxLength={4096}
              disabled={removeKey}
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
              placeholder={config?.source === "workbench" && config.has_api_key ? "已保存，留空保留当前密钥" : "填写提供商密钥"}
            />
          </div>
          {config?.source === "workbench" && config.has_api_key && (
            <label className="check-row mb-sm">
              <input type="checkbox" checked={removeKey} onChange={(e) => setRemoveKey(e.target.checked)} />
              清除已保存的 API Key
            </label>
          )}
          <div className="row">
            <button className="btn primary" type="submit">保存对话模型</button>
            <button
              className="btn"
              type="button"
              disabled={!baseUrl.trim()}
              onClick={() => void run(async () => {
                const result = await client.discoverChatModels(baseUrl.trim(), removeKey ? "" : apiKey || null);
                setModels(result.models);
                const first = result.models[0];
                if (first && !modelName.trim()) setModelName(first);
                setStatus(result.models.length ? `已获取 ${result.models.length} 个模型，可选择或手动输入。` : "服务未返回模型，可以手动输入。");
              })}
            >
              获取模型列表
            </button>
            <button
              className="btn"
              type="button"
              disabled={!config || config.source === "unconfigured"}
              onClick={() => void run(async () => {
                await client.testChatModel();
                setStatus("已保存的对话模型连接成功。");
              })}
            >
              测试连接
            </button>
            {(config?.source === "workbench" || (!config && !!error)) && (
              <button
                className="btn"
                type="button"
                onClick={() => void run(async () => {
                  showConfig(await client.clearChatModel());
                  setStatus("已移除工作台对话模型配置。");
                  onChanged();
                })}
              >
                移除工作台配置
              </button>
            )}
          </div>
        </fieldset>
      </form>
    </section>
  );
}
