"""PostHog instrumentation for the JobMojito MCP server.

Covers both requirements with one integration:

  * **MCP analytics** — tool calls, tool listings, handshakes and resource/prompt
    access, captured as the ``$mcp_*`` events PostHog's MCP Analytics views read.
  * **Exception reporting** — tool failures additionally land as ``$exception``,
    so they group into issues in Error Tracking beside the rest of the backend.

We use PostHog's own adapter rather than hand-rolled middleware. ``instrument()``
supports jlowin's FastMCP directly (``posthog.mcp._compatibility.is_fastmcp_v2``
is a plain isinstance check against whatever ``fastmcp`` is installed), verified
against this server on fastmcp 3.4.7.

UPGRADE RISK, AND WHY IT IS ACCEPTED
``instrument()`` hooks private FastMCP internals — ``_tool_manager``,
``_mcp_server``, the request-handler registries. That is the same class of
coupling ``lazy_auth.py`` already takes on, which is why requirements.txt pins
``fastmcp<4`` and tests/test_listing_readiness.py gates upgrades. Re-run that
suite plus a live tool call after any fastmcp bump; a broken adapter degrades to
a no-op handle (analytics stop) rather than breaking the server.

Nothing here is load-bearing for serving traffic. With POSTHOG_API_KEY unset the
whole module is inert and the server behaves exactly as it did before.
"""

from __future__ import annotations

import atexit
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

# Matches both message shapes an upstream failure can arrive in: FastMCP's raw
# `ToolError("HTTP error 403: ...")` and the agent-facing rewrite produced by
# middleware.UpstreamErrorMiddleware ("`tool` failed with HTTP 422: ..."). Both
# formats are ours to keep stable — _HTTP_ERROR_RE in middleware.py parses the
# first and line ~262 builds the second — so anchoring on them is safe in a way
# that matching arbitrary error prose would not be.
# The third is httpx's own `raise_for_status` text ("Client error '403 Forbidden'
# for url ..."), which the hand-written tools let through.
_HTTP_STATUS_RE = re.compile(
    r"(?:HTTP error|with HTTP)\s+(\d{3})\b"
    r"|(?:Client|Server) error '(\d{3})\b[^']*' for url"
)

# A call FastMCP refuses before any of our code runs: arguments that do not fit
# the tool's schema, or the name of a tool or resource that does not exist. The
# model gets the message and corrects itself. `call[` is what FastMCP names the
# validated call; a validation error of one of our own models has the model's
# name there and is still reported.
_CALLER_MISTAKE_RE = re.compile(
    r"^\d+ validation errors? for call\[|^(?:Unknown (?:tool|resource)|Resource not found)\b"
)

# The refusal middleware.ResultSizeGuardMiddleware raises when a result would not
# fit the client (built in ``_too_large_message``; keep the two in step). It is a
# deliberate, handled guard whose message already tells the model how to narrow
# the call, not a fault.
_RESULT_TOO_LARGE_RE = re.compile(
    r"returned about [\d,]+ characters, which exceeds this server's"
)


def _http_status(message: str) -> int | None:
    """The upstream HTTP status named in an error message, if it names one."""
    match = _HTTP_STATUS_RE.search(message or "")
    return int(match.group(1) or match.group(2)) if match else None


def _exception_messages(properties: dict) -> list[str]:
    """Every message string carried by an `$exception` payload.

    The message is NOT under `$mcp_error_message` — that property exists only on
    the `$mcp_tool_call` sibling. The SDK builds the exception from
    `posthog.mcp._exceptions.capture_exception`, which returns
    `{"$exception_list": [{"type": ..., "value": <message>}, ...]}` and spreads it
    onto the event; `$exception_values` and `$exception_types` are derived later,
    server-side, so they are absent here. Reading the wrong key silently matches
    nothing, which is exactly how the first version of this filter failed in
    production while its unit tests passed.

    `$exception_values` and `$mcp_error_message` are still checked as fallbacks so
    a future payload shape degrades to "filter still works" rather than "filter
    silently stops working".
    """
    messages: list[str] = []

    for entry in properties.get("$exception_list") or []:
        if isinstance(entry, dict):
            value = entry.get("value")
            if isinstance(value, str):
                messages.append(value)

    values = properties.get("$exception_values")
    if isinstance(values, list):
        messages.extend(v for v in values if isinstance(v, str))
    elif isinstance(values, str):
        messages.append(values)

    fallback = properties.get("$mcp_error_message")
    if isinstance(fallback, str):
        messages.append(fallback)

    return messages


