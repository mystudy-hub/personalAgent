import React from "react";
import type { TaskUsage, UsageTotals } from "./api";

const roles: Record<string, string> = { main: "规划", research: "调研", coding: "编码", review: "独立审查" };

function UsageLine({ data }: { data: UsageTotals }) {
  const value = (count: number | null, reported: number) => {
    if (count == null) return "未上报";
    return count.toLocaleString("zh-CN") + (reported < data.calls ? "（" + reported + "/" + data.calls + " 次）" : "");
  };
  return (
    <div className="tabular-nums">
      输入 {value(data.input_tokens, data.input_tokens_calls)} · 输出 {value(data.output_tokens, data.output_tokens_calls)}
      {data.cached_input_tokens != null && <> · 缓存读取 {value(data.cached_input_tokens, data.cached_input_tokens_calls)}</>}
      {data.estimated_usd == null
        ? " · 费用未知"
        : <> · 估算 ${data.estimated_usd.toLocaleString("en-US", { maximumSignificantDigits: 6 })}
          {data.priced_calls < data.calls && <>（仅 {data.priced_calls}/{data.calls} 次）</>}</>}
    </div>
  );
}

export default function TaskUsagePanel({ usage }: { usage: TaskUsage }) {
  if (!usage.calls && usage.legacy) {
    return <p className="muted">旧版任务未记录完整用量，无法汇总模型调用。</p>;
  }
  if (!usage.calls && !usage.limit) return null;
  return (
    <section className="artifact-summary-box mb-sm" aria-label="任务模型用量">
      <div className="row row-between">
        <strong>模型调用 · {usage.calls}{usage.limit != null && " / " + usage.limit} 次</strong>
        {usage.limit != null && <span className="badge">剩余 {Math.max(0, usage.limit - usage.calls)} 次</span>}
      </div>
      {usage.calls > 0 && <>
        <UsageLine data={usage} />
        <details className="mt-xs">
          <summary>按角色和引擎查看 Token 用量</summary>
          {usage.breakdown.map((item) => (
            <div className="mt-xs artifact-text" key={item.role + "/" + item.engine}>
              <strong>{roles[item.role] ?? item.role}</strong> · <code>{item.engine}</code> · {item.calls} 次
              <UsageLine data={item} />
            </div>
          ))}
          <div className="muted text-xs mt-xs">
            按派发后的请求和 CLI 调用计数，含失败、重试与引擎切换。仅汇总已上报的 Token。
            费用按 PA_MODEL_PRICES_USD 估算，未计缓存差价或其他收费。
          </div>
        </details>
      </>}
      {usage.legacy && <div className="muted text-xs">此任务含旧版记录，统计仅覆盖升级后的调用。</div>}
    </section>
  );
}
