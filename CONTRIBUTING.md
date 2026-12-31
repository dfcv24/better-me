# Contributing to Better Me

Thank you for your interest in contributing to Better Me!

## Design Philosophy (Read Before Coding)

Better Me follows **The Bitter Lesson** and three core first principles (see [docs/01-product-principles.md](docs/01-product-principles.md) and [docs/04-brain-edge-architecture.md](docs/04-brain-edge-architecture.md)):

- **Keep the core minimal and model-agnostic**: Put deterministic infrastructure (storage, sandboxes, redaction, offline queues, protocol schemas) in code; leave judgment, compression, attention filtering, and phrasing to frontier models.
- **No hardcoded career skills or keyword blacklists**: Better Me must adapt naturally across professions.
- **Strict Brain / Edge separation**: `better_me_edge` must stay lightweight with **zero LLM SDKs, zero `workspace/` writes, and zero Brain coupling**. `better_me_protocol` must remain zero-dependency pure stdlib Python.
- **Hard security boundaries live in code**: Never weaken `guard.py`, `redact.py`, path sandboxes, or `local_only` blocking.

## Local Development Setup

Requires **Python 3.12+**:

```bash
git clone https://github.com/dfcv24/better-me.git
cd better-me

# Run the full test suite (zero third-party deps required for core tests!)
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## Ways to Contribute

1. **New Edge Collectors** (`src/better_me_edge/collectors/` or standalone scripts using `docs/openapi.yaml`):
   - Great ideas: Cursor logs, Obsidian vaults, macOS iMessage (read-only), Slack/Discord, Gmail/Calendar, Omi/Whisper voice transcript streams.
   - See [examples/custom_collector.py](examples/custom_collector.py) for a 50-line template.
2. **New Optional External Push/Chat Channels** (`src/better_me/channels.py`):
   - Great ideas: Slack Bot, Discord Bot, DingTalk, WeCom, Email digest.
3. **Cross-Platform Packaging & i18n**:
   - Improving Windows tray UX, Homebrew tap, NAS templates, or localization.
4. **Tests & Evaluation Scenarios**:
   - Adding anonymized chronological replay scenarios under `examples/` or edge-case unit tests.

## Pull Request Checklist

- [ ] Rebased on latest `main` (`git pull --rebase`)
- [ ] All unit tests pass (`PYTHONPATH=src python3 -m unittest discover -s tests -v`)
- [ ] New behavior is covered by focused unit tests
- [ ] No secrets, `.env`, `workspace/`, or personal data included in the diff
- [ ] Keeps `better_me_protocol` and `better_me_edge` free of heavy third-party dependencies
