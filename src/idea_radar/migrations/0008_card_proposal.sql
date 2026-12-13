-- 0008 카드 확정 승인 기록 (docs/DESIGN.md §2 ②·§6, 2026-12-13 저녁).
-- 탐색이 내 아이디어를 만들지 않게 되어 승인 도구 propose_idea(카드 + 아이디어 후보 등록)를 propose_card(카드 확정)로 바꿨다.
-- 새 기록은 agent_actions.kind = 'card'. 예전 기록 'idea'는 그대로 두고 화면·이력·취향 정리가 같이 읽는다.
-- 에이전트가 만든 예전 아이디어의 폐지 표시(ideas.data.retired)는 JSONB라 스키마를 바꾸지 않는다 (idea-radar retire-agent-ideas).

ALTER TABLE agent_actions DROP CONSTRAINT IF EXISTS agent_actions_kind_check;
ALTER TABLE agent_actions ADD CONSTRAINT agent_actions_kind_check
    CHECK (kind IN ('card', 'idea', 'memo', 'memo_patch', 'memory', 'techcheck'));
