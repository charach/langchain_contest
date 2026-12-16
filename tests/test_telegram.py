"""텔레그램 (DESIGN §2 ⑤): 주간 소식 시각·내용·한 주 한 번, 봇 글로 아이디어 등록, 토큰 가리기 (가짜 전송)."""

import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import httpx
import psycopg
import pytest
from psycopg.types.json import Jsonb

from idea_radar import db, telegram
from idea_radar.config import Settings
from idea_radar.egress import Egress, EgressError

TOKEN = "123:SECRET-token"
CHAT = 777
KST = telegram.KST


def _settings(**tg):
    return Settings(raw={"net": {"user_agent": "IdeaRadar/0.1 (test)", "min_interval_sec": 3, "max_retries": 0},
                         "telegram": {"digest_weekday": 0, "digest_hour": 9, **tg}},
                    secrets={"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": str(CHAT)})


class FakeApi:
    def __init__(self, updates=None, fail=None):
        self.sent: list[dict] = []
        self.other: list[tuple[str, dict]] = []
        self.updates = updates or []
        self.fail = fail
        self.calls: list[httpx.Request] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(req)
        method = req.url.path.rsplit("/", 1)[-1]
        if self.fail:
            return httpx.Response(self.fail, json={"ok": False, "description": "Bad Request: chat not found"})
        if method == "sendMessage":
            self.sent.append(json.loads(req.content))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(self.sent)}})
        if method in ("answerCallbackQuery", "editMessageReplyMarkup"):
            self.other.append((method, json.loads(req.content)))
            return httpx.Response(200, json={"ok": True, "result": True})
        if method == "getUpdates":
            off = int(req.url.params.get("offset", 0))
            return httpx.Response(200, json={"ok": True, "result": [u for u in self.updates if u["update_id"] >= off]})
        return httpx.Response(404, json={"ok": False, "description": "nope"})


def _bot(api):
    eg = Egress(_settings(), transport=httpx.MockTransport(api), sleep=lambda s: None)
    return telegram.Bot(eg, TOKEN)


@pytest.fixture
def conn(temp_dsn):
    with psycopg.connect(temp_dsn, autocommit=True) as c:
        db.migrate(c)
        yield c


def test_keys_and_split():
    assert telegram.keys(_settings()) == (TOKEN, CHAT)
    assert telegram.keys(Settings(raw={}, secrets={"TELEGRAM_BOT_TOKEN": TOKEN})) is None
    assert telegram.keys(_settings(enabled=False)) is None
    parts = telegram.split("가" * 50 + "\n" + "나" * 9000, limit=4000)
    assert all(len(p) <= 4000 for p in parts) and "".join(parts).replace("\n", "") == "가" * 50 + "나" * 9000


def test_digest_due_monday_nine_once_a_week(conn):
    s = _settings()
    mon_0859 = datetime(2026, 12, 14, 8, 59, tzinfo=KST)        # 월요일
    assert not telegram.digest_due(conn, s, mon_0859)
    assert telegram.digest_due(conn, s, mon_0859 + timedelta(minutes=1))
    assert telegram.digest_due(conn, s, datetime(2026, 12, 17, 15, 0, tzinfo=KST))   # 서버가 꺼져 있었으면 그 주 안에 보낸다
    api = FakeApi()
    out = telegram.send_digest(conn, s, _bot(api), CHAT, datetime(2026, 12, 14, 9, 0, tzinfo=KST))
    assert out["sent"] and len(api.sent) == 1 and api.sent[0]["chat_id"] == CHAT
    assert not telegram.digest_due(conn, s, datetime(2026, 12, 20, 23, 0, tzinfo=KST))
    again = telegram.send_digest(conn, s, _bot(api), CHAT, datetime(2026, 12, 15, 9, 0, tzinfo=KST))
    assert not again["sent"] and len(api.sent) == 1
    assert telegram.digest_due(conn, s, datetime(2026, 12, 21, 9, 0, tzinfo=KST))     # 다음 주


