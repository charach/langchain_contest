import psycopg
import pytest

from idea_radar import budget, db

PRICING = {"claude-sonnet-5-5": {"input": 2.0, "output": 10.0, "cache_read": 0.10},
           "web_search_per_1k": 10.0, "batch_discount": 0.5}


def test_cost():
    u = budget.Usage(model="claude-sonnet-5-5", input_tokens=1_000_000, output_tokens=100_000,
                     cache_read=1_000_000, cache_write_5m=1_000_000, web_searches=3)
    assert budget.cost_usd(u, PRICING) == pytest.approx(2.0 + 1.0 + 0.1 + 2.5 + 0.03)
    u.batch = True
    assert budget.cost_usd(u, PRICING) == pytest.approx((2.0 + 1.0 + 0.1 + 2.5) / 2 + 0.03)


def test_require(temp_dsn):
    with psycopg.connect(temp_dsn) as c:
        db.migrate(c)
        c.execute("INSERT INTO events (id, kind) VALUES (1, 'explore')")
        c.execute("INSERT INTO agent_runs (event_id, cost_usd) VALUES (1, 9.0)")
        c.execute("INSERT INTO llm_batches (batch_id, stage, status, cost_usd) VALUES ('b', 'a', 'ended', 2.0)")
        assert budget.require(c, 15.0, 0.5, "x") == pytest.approx(4.0)
        with pytest.raises(budget.BudgetExceeded):
            budget.require(c, 15.0, 4.5, "x")
