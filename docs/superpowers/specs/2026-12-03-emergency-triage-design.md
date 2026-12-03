# C54 Emergency triage: top-3 a day, graded afterwards, self-adjusting

## Intent
Emergency debates today have no daily cap (only a 2 h per-ticker cooldown), so a busy news day can debate the same
holdings over and over. The user does not want a blunt "once a day" cap. Instead the news watch ranks the
candidates by priority and may put at most **3 a day** into an emergency debate. Afterwards every candidate is
checked against what the stock actually did, and that verdict tunes the priority of the next candidates.
The bot runs unattended (user enlists 2026-12-22), so the tuning must be automatic and visible from the phone.

## Decided with the user
- Up to 3 emergency debates per **US session**, across all holdings (`emergency_daily_max = 3`). A debate counts
  against the first session that closes after it, so overnight/weekend news uses the coming session's slots
  (changed from KST day at the user's request: one US session spans KST midnight).
- "Really urgent" = **A**: in the first trading session that closes after the news, the stock moved
  ≥ 2× its usual daily move (mean |daily return| over the previous 20 sessions). Up or down both count.
- **B** (did the debate's decision help?) is recorded and shown, not learned from.
- Candidates that were *not* debated are graded too, so missed urgent news teaches the bot.
- What adjusts: a weight per news tag (war, bankruptcy, rate hike…).

## Design
- **Candidates:** confirmed (cross-verified), non-contradicted clusters with severity ≥ 2 that touch a holding
  (named in the news, or the tag hits the holding's sector). One row per (cluster, ticker) in a new table
  `emergency_candidates`. Unconfirmed news still waits quietly, as before.
- **Priority** = severity × mean(tag weights; untagged → weight of `_none`) × (1.0 if the ticker is named, 0.8 if
  sector only). Recomputed each poll until debated (a cluster's severity can grow).
- **Eligible** = priority ≥ `severity_threshold` (4), or severity 5 with the ticker named (bankruptcy/fraud of a
  holding can never be learned away).
- **Each news poll (10 min):** rank eligible, not-yet-debated candidates by priority; debate from the top while
  the session's slots remain. A debate that gets no valid answer uses no slot (retried next poll). The 2 h per-ticker
  cooldown and the "this cluster was already debated for this ticker" mark stay. /stop still stops everything.
- **Grading (each post-close, after the debate grading):** for each ungraded candidate whose reaction session has
  a bar: move, usual move, urgent yes/no; for debated ones also B = the move signed in favour of the decision
  (sell side → −move, buy side → +move, hold → 0). Fewer than 10 prior returns → recorded, not learned.
- **Learning:** per graded row, for each of its tags: debated & urgent +0.05; debated & not urgent −0.05;
  not debated & urgent +0.05; not debated & not urgent: no change. The step is divided by the number of rows of
  the same cluster graded together (one sector-wide story is one vote). Weights clamped to [0.6, 1.6], start 1.0.
  Stored in KV `emergency:tag_weights`.
- **Visible:** Telegram `/urgent` (this session's slots used, last 24 h candidates, recent verdicts, hit/false-alarm/missed
  counts, tag weights that moved). Web news tab section "긴급 후보 채점" (`GET /api/news/urgency`). The 🚨 message
  adds "이번 장 긴급 토론 n/3 · 우선도 x.x".

## Non-goals
No LLM in triage (priority stays rule-based, no extra AI cost). The card bot still has no emergency debates.
Non-held tickers are not emergency candidates (unchanged).

## My calls (builder)
Severity floor 2 for recording, sector factor 0.8, step 0.05, clamp [0.6, 1.6], severity-5-named override,
one-vote-per-cluster scaling, grading inside post-close wrapped so a failure never breaks the cycle.