def test_digest_lists_new_ideas_since_last(conn):
    now = datetime.now(timezone.utc)
    conn.execute("INSERT INTO ideas (source, data, created_at) VALUES "
                 "('manual', %s, %s), ('agent', %s, %s), ('agent', %s, %s), ('manual', %s, %s)",
                 (Jsonb({"title": "새 직접", "problem": "문제 " * 100, "via": "telegram"}), now - timedelta(days=1),
                  Jsonb({"title": "새 카드", "memo": {"action": "건너뜀", "skip_reason": "흔한 웹 앱"}}), now - timedelta(days=2),
                  Jsonb({"title": "후보", "candidate": True}), now - timedelta(days=1),
                  Jsonb({"title": "오래된"}), now - timedelta(days=30)))
    d = telegram.digest(conn, _settings(base_url="http://mini:8090/"), now)
    assert len(d["messages"]) == 3                                # 요약 + 아이디어마다 1통
    assert "새 아이디어 2" in d["messages"][0]
    assert "<b>새 직접</b>" in d["messages"][2] and "[내 아이디어] 조사 대기" in d["messages"][2]
    assert "[내 아이디어] 건너뜀" in d["messages"][1] and "http://mini:8090/ideas/" in d["messages"][1]
    assert "후보" not in d["text"] and "오래된" not in d["text"] and "<b>" not in d["text"]
    assert "문제" not in d["text"]                                # 문제 설명은 보내지 않는다 (핵심만)
    conn.execute("INSERT INTO digests (week, sent_at) VALUES ('2026-01-05', %s)", (now - timedelta(hours=30),))
    d2 = telegram.digest(conn, _settings(), now)
    assert "새 직접" in d2["text"] and "새 카드" not in d2["text"]  # 지난 소식 이후만
    conn.execute("UPDATE digests SET sent_at = %s", (now,))
    assert "새 카드·아이디어 없음" in telegram.digest(conn, _settings(), now + timedelta(seconds=1))["text"]


def test_grade_verdict_text():
    """기간 등급 (2026-12-13): "기간 1개월"처럼, 혼자서는 어려움·예전 결론은 그대로."""
    assert telegram._verdict("1개월") == "기간 1개월"
    assert telegram._verdict("건너뜀 · 2주 이내") == "건너뜀 · 기간 2주 이내"
    assert telegram._verdict("혼자서는 어려움") == "혼자서는 어려움"
    assert telegram._verdict("3개월 가능") == "3개월 가능" and telegram._verdict(None) == "조사 대기"


def test_digest_shows_grade(conn):
    now = datetime.now(timezone.utc)
    conn.execute("INSERT INTO ideas (source, data, created_at) VALUES ('manual', %s, %s)",
                 (Jsonb({"title": "센서 키트", "memo": {"action": "조사", "scope_3m": {"in_scope": []},
                                                    "period": {"grade": "6개월 이상", "driver": "하드웨어·연동", "why": "w"}}}),
                  now - timedelta(days=1)))
    d = telegram.digest(conn, _settings(), now)
    assert "[내 아이디어] 기간 6개월 이상" in d["messages"][1]


