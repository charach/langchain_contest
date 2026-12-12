"""화면·텔레그램이 같이 쓰는 표시 형식 (투자 라운드 이름, 금액).

LLM에 넘기는 영어 표기(pipeline.stages._round_label)와는 따로 둔다.
"""

from __future__ import annotations

from typing import Any

ROUND_KO = {"pre-seed": "프리시드", "seed": "시드", "series_a": "시리즈 A", "series_b": "시리즈 B",
            "series_c": "시리즈 C", "series_d": "시리즈 D", "series_e_plus": "시리즈 E+", "bridge": "브리지",
            "growth": "그로스", "grant": "보조금", "debt": "대출"}


def round_ko(key: Any) -> str:
    """라운드 코드(series_a 등)를 한국어로. 모르는 코드는 그대로, 없으면 빈 글."""
    return ROUND_KO.get(key, key) if key else ""


def amount(v: Any) -> str:
    """달러 금액을 짧게 ($3.5M, $800K). 숫자가 아니면 빈 글."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return ""
    if x >= 1e6:
        return f"${x / 1e6:,.1f}M"
    if x >= 1e3:
        return f"${x / 1e3:,.0f}K"
    return f"${x:,.0f}"
