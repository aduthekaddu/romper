# Get a phone push when an agent waits

romper can send a push to your phone when Claude Code or Codex on the host waits for you. The push says which agent waits, and a tap opens the desktop at `https://HOSTNAME/`. By default it says nothing else. With `details = true` it also says what the agent waits for.

Pushes go through [ntfy](https://ntfy.sh). A root service on the host, `romper-notify`, holds the topic and sends every push. Agents run as the `romper` user and only pass it a short event, so they cannot read the topic, choose the title, or change the link.

## Pick a topic

On the public ntfy.sh server, anyone who knows a topic name can read and send to it. Treat the name like a password. Make it long and random, for example:

```sh
# [mac]
echo "romper-$(openssl rand -hex 16)"
```

Install the ntfy app on your phone and subscribe to that topic. If you run your own ntfy server, subscribe there instead.

## Turn pushes on

1. Add this section to `romper.toml` on the Mac. Set `server` only for your own ntfy server. Set `token = true` only if that server needs an access token. Set `details = true` for the details described below.

   ```toml
   [notify]
   server = "https://ntfy.sh"
   token = false
   details = false
   ```

2. Run setup. It asks for the topic, and for the token when `token = true`, with hidden input. It stores them in `/etc/romper/secrets/`, owned by root with mode 0600.

   ```sh
   # [mac]
   ./setup HOST
   ```

   To store the topic before setup instead, type it into this hidden prompt:

   ```sh
   # [mac]
   ssh -t HOST 'read -rsp "ntfy topic: " t && printf "%s\n" "$t" | sudo -n install -m 0600 -o root -g root /dev/stdin /etc/romper/secrets/ntfy-topic'
   ```

## Choose the details

With `details = false`, every push reads like this, and the body is only the machine:

```text
Claude Code needs permission
host
```

With `details = true`, the push names the tool, the project folder, a 4-character session tag, and what the agent said, cut to 120 characters:

```text
Claude Code needs permission to use Bash
website #3f2a on host
npm test -- --watch=false
```

For a permission prompt, the last line is the command or file the tool waits on. Otherwise it is the agent's last reply. Claude Code's comes from its session transcript, and Codex's from its notify message.

The ntfy server receives this text in plain form. On ntfy.sh that is a third party, and anyone who knows the topic can read it. A command can hold a password or a token, so turn details on only if that risk is acceptable, or run your own ntfy server.

## Wire the hooks

romper never edits your agent settings. Add these lines yourself, as the `romper` user on the host.

For Claude Code, merge this into `~/.claude/settings.json`. If you already have `Notification` hooks, add this entry next to them.

```json
{
  "hooks": {
    "Notification": [
      {"hooks": [{"type": "command", "command": "/opt/romper/bin/romper notify hook claude", "timeout": 5}]}
    ]
  }
}
```

For Codex, add this line to `~/.codex/config.toml`, above the first `[table]`. Codex runs only one notify program. If you already have one, have it call this command too, with the same last argument.

```toml
notify = ["/opt/romper/bin/romper", "notify", "hook", "codex"]
```

Claude Code sends a push when it needs permission, when it has waited for your input, and when a tool asks you a question. Codex sends one when it finishes a turn.

For other hooks, have the agent or a script send one JSON object on standard input. Use the key `claude`, `codex`, `grok`, `opencode`, `hermes`, `cursor-agent`, `agy`, or `custom`. Set `kind` to `permission`, `idle`, `turn-done`, or `failed`.

```sh
# [host]
printf '%s\n' '{"kind":"turn-done"}' | romper notify hook cursor-agent
```

If the agent sends its own event format, have your hook script translate it to this object.

## Check it

```sh
# [host]
romper notify status
```

`status` shows whether the relay runs and whether it found a direct hook command in each agent's user settings. If romper cannot inspect the wiring, it reports `unknown`. To confirm that a hook sent a push, read back the last 10 minutes as root.

```sh
# [host]
sudo romper notify recent --since 10m
```

To send a test push, feed a sample event to the hook as `romper`:

```sh
# [host]
echo '{"hook_event_name": "Notification", "notification_type": "idle_prompt"}' | romper notify hook claude
```

Each agent sends at most one push every 30 seconds. A push within that time is dropped.

## Turn pushes off

Remove the `[notify]` section from `romper.toml` and run `./setup HOST` again. Setup stops `romper-notify` and keeps the stored topic. Remove the hook lines from the agent settings too.