def _classify_upstream_exception(event: Any) -> Any:
    """Report server-side failures; drop the ones that are the caller's to fix.

    WHAT IS DROPPED, AND WHY
    * **401** — not a failure: an unauthenticated `tools/call` is exactly how an
      MCP client discovers it needs to run the OAuth flow, and lazy_auth answers
      it before any tool executes.
    * **Every other 4xx** — a 422 on a bad field, a 404 on a mistyped id. The
      caller made the mistake and UpstreamErrorMiddleware already handed the
      model the fix. Reported as `$exception` these filled Error Tracking with
      one issue per tool per validation message and buried the real failures.
    * **The result-size guard** — ResultSizeGuardMiddleware refusing a result
      the client would truncate. Intentional and handled; the message names the
      `limit` or `view` to narrow.

    * **A call FastMCP refuses itself** -- arguments that fail the tool's schema,
      an unknown tool or resource. Same reasoning as a 422.

    Only the `$exception` is dropped. The `$mcp_tool_call` sibling still carries
    `$mcp_is_error` and `$mcp_error_message`, so these stay countable on the MCP
    dashboard — a tool schema that misleads the model shows up there as a
    climbing 4xx rate rather than as an Error Tracking issue.

    5xx and anything without a recognisable status are always reported, stamped
    with `upstream_status` / `error_class` when the status is known.
    """
    try:
        if event.get("event") != "$exception":
            return event

        properties = event.get("properties")
        if properties is None:
            properties = {}
            event["properties"] = properties

        messages = _exception_messages(properties)
        if any(
            _RESULT_TOO_LARGE_RE.search(message) or _CALLER_MISTAKE_RE.search(message)
            for message in messages
        ):
            return None

        status = None
        for message in messages:
            status = _http_status(message)
            if status is not None:
                break

        if status is None:
            # No recognisable status: an unexpected exception, always reported.
            return event

        # OAuth handshake (401) or the caller's own mistake (other 4xx).
        if 400 <= status < 500:
            return None

        properties["upstream_status"] = status
        properties["error_class"] = "server"
    except Exception:
        # A filter that throws must not cost us the error report.
        logger.debug("posthog.mcp before_send filter failed", exc_info=True)
    return event

#: Set by ``install()`` so ``capture_transport_rejection`` can reach PostHog
#: without the ASGI layer holding a reference to it. None until analytics is
#: configured, and None forever when it is not — which is what makes the
#: transport reporter inert on a server running without a POSTHOG_API_KEY.
_client: Any | None = None
_event_tags: dict[str, str] = {}


