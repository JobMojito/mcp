"""get_coaching_balance and the coaching links of invite_candidates (SQL 511).

Run with:  ENABLE_AUTH=false pytest -q tests/test_coaching_balance.py
"""

from __future__ import annotations

import json
import os

import httpx2
import pytest
from fastmcp.exceptions import ToolError, ValidationError

os.environ.setdefault("ENABLE_AUTH", "false")
os.environ.setdefault("JOBMOJITO_OPENAPI_URL", "http://127.0.0.1:1/unreachable")
os.environ.setdefault("FEATUREBASE_API_KEY", "")
os.environ.setdefault("DEVELOPER_DOCS_MCP_URL", "")
os.environ.setdefault("DEVELOPER_DOCS_MCP_CLIENT_ID", "")
os.environ.setdefault("DEVELOPER_DOCS_MCP_CLIENT_SECRET", "")

COACHING = "de300000-0000-0000-0001-000000000011"
LEDGER = [
    {"id": 9, "created_at": "2026-12-20T09:15:00Z", "kind": "refund", "seconds": 412, "balance_after": 54000, "interview_result_id": "r1", "note": None},
    {"id": 8, "created_at": "2026-12-20T09:00:00Z", "kind": "hold", "seconds": -1200, "balance_after": 53588, "interview_result_id": "r1", "note": None},
    "not a row",
]


def _client(monkeypatch, module, answer, seen: dict, status: int = 200):
    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["path"] = request.url.path
        seen["params"] = dict(request.url.params)
        seen["body"] = json.loads(request.content) if request.content else None
        return httpx2.Response(status, json=answer)

    monkeypatch.setattr(module, "build_api_client", lambda: httpx2.AsyncClient(base_url="https://api.test/functions/v1", transport=httpx2.MockTransport(handler)))


async def _tools():
    import server

    return {t.name: t for t in await server.mcp.list_tools()}


def test_learner_billing_has_no_company_minutes():
    from coaching_balance import summarize_balance

    out = summarize_balance({"merchant_id": "m1", "coaching_billing": "learner", "coaching_seconds": 0})
    assert out["coaching_billing"] == "learner" and "coaching_seconds" not in out
    assert "own coaching minutes" in out["note"]
    # an older API without the field is learner billing
    assert summarize_balance({"merchant_id": "m1"})["coaching_billing"] == "learner"


def test_company_pool_balance_minutes_start_rule_and_changes():
    from coaching_balance import summarize_balance

    out = summarize_balance({"merchant_id": "m1", "coaching_billing": "company_pool", "coaching_seconds": 54000, "coaching_seconds_limit": 90000, "coaching_ledger": LEDGER, "credits_interview_extra": 5})
    assert (out["coaching_seconds"], out["coaching_minutes"], out["coaching_seconds_last_grant_balance"], out["can_start_sessions"]) == (54000, 900.0, 90000, True)
    assert [c["kind"] for c in out["recent_changes"]] == ["refund", "hold"]
    assert set(out["recent_changes"][0]) == {"created_at", "kind", "seconds", "balance_after", "interview_result_id", "note"}
    assert "credits_interview_extra" not in out
    low = summarize_balance({"coaching_billing": "company_pool", "coaching_seconds": 119, "coaching_ledger": None})
    assert (low["can_start_sessions"], low["coaching_minutes"], low["recent_changes"]) == (False, 2.0, [])
    unknown = summarize_balance({"coaching_billing": "company_pool", "coaching_seconds": None})
    assert (unknown["can_start_sessions"], unknown["coaching_minutes"]) == (False, None)
    assert summarize_balance({"coaching_billing": "company_pool", "coaching_seconds": True})["coaching_minutes"] is None


def test_no_status_is_a_tool_error():
    from coaching_balance import summarize_balance

    with pytest.raises(ToolError):
        summarize_balance(None)


@pytest.mark.asyncio
async def test_tool_is_read_only_and_reads_merchant_status(monkeypatch):
    import coaching_balance
    import server

    tool = (await _tools())["get_coaching_balance"]
    annotations = tool.annotations.model_dump(exclude_none=True, by_alias=True)
    assert annotations["readOnlyHint"] is True and annotations["destructiveHint"] is False
    seen: dict = {}
    _client(monkeypatch, coaching_balance, {"merchant_id": "m2", "coaching_billing": "company_pool", "coaching_seconds": 600, "coaching_ledger": []}, seen)
    result = await server.mcp.call_tool("get_coaching_balance", {"merchant_id": "m2"})
    assert seen["path"].endswith("/merchant-status") and seen["params"] == {"merchant_id": "m2"}
    assert result.structured_content["coaching_minutes"] == 10.0
    await server.mcp.call_tool("get_coaching_balance", {})
    assert seen["params"] == {}


