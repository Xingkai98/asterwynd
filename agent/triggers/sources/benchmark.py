"""Reserved benchmark trigger source interface (S3: not implemented)."""
from __future__ import annotations

from agent.triggers.sources.base import ReservedTriggerSource


class BenchmarkTriggerSource(ReservedTriggerSource):
    kind = "benchmark"