def test_digest_one_message_per_company_card(conn):
    # 카드 1장 = 회사 1곳 = 메시지 1통. 카드에서 나온 아이디어는 그 회사 메시지에 붙고 따로 보내지 않는다.
    # 2026-12-16: 한 통만 보고 회사를 파악하게 무엇·고객·투자자·카드 이유·인사이트·한국 비교·회사 기술 조사를 싣는다
    now = datetime.now(timezone.utc)
    conn.execute("INSERT INTO companies (id, name_key, display_name, country, data) VALUES "
                 "(1, 'acme', 'Acme <Labs>', 'DE', %s), (2, 'deep', 'DeepFab', 'US', '{}')",
                 (Jsonb({"profile": {"product": {"text": "치과 보험 청구서를 자동으로 써 주는 SaaS"}},
                         "techcheck": {"verdict": "판단 불가", "undecided": "주장 모호", "why": "정확도 수치가 없다",
                                       "claim": "c", "claim_evidence": [], "elements": [], "hardest": "",
                                       "unverified": []}}),))
    conn.execute("INSERT INTO items (id, source_id, signal, url, url_hash, title) VALUES "
                 "(10, 's', 'funding_news', 'https://x/1', 'h1', 't')")
    conn.execute("INSERT INTO mentions (item_id, idx, company_id, decision, data) VALUES (10, 0, 1, 'kept', %s)",
                 (Jsonb({"one_liner_ko": "치과 청구 자동화", "round": "seed", "amount_usd": 3500000,
                         "target_customer_ko": "중소 치과", "investors": ["A", "B", "C", "D"]}),))
    conn.execute("INSERT INTO events (id, kind, company_id, status) VALUES (1, 'explore', 1, 'done'), "
                 "(2, 'explore', 2, 'done')")
    card = {"action": "카드", "card_kind": "사업", "reason": "사업: 한국 치과로 옮길 수 있다",
            "insights": [{"kind": "옮기기", "text": "청구 반려 사유를 먼저 걸러 준다", "item_id": 10,
                          "evidence_quote": "원문 인용 비밀"}],
            "novelty": {"similar_in_ledger": [], "kr_diff": "한국은 심평원 청구라 서식이 다르다", "note": "검색 기록",
                        "kr_similar": [{"name": "덴탈봇", "what": "예약만 한다", "item_id": 10,
                                        "evidence_quote": "q"}]}}
    conn.execute("INSERT INTO agent_runs (id, event_id, action, ended_at, data) VALUES "
                 "(1, 1, 'card', %s, %s), (2, 2, 'card', %s, %s)",
                 (now - timedelta(hours=2), Jsonb({"output": card}),
                  now - timedelta(hours=1), Jsonb({"output": {"action": "카드", "card_kind": "혁신",
                                                              "reason": "혁신: 새 공정",
                                                              "novelty": {"similar_in_ledger": [], "kr_similar": [],
                                                                          "kr_diff": "", "note": ""}}})))
    conn.execute("INSERT INTO ideas (id, source, data, created_at) VALUES (5, 'agent', %s, %s)",
                 (Jsonb({"title": "치과 청구 대행", "from_run_id": 1, "memo": {"action": "조사", "scope_3m": {"core_feasible": True}}}),
                  now - timedelta(hours=2)))
    d = telegram.digest(conn, _settings(), now)
    head, acme, deep = d["messages"]
    assert "카드 2 (사업 1 · 혁신 1) · 새 아이디어 1" in head
    assert "<b>Acme &lt;Labs&gt;</b>" in acme and "시드 $3.5M" in acme and "[사업] 치과 청구 자동화" in acme
    assert "<b>무엇</b> 치과 보험 청구서를" in acme and "<b>고객</b> 중소 치과" in acme
    assert "<b>투자자</b> A, B, C 외 1" in acme
    assert "<b>왜 카드</b> 사업: 한국 치과로 옮길 수 있다" in acme
    assert "• 옮기기: 청구 반려 사유를 먼저 걸러 준다" in acme
    assert "덴탈봇(예약만 한다)" in acme and "<b>한국 차별점</b> 한국은 심평원" in acme
    assert "<b>기술 조사</b> 판단 불가(주장 모호) — 정확도 수치가 없다" in acme
    assert "→ <b>내 아이디어</b> 치과 청구 대행 · 3개월 가능" in acme
    assert "원문 인용 비밀" not in acme and "검색 기록" not in acme    # 인용 원문·검색 기록은 웹에서 본다
    assert "[혁신]" in deep and "<b>왜 카드</b> 혁신: 새 공정" in deep and "→" not in deep
    assert "<b>한국 비슷한 곳</b> 찾지 못함" in deep and "기술 조사" not in deep and "한국 차별점" not in deep
    assert all(len(m) <= telegram.MAX_TEXT for m in d["messages"])
    assert d["buttons"] == [None, 1, 2]
    conn.execute("INSERT INTO decisions (target, target_id, kind) VALUES ('card', 2, 'bookmark')")
    api = FakeApi()
    telegram.send_digest(conn, _settings(), _bot(api), CHAT, now)
    assert len(api.sent) == 3 and all(m["parse_mode"] == "HTML" for m in api.sent)
    assert "reply_markup" not in api.sent[0]                     # 요약에는 버튼이 없다
    row = api.sent[1]["reply_markup"]["inline_keyboard"][0]
    assert [b["text"] for b in row] == ["넘기기", "이미 앎", "북마크"]
    assert [b["callback_data"] for b in row] == ["react:skip:1", "react:known:1", "react:bookmark:1"]
    assert [b["text"] for b in api.sent[2]["reply_markup"]["inline_keyboard"][0]][2] == "✓ 북마크"


