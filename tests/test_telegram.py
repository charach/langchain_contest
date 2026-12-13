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
    # 카드 1장 = 회사 1곳 = 메시지 1통. 카드에서 나온 아이디어는 그 회사 메시지에 붙고 따로 보내지 않는다
    now = datetime.now(timezone.utc)
    conn.execute("INSERT INTO companies (id, name_key, display_name, country) VALUES "
                 "(1, 'acme', 'Acme <Labs>', 'DE'), (2, 'deep', 'DeepFab', 'US')")
    conn.execute("INSERT INTO items (id, source_id, signal, url, url_hash, title) VALUES "
                 "(10, 's', 'funding_news', 'https://x/1', 'h1', 't')")
    conn.execute("INSERT INTO mentions (item_id, idx, company_id, decision, data) VALUES (10, 0, 1, 'kept', %s)",
                 (Jsonb({"one_liner_ko": "치과 청구 자동화", "round": "seed", "amount_usd": 3500000}),))
    conn.execute("INSERT INTO events (id, kind, company_id, status) VALUES (1, 'explore', 1, 'done'), "
                 "(2, 'explore', 2, 'done')")
    card = {"action": "카드", "card_kind": "사업", "reason": "사업: 한국 치과로 옮길 수 있다"}
    conn.execute("INSERT INTO agent_runs (id, event_id, action, ended_at, data) VALUES "
                 "(1, 1, 'card', %s, %s), (2, 2, 'card', %s, %s)",
                 (now - timedelta(hours=2), Jsonb({"output": card}),
                  now - timedelta(hours=1), Jsonb({"output": {"action": "카드", "card_kind": "혁신",
                                                              "reason": "혁신: 새 공정"}})))
    conn.execute("INSERT INTO ideas (id, source, data, created_at) VALUES (5, 'agent', %s, %s)",
                 (Jsonb({"title": "치과 청구 대행", "from_run_id": 1, "memo": {"action": "조사", "scope_3m": {"core_feasible": True}}}),
                  now - timedelta(hours=2)))
    d = telegram.digest(conn, _settings(), now)
    head, acme, deep = d["messages"]
    assert "카드 2 (사업 1 · 혁신 1) · 새 아이디어 1" in head
    assert "<b>Acme &lt;Labs&gt;</b>" in acme and "시드 $3.5M" in acme and "[사업] 치과 청구 자동화" in acme
    assert "→ 치과 청구 대행 · 3개월 가능" in acme and "옮길 수 있다" not in acme   # 카드 이유는 보내지 않는다
    assert "[혁신]" in deep and "새 공정" not in deep and "→" not in deep
    api = FakeApi()
    telegram.send_digest(conn, _settings(), _bot(api), CHAT, now)
    assert len(api.sent) == 3 and all(m["parse_mode"] == "HTML" for m in api.sent)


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
