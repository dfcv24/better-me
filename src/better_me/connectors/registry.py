"""Connector registry — add new sources (WeChat, Recorder, etc.) here without touching core engine/scheduler."""

from __future__ import annotations

from better_me.config import Config
from better_me.connectors.base import SourceConnector
from better_me.connectors.feishu import FeishuConnector
from better_me.connectors.wechat import WeChatConnector
from better_me.workspace import Workspace


def build_connectors(workspace: Workspace, config: Config) -> list[SourceConnector]:
    """Instantiate all registered connectors for the workspace."""
    return [
        FeishuConnector(workspace, config),
        WeChatConnector(workspace, config),
    ]
