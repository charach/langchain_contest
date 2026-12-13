-- 0007 회사 기술 조사 (docs/DESIGN.md §2 ③-1, 2026-12-13).
-- 탐색에서 카드가 된 회사마다 "내세운 핵심 기술이 지금 수준으로 가능한가"를 조사하는 에이전트 과제를 더한다.
-- 이벤트 종류와 승인 기록 종류에 'techcheck'를 더한다. 결과는 companies.data.techcheck(JSONB)에 저장하므로
-- 회사 테이블은 바꾸지 않는다. 0001의 열 CHECK 제약은 PostgreSQL 기본 이름(<테이블>_<열>_check)이다.

ALTER TABLE events DROP CONSTRAINT IF EXISTS events_kind_check;
ALTER TABLE events ADD CONSTRAINT events_kind_check
    CHECK (kind IN ('explore', 'validate', 'watch', 'techcheck'));

ALTER TABLE agent_actions DROP CONSTRAINT IF EXISTS agent_actions_kind_check;
ALTER TABLE agent_actions ADD CONSTRAINT agent_actions_kind_check
    CHECK (kind IN ('idea', 'memo', 'memo_patch', 'memory', 'techcheck'));

-- 회사별 회사 기술 조사 이벤트를 찾는 조회 (회사당 한 번 넣기, 화면의 상태 표시)
CREATE INDEX events_techcheck_company ON events (company_id) WHERE kind = 'techcheck';
