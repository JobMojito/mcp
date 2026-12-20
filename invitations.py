"""Candidate invitations — the same path as the admin console's Add candidates.

``invite_candidates`` calls ``POST /invite-users`` with every row typed
``candidate``, which is what the admin dialog sends: the API creates or finds the
candidate, applies the company's invitation budget and queues the invitation
e-mail (``merchant_send_interview_invitation``), with the recruiter's message.

``/invite-users`` itself stays out of the generated tools (``naming.IGNORED_PATHS``)
because its ``type`` field also creates staff accounts and grants access to other
companies. This tool never sends a ``type`` the caller chose: a prompt-injected
agent can invite candidates, never a team member.

With ``send_email=false`` the same tool registers the candidates through
``POST /job-interview-register-users`` instead and returns each one's personal
interview link; nothing is e-mailed. That endpoint is hidden from the generated
tools (it was ``register_users_for_interview``), so there is one tool for both, and
the result always says whether an e-mail went out.

A coaching session or coaching role-play (SQL 511) is accepted too: the API answers
with each learner's signed coaching-portal link (``interview_url``) instead of a
candidate, on both paths, and sends no e-mail (``CoachingLinkCreated`` on
``/invite-users``). ``max_duration`` and ``expires_in`` shape that link.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any

import httpx2
from fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field

from upstream import build_api_client

logger = logging.getLogger("jobmojito_mcp.invitations")

#: One request at most; the admin dialog sends lists of this size too.
MAX_CANDIDATES = 50

INVITE_CANDIDATES_ANNOTATIONS = {
    "title": "Invite candidates to an interview or position",  # e-mail, or links with send_email=false
    "readOnlyHint": False,
    "destructiveHint": True,
    "idempotentHint": False,
    "openWorldHint": True,
}

INVITE_CANDIDATES_JUSTIFICATION = (
    "readOnlyHint=false / destructiveHint=true: e-mails an interview invitation to "
    "real people and uses the company's invitation budget, which cannot be undone; "
    "with send_email=false it creates or updates candidate records and mints personal "
    "interview links. openWorldHint=true: the e-mail leaves the platform."
)


class CandidateToInvite(BaseModel):
    email: Annotated[str, Field(description="The candidate's e-mail address; the invitation goes here.")]
    name: Annotated[str | None, Field(description="Display name, e.g. 'Jane Doe'.")] = None
    phone: Annotated[
        str | None,
        Field(description="Optional mobile number in international format (+421903123456) for SMS / WhatsApp notifications."),
    ] = None


def _coaching_limits(body: dict[str, Any], max_duration: int | None, expires_in: int | None) -> dict[str, Any]:
    """The optional coaching link fields; the API refuses them for an ordinary interview."""
    if max_duration is not None:
        body["max_duration"] = max_duration
    if expires_in is not None:
        body["expires_in"] = expires_in
    return body


def build_invite_body(
    interview_id: str,
    candidates: list[CandidateToInvite],
    *,
    message_from_recruiter: str | None = None,
    language: str | None = None,
    merchant_id: str | None = None,
    max_duration: int | None = None,
    expires_in: int | None = None,
) -> dict[str, Any]:
    """The /invite-users request the admin's Add candidates sends: candidate rows only."""
    users = []
    for c in candidates:
        row: dict[str, Any] = {"email": c.email.strip(), "type": "candidate", "interview_id": interview_id}
        if c.name and c.name.strip():
            row["name"] = c.name.strip()
        if c.phone and c.phone.strip():
            row["phone"] = c.phone.strip()
        users.append(row)
    body: dict[str, Any] = {
        # like the admin dialog: a candidate still waiting on an earlier invitation gets it again
        "force_invite": True,
        "users": users,
    }
    if message_from_recruiter and message_from_recruiter.strip():
        body["message_from_recruiter"] = message_from_recruiter.strip()
    if language:
        body["mojito_language_code"] = language
    if merchant_id:
        body["merchant_id"] = merchant_id
    return _coaching_limits(body, max_duration, expires_in)


