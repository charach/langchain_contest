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