def test_digest_idea_shows_memo_lines(conn):
    now = datetime.now(timezone.utc)
    memo = {"action": "조사", "scope_3m": {"in_scope": []}, "hardest": {"part": "손동작 구간 나누기", "why": "가림이 잦다",
                                                                     "data_needed": "d"},
            "period": {"grade": "3개월", "driver": "데이터 확보", "why": "현장 영상 200개가 필요하다"}}
    conn.execute("INSERT INTO ideas (source, data, created_at) VALUES ('manual', %s, %s), ('manual', %s, %s)",
                 (Jsonb({"title": "동작 분석", "memo": memo}), now - timedelta(days=1),
                  Jsonb({"title": "예약 앱", "memo": {"action": "건너뜀", "skip_reason": "흔한 웹 앱",
                                                    "period": {"grade": "2주 이내", "driver": "코드", "why": "w"}}}),
                  now - timedelta(hours=1)))
    _, a, b = telegram.digest(conn, _settings(), now)["messages"]
    assert "[내 아이디어] 기간 3개월" in a and "<b>기간 근거</b> [데이터 확보] 현장 영상 200개" in a
    assert "<b>가장 어려운 부분</b> 손동작 구간 나누기 — 가림이 잦다" in a
    assert "건너뜀 · 기간 2주 이내" in b and "<b>건너뛴 이유</b> 흔한 웹 앱" in b and "기간 근거" not in b


def test_send_failure_keeps_week_unsent_and_hides_token(conn):
    api = FakeApi(fail=400)
    now = datetime(2026, 12, 14, 9, 0, tzinfo=KST)
    with pytest.raises(telegram.TelegramError) as e:
        telegram.send_digest(conn, _settings(), _bot(api), CHAT, now)
    assert TOKEN not in str(e.value) and "chat not found" in str(e.value)
    assert conn.execute("SELECT data->'sent' FROM digests").fetchone()[0] == 0
    assert telegram.digest_due(conn, _settings(), now)                       # 다음 확인 때 다시 보낸다
    eg = Egress(_settings(), transport=httpx.MockTransport(lambda r: httpx.Response(500)), sleep=lambda s: None)
    with pytest.raises(telegram.TelegramError) as e:
        telegram.Bot(eg, TOKEN).send(CHAT, "x")
    assert TOKEN not in str(e.value)
    with pytest.raises(EgressError):
        eg.post_json("https://api.telegram.org/x", {}, official_api=False)        # POST는 공식 API에만


def test_poll_registers_idea_from_my_chat_only(conn, temp_dsn):
    ups = [{"update_id": 10, "message": {"chat": {"id": CHAT}, "text": "동네 세탁소 예약 앱\n세탁소가 전화로만 예약을 받는다"}},
           {"update_id": 11, "message": {"chat": {"id": 999}, "text": "남의 글"}},
           {"update_id": 12, "message": {"chat": {"id": CHAT}, "text": "/start"}},
           {"update_id": 13, "message": {"chat": {"id": CHAT}}},
           {"update_id": 14, "message": {"chat": {"id": CHAT}, "text": "하이"}}]
    api = FakeApi(updates=ups)
    bot = _bot(api)

    @contextmanager
    def connect():
        with psycopg.connect(temp_dsn, autocommit=True) as c:
            yield c

    queued: list[int] = []
    assert telegram.poll_once(connect, bot, CHAT, 0, queued.append) == 5
    ideas = conn.execute("SELECT id, source, data FROM ideas").fetchall()
    assert len(ideas) == 1 and queued == [ideas[0][0]]
    iid, source, data = ideas[0]
    assert source == "manual" and data["title"] == "동네 세탁소 예약 앱" and data["problem"].startswith("세탁소가")
    assert data["via"] == "telegram"
    assert conn.execute("SELECT status FROM events WHERE kind = 'validate' AND idea_id = %s", (iid,)).fetchone()[0] == "pending"
    texts = [m["text"] for m in api.sent]
    assert all(m["chat_id"] == CHAT for m in api.sent) and len(texts) == 4     # 남의 채팅에는 답하지 않는다
    assert texts[0].startswith("등록함: 동네 세탁소 예약 앱") and "첫 줄은 제목" in texts[1]
    assert texts[3].startswith("아이디어로 보기엔 짧아서")                  # "하이"는 등록하지 않는다
    # 다음 폴링은 처리한 것 다음부터 (다시 등록하지 않는다)
    assert telegram.poll_once(connect, bot, CHAT, 0, queued.append) == 0
    assert "offset=15" in str(api.calls[-1].url)
    assert conn.execute("SELECT count(*) FROM ideas").fetchone()[0] == 1


