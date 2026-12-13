"""Messages API 가짜 클라이언트 (네트워크 없음). 지시서·감시 검색어·감시 거르기·취향 정리 테스트가 같이 쓴다.
2026-12-13 test_analysis.py를 지우면서 여기로 옮겼다."""

import json


class FakeMessages:
    def __init__(self, out):
        self.out = out
        self.calls: list[dict] = []

    def create(self, **params):
        self.calls.append(params)
        return {"content": [{"type": "thinking", "thinking": "..."}, {"type": "text", "text": json.dumps(self.out)}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 2000, "output_tokens": 800, "cache_read_input_tokens": 0,
                          "cache_creation_input_tokens": 6000}}


class FakeClient:
    def __init__(self, out):
        self.messages = FakeMessages(out)