def build_register_body(
    interview_id: str,
    candidates: list[CandidateToInvite],
    *,
    merchant_id: str | None = None,
    is_test: bool = False,
    max_duration: int | None = None,
    expires_in: int | None = None,
) -> dict[str, Any]:
    """The /job-interview-register-users request: personal links, no e-mail."""
    users = []
    for c in candidates:
        row: dict[str, Any] = {"email": c.email.strip()}
        if c.name and c.name.strip():
            row["name"] = c.name.strip()
        if c.phone and c.phone.strip():
            row["phone"] = c.phone.strip()
        users.append(row)
    body: dict[str, Any] = {"interview_id": interview_id, "users": users}
    if is_test:
        body["is_test"] = True
    if merchant_id:
        body["merchant_id"] = merchant_id
    return _coaching_limits(body, max_duration, expires_in)


#: SQL 404: a row whose e-mail or phone belongs to a confidential candidate the caller cannot open.
CONFIDENTIAL_RESULT = "Confidential"
#: SQL 511: an /invite-users row for a coaching session: the learner's link, no e-mail.
COACHING_LINK_RESULT = "CoachingLinkCreated"
COACHING_LINK_NOTE = (
    " 'CoachingLinkCreated' means the session is a coaching session or role-play: no e-mail was sent "
    "for that row and no candidate was created; give its interview_url (a signed link to the coaching "
    "portal) to the learner."
)

CONFIDENTIAL_NOTE = (
    " 'Confidential' means this person already exists as a confidential candidate you cannot open: nothing "
    "was created or sent. Tell the user who handles them (handled_by) and nothing more; there is nothing "
    "else to look up about them."
)


def _confidential_fields(row: dict[str, Any]) -> dict[str, Any]:
    """handled_by of a Confidential row, as [{type, name}] only; nothing for any other row."""
    if row.get("result") != CONFIDENTIAL_RESULT:
        return {}
    handled = row.get("handled_by")
    return {
        "handled_by": [
            {"type": h.get("type"), "name": h.get("name")}
            for h in (handled if isinstance(handled, list) else [])
            if isinstance(h, dict) and h.get("type") in ("person", "group") and isinstance(h.get("name"), str)
        ]
    }


def summarize_links(rows: Any) -> dict[str, Any]:
    """Per-candidate link plus counts, saying plainly that nothing was e-mailed."""
    results = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue
        results.append(
            {
                "email": r.get("email"),
                "result": r.get("result") or "Error: no result",
                "profile_interview_id": r.get("profile_interview_id"),
                "interview_url": r.get("interview_url"),
                **_confidential_fields(r),
            }
        )
    registered = [r for r in results if r["result"] == "ok"]
    confidential = [r for r in results if r["result"] == CONFIDENTIAL_RESULT]
    return {
        "email_sent": False,
        "registered": len(registered),
        "confidential": len(confidential),
        "failed": len(results) - len(registered) - len(confidential),
        "results": results,
        "note": (
            "No e-mail was sent. Give each interview_url to its candidate yourself; "
            "do not tell the user an invitation went out." + (CONFIDENTIAL_NOTE if confidential else "")
        ),
    }


def summarize_results(rows: Any) -> dict[str, Any]:
    """Per-candidate outcome plus counts, so the agent reports what really happened."""
    results = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue
        results.append(
            {
                "email": r.get("email"),
                "result": r.get("result") or "Error: no result",
                "profile_interview_id": r.get("profile_interview_id"),
                **({"interview_url": r.get("interview_url")} if r.get("result") == COACHING_LINK_RESULT else {}),
                **_confidential_fields(r),
            }
        )
    invited = [r for r in results if r["result"] == "Invited"]
    failed = [r for r in results if str(r["result"]).startswith("Error")]
    confidential = [r for r in results if r["result"] == CONFIDENTIAL_RESULT]
    coaching = [r for r in results if r["result"] == COACHING_LINK_RESULT]
    summary: dict[str, Any] = {
        # a coaching session sends no e-mail: only an 'Invited' row did
        "email_sent": bool(invited) or not coaching,
        "invited": len(invited),
        "failed": len(failed),
        "confidential": len(confidential),
        "other": len(results) - len(invited) - len(failed) - len(confidential) - len(coaching),
        "results": results,
        "note": (
            "'Invited' means the invitation e-mail was queued. Report any other result "
            "to the user as it is; do not say an e-mail was sent for those rows."
            + (CONFIDENTIAL_NOTE if confidential else "")
            + (COACHING_LINK_NOTE if coaching else "")
        ),
    }
    if coaching:
        summary["coaching_links"] = len(coaching)
    return summary


