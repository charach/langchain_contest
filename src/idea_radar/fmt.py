"""화면·텔레그램이 같이 쓰는 표시 형식 (투자 라운드 이름, 금액, Claude 작업 지시서).

LLM에 넘기는 영어 표기(pipeline.stages._round_label)와는 따로 둔다.
"""

from __future__ import annotations

from typing import Any

ROUND_KO = {"pre-seed": "프리시드", "seed": "시드", "series_a": "시리즈 A", "series_b": "시리즈 B",
            "series_c": "시리즈 C", "series_d": "시리즈 D", "series_e_plus": "시리즈 E+", "bridge": "브리지",
            "growth": "그로스", "grant": "보조금", "debt": "대출", "acquisition": "인수", "other": "기타"}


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


def brief_markdown(brief: Any, idea: dict | None = None) -> str:
    """검증 메모의 작업 지시서(build_brief)를 Claude Code에 붙여 넣을 마크다운으로 (DESIGN §2 ③).
    모델은 칸만 채우고 글은 서버가 만든다."""
    if not brief:
        return ""
    b = brief if isinstance(brief, dict) else brief.model_dump()
    idea = idea or {}
    out = [f"# {idea.get('title') or '새 프로젝트'}: 첫 버전 만들기", ""]

    def para(head: str, text: Any) -> None:
        if text:
            out.extend([f"## {head}", str(text).strip(), ""])

    def bullets(head: str, xs: Any) -> None:
        xs = [str(x).strip() for x in (xs or []) if str(x).strip()]
        if xs:
            out.extend([f"## {head}", *[f"- {x}" for x in xs], ""])

    para("무엇을 누구에게", b.get("product"))
    para("첫 사용자", b.get("first_user"))
    para("문제", idea.get("problem"))
    bullets("첫 버전에 넣을 것", b.get("scope_in"))
    bullets("첫 버전에서 뺄 것", b.get("scope_out"))
    para("구성", b.get("stack"))
    steps = b.get("steps") or []
    if steps:
        out.append("## 단계 (순서대로. 한 단계를 끝내고 기준을 확인한 뒤 다음으로 간다)")
        for n, st in enumerate(steps, 1):
            checks = f" (확인할 가설: {', '.join(st.get('checks') or [])})" if st.get("checks") else ""
            out.append(f"{n}. {st.get('goal', '').strip()}{checks}")
            if st.get("done_when"):
                out.append(f"   - 끝 기준: {st['done_when'].strip()}")
        out.append("")
    bullets("먼저 부딪칠 기술 위험", b.get("risks"))
    bullets("내가 직접 구할 것 (없으면 가짜 데이터·목으로 두고 표시해 둔다)", b.get("needs_from_me"))
    para("기간 추정", b.get("estimate"))
    out.append("시작 전에 이 범위로 계획을 먼저 보여 주고, 모르는 것은 추측하지 말고 물어봐 줘.")
    return "\n".join(out).rstrip() + "\n"
