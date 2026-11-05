---
title: "Testing Strategy & Smoke Tests"
wiki_page_id: "page-test-strategy"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [tests/apps_smoke.py](tests/apps_smoke.py)
- [tests/wall_smoke.py](tests/wall_smoke.py)
- [tests/usage_ui_smoke.py](tests/usage_ui_smoke.py)
- [tests/usage_smoke.py](tests/usage_smoke.py)
- [tests/test_verify_recipes.py](tests/test_verify_recipes.py)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [CONTRIBUTING.md](CONTRIBUTING.md)
</details>

# Testing Strategy & Smoke Tests

Romper uses a multi-layered testing strategy to ensure the stability of its browser-based remote desktop environment. The strategy includes automated unit tests, specialized "smoke" tests that drive real browsers, and formal verification of architectural models. Developers must run `make check` before pushing code to execute linting, style checks, and the primary test suite.

Sources: [CONTRIBUTING.md:14-19](CONTRIBUTING.md#L14-L19), [ARCHITECTURE.md:1-5](ARCHITECTURE.md#L1-L5)

## Smoke Testing Framework

Smoke tests in Romper are high-level integration tests that interact with the system as a user or agent would. They typically use Playwright to drive Chrome, verifying UI layout, contrast, and functionality across different themes and device sizes. These tests often target specific components like the "Machine Wall," the Usage UI, or the application catalog.

Sources: [tests/wall_smoke.py:27-35](tests/wall_smoke.py#L27-L35), [tests/usage_ui_smoke.py:19-21](tests/usage_ui_smoke.py#L19-L21)

### Test Execution Modes

Most smoke tests support two execution modes to accommodate different development phases:
*  **Local Mode:** Uses synthetic data or fake backends to test UI logic and layout without requiring a full host deployment.
*  **Host Mode:** Connects to a real Romper host over SSH, relays browser traffic, and verifies the system state against the live host.

Sources: [tests/wall_smoke.py:11-20](tests/wall_smoke.py#L11-L20)

```mermaid
flowchart TD
    subgraph Mac_Client[Mac Client]
        PT[Playwright Test]
        TR[Tunnel/Relay]
    end
    
    subgraph Host_Machine[Ubuntu Host]
        RA[Romper App]
        SSH[SSH / Sudo]
    end
    
    PT --> TR
    TR -- SSH Tunnel --> RA
    PT -- Verify State --> SSH
```

The diagram above shows how a smoke test running on a Mac client interacts with the Romper application on an Ubuntu host machine using tunnels and SSH commands.
Sources: [tests/wall_smoke.py:218-260](tests/wall_smoke.py#L218-L260)

## Core Smoke Test Suites

### Machine Wall Smoke Test (`wall_smoke.py`)
This test verifies the Machine Wall interface, which provides a high-level overview of managed machines. It checks:
*  **Thumbnail Generation:** Ensures the wall captures and updates machine screenshots.
*  **Health & Status:** Verifies CPU and memory metrics match host `/proc/meminfo` data.
*  **Visibility Logic:** Confirms that the UI stops requesting thumbnails when the browser tab is hidden to save resources.
*  **Security:** Checks for Cross-Site Scripting (XSS) vulnerabilities in agent names.

Sources: [tests/wall_smoke.py:14-20](tests/wall_smoke.py#L14-L20), [tests/wall_smoke.py:145-165](tests/wall_smoke.py#L145-L165), [tests/wall_smoke.py:338-345](tests/wall_smoke.py#L338-L345)

### Application Smoke Test (`apps_smoke.py`)
This suite validates the application catalog by launching every installed app on the host's desktop.
*  **Sandbox Verification:** It inspects `/proc/[pid]/status` to ensure Chromium-based apps run with Seccomp filters and proper namespaces.
*  **UI Read-back:** Uses `xdotool` to verify that windows appear with the expected names.
*  **CLI Verification:** Runs `--version` for CLI-only tools to ensure they are correctly installed in the Romper path.

Sources: [tests/apps_smoke.py:8-18](tests/apps_smoke.py#L8-L18), [tests/apps_smoke.py:36-50](tests/apps_smoke.py#L36-L50)

| Feature Checked | Method | Source File |
| :--- | :--- | :--- |
| Chromium Sandbox | Seccomp filter & Namespace check | [tests/apps_smoke.py:36-64](tests/apps_smoke.py#L36-L64) |
| Window Presence | `xdotool search --name` | [tests/apps_smoke.py:114-122](tests/apps_smoke.py#L114-L122) |
| UI Contrast | WCAG 4.5:1 Ratio Calculation | [tests/usage_ui_smoke.py:159-188](tests/usage_ui_smoke.py#L159-L188) |
| Data Parity | Comparison with reference JSON | [tests/test_usage_proof.py:10-50](tests/test_usage_proof.py#L10-L50) |

## Usage and Billing Verification

The usage system is tested for accuracy in token counting and cost reporting. `usage_smoke.py` exercises the CLI, HTTPS synchronization, and browser controls. It verifies that:
1.  **Sync Idempotency:** Repeated sync operations do not duplicate usage records.
2.  **Bearer Security:** Tokens used during sync remain private and are not leaked to logs.
3.  **Visual Accuracy:** Sub-cent costs (e.g., $0.004) are rendered as `<$0.01` rather than `$0.00`.

Sources: [tests/usage_smoke.py:8-18](tests/usage_smoke.py#L8-L18), [tests/wall_smoke.py:188-195](tests/wall_smoke.py#L188-L195)

```mermaid
sequenceDiagram
    participant User as Test Script
    participant CLI as Romper CLI
    participant Ledger as SQLite Ledger
    participant Web as Usage UI
    
    User->>CLI: usage refresh --home
    CLI->>Ledger: Ingest session.jsonl
    User->>Web: Load /romper/usage
    Web->>Ledger: Query totals
    Ledger-->>Web: Return token counts
    Web-->>User: Render $ Cost
```

This sequence shows the flow of usage data from agent logs to the final UI rendering during a smoke test.
Sources: [tests/usage_smoke.py:32-75](tests/usage_smoke.py#L32-L75), [tests/usage_ui_smoke.py:230-260](tests/usage_ui_smoke.py#L230-L260)

## Architectural Verification

Romper uses TLA+ and Mermaid state diagrams to formally verify complex logic, such as the Model Context Protocol (MCP) request lifecycle. The `architecture_chart.py` test ensures the documentation stays in sync with the design by failing if the `ARCHITECTURE.md` Mermaid diagrams are modified without corresponding logic updates.

Sources: [ARCHITECTURE.md:80-95](ARCHITECTURE.md#L80-L95), [tests/test_verify_recipes.py:1-5](tests/test_verify_recipes.py#L1-L5)

### Proof Levels
Developers use "proof recipes" to verify changes. These are shell blocks embedded in Markdown files (e.g., `stream.md`, `backup.md`) that perform specific validation steps, such as checking if a screen size restoration trap is set or if an audit redaction proof is present.

Sources: [tests/test_verify_recipes.py:15-60](tests/test_verify_recipes.py#L15-L60)

## Summary
The testing strategy combines automated linting (`make check`), formal architectural modeling, and comprehensive smoke tests. By driving real browsers and inspecting host-side process states, Romper ensures that its complex interactions between local tunnels, remote desktops, and agent-driven tools remain secure and functional.

Sources: [CONTRIBUTING.md:14-22](CONTRIBUTING.md#L14-L22), [ARCHITECTURE.md:96-105](ARCHITECTURE.md#L96-L105)
