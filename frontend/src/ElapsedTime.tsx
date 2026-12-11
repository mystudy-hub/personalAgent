import { useEffect, useMemo, useState } from "react";
import { elapsedAt, elapsedSampledAt, formatDuration, isElapsedRunning, type ElapsedSample } from "./elapsed";

interface Props {
  sample: ElapsedSample;
  running?: boolean;
  compact?: boolean;
}

/** Interpolate a server snapshot with a monotonic clock; no per-second API polling. */
export default function ElapsedTime({ sample, running = isElapsedRunning(sample), compact = false }: Props) {
  const anchor = useMemo(() => ({ seconds: sample.elapsed_seconds, at: elapsedSampledAt(sample) }), [sample]);
  const [now, setNow] = useState(() => performance.now());
  useEffect(() => {
    if (!running || anchor.seconds == null) return;
    const update = () => setNow(performance.now());
    update();
    const timer = window.setInterval(update, 1000);
    document.addEventListener("visibilitychange", update);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", update);
    };
  }, [running, anchor]);
  const seconds = elapsedAt(anchor.seconds, running, anchor.at, now);
  return <span>{compact && seconds !== null ? `${seconds.toFixed(1)}s` : formatDuration(seconds)}</span>;
}
