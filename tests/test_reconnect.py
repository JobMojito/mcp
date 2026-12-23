"""A client whose sign-in died must be told so at once, in the form it reacts to.

Whole server, real HTTP layer and real signature check (keys served locally): a dead token
gets a 401 on every method, no token still means open discovery, and ChatGPT gets the two
signals it needs (``_meta.securitySchemes`` and ``_meta["mcp/www_authenticate"]``).
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import time

import httpx2
import pytest
from test_token_forgery import MINE, _es256, _public_jwk, KID, REAL

URL = "https://mcp.example.com"
PRM = f"{URL}/.well-known/oauth-protected-resource/mcp"
INIT = {
    "protocolVersion": "2025-06-18",
    "capabilities": {},
    "clientInfo": {"name": "t", "version": "1"},
}


@contextlib.asynccontextmanager
async def _serve(monkeypatch, *, session_status=200, upstream_status=200, **settings_over):
    """The server production builds, on an ASGI transport, with Supabase and the API faked."""
    import server
    from session_verifier import SupabaseSessionVerifier, rejected_tokens

    rejected_tokens.clear()
    over = {
        "enable_auth": True,
        "enable_session_check": True,
        "supabase_project_url": "https://example.supabase.co",
        "base_url": URL,
        "posthog_api_key": None,
        **settings_over,
    }
    monkeypatch.setattr(server, "settings", dataclasses.replace(server.settings, **over))

    async def keys(self):
        return {"keys": [{**_public_jwk(REAL), "kid": KID, "alg": "ES256", "use": "sig"}]}

    # GET /auth/v1/user, the session check itself; a test may change the answer later.
    session = {"status": session_status, "checks": 0}

    def supabase(request):
        assert request.url.path == "/auth/v1/user"
        session["checks"] += 1
        return httpx2.Response(session["status"], json={})

    supabase_client = httpx2.AsyncClient(transport=httpx2.MockTransport(supabase))
    monkeypatch.setattr(SupabaseSessionVerifier, "_fetch_jwks", keys)
    monkeypatch.setattr(SupabaseSessionVerifier, "_ensure_client", lambda self: supabase_client)

    api_calls: list[str] = []

    def api(request):
        api_calls.append(request.url.path)
        return httpx2.Response(upstream_status, json={"error": "nope"})

    monkeypatch.setattr(
        server,
        "build_api_client",
        lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(api), base_url="https://api.example.com"),
    )
    app = server.build_server().http_app(path="/mcp", stateless_http=True, json_response=True)
    async with app.router.lifespan_context(app):
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=URL) as client:

            async def rpc(method, params=None, token=None, http="POST"):
                headers = {"accept": "application/json, text/event-stream"}
                if token:
                    headers["authorization"] = f"Bearer {token}"
                body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
                return await client.request(http, "/mcp", headers=headers, json=body if http == "POST" else None)

            rpc.api_calls = api_calls
            rpc.session = session
            yield rpc
    rejected_tokens.clear()


def _token(key=REAL, **over) -> str:
    return _es256(
        {
            "sub": "u",
            "role": "authenticated",
            "aud": "authenticated",
            "iss": "https://example.supabase.co/auth/v1",
            "exp": int(time.time()) + 600,
            **over,
        },
        key,
    )


def _expired() -> str:
    return _token(exp=int(time.time()) - 60)


def _assert_challenge(response):
    assert response.status_code == 401, response.text
    challenge = response.headers["www-authenticate"]
    assert challenge.startswith("Bearer ")
    assert 'error="invalid_token"' in challenge
    assert f'resource_metadata="{PRM}"' in challenge
    assert challenge.count("scope=") == 1 and "offline_access" in challenge
    # Says "refresh", never "clear your tokens and register again".
    assert "Refresh the token" in challenge
    assert "register" not in response.text.lower()


DISCOVERY = [
    ("initialize", INIT),
    ("tools/list", {}),
    ("ping", {}),
    ("resources/read", {"uri": "ui://prefab/tool/x/renderer.html"}),
    ("tools/call", {"name": "get_tool_reference", "arguments": {"tools": ["list_avatars"]}}),
    ("tools/call", {"name": "list_avatars", "arguments": {}}),
]


@pytest.mark.asyncio
async def test_an_expired_token_gets_a_401_on_every_method(monkeypatch):
    """The reported bug: 200 on connect, then 401 on the first tool call."""
    async with _serve(monkeypatch) as rpc:
        for method, params in DISCOVERY:
            _assert_challenge(await rpc(method, params, _expired()))
        _assert_challenge(await rpc("", token=_expired(), http="GET"))
        assert not rpc.api_calls


@pytest.mark.asyncio
async def test_a_forged_or_signed_out_token_gets_a_401_on_connect(monkeypatch):
    async with _serve(monkeypatch) as rpc:
        _assert_challenge(await rpc("initialize", INIT, _token(MINE)))
        _assert_challenge(await rpc("initialize", INIT, "not-a-jwt"))
    async with _serve(monkeypatch, session_status=403) as rpc:
        _assert_challenge(await rpc("initialize", INIT, _token()))


@pytest.mark.asyncio
async def test_a_dead_token_gets_a_401_with_lazy_auth_off_too(monkeypatch):
    async with _serve(monkeypatch, enable_lazy_auth=False) as rpc:
        _assert_challenge(await rpc("initialize", INIT, _expired()))
        assert (await rpc("initialize", INIT)).status_code == 401


@pytest.mark.asyncio
async def test_no_token_still_means_open_discovery(monkeypatch):
    """Directory crawlers send no token and must keep seeing the tools."""
    async with _serve(monkeypatch) as rpc:
        assert (await rpc("initialize", INIT)).status_code == 200
        listed = await rpc("tools/list")
        assert listed.status_code == 200 and len(listed.json()["result"]["tools"]) > 50
        refused = await rpc("tools/call", {"name": "list_avatars", "arguments": {}})
        assert refused.status_code == 401
        assert "resource_metadata=" in refused.headers["www-authenticate"]
        # Nothing was sent, so nothing is invalid: the client starts a sign-in.
        assert "invalid_token" not in refused.headers["www-authenticate"]


@pytest.mark.asyncio
async def test_a_good_token_connects_and_calls(monkeypatch):
    async with _serve(monkeypatch) as rpc:
        token = _token()
        assert (await rpc("initialize", INIT, token)).status_code == 200
        assert (await rpc("tools/list", token=token)).status_code == 200
        called = await rpc("tools/call", {"name": "list_avatars", "arguments": {}}, token)
        assert called.status_code == 200 and rpc.api_calls


@pytest.mark.asyncio
async def test_every_tool_declares_its_sign_in(monkeypatch):
    async with _serve(monkeypatch) as rpc:
        tools = (await rpc("tools/list")).json()["result"]["tools"]
        again = (await rpc("tools/list")).json()["result"]["tools"]
    oauth = {"type": "oauth2", "scopes": ["openid", "email", "offline_access"]}
    for tool in tools:
        expected = [{"type": "noauth"}, oauth] if tool["name"] == "get_tool_reference" else [oauth]
        assert tool["_meta"]["securitySchemes"] == expected, tool["name"]
    assert tools == again, "listing twice must not change the definitions"
    # What was in _meta before is still there.
    assert next(t for t in tools if t["name"] == "list_avatars")["_meta"]["jobmojito"]


@pytest.mark.asyncio
async def test_an_api_401_carries_the_sign_in_challenge_then_a_real_401(monkeypatch):
    async with _serve(monkeypatch, upstream_status=401) as rpc:
        token = _token()
        call = ("tools/call", {"name": "list_avatars", "arguments": {}}, token)
        first = await rpc(*call)
        result = first.json()["result"]
        assert first.status_code == 200 and result["isError"] is True
        assert "Retry this exact call once" in result["content"][0]["text"]
        (challenge,) = result["_meta"]["mcp/www_authenticate"]
        assert 'error="invalid_token"' in challenge and "error_description=" in challenge
        assert f'resource_metadata="{PRM}"' in challenge and "offline_access" in challenge
        assert token not in json.dumps(result)

        # The session is gone at Supabase as well: the retry gets the real 401, although
        # the session was seen alive seconds ago and is still cached as such.
        rpc.session["status"] = 403
        api_calls = len(rpc.api_calls)
        _assert_challenge(await rpc(*call))
        assert len(rpc.api_calls) == api_calls


@pytest.mark.asyncio
async def test_an_api_401_on_a_live_session_does_not_lock_the_user_out(monkeypatch):
    """Supabase still vouches for the session: signing in again would change nothing."""
    async with _serve(monkeypatch, upstream_status=401) as rpc:
        token = _token()
        call = ("tools/call", {"name": "list_avatars", "arguments": {}}, token)
        assert (await rpc(*call)).status_code == 200
        assert (await rpc(*call)).status_code == 200
        assert rpc.session["checks"] == 2, "the second call must ask Supabase again"


@pytest.mark.asyncio
async def test_a_permission_error_never_asks_to_sign_in(monkeypatch):
    async with _serve(monkeypatch, upstream_status=403) as rpc:
        result = (await rpc("tools/call", {"name": "list_avatars", "arguments": {}}, _token())).json()["result"]
    assert result["isError"] is True
    assert "mcp/www_authenticate" not in (result.get("_meta") or {})
