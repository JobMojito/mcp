"""get_coaching_balance: who pays for coaching and how many coaching minutes are left.

Coaching sessions and coaching role-plays (create_persona with portal="coaching") are
charged per second. Each coaching portal has one payer (SQL 511, ``coaching_billing``):
``learner`` (each learner's own coaching minutes, the default) or ``company_pool`` (the
company's coaching minutes, added by a platform administrator). This tool reads the
coaching part of ``GET /merchant-status`` with the caller's own token, so it answers
what the admin's top bar shows and nothing the caller may not see.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any

import httpx2
from fastmcp.exceptions import ToolError
from pydantic import Field

from upstream import build_api_client

logger = logging.getLogger("jobmojito_mcp.coaching_balance")

#: A session needs this much on a company_pool portal (SQL 511, COACHING_MIN_START_SECONDS).
MIN_START_SECONDS = 120

GET_COACHING_BALANCE_ANNOTATIONS = {
    "title": "Get coaching minutes balance",
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}

GET_COACHING_BALANCE_JUSTIFICATION = (
    "readOnlyHint=true: reads the company status (GET /merchant-status) and never creates, "
    "modifies or deletes anything. idempotentHint=true: repeated calls return the same data. "
    "openWorldHint=true because the tool calls the external JobMojito API rather than acting "
    "on local state."
)

_LEDGER_KEYS = ("created_at", "kind", "seconds", "balance_after", "interview_result_id", "note")


def _minutes(seconds: Any) -> float | None:
    return round(seconds / 60, 1) if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) else None


def summarize_balance(status: Any) -> dict[str, Any]:
    """The coaching fields of a merchant-status answer, with minutes beside seconds."""
    if not isinstance(status, dict):
        raise ToolError("The JobMojito API returned no company status.")
    billing = status.get("coaching_billing") or "learner"
    out: dict[str, Any] = {"merchant_id": status.get("merchant_id"), "coaching_billing": billing}
    if billing != "company_pool":
        out["note"] = (
            "Learners pay for coaching sessions from their own coaching minutes on this portal; "
            "the company has no coaching minutes to spend. A signed embed or invitation link is "
            "paid from the company's interview credits when the session completes."
        )
        return out
    seconds = status.get("coaching_seconds")
    ledger = status.get("coaching_ledger") if isinstance(status.get("coaching_ledger"), list) else []
    out.update(
        {
            "coaching_seconds": seconds,
            "coaching_minutes": _minutes(seconds),
            "coaching_seconds_last_grant_balance": status.get("coaching_seconds_limit"),
            "can_start_sessions": isinstance(seconds, (int, float)) and seconds >= MIN_START_SECONDS,
            "recent_changes": [{k: e.get(k) for k in _LEDGER_KEYS} for e in ledger if isinstance(e, dict)],
            "note": (
                "The company pays for every coaching session on this portal. A session starts only "
                f"while at least {MIN_START_SECONDS} seconds are left; a platform administrator adds minutes."
            ),
        }
    )
    return out


def register(mcp) -> None:
    """Register get_coaching_balance on the given FastMCP server."""

    @mcp.tool(annotations=GET_COACHING_BALANCE_ANNOTATIONS, tags={"jobmojito", "jobmojito-api", "Admin"})
    async def get_coaching_balance(
        merchant_id: Annotated[
            str | None,
            Field(description="Only for an account acting for a sub-merchant; omit for your own company."),
        ] = None,
    ) -> dict:
        """[Admin] Who pays for coaching sessions, and the company's coaching minutes left.

        coaching_billing is 'learner' (each learner pays from their own coaching minutes)
        or 'company_pool' (the company's coaching minutes pay for every session on the
        coaching portal). With company_pool it returns the balance in seconds and minutes,
        whether a new session can start (at least 2 minutes left) and the latest changes:
        grant, hold (reserved when a session starts), refund (the unused part when it ends),
        charge (seconds a session used) and low_balance (the coaching_balance_low webhook
        was sent).
        """
        params = {"merchant_id": merchant_id} if merchant_id else None
        async with build_api_client() as client:
            try:
                resp = await client.get("/merchant-status", params=params)
            except httpx2.HTTPError as exc:
                raise ToolError(f"Could not reach the JobMojito API: {exc}") from exc
        if resp.status_code >= 400:
            # the shape UpstreamErrorMiddleware turns into a cause + next step
            raise ToolError(f"HTTP error {resp.status_code}: {resp.reason_phrase} - {resp.text[:600]}")
        return summarize_balance(resp.json())

    logger.info("Coaching balance registered (get_coaching_balance).")
