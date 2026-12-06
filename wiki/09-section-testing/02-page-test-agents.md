---
title: "Agent Verification Skills"
wiki_page_id: "page-test-agents"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [AGENTS.md](AGENTS.md)
- [CONTRIBUTING.md](CONTRIBUTING.md)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [tests/test_verify_recipes.py](tests/test_verify_recipes.py)
- [tests/wall_smoke.py](tests/wall_smoke.py)
- [tests/usage_smoke.py](tests/usage_smoke.py)
</details>

# Agent Verification Skills

Agent verification skills provide a structured framework for proving that changes to the romper repository function correctly before they are merged. These skills consist of specific "recipes" that verify features like desktop streaming, backups, Cloudflare node configuration, and Model Context Protocol (MCP) functionality.

The verification process ensures that both human developers and AI agents can validate setup changes on the host with reproducible evidence. This is particularly important for AI agents, as the repository includes specialized workflow instructions for agents to prove their changes via pull request comments.
Sources: [AGENTS.md:1-19](AGENTS.md#L1-L19), [CONTRIBUTING.md:29-34](CONTRIBUTING.md#L29-L34)

## Verification Workflow

Verification follows a standardized workflow where a developer or agent picks a proof level, runs affected feature recipes, and posts sanitized evidence as a pull request comment. You must not commit proof files, secrets, public addresses, or personal emails to the repository.
Sources: [CONTRIBUTING.md:29-34](CONTRIBUTING.md#L29-L34)

```mermaid
flowchart TD
    A[Modify Code/Config] --> B[Pick Proof Level]
    B --> C[Run Feature Recipes]
    C --> D[Generate Sanitized Evidence]
    D --> E[Post PR Comment]
    E --> F{CI Check}
    F -->|Pass| G[Merge to Main]
    F -->|Fail| A
```

The diagram shows the standard flow from local modification to merging, emphasizing the manual proof step before CI validation.
Sources: [CONTRIBUTING.md:1-35](CONTRIBUTING.md#L1-L35), [AGENTS.md:21-24](AGENTS.md#L21-L24)

## Core Verification Recipes

Verification is organized into feature-specific Markdown files located in `.agents/skills/verify-romper/features/`. These files contain shell blocks that execute the actual tests.
Sources: [tests/test_verify_recipes.py:7-13](tests/test_verify_recipes.py#L7-L13)

### Stream Verification
The stream recipe ensures the browser-based Xfce desktop functions correctly. It specifically validates that the system saves and restores the initial screen size during the smoke test.
*  **Action**: Captures initial `xrandr` state.
*  **Execution**: Runs `tests/stream_smoke.py`.
*  **Cleanup**: Uses an `EXIT` trap to restore screen size with `xrandr --fb`.
Sources: [tests/test_verify_recipes.py:17-25](tests/test_verify_recipes.py#L17-L25)

### Backup Verification
The backup recipe verifies that the encrypted restic backup system can create snapshots and successfully restore them.
*  **Action**: Captures the ID of a newly created backup.
*  **Validation**: Confirms that a `backup restore` command successfully uses that specific ID.
Sources: [tests/test_verify_recipes.py:28-35](tests/test_verify_recipes.py#L28-L35)

### Node and Cloudflare Verification
This recipe checks the networking and security configuration for the Cloudflare Tunnel and Access components.
*  **Domain Validation**: Ensures the redirect hostname matches the `team_domain` fact.
*  **Security Validation**: Confirms the redirect scheme is strictly `https`.
*  **Path Validation**: Checks that the login path correctly identifies the specific host.
Sources: [tests/test_verify_recipes.py:38-48](tests/test_verify_recipes.py#L38-L48)

## Smoke Testing Framework

The project utilizes "smoke tests" which are high-level integration tests designed to be run from a Mac against an Ubuntu host. These tests often relay browser connections through SSH to simulate real-world usage.
Sources: [tests/wall_smoke.py:1-15](tests/wall_smoke.py#L1-L15)

### Machine Wall Verification
The `wall_smoke.py` script validates the "one-machine wall" which displays health, backup, and agent status. It performs the following checks:
*  **Image Analysis**: Captures thumbnails and verifies they have more than one color and a maximum width of 640px.
*  **UI Consistency**: Validates that agent names render as plain text to prevent XSS.
*  **System Integrity**: Compares the wall's reporting of CPU, memory, and backup states against direct `/proc` and `systemctl` queries on the host.
Sources: [tests/wall_smoke.py:108-115](tests/wall_smoke.py#L108-L115), [tests/wall_smoke.py:348-360](tests/wall_smoke.py#L348-L360)

### Usage and Ledger Verification
The usage verification ensures that token counts and API-equivalent costs are accurately tracked in the SQLite ledger.
*  **Idempotency**: Refreshes the ledger multiple times to ensure totals remain consistent and are not duplicated.
*  **Privacy**: Verifies that bearer tokens used for synchronization remain private and are not leaked in CLI output.
Sources: [tests/usage_smoke.py:133-160](tests/usage_smoke.py#L133-L160), [tests/usage_smoke.py:180-185](tests/usage_smoke.py#L180-L185)

## Evidence and Sanitization

Evidence must be stored in a `.proof/` directory which is ignored by git. The verification scripts enforce strict permissions on these files.
Sources: [tests/test_verify_recipes.py:53-60](tests/test_verify_recipes.py#L53-L60)

| Evidence Type | Requirement | Implementation Detail |
| :--- | :--- | :--- |
| **Log Files** | Mode `0600` | Log files like `make-check.log` are readable only by the owner. |
| **Directories** | Mode `0700` | The `.proof` directory prevents access by other users. |
| **Placeholders** | Sanitization | Real hostnames and emails must be replaced with `HOST`, `example.com`, etc. |
| **Secrets** | Omission | No secrets or public IP addresses may be included in PR comments. |
Sources: [tests/test_verify_recipes.py:73-75](tests/test_verify_recipes.py#L73-L75), [AGENTS.md:8-12](AGENTS.md#L8-L12), [CONTRIBUTING.md:31-33](CONTRIBUTING.md#L31-L33)

## Verification for AI Agents

AI agents interacting with the repository must follow the `agent-workflow` defined in `AGENTS.md`. This includes proving changes using the `verify-romper` skill and posting evidence to PR comments. Agents are granted root access on the host if `agent_root = true` is set, making the verification of security boundaries (like audit log redaction) critical.
Sources: [AGENTS.md:14-25](AGENTS.md#L14-L25), [tests/test_verify_recipes.py:80-86](tests/test_verify_recipes.py#L80-L86)

Verification skills allow the project to maintain a "trust but verify" architecture where complex interactions between Cloudflare, Tailscale, and Xfce are validated through reproducible shell-based recipes and smoke tests.
