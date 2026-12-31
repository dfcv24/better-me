"""Local chronological time-replay harness for evaluating Better Me without leaking future events."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any

from better_me.config import Config
from better_me.engine import BetterMeEngine
from better_me.ingest import ingest_text
from better_me.llm import LLMClient
from better_me.workspace import Workspace


def _parse_iso_dt(raw: str, default_tz: Any) -> datetime | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=default_tz)
        return dt.astimezone(default_tz)
    except ValueError:
        return None


def run_chronological_replay(
    dataset_path: Path,
    workspace: Workspace,
    config: Config,
    *,
    llm_client: LLMClient | None = None,
    wake_hour: str = "22:00:00+08:00",
) -> list[dict[str, Any]]:
    """Replay a chronological JSONL event log day by day, exposing only events up to each day's wake_hour."""
    path = dataset_path.expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Replay dataset not found: {path}")

    ref_wake = datetime.fromisoformat(f"2000-01-01T{wake_hour}".replace("Z", "+00:00"))
    wake_tz = ref_wake.tzinfo or timezone.utc
    wake_hms = ref_wake.timetz().replace(tzinfo=None)

    events_by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        obj = json.loads(line)
        raw_ts = obj.get("timestamp")
        ts_str = str(raw_ts).strip() if raw_ts is not None else ""
        dt = _parse_iso_dt(ts_str, wake_tz)
        if dt is not None:
            bucket_date = dt.date()
            # Events occurring AFTER today's wake_hour belong to the next day's wakeup (zero future leak)
            if dt.time() > wake_hms:
                bucket_date = bucket_date + timedelta(days=1)
            day = bucket_date.isoformat()
        else:
            day = ts_str[:10] if len(ts_str) >= 10 else "1970-01-01"
        events_by_day[day].append(obj)

    workspace.init()
    engine = BetterMeEngine(workspace, config, llm_client=llm_client)
    report: list[dict[str, Any]] = []

    for day in sorted(events_by_day.keys()):
        day_events = events_by_day[day]
        ingested: list[str] = []
        for idx, ev in enumerate(day_events, start=1):
            raw_ts = ev.get("timestamp")
            eff_ts = str(raw_ts).strip() if (raw_ts is not None and str(raw_ts).strip()) else f"{day}T12:00:00+08:00"
            raw_tags = ev.get("tags")
            tags = [str(t).strip() for t in raw_tags if str(t).strip()] if isinstance(raw_tags, list) else None
            rel, created = ingest_text(
                workspace,
                str(ev.get("content", "")),
                source=str(ev.get("source", "replay")),
                actor=str(ev.get("actor", "user")),
                title=str(ev.get("title", f"event-{idx}")),
                timestamp=eff_ts,
                sensitivity=str(ev.get("sensitivity", "normal")),
                tags=tags,
            )
            if created:
                ingested.append(rel)

        before_outputs = set(workspace.list_files("outputs"))
        before_outbox = {it.id for it in workspace.list_outbox()}

        sim_time = f"{day}T{wake_hour}"
        total_steps = 0
        last_wake = engine.wake(trigger=f"replay:{day}", current_time=sim_time)
        total_steps += last_wake.steps_used
        # Drain remaining batches if day had >40 items / >350k chars (bounded against infinite stall)
        prev_rem = last_wake.remaining_inbox_count
        while prev_rem > 0:
            nxt_wake = engine.wake(trigger=f"replay:{day}", current_time=sim_time)
            total_steps += nxt_wake.steps_used
            last_wake = nxt_wake
            if nxt_wake.remaining_inbox_count >= prev_rem:
                break
            prev_rem = nxt_wake.remaining_inbox_count

        after_outputs = set(workspace.list_files("outputs"))
        after_outbox = [it for it in workspace.list_outbox() if it.id not in before_outbox]

        report.append(
            {
                "day": day,
                "ingested_count": len(ingested),
                "steps_used": total_steps,
                "commit": last_wake.snapshot.get("commit", ""),
                "new_outputs": sorted(after_outputs - before_outputs),
                "new_outbox": [{"id": it.id, "kind": it.kind, "title": it.title} for it in after_outbox],
                "summary": last_wake.summary,
            }
        )

    return report
