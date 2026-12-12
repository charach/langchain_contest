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


# ── 검증 ──

class Evidence(BaseModel):
    kind: Literal["ledger", "patent", "paper", "web"]
    ref_id: str = Field(description="ledger: item_id, patent: 출원번호, paper: 논문 id, web: URL")
    quote: str = Field(description="그 출처 원문에 그대로 있는 짧은 인용")
    note: str = ""


class Hypothesis(BaseModel):
    id: str = Field(description="H1, H2, ...")
    status: Literal["지지", "반박", "모름"]
    claim: str
    evidence: list[Evidence] = Field(default_factory=list)


class Existing(BaseModel):
    company_id: int
    level: Literal["같음", "비슷함", "인접"]
    same: str
    diff: str
    item_id: int
    evidence_quote: str


class RedTeam(BaseModel):
    response: Literal["수용", "재반박"]
    objection: str
    evidence: str
    note: str = ""


class Objection(BaseModel):
    strength: Literal["강", "중", "약"] = Field(description="이 반론이 판정을 뒤집을 만한 정도")
    target_hypothesis: str = Field(description="반박하는 가설 id (H1...). 전체에 대한 반론이면 ALL")
    objection: str = Field(description="반론 한두 문장 (한국어)")
    evidence_kind: Literal["ledger", "web", "none"]
    ref_id: str = Field(default="", description="ledger: 한국 뉴스 item_id 또는 해외 회사 C+company_id, web: URL, none: 빈칸")
    quote: str = Field(default="", description="그 출처 원문에 그대로 있는 짧은 인용")


class RedTeamFindings(BaseModel):
    """반론 서브에이전트의 출력."""
    objections: list[Objection] = Field(description="가장 강한 것부터 최대 5개")


class PriorArt(BaseModel):
    tech_startup: bool
    skipped_reason: str = ""
    patents: list[str] = Field(default_factory=list, description="참고한 특허 출원번호")
    papers: list[str] = Field(default_factory=list, description="참고한 논문 id")


class Experiment(BaseModel):
    target_hypothesis: str
    method: str
    detail: str


class SelfCheck(BaseModel):
    passed: bool
    rounds: int
    notes: str = ""


class WatchTerms(BaseModel):
    """감시 검색어 (watchterms.py가 메모 저장 뒤 Haiku로 쓴다). 회사의 한국어 한 줄 요약·키워드에서 찾는다."""
    customer: list[str] = Field(description="누구에게: 업종·고객층·현장 2~5개 (1~3단어)")
    problem: list[str] = Field(description="무엇을 어떻게: 이 아이디어만의 문제·방식 3~6개 (1~3단어)")


class PrefRule(BaseModel):
    rule: str = Field(description="다음 탐색·검증에서 따를 취향 규칙 한 문장 (150자 안)")
    evidence: list[str] = Field(description="이 규칙의 근거가 된 이유 id 2개 이상 (입력에 나온 D…·A… 그대로)")


class PrefsOutput(BaseModel):
    """취향 정리 (prefs.py): 넘기기·보관·거절 이유에서 반복되는 취향을 규칙으로. 패턴이 없으면 빈 목록."""
    rules: list[PrefRule] = Field(description="새 규칙 0~2개")


class BuildStep(BaseModel):
    goal: str = Field(description="이 단계에서 Claude가 만들 것 (한두 문장)")
    done_when: str = Field(description="끝났다고 볼 기준: 누가 무엇을 할 수 있으면 되는가")
    checks: list[str] = Field(description="이 단계로 확인하는 가설 id (H2 등). 없으면 빈 목록")


class BuildBrief(BaseModel):
    """Claude Code에 그대로 넘길 작업 지시서 (brief.py가 메모 저장 뒤 따로 쓴다). 붙여 넣을 마크다운은 서버가 만든다
    (fmt.brief_markdown). 메모 스키마에 넣으면 구조화 출력 문법이 한도를 넘어서 따로 둔다."""
    product: str = Field(description="무엇을 누구에게 파는가, 한두 문장")
    first_user: str = Field(description="첫 사용자(고객)와 그가 첫 버전으로 하는 일")
    scope_in: list[str] = Field(description="첫 버전에 넣을 것 3~6개")
    scope_out: list[str] = Field(description="첫 버전에서 일부러 뺄 것")
    steps: list[BuildStep] = Field(description="순서대로 만들 단계 3~6개. 조건부면 첫 단계가 조건의 가설을 확인한다")
    stack: str = Field(description="구성(언어·저장소·배포·외부 API). 프로필의 기술에 맞춘다")
    needs_from_me: list[str] = Field(description=(
        "Claude가 못 해서 내가 직접 구해야 하는 것 (고객 인터뷰·현장 데이터·계정·계약·면허·하드웨어)"))
    risks: list[str] = Field(description="만들면서 먼저 부딪칠 기술 위험")
    estimate: str = Field(description="프로필의 만드는 방식 기준 첫 버전까지 기간 추정과 그 이유")


class ValidateOutput(BaseModel):
    verdict: Literal["해볼 만함", "조건부", "접기 권장"]
    condition: str = Field(default="", description="조건부일 때: 가설 번호(H2 등)와, 어떤 결과면 해볼 만함이고 어떤 결과면 접기인지. 좁힌 방향 때문에 조건부면 그 방향")
    hypotheses: list[Hypothesis]
    existing: list[Existing] = Field(default_factory=list)
    red_team: list[RedTeam] = Field(default_factory=list)
    prior_art: PriorArt
    unknowns: list[str] = Field(default_factory=list)
    next_experiments: list[Experiment] = Field(description="가장 약한 가설을 가장 싸게 확인하는 방법 3개")
    coverage_note: str = Field(description="장부의 범위와 한계 (나라 수·기간, 투자받은 회사만 있음 등)")
    self_check: SelfCheck



# ── 감시 ──

class Affected(BaseModel):
    hypothesis_id: str
    change: str


class Match(BaseModel):
    company_id: int
    idea_id: int
    item_id: int
    evidence_quote: str


class WatchOutput(BaseModel):
    action: Literal["제안", "침묵"]
    reason: str
    match: Match | None = None
    affected: list[Affected] = Field(default_factory=list)
    memo_patch: str | None = Field(default=None, description="메모에 반영할 변경점 (제안일 때)")
