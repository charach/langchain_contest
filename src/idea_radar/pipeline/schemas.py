"""배치 단계 A·B·C의 구조화 출력 JSON 스키마 (output_config.format, Go 레이더 internal/model을 옮김).

구조화 출력 제약 (claude-api 스킬 shared/tool-use-concepts.md "JSON Schema Limitations"):
모든 object에 additionalProperties: false, 숫자·길이 제약 없음, enum·anyOf는 된다.
속성 순서는 출력 순서다: C단계는 판정(rec)을 이유(rec_reason)보다 앞에 둔다 (배치에서 이유가 비는 문제가 있었다).
"""

from __future__ import annotations

CATEGORIES = [
    "AI·데이터", "개발자도구·인프라", "보안", "핀테크", "인슈어테크", "헬스케어", "바이오",
    "커머스·리테일", "푸드·농업", "모빌리티", "물류", "에너지·기후", "교육", "HR·업무툴",
    "부동산·건설", "미디어·콘텐츠", "게임", "여행·레저", "하드웨어·로보틱스", "생활·소비자앱", "기타",
]
ROUNDS = ["pre-seed", "seed", "series_a", "series_b", "series_c", "series_d", "series_e_plus",
          "bridge", "growth", "grant", "debt", "acquisition", "other"]
CUSTOMER_TYPES = ["B2B", "B2C", "B2B2C", "B2G", "unknown"]
COMPANY_TYPES = ["startup", "big_company", "public_company", "investor", "public_institution", "unknown"]
RECS = ["추천", "혁신", "보류", "제외"]
REC_PASS = ("추천", "혁신")   # B단계와 탐색으로 가는 판정 (혁신: 직접은 못 하지만 혁신적, 2026-12-12)
KR_SIMILAR = ["있음", "비슷함", "없음", "모름"]

_STR = {"type": "string"}
_NULL = {"type": "null"}


def _or_null(t: dict) -> dict:
    return {"anyOf": [t, _NULL]}


def _enum(values: list[str], nullable: bool = False) -> dict:
    e = {"type": "string", "enum": list(values)}
    return _or_null(e) if nullable else e


def _obj(props: dict) -> dict:
    return {"type": "object", "additionalProperties": False, "properties": props, "required": list(props)}


MENTION = _obj({
    "company_name": _STR,
    "company_name_native": _or_null(_STR),
    "website": _or_null(_STR),
    "country": _or_null(_STR),
    "one_liner_ko": _STR,
    "target_customer_ko": _STR,
    "customer_type": _enum(CUSTOMER_TYPES),
    "category": _enum(CATEGORIES),
    "round": _enum(ROUNDS, nullable=True),
    "amount": _or_null({"type": "number"}),
    "currency": _or_null(_STR),
    "investors": {"type": "array", "items": _STR},
    "award_prize": _or_null(_STR),
    "is_winner": _or_null({"type": "boolean"}),
    "evidence_quote": _STR,
    "keywords_ko": {"type": "array", "items": _STR},
    "company_type": _enum(COMPANY_TYPES),
})

EXTRACTION = _obj({
    "is_funding_event": {"type": "boolean"},
    "mentions": {"type": "array", "items": MENTION},
})

RECOMMEND = _obj({
    "rec": _enum(RECS),
    "rec_reason": _STR,
})

_FROM = ["article", "knowledge", "inferred", "unknown"]


def _field(froms: list[str]) -> dict:
    return _obj({"text": _STR, "from": _enum(froms)})


PROFILE_KR = _obj({
    "business": _field(["article", "knowledge", "unknown"]),
    "product": _field(["article", "knowledge", "unknown"]),
    "bm": _field(_FROM),
    "competitors": {"type": "array", "items": _obj({"name": _STR, "note": _STR,
                                                     "from": _enum(["article", "knowledge"])})},
    "kr_similar": _enum(KR_SIMILAR),
    "matches": {"type": "array", "items": _obj({
        "name": _STR,
        "from": _enum(["db", "knowledge"]),
        "candidate_id": _or_null({"type": "integer"}),
        "note": _STR,
    })},
    "reason_ko": _STR,
})

SCHEMAS = {"a": EXTRACTION, "c": RECOMMEND, "b": PROFILE_KR}


# T단계: 아이템 주제 묶기. 주제 목록을 먼저 내고(새로 만든 것만, key는 N1·N2…), 회사마다 주제 key 하나를 붙인다.
# 기존 주제의 key는 입력에 준 T<id>를 그대로 쓴다.
THEMES = _obj({
    "new_themes": {"type": "array", "items": _obj({"key": _STR, "name": _STR, "description": _STR})},
    "assignments": {"type": "array", "items": _obj({"company_id": {"type": "integer"}, "theme": _STR})},
})
