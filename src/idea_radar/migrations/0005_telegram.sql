-- 0005 텔레그램 (docs/DESIGN.md §2 ⑤): 처리한 봇 업데이트와 보낸 주간 소식.
CREATE TABLE telegram_updates (
    update_id  bigint PRIMARY KEY,            -- 텔레그램 업데이트 id (다시 처리하지 않는다)
    chat_id    bigint,
    idea_id    bigint REFERENCES ideas (id) ON DELETE SET NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    data       jsonb NOT NULL DEFAULT '{}'    -- 무시한 사유 등 (글 본문은 아이디어에 있다)
);

CREATE TABLE digests (
    id      bigserial PRIMARY KEY,
    week    date NOT NULL UNIQUE,             -- 그 주 월요일 (KST)
    sent_at timestamptz NOT NULL DEFAULT now(),
    data    jsonb NOT NULL DEFAULT '{}'       -- idea_ids, text
);
