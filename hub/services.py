"""Wiring for the operations hub: one object holding every store and the supervisor."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from core.config import settings

from .approvals import ApprovalQueue
from .connectors import ConnectorRegistry
from .feedback import FeedbackStore
from .inbound import InboundRegistry
from .llm import AnthropicClient, LLMClient
from .metrics import MetricsStore
from .supervisor import RunStore, Supervisor


@dataclass
class HubServices:
    data_dir: Path
    feedback: FeedbackStore
    approvals: ApprovalQueue
    metrics: MetricsStore
    connectors: ConnectorRegistry
    runs: RunStore
    supervisor: Supervisor
    llm_configured: Callable[[], bool]
    inbound: InboundRegistry

    def prices(self) -> dict:
        return {
            "llm_input_per_mtok_usd": settings.llm_price_input_per_mtok_usd,
            "llm_output_per_mtok_usd": settings.llm_price_output_per_mtok_usd,
            "lipsync_per_generation_usd": settings.lipsync_price_per_generation_usd,
            "web_search_per_1000_usd": settings.web_search_price_per_1000_usd,
        }

    @property
    def files_dir(self) -> Path:
        return self.data_dir / "files"


def build_services(
    data_dir: str | Path | None = None,
    llm_factory: Callable[[], LLMClient] | None = None,
    video_runner: Callable[..., dict] | None = None,
    http_get: Callable[..., Any] | None = None,
    post: Callable[..., int] | None = None,
    wait: Any = None,
    script_reader: Callable[..., Any] | None = None,
) -> HubServices:
    root = Path(data_dir or settings.hub_data_dir)
    feedback = FeedbackStore(root / "feedback.json")
    approvals = ApprovalQueue(root / "approvals.json")
    metrics = MetricsStore(root / "metrics.json")
    connectors = ConnectorRegistry(root / "connectors.json", post=post, wait=wait)
    runs = RunStore(root / "runs")
    inbound = InboundRegistry(root / "inbound.json")
    supervisor = Supervisor(
        runs, approvals, metrics, connectors, feedback,
        llm_factory or AnthropicClient, video_runner=video_runner, http_get=http_get, script_reader=script_reader,
    )
    runs.recover_interrupted()
    configured = (lambda: True) if llm_factory else (lambda: bool(settings.anthropic_api_key))
    return HubServices(root, feedback, approvals, metrics, connectors, runs, supervisor, configured, inbound)
