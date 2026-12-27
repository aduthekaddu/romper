# Run a coding agent on a repository

A run gives one coding agent a copy of one repository you approved, a prompt, and a sandbox to work in. You can follow it, steer it, stop it, and read the patch it made. The run goes on when you close your terminal. Commands marked `[mac]` run on your Mac. Commands marked `[host]` run on the Ubuntu machine.

## Set up the first run

1. `[host]` Make a mirror of the repository that only root can write. Runs start from this copy, so update it with `sudo git -C /srv/romper-repos/scratch.git remote update` when you want newer commits.

   ```sh
   # [host]
   sudo install -d -m 0755 /srv/romper-repos
   sudo git clone --mirror https://git.example.com/scratch.git /srv/romper-repos/scratch.git
   ```

2. `[mac]` Approve it in `romper.toml`, and name the agent's own program as its worker. Then run `./setup HOST`. Without a `worker` line an agent runs romper's own test program, which changes a fixed file and calls no model. A table that names a `command` runs that command instead.

   ```toml
   [runs.repos.scratch]
   path = "/srv/romper-repos/scratch.git"
   base_ref = "refs/heads/main"

   [runs.agents.codex]
   worker = "codex"
   ```

3. `[host]` Store a credential for that agent with `sudo romper run credential set codex`. Use a key or an account that you use for nothing else, with a spend limit if the provider has one.
4. `[host]` Run `sudo romper run agents`. It prints `ready` for each agent that can run, and what is missing for each one that cannot.
5. `[host]` Start a run. It prints the run's ID.

   ```sh
   # [host]
   sudo romper run create --repo scratch --agent codex --prompt 'Add a test for the date parser.'
   ```

The settings file `config/romper.example.toml` describes the other keys: time and concurrency limits, name servers, a private screen, webhooks, and a worker of your own.

## Follow it, steer it, stop it

There are three ways in, and each does the same twelve things. The host commands need root. The REST routes and the MCP tools answer at `https://TAILNET_HOST:8445`, for a client on your tailnet that holds a run token.

| To | Command | MCP tool | REST route |
| --- | --- | --- | --- |
| See which agents can run | `[host] sudo romper run agents` | `agents_list` | `GET /v1/agents` |
| Start a run | `[host] sudo romper run create` | `run_create` | `POST /v1/runs` |
| List the runs | `[host] sudo romper run list` | `run_list` | `GET /v1/runs` |
| Read one run | `[host] sudo romper run show` | `run_get` | `GET /v1/runs/{run_id}` |
| Read its events | `[host] sudo romper run events` | `run_events` | `GET /v1/runs/{run_id}/events` |
| Read its patch | `[host] sudo romper run diff` | `run_diff` | `GET /v1/runs/{run_id}/diff` |
| List and fetch its recordings | `[host] sudo romper run artifacts` | `run_artifacts` | `GET /v1/runs/{run_id}/artifacts`, `GET /v1/runs/{run_id}/artifacts/{artifact_id}` |
| Queue one more prompt | `[host] sudo romper run message` | `run_message` | `POST /v1/runs/{run_id}/messages` |
| Correct the turn it runs now | `[host] sudo romper run steer` | `run_steer` | `POST /v1/runs/{run_id}/messages` |
| Go on with a finished run | `[host] sudo romper run resume` | `run_resume` | `POST /v1/runs/{run_id}/resume` |
| End the turn it runs now | `[host] sudo romper run interrupt` | `run_interrupt` | `POST /v1/runs/{run_id}/interrupt` |
| Stop the run | `[host] sudo romper run stop` | `run_stop` | `POST /v1/runs/{run_id}/stop` |

A turn is one prompt and the agent's work on it. Over REST a steer is a message with `"delivery": "steer"`. Not every agent can take one. `[host] sudo romper run agents` prints `steer=none` for an agent that cannot, and a queued message or an interrupt still works there. Ask the events route for `text/event-stream` to get events as they happen.

## Drive runs from another machine

1. `[host]` Run `sudo romper run token add claude-mac --scope runs:read,runs:create,runs:steer,runs:stop --repo scratch` in a private terminal. It shows the token once.
2. `[mac]` Give the token to your client without putting it on a command line. This lists the runs:

   ```sh
   # [mac] in bash or zsh
   read -rs ROMPER_RUN_TOKEN
   curl --header @<(printf 'Authorization: Bearer %s' "$ROMPER_RUN_TOKEN") https://TAILNET_HOST:8445/v1/runs
   ```

3. `[mac]` An MCP client takes the same token at `https://TAILNET_HOST:8445/mcp`. [Connect an agent](mcp.md) shows how to register one with Claude Code. Use this address and this token there.

[Drive runs over the tailnet](host.md#drive-runs-over-the-tailnet) lists the scopes, every tool's arguments, and the webhooks romper can send.

## What a run can reach

A run can read and write its own copy of the repository, and it can reach the public internet. It holds its agent's credential while a turn runs. The agent asks nobody before it edits a file or runs a command.

A run cannot reach your files, the desktop, the desktop's sign-ins, another run, this host's own services, your local network or your tailnet. There is one exception, which you make yourself: port 53 of each name server you list in `[runs.egress] dns`. That server may be on your local network, but not on your tailnet. A run holds no login for your Git host, and the repository you approved does not change.

So a run that reads a hostile file or web page can still send the repository's code and that one credential to any public address. Approve only repositories whose code may leave the host. The [threat model](threat-model.md#what-a-run-worker-can-reach) has the details.

## Where the patch comes from

When a turn ends, romper copies the run's files into a store that only root can write. Once the run has finished its turns, `[host] sudo romper run diff` compares that copy with the commit the run started from. The agent cannot change it afterwards. A run with no such copy, for example one that failed before it could start, has no patch. Read the patch before you apply it.

The runs stay in `/var/lib/romper/runs`. Nothing deletes old runs or their recordings yet, so watch the free space on a host that runs many ([#101](https://github.com/aduthekaddu/romper/issues/101)).
