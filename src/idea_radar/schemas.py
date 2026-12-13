"""에이전트 구조화 출력 (DESIGN §6 "구조화 출력").

판정 칸을 이유 칸보다 앞에 둔다 (Go 레이더 배치에서 이유가 비는 문제가 있었다).
id 칸은 반드시 도구 결과에 나온 id를 쓴다. 서버(judge)가 실제로 있는지, 인용이 원문에 있는지 검사한다.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

KrExists = Literal["있음", "비슷함", "없음", "모름"]


# ── 탐색 ──

class Insight(BaseModel):
    kind: Literal["옮기기", "좁히기", "빌려오기", "관점"]
    text: str = Field(description="가져올 인사이트 한두 문장 (한국어)")
    item_id: int = Field(description="근거 기사의 item_id (get_company 결과에 있는 것)")
    evidence_quote: str = Field(description="그 기사 원문에 그대로 있는 짧은 인용 (번역하지 않는다)")


class Novelty(BaseModel):
    similar_in_ledger: list[int] = Field(description="장부에서 찾은 비슷한 회사의 company_id. 열어서 고객·문제가 정말 같은지 비교한 것만")
    kr_exists: KrExists
    note: str = Field(description="비슷한 회사와 무엇이 같고 다른지, 한국 유사 서비스 근거")


class IdeaDraft(BaseModel):
    title: str = Field(description="한 줄 아이템 이름, 공백 포함 40자 이내")
    problem: str
    customer: str
    approach: str
    why_now: str
    korea_diff: str = Field(description="한국에서의 차별점")


CardKind = Literal["사업", "아이디어", "혁신"]


class ExploreOutput(BaseModel):
    action: Literal["카드", "침묵", "보류"]
    card_kind: CardKind | None = Field(
        default=None,
        description="카드일 때만. 사업: 새롭지 않아도 작은 팀이 만들어 팔 수 있음 · 아이디어: 나에게 신박함 · "
                    "혁신: 직접은 못 하지만 정말 혁신적(초안 없음, 참고용)")
    reason: str = Field(description="이 판단의 이유. 카드면 왜 이 종류인지, 침묵이면 어떤 침묵 사유인지 "
                                    "(관심 없음·넘긴 것과 비슷함·내 아이디어와 같음·중복)")
    novelty: Novelty
    insights: list[Insight] = Field(default_factory=list, description="카드일 때만. 1~3개")
    related_ideas: list[int] = Field(default_factory=list, description="이어지는 내 아이디어의 idea_id")
    idea_draft: IdeaDraft | None = Field(default=None, description="사업·아이디어 카드일 때만 (혁신 카드는 비운다)")


# ── 기술 가능성 조사 (내부 이름 validate, 2026-12-13) ──

class Evidence(BaseModel):
    kind: Literal["ledger", "patent", "paper", "web"]
    ref_id: str = Field(description="ledger: item_id, patent: 출원번호, paper: 논문 id, web: URL")
    quote: str = Field(description="그 출처 원문에 그대로 있는 짧은 인용")
    note: str = ""


class TechElement(BaseModel):
    element: str = Field(description="성패를 가르는 핵심 기술 요소 (예: 영상에서 양손 동작 구간 나누기)")
    state: str = Field(description="현재 수준 한두 문장. 벤치마크·논문의 수치와 그 조건(데이터셋·환경)을 쓴다")
    evidence: list[Evidence] = Field(description="수준의 근거 1개 이상")


class Reuse(BaseModel):
    name: str = Field(description="오픈소스·모델·API·데이터셋·서비스 이름")
    kind: Literal["오픈소스", "모델", "API", "데이터셋", "서비스"]
    url: str = Field(default="", description="이 조사의 웹 검색 결과·논문 조회에 실제로 나온 URL만. 없으면 빈칸")
    use_for: str = Field(description="어느 기술 요소에 무엇으로 쓰나")
    note: str = Field(default="", description="제약: 라이선스·한도·입력 조건")


class UnitCost(BaseModel):
    unit: str = Field(description="건당 단위 (예: 영상 1분, 문서 1장)")
    usd_low: float | None = Field(default=None, description="단위당 비용 하한 (USD). 모르면 비운다")
    usd_high: float | None = Field(default=None, description="단위당 비용 상한 (USD)")
    calc: str = Field(description="계산식 문장: 단가 × 사용량. 모르면 범위와 그 이유")
    evidence: list[Evidence] = Field(default_factory=list, description="단가의 출처")


class Hardest(BaseModel):
    part: str = Field(description="3개월 안에 가장 막히기 쉬운 곳 하나")
    why: str = Field(description="왜 막히나 (수치·조건)")
    data_needed: str = Field(description="그것을 넘는 데 필요한 데이터")


class Scope3m(BaseModel):
    core_feasible: bool = Field(description="핵심 기능이 혼자 Claude Code로 3개월 안에 되는가")
    in_scope: list[str] = Field(description="3개월 안에 되는 것")
    out_of_scope: list[str] = Field(description="3개월 안에 안 되는 것")
    why: str = Field(description="핵심이 되는지(안 되는지)의 이유")


class Hypothesis(BaseModel):
    id: Literal["H5", "H7", "H8"]
    status: Literal["지지", "반박", "모름"]
    claim: str
    evidence: list[Evidence] = Field(default_factory=list)


class FeasibilityOutput(BaseModel):
    """기술 가능성 메모 (DESIGN §2 ③). 질문: 혼자 Claude Code로 3개월 안에 만들 수 있나, 어디서 막히나."""
    action: Literal["조사", "건너뜀"] = Field(description="기술 미지수가 없으면 건너뜀")
    skip_reason: str = Field(default="", description="건너뜀일 때: 무엇이 왜 흔한 기술인지 한두 문장")
    core_tech: list[TechElement] = Field(default_factory=list, description="핵심 기술 요소 2~4개와 현재 수준")
    reuse: list[Reuse] = Field(default_factory=list, description="가져다 쓸 것")
    unit_cost: UnitCost | None = None
    hardest: Hardest | None = Field(default=None, description="가장 어려운 부분. 조사했으면 비울 수 없다")
    scope_3m: Scope3m | None = None
    needs_from_me: list[str] = Field(default_factory=list, description="내가 직접 구해야 하는 것 (데이터·허가·계정·하드웨어)")
    unverified: list[str] = Field(default_factory=list, description="확인하지 못한 것")
    hypotheses: list[Hypothesis] = Field(default_factory=list, description="H5·H8은 꼭, H7은 특허를 봤을 때")
    patent_note: str = Field(default="", description="특허 확인 결과 한 줄. 키가 없으면 \"특허: 확인 안 함(키 없음)\"")


class Objection(BaseModel):
    strength: Literal["강", "중", "약"] = Field(description="이 반론이 3개월 판단·가장 어려운 부분·원가를 바꿀 만한 정도")
    target: str = Field(description="반박하는 주장 (기술 요소 이름, 가져다 쓸 것 이름, 원가, H5·H8)")
    objection: str = Field(description="반론 한두 문장 (한국어)")
    evidence_kind: Literal["paper", "web", "none"]
    ref_id: str = Field(default="", description="paper: 논문 id, web: URL, none: 빈칸")
    quote: str = Field(default="", description="그 출처 원문에 그대로 있는 짧은 인용")


class RedTeamFindings(BaseModel):
    """반론 서브에이전트의 출력 (설정 agent.feasibility.red_team일 때만)."""
    objections: list[Objection] = Field(description="가장 강한 것부터 최대 5개")


class WatchTerms(BaseModel):
    """감시 검색어 (watchterms.py가 아이디어 본문으로 Haiku 1회). 회사의 한국어 한 줄 요약·키워드에서 찾는다."""
    customer: list[str] = Field(description="누구에게: 업종·고객층·현장 2~5개 (1~3단어)")
    problem: list[str] = Field(description="무엇을 어떻게: 이 아이디어만의 문제·방식 3~6개 (1~3단어)")


class PrefRule(BaseModel):
    rule: str = Field(description="다음 탐색·조사에서 따를 취향 규칙 한 문장 (150자 안)")
    evidence: list[str] = Field(description="이 규칙의 근거가 된 이유 id 2개 이상 (입력에 나온 D…·A… 그대로)")


class PrefsOutput(BaseModel):
    """취향 정리 (prefs.py): 넘기기·보관·거절 이유에서 반복되는 취향을 규칙으로. 패턴이 없으면 빈 목록."""
    rules: list[PrefRule] = Field(description="새 규칙 0~2개")


class BuildStep(BaseModel):
    goal: str = Field(description="이 단계에서 Claude가 만들 것 (한두 문장)")
    done_when: str = Field(description="끝났다고 볼 기준: 누가 무엇을 할 수 있으면 되는가")
    checks: list[str] = Field(description="이 단계로 확인하는 메모의 가설 id (H5·H7·H8). 없으면 빈 목록")


class BuildBrief(BaseModel):
    """Claude Code에 그대로 넘길 작업 지시서 (brief.py가 기술 메모 저장 뒤 따로 쓴다). 붙여 넣을 마크다운은 서버가 만든다
    (fmt.brief_markdown). 메모 스키마에 넣으면 구조화 출력 문법이 커져서 따로 둔다."""
    product: str = Field(description="무엇을 누구에게 파는가, 한두 문장")
    first_user: str = Field(description="첫 사용자(고객)와 그가 첫 버전으로 하는 일")
    scope_in: list[str] = Field(description="첫 버전에 넣을 것 3~6개")
    scope_out: list[str] = Field(description="첫 버전에서 일부러 뺄 것")
    steps: list[BuildStep] = Field(description="순서대로 만들 단계 3~6개. 첫 단계는 가장 어려운 부분을 먼저 확인한다")
    stack: str = Field(description="구성(언어·저장소·배포·외부 API). 메모의 가져다 쓸 것을 이름으로 넣는다")
    needs_from_me: list[str] = Field(description=(
        "Claude가 못 해서 내가 직접 구해야 하는 것 (고객 인터뷰·현장 데이터·계정·계약·면허·하드웨어)"))
    risks: list[str] = Field(description="만들면서 먼저 부딪칠 기술 위험 (메모의 가장 어려운 부분 포함)")
    estimate: str = Field(description="프로필의 만드는 방식 기준 첫 버전까지 기간 추정과 그 이유")


# ── 감시 거르기 (watch.py, 2026-12-13) ──

class WatchCheck(BaseModel):
    """새 회사가 내 아이디어와 겹치는가 (Haiku 1회). 같음·비슷함이면 서버가 아이디어의 참고 목록에 더한다."""
    level: Literal["같음", "비슷함", "무관"] = Field(
        description="같음: 같은 고객의 같은 문제를 같은 방식으로 · 비슷함: 고객이나 방식 중 하나가 같음 · 무관: 말만 겹침")
    note: str = Field(description="한 줄: 무엇이 같고 무엇이 다른가 (한국어)")
    item_id: int = Field(description="근거 기사의 item_id (입력에 나온 것). 무관이면 0")
    evidence_quote: str = Field(description="그 기사 원문에 그대로 있는 짧은 인용. 무관이면 빈칸")
