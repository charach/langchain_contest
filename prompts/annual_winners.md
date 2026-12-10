<!-- prompt_ver: w-0.2 · 모델: claude-haiku-5-5 · 연간 결과 페이지(annual_winners_page) 수상자 추출
     Go 레이더 prompts/annual_winners.md를 그대로 옮김 (2026-12-10). stage_a.md 와 같은 스키마를 쓰고 지시만 바꾼다. -->

[system]
stage_a.md 의 [system] 전체 + 아래 한 줄.

이 페이지는 {event} {year} 결과 페이지다. 수상자(우승·입상·Best of 등)만 mentions에 넣고,
심사위원·후원사·참가 기업 목록은 넣지 마라. 모든 수상자는 is_winner = true, award_prize 에 상 이름.

[user]
event: {event}   year: {year}   source: {source_name}
url: {url}
text: {page_text}

[schema]
stage_a.md 와 같다.
