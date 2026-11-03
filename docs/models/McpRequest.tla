---- MODULE McpRequest ----
\* One MCP desktop request after it reaches romper.
\* Authentication, audit, argument checks, and revocation follow
\* romper/mcp/server.py and romper/mcp/tokens.py.
\* The model leaves out Cloudflare, Tailscale, the firewall, and the desktop itself.

VARIABLES phase, token, revoked, acted
vars == <<phase, token, revoked, acted>>

TypeOK ==
    /\ phase \in {"waiting", "refused", "admitted", "audited", "audit_failed", "args_refused", "done", "failed"}
    /\ token \in {"unset", "none", "usage", "mcp"}
    /\ revoked \in BOOLEAN
    /\ acted \in BOOLEAN

Init ==
    /\ phase = "waiting"
    /\ token = "unset"
    /\ revoked = FALSE
    /\ acted = FALSE

\* A bearer with the mcp scope passes the gate.
ClientSendsMcp ==
    /\ phase = "waiting"
    /\ phase' = "admitted"
    /\ token' = "mcp"
    /\ UNCHANGED <<revoked, acted>>

\* A missing token, or a usage-sync token, is refused before any tool runs.
ClientSendsUnusable ==
    /\ phase = "waiting"
    /\ token' \in {"none", "usage"}
    /\ phase' = "refused"
    /\ UNCHANGED <<revoked, acted>>

\* The audit record is written before the desktop action.
AuditSucceeds ==
    /\ phase = "admitted"
    /\ phase' = "audited"
    /\ UNCHANGED <<token, revoked, acted>>

AuditFails ==
    /\ phase = "admitted"
    /\ phase' = "audit_failed"
    /\ UNCHANGED <<token, revoked, acted>>

\* Unknown tools and bad arguments never reach the desktop.
ArgumentsRejected ==
    /\ phase = "audited"
    /\ phase' = "args_refused"
    /\ UNCHANGED <<token, revoked, acted>>

ActionFinishes ==
    /\ phase = "audited"
    /\ phase' = "done"
    /\ acted' = TRUE
    /\ UNCHANGED <<token, revoked>>

ActionFails ==
    /\ phase = "audited"
    /\ phase' = "failed"
    /\ acted' = TRUE
    /\ UNCHANGED <<token, revoked>>

\* Revocation is read on the next HTTP request. This request keeps going.
TokenRevoked ==
    /\ phase \in {"admitted", "audited"}
    /\ ~revoked
    /\ revoked' = TRUE
    /\ UNCHANGED <<phase, token, acted>>

\* End states stay put so the checker can finish.
Settled ==
    /\ phase \in {"refused", "audit_failed", "args_refused", "done", "failed"}
    /\ UNCHANGED vars

Next ==
    \/ ClientSendsMcp
    \/ ClientSendsUnusable
    \/ AuditSucceeds
    \/ AuditFails
    \/ ArgumentsRejected
    \/ ActionFinishes
    \/ ActionFails
    \/ TokenRevoked
    \/ Settled

NoActionWithoutMcp == acted => token = "mcp" /\ phase \in {"done", "failed"}

UsageTokenNeverActs == token = "usage" => phase = "refused" /\ ~acted

MissingTokenNeverActs == token = "none" => phase = "refused" /\ ~acted

AuditFailureNeverActs == phase = "audit_failed" => ~acted

BadArgumentsNeverActs == phase = "args_refused" => ~acted

\* A revoked token does not turn this request into a refusal, and a finished
\* action is still a finished action.
RevokeDoesNotCancel ==
    /\ (revoked /\ phase \in {"done", "failed"}) => acted
    /\ ~(revoked /\ phase = "refused")
    /\ (phase \in {"waiting", "admitted", "audited"}) => ~acted

Spec == Init /\ [][Next]_vars

====
