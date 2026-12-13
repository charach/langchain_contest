-- 0006 기술 가능성 조사로 좁히기 (docs/DESIGN.md, 2026-12-13).
-- 시장 검증 메모(옛 형식)와 그 메모에서 나온 것, 아이디어 분석을 ideas.data.legacy로 옮긴다 (지우지 않는다).
--   옛 메모 = memo에 action 키가 없는 것. 새 기술 메모는 action(조사/건너뜀)이 있다.
--   그 메모에서 나온 build_brief(+_error)도 함께 옮긴다. memo_updates·analysis(+_error)는 기능을 지웠으므로 옮긴다.
--   watch_terms는 fields_hash가 없는 옛 것(메모 기반)만 옮긴다. 다음 cycle의 감시 검색어 단계가 본문으로 다시 쓴다.
-- 옛 메모가 있던 활성 아이디어는 기술 조사 대기 이벤트를 다시 만든다 (이미 대기·실행 중이면 만들지 않는다).
-- 스키마는 바꾸지 않는다 (고정 컬럼·제약 그대로).

WITH src AS (
    SELECT id, data,
           (data ? 'memo' AND jsonb_typeof(data->'memo') = 'object' AND NOT (data->'memo' ? 'action')) AS old_memo
    FROM ideas
), moving AS (
    SELECT s.id,
           ARRAY(SELECT e.key FROM jsonb_each(s.data) AS e(key, value)
                 WHERE e.key IN ('memo_updates', 'analysis', 'analysis_error', 'watch_terms_error')
                    OR (s.old_memo AND e.key IN ('memo', 'build_brief', 'build_brief_error'))
                    OR (e.key = 'watch_terms'
                        AND NOT (jsonb_typeof(e.value) = 'object' AND e.value ? 'fields_hash'))) AS keys
    FROM src s
)
UPDATE ideas t
SET data = (t.data - m.keys)
           || jsonb_build_object('legacy',
                  coalesce(t.data->'legacy', '{}'::jsonb)
                  || (SELECT jsonb_object_agg(e.key, e.value) FROM jsonb_each(t.data) AS e(key, value)
                      WHERE e.key = ANY (m.keys))
                  || jsonb_build_object('moved_at', now(), 'moved_by', '0006_feasibility')),
    updated_at = now()
FROM moving m
WHERE m.id = t.id AND cardinality(m.keys) > 0;

INSERT INTO events (kind, idea_id, status, data)
SELECT 'validate', i.id, 'pending', '{"reason": "기술 조사로 바꿈 (0006)"}'::jsonb
FROM ideas i
WHERE i.active
  AND i.data->'legacy' ? 'memo'
  AND NOT (i.data ? 'memo')
  AND NOT EXISTS (SELECT 1 FROM events e
                  WHERE e.kind = 'validate' AND e.idea_id = i.id AND e.status IN ('pending', 'running'));
