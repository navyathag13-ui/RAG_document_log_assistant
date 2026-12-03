"""Token auth and per-tool permissions for the MCP server.

The server is configured with MCP_AUTH_TOKENS, a JSON object that maps the
SHA-256 hex digest of each token to the tools that token may call ("*" means
all tools). Only digests are stored, so the config never holds a usable token:

  MCP_AUTH_TOKENS='{"<sha256 of token A>": ["search_documents"],
                    "<sha256 of token B>": ["*"]}'

The client passes its token in MCP_CLIENT_TOKEN. Over stdio the client starts
the server process, so it sets this in the server's environment (the "env"
block of an MCP client config).

If MCP_AUTH_TOKENS is not set, auth is off and every tool is allowed (local
development); a warning is logged. If it is set, a missing or unknown token
gets no tools at all.

  Make a token:   python -m app.mcp_auth new search_documents check_equipment_status
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import sys
from dataclasses import dataclass

log = logging.getLogger("mcp.auth")

ALL = "*"


class AuthError(PermissionError):
    """Raised when a tool call is not allowed."""


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class Policy:
    enabled: bool
    allowed: frozenset[str]  # tools this client may call; contains ALL for every tool
    reason: str = ""

    def allows(self, tool: str) -> bool:
        return not self.enabled or ALL in self.allowed or tool in self.allowed

    def check(self, tool: str) -> None:
        if self.allows(tool):
            log.info("allow tool=%s", tool)
            return
        log.warning("deny tool=%s reason=%s", tool, self.reason or "not permitted for this token")
        if self.reason:
            raise AuthError(f"Unauthorized: {self.reason}")
        raise AuthError(f"Forbidden: this token may not call '{tool}'")


def load_policy(env: dict[str, str] | None = None) -> Policy:
    env = os.environ if env is None else env
    raw = env.get("MCP_AUTH_TOKENS", "").strip()
    if not raw:
        log.warning("MCP_AUTH_TOKENS is not set: auth is OFF and every tool is allowed")
        return Policy(enabled=False, allowed=frozenset({ALL}))

    try:
        table = json.loads(raw)
        if not isinstance(table, dict):
            raise ValueError("expected a JSON object")
        table = {str(k).lower(): frozenset(map(str, v)) for k, v in table.items()}
    except (ValueError, TypeError) as exc:
        # Fail closed: a broken config must not open the server.
        log.error("MCP_AUTH_TOKENS is invalid (%s): every call will be refused", exc)
        return Policy(enabled=True, allowed=frozenset(), reason="server auth config is invalid")

    token = env.get("MCP_CLIENT_TOKEN", "")
    if not token:
        return Policy(enabled=True, allowed=frozenset(), reason="no token was provided")

    given = digest(token)
    match = None
    for stored, tools in table.items():
        # Compare every entry in constant time so timing does not leak which digest is close.
        if hmac.compare_digest(given, stored):
            match = tools
    if match is None:
        return Policy(enabled=True, allowed=frozenset(), reason="the token is not recognised")
    log.info("token accepted; allowed tools: %s", sorted(match))
    return Policy(enabled=True, allowed=match)


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] != "new":
        sys.exit("usage: python -m app.mcp_auth new <tool> [<tool> ...]   (use '*' for all tools)")
    tok = secrets.token_urlsafe(32)
    print("token (give to the client as MCP_CLIENT_TOKEN):", tok)
    print("MCP_AUTH_TOKENS entry:", json.dumps({digest(tok): sys.argv[2:]}))