@pytest.mark.asyncio
async def test_tool_errors(monkeypatch):
    import coaching_balance
    import server

    _client(monkeypatch, coaching_balance, {"error": "Hiring managers cannot"}, {}, status=403)
    with pytest.raises(ToolError, match="HTTP 403"):
        await server.mcp.call_tool("get_coaching_balance", {})

    def broken():
        def handler(request):
            raise httpx2.ConnectError("down")
        return httpx2.AsyncClient(base_url="https://api.test/functions/v1", transport=httpx2.MockTransport(handler))

    monkeypatch.setattr(coaching_balance, "build_api_client", broken)
    with pytest.raises(ToolError, match="Could not reach"):
        await server.mcp.call_tool("get_coaching_balance", {})


def test_justification_is_listed():
    import naming

    assert "readOnlyHint=true" in naming.annotation_justifications()["get_coaching_balance"]


# ---- invite_candidates for a coaching session ------------------------------------------------


def test_bodies_carry_the_coaching_link_fields_only_when_given():
    from invitations import CandidateToInvite, build_invite_body, build_register_body

    people = [CandidateToInvite(email="ana@example.org")]
    assert "max_duration" not in build_invite_body(COACHING, people) and "expires_in" not in build_register_body(COACHING, people)
    assert build_invite_body(COACHING, people, max_duration=900, expires_in=3600)["max_duration"] == 900
    body = build_register_body(COACHING, people, max_duration=900, expires_in=3600)
    assert (body["max_duration"], body["expires_in"]) == (900, 3600)


def test_coaching_rows_report_their_link_and_no_email():
    from invitations import summarize_results

    out = summarize_results([
        {"email": "a@example.org", "result": "CoachingLinkCreated", "interview_url": "https://coach.test/embed?x", "profile_interview_id": None},
        {"email": "b@example.org", "result": "Error: The coaching portal of this company is off."},
    ])
    assert (out["email_sent"], out["invited"], out["coaching_links"], out["failed"], out["other"]) == (False, 0, 1, 1, 0)
    assert out["results"][0]["interview_url"] == "https://coach.test/embed?x"
    assert "interview_url" not in out["results"][1]
    assert "CoachingLinkCreated" in out["note"]
    # an ordinary invitation is unchanged
    plain = summarize_results([{"email": "c@example.org", "result": "Invited"}])
    assert plain["email_sent"] is True and "coaching_links" not in plain and "CoachingLinkCreated" not in plain["note"]


@pytest.mark.parametrize(("send_email", "path", "answer"), [
    (True, "/invite-users", [{"email": "a@example.org", "result": "CoachingLinkCreated", "interview_url": "https://coach.test/embed?x"}]),
    (False, "/job-interview-register-users", [{"email": "a@example.org", "result": "ok", "interview_url": "https://coach.test/embed?x"}]),
])
@pytest.mark.asyncio
async def test_invite_candidates_passes_the_link_fields(monkeypatch, send_email, path, answer):
    import invitations
    import server

    seen: dict = {}
    _client(monkeypatch, invitations, answer, seen)
    result = await server.mcp.call_tool("invite_candidates", {
        "interview_id": COACHING, "candidates": [{"email": "a@example.org"}], "send_email": send_email, "max_duration": 600, "expires_in": 86400,
    })
    assert seen["path"].endswith(path)
    assert (seen["body"]["max_duration"], seen["body"]["expires_in"]) == (600, 86400)
    data = result.structured_content
    assert data["email_sent"] is False and data["results"][0]["interview_url"] == "https://coach.test/embed?x"


@pytest.mark.parametrize("arguments", [{"max_duration": 119}, {"max_duration": 3601}, {"expires_in": 59}, {"expires_in": 7776001}])
@pytest.mark.asyncio
async def test_link_fields_out_of_range_never_reach_the_api(monkeypatch, arguments):
    import invitations
    import server

    seen: dict = {}
    _client(monkeypatch, invitations, [], seen)
    with pytest.raises(ValidationError):
        await server.mcp.call_tool("invite_candidates", {"interview_id": COACHING, "candidates": [{"email": "a@example.org"}], **arguments})
    assert seen == {}


@pytest.mark.asyncio
async def test_hints_say_who_pays_for_coaching():
    tools = await _tools()
    assert "get_coaching_balance" in tools["create_persona"].description
    assert "coaching portal" in tools["generate_interview_url"].description
    assert "max_duration" in tools["generate_interview_url"].parameters["properties"]
    assert "coaching" in tools["invite_candidates"].description
