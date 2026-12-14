"""에이전트 구조화 출력 (DESIGN §6 "구조화 출력").

판정 칸을 이유 칸보다 앞에 둔다 (Go 레이더 배치에서 이유가 비는 문제가 있었다).
id 칸은 반드시 도구 결과에 나온 id를 쓴다. 서버(judge)가 실제로 있는지, 인용이 원문에 있는지 검사한다.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_serializer, model_validator

# ── 탐색 ──

class Insight(BaseModel):
    kind: Literal["옮기기", "좁히기", "빌려오기", "관점"]
    text: str = Field(description="가져올 인사이트 한두 문장 (한국어)")
    item_id: int = Field(description="근거 기사의 item_id (get_company 결과에 있는 것)")
    evidence_quote: str = Field(description="그 기사 원문에 그대로 있는 짧은 인용 (번역하지 않는다)")


class KrSimilar(BaseModel):
    """한국에서 비슷한 곳 1개 (DESIGN §2 ① "한국 비교", 2026-12-13 저녁). 근거는 인사이트와 같은 형식(item_id + 원문 인용)."""
    name: str = Field(description="한국 서비스·회사 이름 (근거 기사에 나온 대로)")
    what: str = Field(description="무엇이 비슷하고 무엇이 다른지 한 문장 (고객·문제·방식)")
    item_id: int = Field(description="근거 한국 기사의 item_id (search_korea 결과, 또는 get_company의 kr_matches에 있는 것)")
    evidence_quote: str = Field(description="그 기사 원문에 그대로 있는 짧은 인용 (이 서비스를 가리키는 문장, 번역하지 않는다)")


class Novelty(BaseModel):
    """겹침과 한국 비교. 2026-12-13 저녁에 kr_exists 라벨(있음·비슷함·없음·모름)을 kr_similar·kr_diff로 바꿨다:
    라벨은 서버가 만든다 (web.data.card_kr). 새 칸은 기본값 없는 필수 칸이다 (구조화 출력 문법 한도: 선택 칸을 줄인다)."""
    similar_in_ledger: list[int] = Field(description="장부에서 찾은 비슷한 회사의 company_id. 열어서 고객·문제가 정말 같은지 비교한 것만")
    kr_similar: list[KrSimilar] = Field(description="한국에서 비슷한 곳 0~3개. 근거 한국 기사가 있는 것만. 못 찾으면 빈 목록")
    kr_diff: str = Field(description="한국에서의 차별점: 이 아이템을 한국에서 할 때 무엇이 다른가·어디가 빈자리인가 "
                                     "(카드면 꼭 쓴다. 침묵·보류는 빈칸)")
    note: str = Field(description="장부의 비슷한 회사와 무엇이 같고 다른지, 그리고 한국 검색 기록 "
                                  "(쓴 검색어와 결과. 못 찾았으면 \"한국: 찾지 못함 (검색어: …)\")")


CardKind = Literal["사업", "아이디어", "혁신"]


class ExploreOutput(BaseModel):
    action: Literal["카드", "침묵", "보류"]
    card_kind: CardKind | None = Field(
        default=None,
        description="카드일 때만. 사업: 새롭지 않아도 작은 팀이 만들어 팔 수 있음 · 아이디어: 나에게 신박함 · "
                    "혁신: 직접은 못 하지만 정말 혁신적(참고용)")
    reason: str = Field(description="이 판단의 이유. 카드면 왜 이 종류인지, 침묵이면 어떤 침묵 사유인지 "
                                    "(관심 없음·넘긴 것과 비슷함·내 아이디어와 같음·중복)")
    novelty: Novelty
    insights: list[Insight] = Field(default_factory=list, description="카드일 때만. 1~3개")
    related_ideas: list[int] = Field(default_factory=list, description="이어지는 내 아이디어의 idea_id")
    # idea_draft("내 아이디어 후보" 초안)는 2026-12-13 저녁에 지웠다 (DESIGN §2 ②). 예전 카드의 저장된 초안은 화면이 읽기만 한다


class CardProposal(ExploreOutput):
    """propose_card의 인자 (2026-12-13, 저녁에 propose_idea에서 바꿈). 출력 스키마(ExploreOutput)를 그대로 쓰면 인자에서
    침묵·보류를 고를 수 있어 보류 실행에서 propose_idea(보류)가 나왔다 (재생 실행 4). 카드만 받게 좁힌다.
    검사는 judge_proposal이 그대로 한다."""
    action: Literal["카드"] = Field(description="제안은 카드일 때만. 침묵·보류는 이 도구를 부르지 않고 최종 출력으로 낸다")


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
    part: str = Field(description="핵심 기능을 만들 때 가장 막히기 쉬운 곳 하나")
    why: str = Field(description="왜 막히나 (수치·조건)")
    data_needed: str = Field(description="그것을 넘는 데 필요한 데이터")


class Scope3m(BaseModel):
    """먼저 만들 범위 (칸 이름 scope_3m은 예전 메모와 같게 둔다). 범위를 좁힌 첫 판이다. 기간 등급은 여기가 아니라
    아이디어에 적힌 핵심 기능 기준으로 period에 매긴다. 예전 메모에는 core_feasible·why가 있다 (judge.core_feasible이 읽는다)."""
    in_scope: list[str] = Field(description="범위를 좁혀 먼저 만들 수 있는 것 (첫 판)")
    out_of_scope: list[str] = Field(description="첫 판에서 빠지는 것 (핵심 기능 중 먼저 만들 수 없는 것 포함)")


Grade = Literal["2주 이내", "1개월", "3개월", "6개월 이상", "혼자서는 어려움"]
GRADES: tuple[str, ...] = ("2주 이내", "1개월", "3개월", "6개월 이상", "혼자서는 어려움")
Driver = Literal["코드", "데이터 확보", "하드웨어·연동", "정확도 검증"]


class Period(BaseModel):
    """기간 등급 (DESIGN §2 ③ "기간 등급", 2026-12-13). 거친 등급이고 근거는 메모의 다른 칸에 있다.
    핵심이 3개월 안에 되는지(core_feasible)는 묻지 않는다. 서버가 등급에서 만든다 (judge.core_feasible)."""
    grade: Grade = Field(description=(
        "혼자, 회사 일과 병행하며 Claude Code로 만들 때 아이디어에 적힌 핵심 기능이 실제 입력에서 쓸 만하게 돌 때까지 "
        "걸리는 기간. 고객 확보 기간은 빼고, 직접 구해야 하는 데이터·장비·연동에 드는 시간은 넣는다. "
        "범위를 좁힌 판이 아니라 핵심 기능 기준"))
    driver: Driver = Field(description="기간을 좌우하는 것 하나")
    why: str = Field(description="그것이 왜 그만큼 걸리나 (가장 어려운 부분과 이어지게, 수치·조건으로)")


class Hypothesis(BaseModel):
    id: Literal["H5", "H7", "H8"]
    status: Literal["지지", "반박", "모름"]
    claim: str
    evidence: list[Evidence] = Field(default_factory=list)


class FeasibilityOutput(BaseModel):
    """기술 가능성 메모 (DESIGN §2 ③). 질문: 혼자 Claude Code로 핵심 기능을 만드는 데 얼마나 걸리나(기간 등급), 어디서 막히나."""
    action: Literal["조사", "건너뜀"] = Field(description="기술 미지수가 없으면 건너뜀")
    skip_reason: str = Field(default="", description="건너뜀일 때: 무엇이 왜 흔한 기술인지 한두 문장")
    core_tech: list[TechElement] = Field(default_factory=list, description="핵심 기술 요소 2~4개와 현재 수준")
    reuse: list[Reuse] = Field(default_factory=list, description="가져다 쓸 것")
    unit_cost: UnitCost | None = None
    hardest: Hardest | None = Field(default=None, description="가장 어려운 부분. 조사했으면 비울 수 없다")
    scope_3m: Scope3m | None = Field(default=None, description="먼저 만들 범위 (범위를 좁힌 첫 판). 조사했을 때만")
    needs_from_me: list[str] = Field(default_factory=list, description="내가 직접 구해야 하는 것 (데이터·허가·계정·하드웨어)")
    unverified: list[str] = Field(default_factory=list, description="확인하지 못한 것")
    hypotheses: list[Hypothesis] = Field(default_factory=list, description="H5·H8은 꼭, H7은 특허를 봤을 때")
    patent_note: str = Field(default="", description="특허 확인 결과 한 줄. 키가 없으면 \"특허: 확인 안 함(키 없음)\"")
    # 기간 등급은 모델에게 펼친 칸 셋으로, 맨 뒤에 받는다. Period 객체로 받으면 도구 스키마와 합친 구조화 출력 문법이
    # 한도를 넘고(2026-12-13 실측 400 "compiled grammar is too large"), 펼쳐도 scope_3m 바로 뒤에 두면 400
    # "Schema is too complex"였다. 맨 뒤에 두어야 통과했다. 여유는 문자열 칸 두 개 미만: 칸을 더하면 실제 요청으로 다시 잰다.
    # 저장·화면·judge는 period {grade, driver, why}로 본다 (아래 _nest·_flatten·period).
    grade: Grade = Field(default=None, description=(  # type: ignore[assignment]  # 기본값 None은 "안 냄" (judge가 실패로 본다)
        "기간 등급 (꼭 낸다, 조사했어도 건너뛰었어도). 혼자, 회사 일과 병행하며 Claude Code로 만들 때 아이디어에 적힌 "
        "핵심 기능이 실제 입력에서 쓸 만하게 돌 때까지 걸리는 기간. 고객 확보 기간은 빼고, 직접 구해야 하는 "
        "데이터·장비·연동에 드는 시간은 넣는다. 범위를 좁힌 판이 아니라 핵심 기능 기준"))
    grade_driver: Driver = Field(default=None, description="기간을 좌우하는 것 하나")  # type: ignore[assignment]
    grade_why: str = Field(default="", description="그것이 왜 그만큼 걸리나 (가장 어려운 부분과 이어지게, 수치·조건으로)")

    @model_validator(mode="before")
    @classmethod
    def _flatten(cls, v: Any) -> Any:
        """저장된 메모(period {grade, driver, why})도 받는다."""
        if isinstance(v, dict) and "period" in v:
            v = dict(v)
            p = v.pop("period")
            if isinstance(p, BaseModel):
                p = p.model_dump()
            if isinstance(p, dict):
                v.setdefault("grade", p.get("grade"))
                v.setdefault("grade_driver", p.get("driver"))
                v.setdefault("grade_why", p.get("why") or "")
        return v

    @model_serializer(mode="wrap")
    def _nest(self, handler: Any) -> dict:
        """저장할 때는 period {grade, driver, why}로 묶는다 (등급을 안 냈으면 period 없음)."""
        d = handler(self)
        g, dr, why = d.pop("grade", None), d.pop("grade_driver", None), d.pop("grade_why", "")
        if g is not None:
            d["period"] = {"grade": g, "driver": dr, "why": why}
        return d

    @property
    def period(self) -> Period | None:
        if self.grade is None:
            return None
        return Period.model_construct(grade=self.grade, driver=self.grade_driver, why=self.grade_why)

    @period.setter
    def period(self, p: Period | None) -> None:
        self.grade = p.grade if p else None
        self.grade_driver = p.driver if p else None
        self.grade_why = p.why if p else ""


# ── 회사 기술 조사 (내부 이름 techcheck, DESIGN §2 ③-1, 2026-12-13) ──

TechVerdict = Literal["가능", "과장 가능성", "판단 불가", "건너뜀"]
TECH_VERDICTS: tuple[str, ...] = ("가능", "과장 가능성", "판단 불가", "건너뜀")
# 판단 불가의 종류 (2026-12-14 사용자 결정). 다른 판정이면 "해당 없음"
TechUndecided = Literal["주장 모호", "근거 부족", "해당 없음"]
TECH_UNDECIDED: tuple[str, ...] = ("주장 모호", "근거 부족")
TECH_NA = "해당 없음"


class TechcheckOutput(BaseModel):
    """회사 기술 조사: 이 회사가 내세운 핵심 기술이 지금 수준으로 가능한가, 근거는 무엇인가.
    FeasibilityOutput과 따로 둔다 (그쪽은 도구 스키마와 합친 구조화 출력 문법 한도에 거의 꽉 찼다, 2026-12-13 실측).
    칸·enum·선택 칸을 최소로: 칸 8개 전부 필수(기본값 없음), 건너뜀은 action·skip_reason 대신 verdict 값과 why로 받는다.
    undecided(판단 불가의 종류)는 2026-12-14에 더했다.
    기술 요소는 TechElement, 근거는 Evidence를 그대로 쓴다 (같은 $defs)."""
    claim: str = Field(description="회사가 내세운 핵심 기술 주장 한두 문장 (한국어). 성능 수치·방식·적용 범위를 기사에 있는 대로")
    claim_evidence: list[Evidence] = Field(
        description="그 주장의 근거: 이 회사 기사의 원문 인용 1~2개 (kind=ledger, ref_id=item_id, 번역하지 않는다)")
    elements: list[TechElement] = Field(description="주장을 나눈 핵심 기술 요소 1~3개와 지금 수준. 건너뜀이면 빈 목록")
    verdict: TechVerdict = Field(description=(
        "가능: 요소마다 찾은 지금 수준이 주장에 닿는다 · 과장 가능성: 주장이 찾은 최고 수준을 넘거나 실험실 수치를 "
        "현장처럼 말한다 · 판단 불가: 주장이 모호하거나 근거를 못 찾음 · 건너뜀: 기술 미지수가 없는 사업(흔한 웹·중개·운영)"))
    undecided: TechUndecided = Field(description=(
        "판단 불가의 종류. 주장 모호: 기사에 견줄 성능 수치·방식이 없다 · 근거 부족: 주장은 있는데 지금 수준을 찾지 못했다 · "
        "해당 없음: 판정이 판단 불가가 아니다"))
    why: str = Field(description="그 판정의 이유 (수치·조건으로). 건너뜀이면 무엇이 왜 흔한 기술인지")
    hardest: str = Field(description="그 회사가 넘어야 할 가장 어려운 부분과 이유. 건너뜀이면 빈칸")
    unverified: list[str] = Field(description="확인하지 못한 것")


class Objection(BaseModel):
    strength: Literal["강", "중", "약"] = Field(description="이 반론이 기간 등급·가장 어려운 부분·원가를 바꿀 만한 정도")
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
    estimate: str = Field(description="프로필의 만드는 방식 기준 첫 버전까지 기간 추정과 그 이유. 메모의 기간 등급(핵심 기능 기준)과 어긋나지 않게: 핵심 기능까지는 등급을 따르고, 더 짧은 첫 판이면 무엇이 빠지는지 적는다")


# ── 감시 거르기 (watch.py, 2026-12-13) ──

class WatchCheck(BaseModel):
    """새 회사가 내 아이디어와 겹치는가 (Haiku 1회). 같음·비슷함이면 서버가 아이디어의 참고 목록에 더한다."""
    level: Literal["같음", "비슷함", "무관"] = Field(
        description="같음: 같은 고객의 같은 문제를 같은 방식으로 · 비슷함: 고객이나 방식 중 하나가 같음 · 무관: 말만 겹침")
    note: str = Field(description="한 줄: 무엇이 같고 무엇이 다른가 (한국어)")
    item_id: int = Field(description="근거 기사의 item_id (입력에 나온 것). 무관이면 0")
    evidence_quote: str = Field(description="그 기사 원문에 그대로 있는 짧은 인용. 무관이면 빈칸")