class FlakyApi(FakeApi):
    """n번째 sendMessage부터 실패한다."""
    def __init__(self, fail_from: int):
        super().__init__()
        self.fail_from, self.tries = fail_from, 0

    def __call__(self, req):
        if req.url.path.endswith("/sendMessage"):
            self.tries += 1
            if self.tries >= self.fail_from:
                return httpx.Response(400, json={"ok": False, "description": "Bad Request: flaky"})
        return super().__call__(req)


def test_digest_resumes_after_partial_send_without_resending(conn):
    # 메시지 3통(요약 + 아이디어 2) 중 2통째에서 실패 → 다음에는 2통째부터 이어 보낸다 (앞의 것을 다시 보내지 않는다)
    now = datetime.now(timezone.utc)
    conn.execute("INSERT INTO ideas (source, data, created_at) VALUES ('manual', %s, %s), ('manual', %s, %s)",
                 (Jsonb({"title": "하나"}), now - timedelta(days=1), Jsonb({"title": "둘"}), now - timedelta(hours=1)))
    flaky = FlakyApi(fail_from=2)
    with pytest.raises(telegram.TelegramError):
        telegram.send_digest(conn, _settings(), _bot(flaky), CHAT, now)
    assert len(flaky.sent) == 1 and telegram.digest_due(conn, _settings(), now + timedelta(minutes=1))
    api = FakeApi()
    out = telegram.send_digest(conn, _settings(), _bot(api), CHAT, now + timedelta(minutes=1))
    assert out["sent"] and [m["text"] for m in api.sent] == ["<b>하나</b>\n[내 아이디어] 조사 대기",
                                                              "<b>둘</b>\n[내 아이디어] 조사 대기"]
    assert not telegram.digest_due(conn, _settings(), now + timedelta(minutes=2))
    assert not telegram.send_digest(conn, _settings(), _bot(api), CHAT, now + timedelta(minutes=2))["sent"]


def _card_run(conn, run_id=7, name="Acme"):
    conn.execute("INSERT INTO companies (id, name_key, display_name) VALUES (%s, %s, %s)", (run_id, name.lower(), name))
    conn.execute("INSERT INTO events (id, kind, company_id, status) VALUES (%s, 'explore', %s, 'done')", (run_id, run_id))
    conn.execute("INSERT INTO agent_runs (id, event_id, action, data) VALUES (%s, %s, 'card', %s)",
                 (run_id, run_id, Jsonb({"output": {"action": "카드"}})))


def _press(uid, data, chat=CHAT, mid=500):
    return {"update_id": uid, "callback_query": {"id": f"cb{uid}", "data": data,
                                                 "message": {"message_id": mid, "chat": {"id": chat}}}}


def _connect(temp_dsn):
    @contextmanager
    def connect():
        with psycopg.connect(temp_dsn, autocommit=True) as c:
            yield c
    return connect


