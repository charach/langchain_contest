"""이벤트 처리 순서 (events.run_pending)."""

from idea_radar import db, events


class FakeRunner:
    """탐색이 카드를 내면 미리 검증 이벤트를 만드는 흐름을 흉내 낸다."""

    def __init__(self, conn):
        self.conn = conn
        self.calls: list[tuple[str, int]] = []

    def _done(self, event_id):
        self.conn.execute("UPDATE events SET status = 'done' WHERE id = %s", (event_id,))

    def start_explore(self, company_id, event_id):
        self.calls.append(("explore", event_id))
        idea_id = self.conn.execute("INSERT INTO ideas (source) VALUES ('agent') RETURNING id").fetchone()[0]
        self.conn.execute("INSERT INTO events (kind, idea_id) VALUES ('validate', %s)", (idea_id,))
        self._done(event_id)

    def start_validate(self, idea_id, event_id):
        self.calls.append(("validate", event_id))
        self._done(event_id)

    def start_watch(self, company_id, idea_id, event_id):
        self.calls.append(("watch", event_id))
        self._done(event_id)


def test_events_created_during_run_are_processed_in_same_run(temp_dsn):
    with db.connect(temp_dsn, autocommit=True) as conn:
        db.migrate(conn)
        conn.execute("INSERT INTO events (kind) VALUES ('explore'), ('explore')")
        runner = FakeRunner(conn)
        st = events.run_pending(runner, conn)
        assert [k for k, _ in runner.calls] == ["explore", "explore", "validate", "validate"]
        assert len(st.done) == 4 and not st.failed
        assert conn.execute("SELECT count(*) FROM events WHERE status = 'pending'").fetchone()[0] == 0


def test_limit_caps_total_including_new_events(temp_dsn):
    with db.connect(temp_dsn, autocommit=True) as conn:
        db.migrate(conn)
        conn.execute("INSERT INTO events (kind) VALUES ('explore'), ('explore')")
        runner = FakeRunner(conn)
        st = events.run_pending(runner, conn, limit=3)
        assert len(st.done) == 3
        assert conn.execute("SELECT count(*) FROM events WHERE status = 'pending'").fetchone()[0] == 1


class FailingRunner(FakeRunner):
    def start_validate(self, idea_id, event_id):
        self.calls.append(("validate", event_id))
        raise RuntimeError("thinking 서명 오류")


def _status(conn, event_id):
    return conn.execute("SELECT status, (data->>'retries')::int FROM events WHERE id = %s", (event_id,)).fetchone()


def test_failed_event_goes_back_to_pending_once_then_fails(temp_dsn):
    with db.connect(temp_dsn, autocommit=True) as conn:
        db.migrate(conn)
        idea = conn.execute("INSERT INTO ideas (source, active) VALUES ('manual', true) RETURNING id").fetchone()[0]
        eid = conn.execute("INSERT INTO events (kind, idea_id) VALUES ('validate', %s) RETURNING id", (idea,)).fetchone()[0]
        runner = FailingRunner(conn)
        st = events.run_pending(runner, conn, retries=1)
        assert len(runner.calls) == 1            # 같은 실행에서는 다시 잡지 않는다
        assert st.failed and _status(conn, eid) == ("pending", 1)
        events.run_pending(runner, conn, retries=1)
        assert _status(conn, eid) == ("failed", 1)
        events.run_pending(runner, conn, retries=1)
        assert len(runner.calls) == 2


def test_retry_failed_requeues_but_skips_rejected_candidates(temp_dsn):
    with db.connect(temp_dsn, autocommit=True) as conn:
        db.migrate(conn)
        ok = conn.execute("INSERT INTO ideas (source, active) VALUES ('manual', true) RETURNING id").fetchone()[0]
        gone = conn.execute("INSERT INTO ideas (source, active, data) VALUES ('agent', false, "
                            "'{\"candidate\": true, \"rejected\": true}') RETURNING id").fetchone()[0]
        e1 = conn.execute("INSERT INTO events (kind, idea_id, status, data) VALUES ('validate', %s, 'failed', "
                          "'{\"retries\": 1, \"error\": \"x\"}') RETURNING id", (ok,)).fetchone()[0]
        e2 = conn.execute("INSERT INTO events (kind, idea_id, status) VALUES ('validate', %s, 'failed') RETURNING id",
                          (gone,)).fetchone()[0]
        assert events.retry_failed(conn) == [e1]
        assert _status(conn, e1) == ("pending", 0) and _status(conn, e2)[0] == "failed"


def test_retry_failed_skips_retired_agent_ideas(temp_dsn):
    """폐지한 에이전트 아이디어(data.retired, 2026-12-13 저녁)는 실패한 조사를 다시 넣지 않는다."""
    with db.connect(temp_dsn, autocommit=True) as conn:
        db.migrate(conn)
        iid = conn.execute("INSERT INTO ideas (source, active, data) VALUES ('agent', true, "
                           "'{\"retired\": \"x\"}') RETURNING id").fetchone()[0]
        eid = conn.execute("INSERT INTO events (kind, idea_id, status) VALUES ('validate', %s, 'failed') RETURNING id",
                           (iid,)).fetchone()[0]
        assert events.retry_failed(conn) == []
        assert _status(conn, eid)[0] == "failed"
