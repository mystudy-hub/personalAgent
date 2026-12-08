# 多 Provider 配置方案

> **状态（2026-12-07）：未落地设计草稿，未作为已确认实施方案或当前能力。** 当前 `core/chat_model_settings.py` 保存单套 `.chat-model.dpapi` 配置，没有本文的 `MultiProviderConfig` 与 `/chat/providers` 路由。以下代码和使用示例是设计素材，未经实现/运行验证，不能用于当前部署；配置存储、协议支持、迁移和优先级须另行定稿。项目现状统一见 [规划书「当前项目状态」](docs/01-项目建设规划书.md#当前项目状态2026-12-07)。

## 概述
拟支持保存多个 API provider 并在其间切换；本文所示 `settings.json` 结构尚未实现。

## 1. 后端配置结构

### 修改 `core/chat_model_settings.py`

```python
@dataclass(frozen=True)
class ProviderConfig:
    """单个 provider 的配置"""
    name: str  # provider 名称（如 "openai", "anthropic", "claude-local"）
    base_url: str
    model_name: str
    api_key: str = field(repr=False)

    def view(self) -> dict:
        return {
            "name": self.name,
            "base_url": self.base_url,
            "model_name": self.model_name,
            "has_api_key": bool(self.api_key),
        }

@dataclass(frozen=True)
class MultiProviderConfig:
    """多 provider 配置"""
    providers: dict[str, ProviderConfig]  # name -> ProviderConfig
    active_provider: str  # 当前活跃的 provider 名称

    def get_active(self) -> ProviderConfig:
        if self.active_provider not in self.providers:
            raise ValueError(f"Active provider '{self.active_provider}' not found")
        return self.providers[self.active_provider]

class ChatModelSettings:
    """支持多 provider 的配置管理"""
    
    def load(self) -> MultiProviderConfig | None:
        """加载多 provider 配置"""
        try:
            with self._lock:
                encrypted = self.path.read_bytes()
            data = json.loads(_dpapi(encrypted, decrypt=True))
            
            providers = {}
            for name, prov_data in data.get("providers", {}).items():
                if all(isinstance(prov_data[k], str) for k in ["base_url", "model_name", "api_key"]):
                    providers[name] = ProviderConfig(
                        name=name,
                        base_url=prov_data["base_url"],
                        model_name=prov_data["model_name"],
                        api_key=prov_data["api_key"]
                    )
            
            if not providers:
                return None
                
            active_provider = data.get("active_provider")
            if not active_provider:
                active_provider = next(iter(providers.keys()))
            
            return MultiProviderConfig(providers, active_provider)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError, KeyError):
            raise SettingsUnavailable("Failed to read provider configuration")
    
    def save_provider(self, name: str, base_url: str, model_name: str, api_key: str | None) -> MultiProviderConfig:
        """保存或更新单个 provider"""
        # 验证输入
        base_url = normalize_model_base_url(base_url)
        if base_url.endswith("/responses"):
            raise ValueError("Enter the base URL without /responses")
        if api_key and any(not 33 <= ord(c) <= 126 for c in api_key):
            raise ValueError("API Key must contain printable ASCII")
        
        with self._lock:
            current = self.load()
            providers = {p.name: {
                "base_url": p.base_url,
                "model_name": p.model_name,
                "api_key": p.api_key
            } for p in (current.providers.values() if current else [])}
            
            # 保留旧的 api_key 如果未提供新的
            if api_key is None and name in providers:
                api_key = providers[name]["api_key"]
            else:
                api_key = api_key or ""
            
            providers[name] = {
                "base_url": base_url,
                "model_name": model_name,
                "api_key": api_key
            }
            
            # 确保活跃 provider 存在
            active_provider = current.active_provider if current else name
            if active_provider not in providers:
                active_provider = name
            
            payload = _dpapi(json.dumps({
                "providers": providers,
                "active_provider": active_provider
            }, ensure_ascii=False).encode(), decrypt=False)
            
            self._write_config(payload)
            return self.load()
    
    def set_active_provider(self, name: str) -> MultiProviderConfig:
        """切换活跃 provider"""
        with self._lock:
            config = self.load()
            if not config or name not in config.providers:
                raise ValueError(f"Provider '{name}' not found")
            
            payload = _dpapi(json.dumps({
                "providers": {p.name: {
                    "base_url": p.base_url,
                    "model_name": p.model_name,
                    "api_key": p.api_key
                } for p in config.providers.values()},
                "active_provider": name
            }, ensure_ascii=False).encode(), decrypt=False)
            
            self._write_config(payload)
            return self.load()
    
    def delete_provider(self, name: str) -> MultiProviderConfig:
        """删除 provider"""
        with self._lock:
            config = self.load()
            if not config or name not in config.providers:
                raise ValueError(f"Provider '{name}' not found")
            
            if len(config.providers) == 1:
                raise ValueError("Cannot delete the last provider")
            
            # 如果删除的是活跃 provider，切换到第一个可用的
            active_provider = config.active_provider
            if active_provider == name:
                remaining = [n for n in config.providers.keys() if n != name]
                active_provider = remaining[0]
            
            providers = {n: {
                "base_url": p.base_url,
                "model_name": p.model_name,
                "api_key": p.api_key
            } for n, p in config.providers.items() if n != name}
            
            payload = _dpapi(json.dumps({
                "providers": providers,
                "active_provider": active_provider
            }, ensure_ascii=False).encode(), decrypt=False)
            
            self._write_config(payload)
            return self.load()
    
    def _write_config(self, payload: bytes) -> None:
        """写配置到磁盘"""
        temporary = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=self.path.parent, delete=False) as f:
                temporary = Path(f.name)
                f.write(payload)
            os.replace(temporary, self.path)
        except OSError:
            raise SettingsUnavailable("Failed to write provider configuration")
        finally:
            if temporary:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)
```

## 2. 前端 API 接口

### 修改 `frontend/src/api.ts`

```typescript
export interface ProviderConfig {
  name: string;
  base_url: string;
  model_name: string;
  has_api_key: boolean;
}

export interface ChatModelConfig {
  providers: ProviderConfig[];
  active_provider: string;
  source: "unconfigured" | "environment" | "workbench";
}

export class ApiClient {
  // 获取所有 providers
  async getChatModelProviders(signal: AbortSignal): Promise<ChatModelConfig> {
    return this.call("GET", "/chat/providers", "", signal);
  }
  
  // 保存 provider
  async saveChatProvider(
    name: string,
    base_url: string,
    modelName: string,
    apiKey: string | null,
    signal: AbortSignal
  ): Promise<ProviderConfig> {
    return this.call("POST", "/chat/providers", {
      name, base_url, model_name: modelName, api_key: apiKey
    }, signal);
  }
  
  // 切换活跃 provider
  async setActiveProvider(name: string, signal: AbortSignal): Promise<void> {
    return this.call("POST", `/chat/providers/${name}/activate`, {}, signal);
  }
  
  // 删除 provider
  async deleteProvider(name: string, signal: AbortSignal): Promise<void> {
    return this.call("DELETE", `/chat/providers/${name}`, "", signal);
  }
}
```

## 3. 前端 UI 组件

### 修改 `frontend/src/ChatModelSettings.tsx`

```typescript
export default function ChatModelSettings({
  client,
  onChanged
}: {
  client: ApiClient;
  onChanged: () => void;
}) {
  const [config, setConfig] = useState<ChatModelConfig | null>(null);
  const [providers, setProviders] = useState<ProviderConfig[]>([]);
  const [activeProvider, setActiveProvider] = useState("");
  
  // 新增 provider 表单
  const [newProviderName, setNewProviderName] = useState("");
  const [newProviderUrl, setNewProviderUrl] = useState("");
  const [newProviderModel, setNewProviderModel] = useState("");
  const [newProviderKey, setNewProviderKey] = useState("");
  
  // 编辑模式
  const [editingName, setEditingName] = useState("");
  const [editUrl, setEditUrl] = useState("");
  const [editModel, setEditModel] = useState("");
  const [editKey, setEditKey] = useState("");
  
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");
  const [status, setStatus] = useState("");

  useEffect(() => {
    const request = new AbortController();
    void client.getChatModelProviders(request.signal)
      .then((cfg) => {
        setConfig(cfg);
        setProviders(cfg.providers);
        setActiveProvider(cfg.active_provider);
      })
      .catch((err) => {
        if (!request.signal.aborted) setError(String(err));
      })
      .finally(() => {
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

  async function addProvider(e: React.FormEvent) {
    e.preventDefault();
    await run(async () => {
      await client.saveChatProvider(
        newProviderName.trim(),
        newProviderUrl.trim(),
        newProviderModel.trim(),
        newProviderKey || null,
        new AbortSignal()
      );
      const cfg = await client.getChatModelProviders(new AbortSignal());
      setProviders(cfg.providers);
      setNewProviderName("");
      setNewProviderUrl("");
      setNewProviderModel("");
      setNewProviderKey("");
      setStatus(`Provider '${newProviderName}' 已添加`);
      onChanged();
    });
  }

  async function switchProvider(name: string) {
    await run(async () => {
      await client.setActiveProvider(name, new AbortSignal());
      const cfg = await client.getChatModelProviders(new AbortSignal());
      setActiveProvider(cfg.active_provider);
      setStatus(`已切换到 '${name}'`);
      onChanged();
    });
  }

  async function removeProvider(name: string) {
    if (!confirm(`确定删除 provider '${name}'？`)) return;
    await run(async () => {
      await client.deleteProvider(name, new AbortSignal());
      const cfg = await client.getChatModelProviders(new AbortSignal());
      setProviders(cfg.providers);
      setActiveProvider(cfg.active_provider);
      setStatus(`Provider '${name}' 已删除`);
      onChanged();
    });
  }

  return (
    <section className="card">
      <h2>对话模型 - 多 Provider</h2>
      
      {/* 现有 providers 列表 */}
      <div>
        <h3>已配置的 Providers</h3>
        {providers.map((prov) => (
          <div key={prov.name} className="provider-item" style={{
            padding: "10px",
            border: "1px solid #ccc",
            marginBottom: "10px",
            backgroundColor: activeProvider === prov.name ? "#f0f0f0" : "white"
          }}>
            <strong>{prov.name}</strong>
            {activeProvider === prov.name && <span> ✓ (活跃)</span>}
            <p>{prov.base_url} / {prov.model_name}</p>
            <div>
              {activeProvider !== prov.name && (
                <button onClick={() => void switchProvider(prov.name)} disabled={busy}>
                  切换到此 Provider
                </button>
              )}
              <button onClick={() => void removeProvider(prov.name)} disabled={busy || providers.length === 1}>
                删除
              </button>
            </div>
          </div>
        ))}
      </div>

      {/* 添加新 provider 表单 */}
      <form onSubmit={addProvider}>
        <h3>添加新 Provider</h3>
        <div>
          <label>Provider 名称:</label>
          <input
            type="text"
            value={newProviderName}
            onChange={(e) => setNewProviderName(e.target.value)}
            placeholder="e.g., anthropic, openai, deepseek"
            required
            disabled={busy}
          />
        </div>
        <div>
          <label>API 基础地址:</label>
          <input
            type="url"
            value={newProviderUrl}
            onChange={(e) => setNewProviderUrl(e.target.value)}
            placeholder="https://api.anthropic.com/v1"
            required
            disabled={busy}
          />
        </div>
        <div>
          <label>模型名称:</label>
          <input
            type="text"
            value={newProviderModel}
            onChange={(e) => setNewProviderModel(e.target.value)}
            placeholder="claude-opus-5-5"
            required
            disabled={busy}
          />
        </div>
        <div>
          <label>API Key:</label>
          <input
            type="password"
            value={newProviderKey}
            onChange={(e) => setNewProviderKey(e.target.value)}
            placeholder="sk-..."
            disabled={busy}
          />
        </div>
        <button type="submit" disabled={busy || !newProviderName.trim()}>
          添加 Provider
        </button>
      </form>

      {error && <div className="error-banner">{error}</div>}
      {status && <div className="ok-banner">{status}</div>}
    </section>
  );
}
```

## 4. 后端路由

### 修改 `core/chat_routes.py`

```python
@app.get("/chat/providers")
async def get_providers(request: Request) -> dict:
    """获取所有 providers"""
    config = settings.load()
    if not config:
        return {"providers": [], "active_provider": "", "source": "unconfigured"}
    
    return {
        "providers": [p.view() for p in config.providers.values()],
        "active_provider": config.active_provider,
        "source": "workbench"
    }

@app.post("/chat/providers")
async def save_provider(request: Request, body: dict) -> dict:
    """保存或更新 provider"""
    name = body.get("name", "").strip()
    base_url = body.get("base_url", "").strip()
    model_name = body.get("model_name", "").strip()
    api_key = body.get("api_key")
    
    if not all([name, base_url, model_name]):
        raise ValueError("name, base_url, model_name are required")
    
    config = settings.save_provider(name, base_url, model_name, api_key)
    return config.get_active().view()

@app.post("/chat/providers/{name}/activate")
async def activate_provider(request: Request, name: str) -> dict:
    """切换活跃 provider"""
    config = settings.set_active_provider(name)
    return {"active_provider": config.active_provider}

@app.delete("/chat/providers/{name}")
async def delete_provider(request: Request, name: str) -> dict:
    """删除 provider"""
    config = settings.delete_provider(name)
    return {"active_provider": config.active_provider}
```

## 5. 使用示例

### 环境变量配置（可选）

```bash
# 仍支持环境变量方式（单个 provider）
PA_MODEL_BASE_URL=https://api.anthropic.com/v1
PA_MODEL_NAME=claude-opus-5-5
PA_API_KEY=sk-ant-...
```

### 工作台 UI 操作

1. 在设置页面"对话模型"中添加多个 providers
2. 每个 provider 可设置不同的 base_url 和 model_name
3. 点击"切换到此 Provider"激活不同的 provider
4. 活跃的 provider 用于后续的对话请求

## 6. 拟议兼容性（待定稿）

- 拟保留单 provider 的使用方式，但旧 DPAPI 配置迁移尚未实现。
- 当前实现是 **工作台 Chat 配置优先于环境配置**，移除工作台配置后恢复环境配置；本草稿原先的“环境变量优先”不是当前行为，也未被确认作为未来改动。
- 多 provider 即时切换尚未实现；上文 API、界面和环境变量示例不代表当前可用入口。
