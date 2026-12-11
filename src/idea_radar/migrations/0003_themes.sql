-- 0003 아이템 주제 (docs/DESIGN.md §4 T단계, §5). 분석 화면이 산업보다 좁은 단위로 회사를 묶는다.
CREATE TABLE themes (
    id         bigserial PRIMARY KEY,
    name       text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now(),
    data       jsonb NOT NULL DEFAULT '{}'   -- description, batch_id
);

ALTER TABLE companies ADD COLUMN theme_id bigint REFERENCES themes(id) ON DELETE SET NULL;
CREATE INDEX companies_theme ON companies (theme_id);
