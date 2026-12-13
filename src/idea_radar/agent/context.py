"""실행마다 그래프에 넘기는 값 (`context_schema`). 도구·미들웨어가 runtime.context로 읽는다."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Task = Literal["explore", "validate", "techcheck"]   # validate = 기술 가능성 조사 (내부 이름은 그대로), techcheck = 회사 기술 조사 (2026-12-13)


@dataclass
class Ctx:
    user_id: str        # /memories/ 구분. 영문·숫자·-_.@+:~ 만
    task: Task
    event_id: int
    run_id: int
