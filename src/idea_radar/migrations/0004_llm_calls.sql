-- 0004 배치가 아닌 LLM 호출 기록 (docs/DESIGN.md §2 ②-1 아이디어 분석, §5). 주간 사용액에 든다.
CREATE TABLE llm_calls (
    id         bigserial PRIMARY KEY,
    kind       text NOT NULL,                 -- analysis
    ref_id     bigint,                        -- analysis: ideas.id
    model      text NOT NULL,
    cost_usd   numeric(10, 4) NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    data       jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX llm_calls_created ON llm_calls (created_at);
