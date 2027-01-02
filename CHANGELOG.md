# Changelog

All notable changes are documented here, following [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Voice-note transcription uses Scribe v2 and accepts `stt_keyterms` — names and terms the transcriber should recognise.
- Keep fenced code blocks intact when splitting Telegram replies, and balance fences when an oversized block needs multiple messages.
- Add tap-to-answer buttons to agent replies using the `[tg-buttons]` marker.
- Add `stt_fallback_cmd`: a local transcription command used when ElevenLabs transcription fails; the agent sees the transcript marked as a local fallback.
- Voice replies with transcripts (`/voice t`): the agent writes the reply twice — rich markdown for the text transcript, then a `<<<SPOKEN>>>` line and a speakable version for the voice note — so the transcript keeps headings, lists and tables.
- Add stall recovery for Claude Code lanes: when a session makes no transcript progress, the inactivity notice now says what the agent was last doing and since when; after `stall_restart_s` (default 900 s, 0 disables) the session is restarted and resumed, and the unanswered messages are resent with a short note to the agent.
- Add hidden keepalive turns every `keepalive_minutes`, with optional silent notices via `idle_notices`.
- Add the `/handoff` command to archive the current context and continue in a fresh conversation.
- Add automatic handoff after idle time or at a configured context size, with a `/compact` fallback.
- Add a silent early warning when context reaches 80% of the automatic handoff threshold.
- Send system notices silently, without a notification sound.

### Fixed
- `/renew` on a parked topic waits for the resumed session to be ready, and a topic whose session died during `/renew` starts a new conversation with the next message instead of silently holding it.
- Continue forwarding replies after a bridge restart when Claude Code adopts a new transcript during a reset.
- Submit long Claude Code messages whose prompt scrolls out of view only after verifying both ends of the composer.
- Recognize Codex's `»` input prompt while keeping history and dialogs outside the composer focus check.
- Do not send idle keepalives or start automatic handoffs until a lane has received a user turn since its last reset.
- Wait briefly after Claude Code's Stop hook before finalizing a close summary, so a transcript record still being written can be archived.
- After an idle `/compact`, the recorded context size is the post-compaction size from the transcript's compact boundary, not the stale pre-compaction usage.
- Automatic handoff and keepalive now run on started lanes; previously no lane qualified, so neither ever fired.
- After a restart, a lane that was live with context at or above `handoff_ctx_tokens` and not yet handed off is started again, so its automatic handoff still happens instead of the next message resuming the full context.

## [0.4.0] - 2026-11-10

### Added
- Add `notify` for posting a system notification in a topic without waking its agent. A quoted reply forwards the quoted text to the agent with the reply.

### Changed
- `send` now delivers a prompt to the topic's agent without posting the prompt in the topic; only the agent's reply appears there.

## [0.3.0] - 2026-11-02

### Added
- Show the transcript model in topic status.
- Add `/renew` to archive the current conversation and start a fresh one, with a clearer reply from `/new`.
- Add the `close`, `send` and `restart` commands for controlling topic sessions from local automation.
- Show blocking dialogs with an inner separator and report silent Telegram turns.

### Changed
- Closing a topic no longer waits for compaction to finish.
- Preserve single line breaks when sending rich text.
- Format new-conversation replies with plain effort text and status dots on usage lines.

## [0.2.0] - 2026-11-01

### Added
- Archive topics with `/close`; a new message during closing resumes the topic instead.

### Changed
- Pass unknown slash commands to the agent without a `[TG]` prefix, and keep `/exit` and `/quit` from being forwarded.
- Find the composer across the full terminal pane after typing a long message.

### Fixed
- Make topic closing and archiving reliable when messages arrive during a close, and prefer the final summary when saving the archive.

## [0.1.0] - 2026-10-31

Agent2TelegramTopic lets you talk to long-lived Claude Code or Codex sessions from Telegram, with one independent session per topic.

### Added
- Add a startup log line and warn when the configured bot username differs from Telegram's bot username.
- Write a status file for external monitoring.
- Forward blocking terminal dialogs to Telegram as buttons.
- Add `/rename` to rename a topic.
- Document that the configured work directory is the lane root itself.
- Support an optional custom text-to-speech endpoint.

[0.4.0]: https://github.com/FialaDavid/agent2telegramtopic/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/FialaDavid/agent2telegramtopic/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/FialaDavid/agent2telegramtopic/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/FialaDavid/agent2telegramtopic/releases/tag/v0.1.0
