-- 0001 초기 스키마 (docs/DESIGN.md §5).
-- 조회·유일성·상태에 쓰는 값만 고정 컬럼으로 두고 나머지는 data JSONB에 넣는다.
-- 이 파일은 고치지 않는다. 바꿀 때는 0002_*.sql을 새로 만든다.
-- LangGraph 체크포인터·스토어 테이블은 라이브러리의 setup()이 만든다.

-- ── 수집·판정 ──

CREATE TABLE sources (
    source_id            text PRIMARY KEY,
    active               boolean NOT NULL,
    fetch_type           text NOT NULL,
    signal               text NOT NULL,
    feed_status          text NOT NULL DEFAULT 'unverified',
    consecutive_failures int  NOT NULL DEFAULT 0,
    disabled_at          timestamptz,
    data                 jsonb NOT NULL DEFAULT '{}',   -- CSV 행 전체, etag·last_modified, 마지막 오류
    updated_at           timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE fetch_log (
    id          bigserial PRIMARY KEY,
    cycle       text NOT NULL,                -- 회차 (예: 2026-12-17T03)
    source_id   text NOT NULL,
    outcome     text NOT NULL,                -- ok/not_modified/http_error/timeout/parse_error/robots_blocked/challenge/skipped
    http_status int,
    n_new       int NOT NULL DEFAULT 0,
    at          timestamptz NOT NULL DEFAULT now(),
    data        jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX fetch_log_cycle ON fetch_log (cycle);
CREATE INDEX fetch_log_source ON fetch_log (source_id, at DESC);

CREATE TABLE items (
    id            bigserial PRIMARY KEY,
    source_id     text NOT NULL,
    signal        text NOT NULL,
    url           text NOT NULL,
    url_hash      text NOT NULL UNIQUE,
    title         text NOT NULL DEFAULT '',
    title_key     text NOT NULL DEFAULT '',
    summary       text NOT NULL DEFAULT '',
    status        text NOT NULL DEFAULT 'new', -- new/dup/kr_index/archived/prefiltered/llm_pending/extracted/llm_error
    published_at  timestamptz,
    fetched_at    timestamptz NOT NULL DEFAULT now(),
    dup_of        bigint REFERENCES items(id),
    data          jsonb NOT NULL DEFAULT '{}', -- 본문, 언어, 나라, 상태 사유
    search_tsv    tsvector GENERATED ALWAYS AS (to_tsvector('simple', title || ' ' || summary)) STORED
);
CREATE INDEX items_status ON items (status);
CREATE INDEX items_fetched ON items (fetched_at);
CREATE INDEX items_title_key ON items (title_key);
CREATE INDEX items_search ON items USING gin (search_tsv);

CREATE TABLE companies (
    id            bigserial PRIMARY KEY,
    name_key      text NOT NULL,
    domain        text,                        -- 등록 도메인
    display_name  text NOT NULL,
    country       text,
    rec           text,                        -- C단계: 추천/보류/제외
    kr_similar    text,                        -- B단계: 있음/비슷함/없음/모름
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at  timestamptz NOT NULL DEFAULT now(),
    data          jsonb NOT NULL DEFAULT '{}'  -- 추천 이유, 회사 소개, 한국 비교 근거
);
-- 같은 회사: 등록 도메인이 같거나, 도메인이 없으면 회사명 키가 같다 (DESIGN §4)
CREATE UNIQUE INDEX companies_domain ON companies (domain) WHERE domain IS NOT NULL;
CREATE UNIQUE INDEX companies_name_key_nodomain ON companies (name_key) WHERE domain IS NULL;
CREATE INDEX companies_name_key ON companies (name_key);
CREATE INDEX companies_rec ON companies (rec);

CREATE TABLE mentions (
    id             bigserial PRIMARY KEY,
    item_id        bigint NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    idx            int NOT NULL,               -- 기사 안 순서
    company_id     bigint REFERENCES companies(id),
    decision       text,                       -- kept/discarded/kr_index
    discard_reason text,
    country        text,
    data           jsonb NOT NULL DEFAULT '{}', -- A단계 추출 필드 전부, 모델, 프롬프트 버전
    created_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (item_id, idx)
);
CREATE INDEX mentions_company ON mentions (company_id);
CREATE INDEX mentions_decision ON mentions (decision);

CREATE TABLE llm_batches (
    id           bigserial PRIMARY KEY,
    batch_id     text NOT NULL UNIQUE,
    stage        text NOT NULL,                -- a/b/c
    status       text NOT NULL,                -- submitted/ended/failed/expired
    cost_usd     numeric(10, 4) NOT NULL DEFAULT 0,
    submitted_at timestamptz NOT NULL DEFAULT now(),
    ended_at     timestamptz,
    data         jsonb NOT NULL DEFAULT '{}'   -- 요청 id ↔ 대상, 토큰 사용량
);
CREATE INDEX llm_batches_submitted ON llm_batches (submitted_at);

-- ── 사용자·에이전트 ──

CREATE TABLE profile (
    id         int PRIMARY KEY DEFAULT 1 CHECK (id = 1),   -- 사용자 1명
    data       jsonb NOT NULL DEFAULT '{}',               -- 관심 분야·고객 유형·관심 없음·기술
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ideas (
    id         bigserial PRIMARY KEY,
    source     text NOT NULL CHECK (source IN ('manual', 'agent')),
    active     boolean NOT NULL DEFAULT true,
    data       jsonb NOT NULL DEFAULT '{}',    -- 아이디어 본문, 노트, 검증 메모
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE events (
    id         bigserial PRIMARY KEY,
    kind       text NOT NULL CHECK (kind IN ('explore', 'validate', 'watch')),
    company_id bigint REFERENCES companies(id),
    idea_id    bigint REFERENCES ideas(id),
    status     text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'running', 'done', 'failed')),
    created_at timestamptz NOT NULL DEFAULT now(),
    data       jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX events_status ON events (status, kind);
-- 같은 회사×아이디어 조합은 다시 알리지 않는다 (DESIGN §2 ④)
CREATE UNIQUE INDEX events_watch_once ON events (company_id, idea_id) WHERE kind = 'watch';

CREATE TABLE agent_runs (
    id           bigserial PRIMARY KEY,
    event_id     bigint NOT NULL REFERENCES events(id),
    action       text,                         -- card/silent/held/memo/proposal/judge_failed/error
    verdict      text,
    trace_id     text,
    cost_usd     numeric(10, 4) NOT NULL DEFAULT 0,
    started_at   timestamptz NOT NULL DEFAULT now(),
    ended_at     timestamptz,
    data         jsonb NOT NULL DEFAULT '{}'   -- 출력, 작업 노트, 도구 호출 기록, judge 결과
);
CREATE INDEX agent_runs_event ON agent_runs (event_id);
CREATE INDEX agent_runs_started ON agent_runs (started_at);

CREATE TABLE agent_actions (
    id         bigserial PRIMARY KEY,
    run_id     bigint NOT NULL REFERENCES agent_runs(id),
    kind       text NOT NULL CHECK (kind IN ('idea', 'memo', 'memo_patch', 'memory')),
    thread_id  text NOT NULL,
    status     text NOT NULL DEFAULT 'proposed'
               CHECK (status IN ('proposed', 'approved', 'edited', 'rejected', 'done')),
    created_at timestamptz NOT NULL DEFAULT now(),
    decided_at timestamptz,
    data       jsonb NOT NULL DEFAULT '{}'     -- 제안 내용, 고친 내용, 거절 사유
);
CREATE INDEX agent_actions_status ON agent_actions (status);

CREATE TABLE decisions (
    id         bigserial PRIMARY KEY,
    target     text NOT NULL CHECK (target IN ('card', 'idea', 'overlap')),
    target_id  bigint NOT NULL,
    kind       text NOT NULL CHECK (kind IN ('skip', 'known', 'bookmark')),
    created_at timestamptz NOT NULL DEFAULT now(),
    data       jsonb NOT NULL DEFAULT '{}',
    UNIQUE (target, target_id, kind)
);

CREATE TABLE prior_art_cache (
    id         bigserial PRIMARY KEY,
    source     text NOT NULL,                  -- kipris/openalex/arxiv
    query      text NOT NULL,                  -- 정규화한 요청 (도구 + 인자)
    fetched_at timestamptz NOT NULL DEFAULT now(),
    data       jsonb NOT NULL DEFAULT '{}',    -- 응답
    UNIQUE (source, query)
);

CREATE TABLE web_evidence (
    id         bigserial PRIMARY KEY,
    run_id     bigint NOT NULL REFERENCES agent_runs(id),
    url        text NOT NULL,
    fetched_at timestamptz NOT NULL DEFAULT now(),
    data       jsonb NOT NULL DEFAULT '{}'     -- 제목, 인용, 검색어
);
CREATE INDEX web_evidence_run ON web_evidence (run_id);
