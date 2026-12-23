# Changelog — 大肥鱼

A WeChat group bot running in production since November 2026 for one
real community. This log records what actually broke, what users
actually said, and what changed — not a feature wishlist.

Maintenance principles (2026-12-23): run it for real, for months.
Real user feedback, fault monitoring, cost reviews, and version
history all land here and in periodic retrospectives.

## 2026-12-20 — Flood throttling, screenshot privacy, learning isolation
- Sticker replies capped: 60s cooldown, max 3 per 10 min. The bare
  40% roll let a sticker flood drive a caption + keyboard send every
  ~2.5 messages inside the sequential pump, queueing @ replies.
- Bare-media captions spaced 20s apart; throttled images are marked
  unseen instead of stalling the queue. @-question captions unthrottled.
- Screenshot captioning hardened: refuse unless the WeChat window is
  foreground (never describe the operator's other conversations or
  lock screen), crop to the WeChat window instead of grabbing the full
  desktop, unique temp file deleted after the vision call.
- Cross-group learning pollution fixed: chat-log / sticker / weekly
  collectors now ingest only the served group; historical records from
  the withdrawn group are filtered out of weekly learning.
- Image-delivery verification false negatives fixed: snapshot now
  carries the last item's UIA RuntimeId, so rapid sticker sends no
  longer look like nothing changed.

## 2026-12-19 — Full audit, two fix batches
Audit found the single-group constraint was not enforced at every
entry point weeks after withdrawing from a second group.
- Hard whitelist at every entry: bridge, io-wechat sender, welcome,
  root commands, scheduled posters. Non-whitelisted groups blocked
  unconditionally; a duplicate daily finance poster removed.
- All keyboard sends serialized on one lock; sends abort if WeChat is
  not foreground instead of typing into whatever app is on top.
- Recipient verification: exact-name match wins, ambiguous partial
  matches abort without clicking, no coordinate blind-click after a
  proven no-result search.
- Image delivery must prove a new image bubble appeared before
  reporting success; disguised `.gif` files validated by magic bytes.
- Link fetching restricted to public IPs (`ip.is_global`, catching
  Tailscale CGNAT range) with per-redirect re-validation; web search
  queries built only from the asker's original words.
- Health check: frozen-feed detection actually works (timestamp only
  moves when seq moves), correct timezone window, restart paths that
  cannot double-start the bot.
- Persona-card store: corrupt file aborts without writing (previously
  could wipe every card); atomic saves.

## 2026-12-16 — Real-name hard block
Group members whose display names are real names must never be named
by the bot. Soft persona rule plus hard outgoing stripping in the
send chain, backed by a laptop-local blocklist that never enters this
repo. Welcome messages fall back to a generic greeting for blocked
nicknames.

## 2026-12-11 — Image recognition, flood control
- Screenshot caption gate replaced with deterministic UIA checks
  (asking the vision model to read the title bar from pixels proved
  unreliable in production).
- Context compression tightened and stale replies (>180s) dropped
  after the bot flooded replies during fast owner chatting; owner
  bypass gained a 300s cooldown.

## 2026-12-07 — Wrong-chat vision incident
The window sat on the chat list and the vision model described a list
row as a poster; the fake caption reached the reply model. Proactive
sends whitelisted to the served group only. Same week: a member
reported replies losing their second half — the clause-comma
truncation was removed, replies now cut at the first sentence end.

## 2026-12-05 — False-success sends
Keyboard sends verified by paste match, input-box-empty after Enter,
and read-back in the message list. A send is only "sent" when the log
proves delivery — a lesson relearned more than once.

## 2026-12-04 — MaiBot-style behavior suite
Persona framing, planner paraphrase wall, mood-matched sticker
replies (153 captioned stickers), link/quote reading with cache,
two reply tiers, duplicate-question awareness, view-frequency quota.
Reply model moved to DeepSeek; vision stays Qwen3-VL (DeepSeek has
no vision). Withdrawn from the second group the same day.

## 2026-11 — Launch and persona
- 2026-11-18: persona set to a playful cat-girl style, one short
  sentence per reply, never split across messages.
- 2026-11-17: sticker stealing + vision captioning; members pushed
  back on the bot narrating stickers ("who commentates on memes"),
  so bare media is captioned silently and dropped.
- Scheduled content: morning/noon/evening AI posters, finance,
  sports, events, daily joke/topic — image-only posters, text joke.

## Operations
- Health check every 30 min (systemd timer, zero LLM quota): feed
  seq/received evidence required — an HTTP 200 alone does not prove
  WeChat is logged in. Daily digest reports only on change.
- Known recurring fault: Tailscale/SSH probe drops on campus WiFi
  (e.g. 12 transient proxy-407 failures on 2026-12-22/23, bot itself
  healthy whenever reachable). Distinguishing probe failure from bot
  failure is a standing monitoring requirement.
- Cost posture: DeepSeek for replies, Qwen3-VL free quota for vision
  (1M tokens, expires 2027-02-18), scheduled jobs on zero-quota
  timers instead of agent crons wherever possible.
