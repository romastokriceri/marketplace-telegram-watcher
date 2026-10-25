"""Small, secret-free timing traces for the local checkout agent."""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterator


@dataclass(frozen=True)
class TimingStage:
    name: str
    duration_ms: int
    outcome: str


class CheckoutTrace:
    """Monotonic checkout timings with a compact append-only local log.

    Item URLs, cookies and page content are intentionally never recorded.
    """

    def __init__(self, trace_id: str, *, kind: str) -> None:
        self.trace_id = trace_id
        self.kind = kind
        self.started_at = datetime.now(UTC).isoformat()
        self._started = time.perf_counter()
        self._stages: list[TimingStage] = []

    @contextmanager
    def stage(self, name: str) -> Iterator[None]:
        started = time.perf_counter()
        outcome = "ok"
        try:
            yield
        except Exception:
            outcome = "error"
            raise
        finally:
            self._stages.append(
                TimingStage(
                    name=name,
                    duration_ms=round((time.perf_counter() - started) * 1_000),
                    outcome=outcome,
                )
            )

    def mark(self, name: str, *, outcome: str = "ok") -> None:
        self._stages.append(TimingStage(name=name, duration_ms=0, outcome=outcome))

    @property
    def elapsed_ms(self) -> int:
        return round((time.perf_counter() - self._started) * 1_000)

    def stages(self) -> list[dict[str, object]]:
        return [asdict(stage) for stage in self._stages]

    def persist(self, path: Path, *, result_code: str) -> None:
        """Best-effort JSONL output. A timing failure must not affect checkout."""
        record = {
            "trace_id": self.trace_id,
            "kind": self.kind,
            "started_at": self.started_at,
            "elapsed_ms": self.elapsed_ms,
            "result_code": result_code,
            "stages": self.stages(),
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=True) + "\n")
        except OSError:
            pass
