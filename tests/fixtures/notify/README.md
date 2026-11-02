Hook payload fixtures for `tests/test_notify.py`.

- `codex-*.json` follow `UserNotification` in `codex-rs/hooks/src/legacy_notify.rs` at the `rust-v0.163.0` tag, commit `129b8ec7ee6f4511557a4856279f529025c25af4`. Codex passes the JSON as the notify program's last argument. `codex-other.json` is an invented type that must send nothing.
- `claude-*.json` follow the Claude Code hooks reference for the `Notification` event. The pinned 2.1.304 binary contains `hook_event_name`, `notification_type`, `permission_prompt`, `idle_prompt`, `elicitation_dialog` and `auth_success`. The host proof compares these files with payloads captured from the real agents.
- `ntfy-poll.jsonl` follows ntfy's JSON poll stream: `open`, `message` and `keepalive` events, one per line.

The `secret-*` strings must never appear in a push.
- `claude-transcript*.jsonl` follow the line shapes of a real Claude Code 2.1.304 transcript: `assistant` lines whose `message.content` holds `text` and `tool_use` blocks, with `name` and `input`. The text is synthetic.
