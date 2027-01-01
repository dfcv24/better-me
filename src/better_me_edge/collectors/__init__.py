"""Cross-platform Edge collector plugins."""

from better_me_edge.collectors.agent_logs import AgentLogsCollector
from better_me_edge.collectors.git_docs import GitDocsCollector
from better_me_edge.collectors.wechat_macos import WeChatEdgeCollector, WeChatMacOSEdgeCollector

__all__ = [
    "AgentLogsCollector",
    "GitDocsCollector",
    "WeChatEdgeCollector",
    "WeChatMacOSEdgeCollector",
]
