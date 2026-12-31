"""Local chronological time-replay harness for evaluating Better Me without leaking future events."""

from __future__ import annotations

from collections import defaultdict
import json
from pathlib import Path
from typing import Any

from better_me.config import Config
from better_me.engine import BetterMeEngine
from better_me.ingest import ingest_text
from better_me.llm import LLMClient
from better_me.workspace import Workspace


def run_chronological_replay(
    dataset_path: Path,
    workspace: Workspace,
    config: Config,
    *,
    llm_client: LLMClient | None = None,
    wake_hour: str = "22:00:00+08:00",
) -> list[dict[str, Any]]:
    """Replay a chronological JSONL event log day by day, exposing only events up to each day."""
    path = dataset_path.expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Replay dataset not found: {path}")

    events_by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        obj = json.loads(line)
        ts = str(obj.get("timestamp", ""))
        day = ts[:10] if len(ts) >= 10 else "1970-01-01"
        events_by_day[day].append(obj)

    workspace.init()
    engine = BetterMeEngine(workspace, config, llm_client=llm_client)
    report: list[dict[str, Any]] = []

    for day in sorted(events_by_day.keys()):
        day_events = events_by_day[day]
        ingested: list[str] = []
        for idx, ev in enumerate(day_events, start=1):
            rel, created = ingest_text(
                workspace,
                str(ev.get("content", "")),
                source=str(ev.get("source", "replay")),
                actor=str(ev.get("actor", "user")),
                title=str(ev.get("title", f"event-{idx}")),
                timestamp=str(ev.get("timestamp", f"{day}T12:00:00+08:00")),
                sensitivity=str(ev.get("sensitivity", "normal")),
            )
            if created:
                ingested.append(rel)

        before_outputs = set(workspace.list_files("outputs"))
        before_outbox = {it.id for it in workspace.list_outbox()}

        sim_time = f"{day}T{wake_hour}"
        wake_res = engine.wake(trigger=f"replay:{day}", current_time=sim_time)

        after_outputs = set(workspace.list_files("outputs"))
        after_outbox = [it for it in workspace.list_outbox() if it.id not in before_outbox]

        report.append(
            {
                "day": day,
                "ingested_count": len(ingested),
                "steps_used": wake_res.steps_used,
                "commit": wake_res.snapshot.get("commit", ""),
                "new_outputs": sorted(after_outputs - before_outputs),
                "new_outbox": [{"id": it.id, "kind": it.kind, "title": it.title} for it in after_outbox],
                "summary": wake_res.summary,
            }
        )

    return report
