"""LangSmith: trace 링크와 승인·거절 피드백.

LANGSMITH_API_KEY가 있을 때만 쓴다 (config.setup_tracing이 True를 돌려준 경우).
langsmith는 setup_tracing 뒤에 함수 안에서 불러온다 (환경 변수를 먼저 읽지 않게).
"""

from __future__ import annotations

import logging
import threading

log = logging.getLogger(__name__)

SCORE = {"approve": 1, "edit": 1, "reject": 0}


class LangSmith:
    def __init__(self, project: str, enabled: bool):
        self.project = project
        self.enabled = enabled
        self.project_url: str | None = None     # .../o/<tenant>/projects/p/<project_id>
        self.project_id: str | None = None
        self._client = None
        self._lock = threading.Lock()

    def client(self):
        with self._lock:
            if self._client is None:
                from langsmith import Client
                self._client = Client()
            return self._client

    def resolve_async(self) -> None:
        """프로젝트 주소를 한 번 알아 둔다 (화면이 trace 링크를 만들 수 있게). 실패하면 id만 보인다."""
        if not self.enabled:
            return
        threading.Thread(target=self._resolve, name="langsmith-resolve", daemon=True).start()

    def _resolve(self) -> None:
        try:
            c = self.client()
            proj = c.read_project(project_name=self.project)
            self.project_id = str(proj.id)
            tenant = c._get_tenant_id()   # get_run_url이 쓰는 것과 같은 값 (라이브러리 내부 함수)
            self.project_url = f"{c._host_url}/o/{tenant}/projects/p/{proj.id}"
        except Exception as e:  # noqa: BLE001 — 링크는 없어도 된다
            log.warning("LangSmith 프로젝트 주소를 알 수 없음: %s", e)

    def trace_url(self, trace_id: str | None) -> str | None:
        if not trace_id or not self.project_url:
            return None
        return f"{self.project_url}/r/{trace_id}?poll=true"

    def send_decision(self, trace_id: str | None, decision: str, reason: str | None = None) -> bool:
        """승인·고쳐서 승인 1점, 거절 0점. 사유는 comment로."""
        if not self.enabled or not trace_id or decision not in SCORE:
            return False
        try:
            c = self.client()
            kwargs = {"session_id": self.project_id} if self.project_id else {}
            c.create_feedback(trace_id=trace_id, key="user_decision", score=SCORE[decision],
                              value=decision, comment=reason or None, **kwargs)
            if hasattr(c, "flush"):
                c.flush()
            return True
        except Exception as e:  # noqa: BLE001 — 피드백 실패가 결정을 막지 않게
            log.warning("LangSmith 피드백 실패: %s", e)
            return False