def test_buttons_toggle_card_reactions_and_ask_skip_reason(conn, temp_dsn):
    """카드 반응 버튼 (DESIGN §2 ⑤, 2026-12-16): 웹과 같은 decisions를 켜고 끄고, 넘기기는 이유를 답장으로 받는다."""
    _card_run(conn)
    api = FakeApi(updates=[_press(1, "react:bookmark:7"), _press(2, "react:skip:7")])
    connect, bot = _connect(temp_dsn), _bot(api)
    assert telegram.poll_once(connect, bot, CHAT, 0, lambda i: None) == 2
    rows = dict(conn.execute("SELECT kind, data FROM decisions WHERE target = 'card' AND target_id = 7").fetchall())
    assert set(rows) == {"bookmark", "skip"} and rows["skip"]["via"] == "telegram"
    answers = [d for m, d in api.other if m == "answerCallbackQuery"]
    assert [a["text"] for a in answers] == ["북마크 표시함", "넘기기 표시함"]
    edits = [d for m, d in api.other if m == "editMessageReplyMarkup"]
    assert edits[-1]["message_id"] == 500 and edits[-1]["chat_id"] == CHAT
    assert [b["text"] for b in edits[-1]["reply_markup"]["inline_keyboard"][0]] == ["✓ 넘기기", "이미 앎", "✓ 북마크"]
    # 넘기기를 켜면 이유를 묻는다 (답장 칸이 열리는 질문). 그 질문의 id를 넘기기에 적어 둔다
    ask = api.sent[-1]
    assert ask["text"].startswith(telegram.PROMPT_HEAD) and "Acme" in ask["text"] and ask["reply_markup"]["force_reply"]
    assert rows["skip"]["tg_prompt"] == "1"                       # FakeApi의 message_id
    # 질문에 답장 → 그 넘기기의 이유. 아이디어로 등록하지 않는다
    api.updates.append({"update_id": 3, "message": {"chat": {"id": CHAT}, "text": "의료는 관심 밖이다",
                                                    "reply_to_message": {"message_id": 1, "from": {"is_bot": True},
                                                                         "text": ask["text"]}}})
    telegram.poll_once(connect, bot, CHAT, 0, lambda i: None)
    note = conn.execute("SELECT data->>'note' FROM decisions WHERE kind = 'skip'").fetchone()[0]
    assert note == "의료는 관심 밖이다" and api.sent[-1]["text"].startswith("넘기는 이유를 적었다")
    assert conn.execute("SELECT count(*) FROM ideas").fetchone()[0] == 0
    # 다시 누르면 지운다. 그 뒤 질문에 답장하면 적지 않는다
    api.updates += [_press(4, "react:skip:7"),
                    {"update_id": 5, "message": {"chat": {"id": CHAT}, "text": "늦은 이유",
                                                 "reply_to_message": {"message_id": 1, "from": {"is_bot": True},
                                                                      "text": ask["text"]}}}]
    telegram.poll_once(connect, bot, CHAT, 0, lambda i: None)
    assert conn.execute("SELECT kind FROM decisions").fetchall() == [("bookmark",)]
    assert api.sent[-1]["text"].startswith("그 카드의 넘기기 표시를 지워서")
    assert conn.execute("SELECT count(*) FROM ideas").fetchone()[0] == 0


def test_buttons_from_other_chat_or_bad_data_change_nothing(conn, temp_dsn):
    _card_run(conn)
    api = FakeApi(updates=[_press(1, "react:skip:7", chat=999), _press(2, "react:skip:12345"),
                           _press(3, "drop table")])
    telegram.poll_once(_connect(temp_dsn), _bot(api), CHAT, 0, lambda i: None)
    assert conn.execute("SELECT count(*) FROM decisions").fetchone()[0] == 0
    answers = [d for m, d in api.other if m == "answerCallbackQuery"]
    assert [a["callback_query_id"] for a in answers] == ["cb2", "cb3"]   # 다른 채팅에는 답하지 않는다
    assert all(a["text"] == "알 수 없는 버튼" for a in answers) and not api.sent
    assert "callback_query" in str(api.calls[0].url.params.get("allowed_updates"))


def test_web_react_and_telegram_share_decisions(conn):
    _card_run(conn)
    from idea_radar import events
    assert events.toggle_card_reaction(conn, 7, "skip", note="  너무   큼  ")[0]
    assert conn.execute("SELECT data->>'note' FROM decisions").fetchone()[0] == "너무 큼"
    assert events.card_reactions(conn, 7) == {"skip"}
    assert events.toggle_card_reaction(conn, 7, "skip") == (False, None) and events.card_reactions(conn, 7) == set()