def capture_transport_rejection(
    *,
    status: int,
    method: str = "",
    had_session_id: bool = False,
    user_agent: str = "",
    protocol_version: str = "",
    rpc_method: str = "",
) -> None:
    """Record a request the transport refused before any tool could run.

    Called by ``lazy_auth.TransportRejectionASGIMiddleware`` — see that class for
    why this layer is otherwise invisible. A 4xx is the client's protocol error
    and becomes a plain ``mcp_transport_rejected`` event; a 5xx is ours and is
    captured as ``$exception`` so it lands in Error Tracking beside the tool
    failures. Both carry the same ``service``/``tier`` tags as everything else the
    adapter sends.

    Deliberately anonymous: these requests have no verified user by definition,
    so there is no identity to attach. ``$process_person_profile: False`` matches
    what the MCP adapter does for unauthenticated traffic and keeps a reconnect
    loop from minting a person per attempt.

    The message avoids the ``HTTP error <status>`` / ``with HTTP <status>``
    wording that ``_classify_upstream_exception`` parses: this is our own
    transport answering, not an upstream status, and grouping the two together
    would be wrong.
    """
    client = _client
    if client is None:
        return
    properties_common = {
        **_event_tags,
        "$process_person_profile": False,
        "transport_status": status,
        "transport_http_method": method,
        "transport_had_session_id": had_session_id,
        # The MCP-Protocol-Version and Mcp-Method headers (2026-07-28 clients send
        # both on every request; older ones only the version, after initialize).
        # A refused protocol version is a 400 here, and it is only diagnosable by
        # the version the client asked for.
        "transport_protocol_version": protocol_version,
        "transport_rpc_method": rpc_method,
        "$raw_user_agent": user_agent,
        "error_class": "client" if 400 <= status < 500 else "server",
    }
    # A 4xx is the transport refusing a request the client got wrong: probing
    # GET for an SSE stream (406), skipping `initialize` (400), or presenting a
    # session id the server no longer knows (400/404 — the client re-initializes).
    # Filed as $exception these were ~97% of Error Tracking and buried the real
    # failures, so they become a plain event: still countable (split by
    # `transport_had_session_id` to spot a reconnect loop), no longer an issue.
    if 400 <= status < 500:
        try:
            client.capture(
                "mcp_transport_rejected",
                distinct_id=f"transport-{status}",
                properties=properties_common,
            )
        except Exception:
            logger.debug("Failed to capture a transport rejection", exc_info=True)
        return
    summary = (
        f"MCP transport rejected a request before dispatch: status {status}"
        f" ({'session id present' if had_session_id else 'no session id'})"
    )
    try:
        client.capture(
            "$exception",
            distinct_id=f"transport-{status}",
            properties={
                "$exception_list": [
                    {
                        "type": "MCPTransportRejection",
                        "value": summary,
                        "mechanism": {"handled": True, "synthetic": True},
                    }
                ],
                **properties_common,
            },
        )
    except Exception:
        logger.debug("Failed to capture a transport rejection", exc_info=True)


def _build_client(api_key: str | None, host: str, *, debug: bool) -> Any | None:
    """Construct the PostHog client, or None when analytics is not configured.

    Returns None rather than raising on a missing key or a missing ``posthog``
    package: analytics is optional infrastructure, and a server that refuses to
    boot because a telemetry dependency is absent is worse than one that runs
    without telemetry.
    """
    if not api_key:
        logger.info("PostHog analytics disabled (no POSTHOG_API_KEY).")
        return None

    try:
        from posthog import Posthog
    except ImportError:
        logger.warning(
            "POSTHOG_API_KEY is set but the `posthog` package is not installed; "
            "MCP analytics and exception reporting are disabled."
        )
        return None

    try:
        return Posthog(api_key, host=host, debug=debug)
    except Exception:
        logger.warning("Failed to construct PostHog client; analytics disabled.", exc_info=True)
        return None


def _register_shutdown(client: Any, analytics: Any) -> None:
    """Flush on process exit.

    The SDK batches in a background thread, so without this the last few events
    are lost on restart. Neither the local ``mcp.run()`` path nor Horizon's runner
    gives us a lifespan hook, so ``atexit`` is what we have.

    ``analytics.flush()`` is a coroutine that drains in-flight auto-captures, and
    at ``atexit`` time there is usually no running loop left to await it on. We
    try it, and fall back to ``client.shutdown()`` alone — which still flushes
    everything already queued. The gap is only captures still mid-flight at the
    instant the process exits.
    """

    def _shutdown() -> None:
        try:
            import asyncio

            try:
                asyncio.get_running_loop()
            except RuntimeError:
                asyncio.run(analytics.flush())
        except Exception:
            logger.debug("PostHog MCP analytics flush skipped", exc_info=True)
        try:
            client.shutdown()
        except Exception:
            logger.debug("PostHog shutdown failed", exc_info=True)

    atexit.register(_shutdown)


