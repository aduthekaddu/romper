export const title = "One desktop request";

export const colors = {
  Closed: "blue",
  "In flight": "orange",
  Stopped: "tan",
  Finished: "teal",
};

export const state = (v) => {
  if (v.phase === "waiting") return "Waiting for a request";
  if (v.phase === "refused") return "Refused. The desktop does not move";
  if (v.phase === "audit_failed") return "Stopped. The audit write failed";
  if (v.phase === "args_refused") return "Stopped. The arguments were rejected";
  if (v.phase === "done") return "Desktop action finished";
  if (v.phase === "failed") return "Desktop action failed";
  if (v.phase === "admitted" && v.revoked) return "Token revoked, before the audit write";
  if (v.phase === "audited" && v.revoked) return "Token revoked, after the audit write";
  if (v.phase === "admitted") return "Admitted. The audit write is next";
  return "Audit recorded";
};

export const group = (v) => {
  if (v.phase === "waiting" || v.phase === "refused") return "Closed";
  if (v.phase === "audit_failed" || v.phase === "args_refused") return "Stopped";
  if (v.phase === "done" || v.phase === "failed") return "Finished";
  return "In flight";
};

export const step = (action) => {
  if (action === "ClientSendsMcp") return "you send a request with an MCP token";
  if (action === "ClientSendsUnusable") return "you send a request without an MCP token";
  if (action === "AuditFails") return "the audit write fails";
  if (action === "ArgumentsRejected") return "the arguments are rejected";
  if (action === "ActionFinishes") return "the desktop action finishes";
  if (action === "ActionFails") return "the desktop action fails";
  if (action === "TokenRevoked") return "the token is revoked";
  if (action === "AuditSucceeds") return "the audit write succeeds";
  if (action === "Settled") return null;
  return action;
};
