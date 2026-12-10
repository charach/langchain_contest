"""수집 계층: 허가 소스 수집 → items 저장 → 중복·상태 분류·사전 차단 (DESIGN §4).

바깥 요청은 egress만 한다. 판정 규칙(규칙 0·0b, 해커톤 규모)은 judge에 있다.
"""

from .cycle import CycleReport, format_report, run_collect

__all__ = ["CycleReport", "format_report", "run_collect"]
