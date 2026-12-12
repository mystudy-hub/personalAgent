"""Task-level metering of host requests and CLI invocations, independent of artifacts."""

import json
from decimal import Decimal


class CallBudgetExceeded(Exception):
    """The task-wide limit is exhausted, including across engines and retries."""


def validate_prices(prices: dict) -> dict:
    """Optional operator-supplied dollars per million reported input/output tokens."""
    for engine, pair in prices.items():
        if (not isinstance(engine, str) or not engine.strip() or not isinstance(pair, dict)
                or set(pair) != {"input", "output"}
                or not all(type(v) in (int, float) and 0 <= v <= 1_000_000 for v in pair.values())):
            raise ValueError('PA_MODEL_PRICES_USD must map engine IDs to nonnegative input and output rates per million')
    return prices


def token_counts(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    details = raw.get("input_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    fields = {
        "input_tokens": raw.get("input_tokens"),
        "output_tokens": raw.get("output_tokens"),
        "cached_input_tokens": raw.get("cached_input_tokens", cached),
    }
    return {name: value for name, value in fields.items() if type(value) is int and 0 <= value <= 10**12}


def _aggregate(calls):
    totals = {"calls": len(calls)}
    for key in ("input_tokens", "output_tokens", "cached_input_tokens"):
        values = [counts[key] for _, counts in calls if key in counts]
        totals[key] = sum(values) if values else None
        totals[key + "_calls"] = len(values)
    estimates = []
    for reservation, counts in calls:
        prices = reservation.get("prices")
        if prices and "input_tokens" in counts and "output_tokens" in counts:
            estimates.append(sum(Decimal(str(prices[k])) * counts[k + "_tokens"] for k in ("input", "output")))
    totals["priced_calls"] = len(estimates)
    totals["estimated_usd"] = float(sum(estimates) / 1_000_000) if estimates else None
    return totals


RESERVATIONS = ("main.call_reserved", "research.call_reserved", "coding.call_reserved", "review.call_reserved")


def check_budget(db, task, required_calls=1):
    cap = ((task["plan"] or {}).get("workflow") or {}).get("max_model_calls")
    if cap is None:
        return
    # Caller holds BEGIN IMMEDIATE through the reservation, including for parallel nodes.
    count = db.execute(
        """SELECT count(*) FROM events WHERE task_id=? AND kind IN (?,?,?,?)
           AND json_extract(payload, '$.call_id') IS NOT NULL""",
        (task["id"], *RESERVATIONS),
    ).fetchone()[0]
    if count >= cap:
        raise CallBudgetExceeded(f"Task model call budget exhausted ({count}/{cap})")
    if count + required_calls > cap:
        raise CallBudgetExceeded(f"Task model call budget unavailable ({cap - count} left, {required_calls} required)")


def usage_summary(db, task):
    reservations, reports = {}, {}
    legacy = False
    for row in db.execute(
        """SELECT kind, payload FROM events WHERE task_id=? AND kind IN (?,?,?,?,'usage.recorded')
           ORDER BY sequence""", (task["id"], *RESERVATIONS),
    ):
        data = json.loads(row["payload"])
        call_id = data.get("call_id")
        if not call_id:
            if data.get("engine") not in ("host_files", "host_merge"):
                legacy = True
        elif row["kind"] == "usage.recorded":
            reports[call_id] = data["tokens"]
        else:
            reservations[call_id] = data

    groups = {}
    calls = []
    for call_id, data in reservations.items():
        call = (data, reports.get(call_id, {}))
        calls.append(call)
        groups.setdefault((data["role"], data["engine"]), []).append(call)
    return {
        **_aggregate(calls),
        "limit": ((task["plan"] or {}).get("workflow") or {}).get("max_model_calls"),
        "legacy": legacy,
        "breakdown": [
            {"role": role, "engine": engine, **_aggregate(items)}
            for (role, engine), items in groups.items()
        ],
    }