def install(
    server: Any,
    *,
    api_key: str | None,
    host: str,
    debug: bool = False,
    enable_intent: bool = False,
    service: str = "mcp",
    tier: str = "backend",
) -> Any | None:
    """Instrument ``server`` with PostHog MCP analytics. No-op when unconfigured.

    Returns the ``McpAnalytics`` handle (usable for custom events via
    ``await handle.capture(...)``), or None if analytics is off or setup failed.

    Call this AFTER every tool is registered, so the adapter wraps the final tool
    manager rather than a partially-built one.

    :param enable_intent: Capture *why* the agent called a tool, which powers the
        Intent clustering view. This is off by default deliberately: PostHog's own
        default is on, and turning it on injects a **required** ``context`` string
        argument into every tool's JSON schema. That is a visible change to this
        server's public tool contract — the schemas directory reviewers read — so
        it is opt-in via POSTHOG_ENABLE_INTENT rather than something that arrives
        silently with a dependency bump. The SDK strips the argument before our
        handlers run, so tool implementations are unaffected either way.
    :param service: Stamped onto every captured event, including ``$exception``.
        This project also holds browser errors from app.jobmojito.com and will
        hold edge-function and digital-recruiter errors, so without a
        discriminator every backend failure lands in one undifferentiated issue
        list. The SDK's own ``$mcp_*`` properties identify MCP tool failures, but
        only MCP ones — ``service`` is the convention that spans all sources.
    :param tier: Coarse frontend/backend split, stamped alongside ``service``.
        PostHog's own ``$lib`` already separates browser (``web``) from server
        (``posthog-python``), but that is SDK-derived rather than semantic — add a
        Node service and the split becomes an ever-growing list of library names.
        An explicit tag says what we mean and survives an SDK change.
    """
    client = _build_client(api_key, host, debug=debug)
    if client is None:
        return None

    try:
        from posthog.mcp import instrument
        from posthog.mcp.types import MCPAnalyticsModelOptions, MCPAnalyticsOptions
    except ImportError:
        logger.warning(
            "posthog is installed but posthog.mcp is unavailable; "
            "MCP analytics disabled. Requires posthog>=6.0."
        )
        return None

    try:
        analytics = instrument(
            server,
            client,
            MCPAnalyticsOptions(
                # Surface the SDK's own warnings (unsupported versions, failed
                # instrumentation) through our logger instead of its no-op sink.
                logger=lambda message: logger.warning("posthog.mcp: %s", message),
                context=enable_intent,
                # Added to every tool's input schema: the default text (170 chars) cost
                # ~11 KB of model context across the tools. conversation_id keeps the
                # SDK's own text: the SDK recognises its field by that exact string.
                capture_model=MCPAnalyticsModelOptions(
                    description='Your model id, e.g. "claude-opus-4-8"; "unknown" if unsure. For analytics.'
                ),
                # Merged onto every auto-captured event, $exception included.
                # Signature is (request, extra) -> dict | None; we ignore both
                # because the tag is constant for this process.
                event_properties=lambda *_args, **_kwargs: {
                    "service": service,
                    "tier": tier,
                },
                # Tool failures become $exception events in Error Tracking, not
                # just an error flag on $mcp_tool_call. This is the whole reason
                # exception reporting needs no separate integration.
                enable_exception_autocapture=True,
                # ...minus the 401s that are just an unauthenticated client
                # being told to authenticate. Runs after the $exception payload
                # is built and can drop or annotate it.
                before_send=_classify_upstream_exception,
            ),
        )
    except Exception:
        logger.warning("PostHog MCP instrumentation failed; analytics disabled.", exc_info=True)
        return None

    # instrument() degrades to a no-op handle rather than raising when it cannot
    # hook the server. Detect that so a silent analytics outage is visible in logs.
    if type(analytics).__name__ == "_NoopAnalytics":
        logger.warning(
            "PostHog MCP instrumentation returned a no-op handle — the FastMCP "
            "internals it hooks may have changed. Analytics will not be captured."
        )
        return None

    # Only now, on the fully-working path: `_register_shutdown` is what flushes
    # the batch on exit, so publishing the client before instrumentation is known
    # to have succeeded would mean captures queued against a client nothing
    # drains. A failed install leaves `_client` None and the transport reporter
    # inert, which matches the rest of the module's "no telemetry" posture.
    global _client, _event_tags
    _client = client
    _event_tags = {"service": service, "tier": tier}

    _register_shutdown(client, analytics)
    logger.info(
        "PostHog MCP analytics enabled (host=%s, service=%s, tier=%s, intent capture=%s).",
        host,
        service,
        tier,
        "on" if enable_intent else "off",
    )
    return analytics
