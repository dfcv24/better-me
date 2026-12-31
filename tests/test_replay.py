"""Tests for the chronological local time-replay harness."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from better_me.config import Config
from better_me.llm import LLMResponse, ScriptedMockClient
from better_me.replay import run_chronological_replay
from better_me.workspace import Workspace


class TestReplay(unittest.TestCase):
    def test_chronological_replay_hides_future_days(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Workspace(Path(tmp) / "replay-ws")
            cfg = Config(provider="mock", model="mock-v1", is_local_model=True, workspace_dir=ws.root)
            sample = Path(__file__).resolve().parent.parent / "examples" / "sample_replay.jsonl"

            mock = ScriptedMockClient(
                responses=[
                    LLMResponse(content="Day 1 digested."),
                    LLMResponse(content="Day 2 digested."),
                    LLMResponse(content="Day 3 digested."),
                ]
            )
            report = run_chronological_replay(sample, ws, cfg, llm_client=mock)

            self.assertEqual([r["day"] for r in report], ["2026-12-21", "2026-12-22", "2026-12-23"])
            # Day 1 prompt must NOT contain Day 3's "客户B" or "骑士制度"!
            day1_prompt = mock.calls[0][1]["content"]
            self.assertIn("周一经营会", day1_prompt)
            self.assertNotIn("客户B", day1_prompt)
            self.assertNotIn("骑士制度", day1_prompt)

            # Day 3 prompt sees Day 3 events
            day3_prompt = mock.calls[2][1]["content"]
            self.assertIn("客户B", day3_prompt)
            self.assertIn("骑士制度", day3_prompt)


if __name__ == "__main__":
    unittest.main()
