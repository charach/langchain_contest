"""승인 결정 처리 (백그라운드).

Runner.decide는 에이전트를 재개해 모델을 부르므로 요청 안에서 기다리지 않는다.
작업은 한 줄로 세워 하나씩 처리한다 (같은 thread를 동시에 재개하지 않게). 기록은 메모리에만 둔다.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable

log = logging.getLogger(__name__)
KEEP = 30


@dataclass
class Job:
    id: int
    action_id: int
    run_id: int
    kind: str
    decision: dict
    trace_id: str | None
    status: str = "queued"          # queued/running/done/error
    error: str | None = None
    feedback_sent: bool = False
    created: float = field(default_factory=time.time)
    finished: float | None = None

    @property
    def active(self) -> bool:
        return self.status in ("queued", "running")


class Jobs:
    def __init__(self, decide: Callable[[int, dict], None], send_feedback: Callable[..., bool] | None = None):
        self._decide = decide
        self._feedback = send_feedback
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="decide")
        self._jobs: OrderedDict[int, Job] = OrderedDict()
        self._lock = threading.Lock()
        self._seq = 0

    def submit(self, action_id: int, run_id: int, kind: str, decision: dict, trace_id: str | None) -> Job:
        with self._lock:
            if any(j.action_id == action_id and j.active for j in self._jobs.values()):
                raise ValueError(f"승인 대기 {action_id}는 이미 처리 중")
            self._seq += 1
            job = Job(self._seq, action_id, run_id, kind, decision, trace_id)
            self._jobs[job.id] = job
            while len(self._jobs) > KEEP:
                oldest = next(iter(self._jobs))
                if self._jobs[oldest].active:
                    break
                self._jobs.pop(oldest)
        self._pool.submit(self._run, job)
        return job

    def _run(self, job: Job) -> None:
        job.status = "running"
        recorded = True
        try:
            self._decide(job.action_id, job.decision)
            job.status = "done"
        except Exception as e:  # noqa: BLE001 — 화면에 사유를 보인다
            log.exception("결정 처리 실패 (action %s)", job.action_id)
            job.status = "error"
            job.error = f"{type(e).__name__}: {e}"[:600]
            recorded = not isinstance(e, ValueError)   # ValueError는 결정을 기록하기 전에 난다 (없음·이미 결정됨)
        finally:
            job.finished = time.time()
        if self._feedback and recorded:
            job.feedback_sent = self._feedback(job.trace_id, job.decision["type"], job.decision.get("message"))

    def recent(self) -> list[Job]:
        with self._lock:
            return list(reversed(self._jobs.values()))

    def active_for_runs(self) -> dict[int, Job]:
        return {j.run_id: j for j in self.recent() if j.active}

    def any_active(self) -> bool:
        return any(j.active for j in self.recent())

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)
