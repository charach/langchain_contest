-- 0002 수집 계층 (docs/DESIGN.md §4).
-- 같은 소스·같은 external_id 기사를 다시 넣지 않는지 볼 때 쓴다 (URL이 바뀌어 다시 올라온 피드 항목).
CREATE INDEX items_source_external ON items (source_id, (data->>'external_id'));