def register(mcp) -> None:
    """Register invite_candidates on the given FastMCP server."""

    @mcp.tool(annotations=INVITE_CANDIDATES_ANNOTATIONS, tags={"jobmojito", "jobmojito-api", "Interviews"})
    async def invite_candidates(
        interview_id: Annotated[
            str,
            Field(description="The interview or position: its `id` from list_interviews, or the interview_def_set_id create_interview returned."),
        ],
        candidates: Annotated[
            list[CandidateToInvite],
            Field(min_length=1, max_length=MAX_CANDIDATES, description="The people to invite."),
        ],
        message_from_recruiter: Annotated[
            str | None,
            Field(description="Optional personal note shown above the invitation in the e-mail."),
        ] = None,
        language: Annotated[
            str | None,
            Field(description="Language code for new candidates (e.g. 'en', 'sk'); defaults to English."),
        ] = None,
        merchant_id: Annotated[
            str | None,
            Field(description="Only for an account acting for a sub-merchant; omit for your own company."),
        ] = None,
        send_email: Annotated[
            bool,
            Field(
                description=(
                    "true (default): e-mail each candidate their invitation. false: send NOTHING; "
                    "register them and return each one's personal interview_url, shared outside this tool."
                )
            ),
        ] = True,
        is_test: Annotated[
            bool,
            Field(description="Only with send_email=false: test links for trying the interview yourself; they also work on a draft. Not for real candidates: their results are marked as tests."),
        ] = False,
        max_duration: Annotated[
            int | None,
            Field(ge=120, le=3600, description="Coaching session or role-play only: the longest session each link opens, in seconds (120-3600). Signed into the link."),
        ] = None,
        expires_in: Annotated[
            int | None,
            Field(ge=60, le=7776000, description="Coaching session or role-play only: seconds until each link stops working (60 s to 90 days; default 30 days)."),
        ] = None,
    ) -> dict:
        """[Interviews] Invite candidates to an interview or position: e-mails each one their invitation.

        The same invitation the admin console's Add candidates sends: creates or
        finds the candidate, uses the company's invitation budget, and queues the
        invitation e-mail (with the optional recruiter message). Each row comes
        back with its outcome; only 'Invited' means an e-mail was queued.

        With send_email=false NOTHING is e-mailed: each candidate is registered and
        their personal interview_url comes back; nothing is sent. The result's
        email_sent says which happened. send_email=false sends nothing now or later: no
        invitation, no reminders, no SMS or WhatsApp, and it does not use the invitation
        budget.

        A draft interview is not refused, but candidates can use their links only once
        it is active; activating it is a separate step (set_interview_state).
        is_test=true (with send_email=false) gives test links that also work on a draft,
        for trying the interview yourself; they are not for candidates, whose results
        would be marked as tests.

        For a coaching session or coaching role-play (the company's coaching portal must
        be on) each learner gets a signed link to the coaching portal instead, on either
        path, and nothing is e-mailed; max_duration and expires_in shape that link.
        """
        if send_email:
            path = "/invite-users"
            body = build_invite_body(
                interview_id,
                candidates,
                message_from_recruiter=message_from_recruiter,
                language=language,
                merchant_id=merchant_id,
                max_duration=max_duration,
                expires_in=expires_in,
            )
        else:
            path = "/job-interview-register-users"
            body = build_register_body(
                interview_id, candidates, merchant_id=merchant_id, is_test=is_test,
                max_duration=max_duration, expires_in=expires_in,
            )
        async with build_api_client() as client:
            try:
                resp = await client.post(path, json=body)
            except httpx2.HTTPError as exc:
                raise ToolError(f"Could not reach the JobMojito API: {exc}") from exc
        if resp.status_code >= 400:
            # the shape UpstreamErrorMiddleware turns into a cause + next step
            raise ToolError(f"HTTP error {resp.status_code}: {resp.reason_phrase} - {resp.text[:600]}")
        return summarize_results(resp.json()) if send_email else summarize_links(resp.json())

    logger.info("Candidate invitations registered (invite_candidates).")
