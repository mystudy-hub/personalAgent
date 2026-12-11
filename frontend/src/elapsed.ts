export interface ElapsedSample {
  elapsed_seconds?: number | null;
  elapsed_running?: boolean;
  status?: string;
}

const sampledAt = new WeakMap<object, number>();

/** Stamp at API receipt, so opening a panel later does not restart a stale sample. */
export function rememberElapsedSamples(value: unknown, now = performance.now()): void {
  if (!value || typeof value !== "object") return;
  if ("elapsed_seconds" in value) sampledAt.set(value, now);
  for (const child of Object.values(value)) rememberElapsedSamples(child, now);
}

export function elapsedSampledAt(sample: ElapsedSample): number {
  if (!sampledAt.has(sample)) sampledAt.set(sample, performance.now());
  return sampledAt.get(sample)!;
}

export function isElapsedRunning(sample: ElapsedSample): boolean {
  return sample.elapsed_running ?? ["RUNNING", "PLANNING", "REVIEWING"].includes(sample.status ?? "");
}

export function elapsedAt(seconds: number | null | undefined, running: boolean, sampledAt: number, now: number): number | null {
  if (seconds === undefined || seconds === null || !Number.isFinite(seconds)) return null;
  return Math.max(0, seconds) + (running ? Math.max(0, now - sampledAt) / 1000 : 0);
}

export function formatDuration(seconds: number | null | undefined): string {
  if (seconds === undefined || seconds === null) return "-";
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  const whole = Math.round(seconds);
  return `${Math.floor(whole / 60)}m${whole % 60}s`;
}
