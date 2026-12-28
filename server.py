"""JobMojito MCP server (FastMCP).

Entrypoint object: ``mcp`` — point Prefect Horizon at ``server.py:mcp``.

What this server exposes:
  * API tools auto-generated from the live JobMojito OpenAPI spec (interviews,
    candidates, knowledge base, analytics), with curated names, titles and MCP
    annotations.
  * 2 documentation tools that read developer + help docs live (single-source).
  * A merchant picker (``jobmojito_configuration``) and its text fallback.
  * Unauthenticated operational routes (health probe, directory verification).

End-user auth uses Supabase OAuth (FastMCP SupabaseProvider). The authenticated
user's Supabase JWT is forwarded to the JobMojito API on every tool call, so
every action runs with that user's own permissions.

Capability discovery (``initialize`` / ``tools/list``) is servable without a
token — see ``lazy_auth.py`` for why and how. Every tool call still requires a
verified token.
"""

from __future__ import annotations

import copy
import logging
import os
import re

from fastmcp import FastMCP
from mcp.types import Icon, ToolAnnotations

try:  # FastMCP 3.x location
    from fastmcp.server.providers.openapi import MCPType, OpenAPITool, RouteMap
except ImportError:  # FastMCP 2.x fallback
    from fastmcp.server.openapi import MCPType, OpenAPITool, RouteMap

import coaching_balance
import docs_tools
import invitations
import media_upload
import merchants
import tool_reference
import wellknown
from config import settings
from naming import (
    IGNORED_OPERATIONS,
    IGNORED_PATHS,
    curated_defaults,
    fallback_meta,
    json_string_tool_args,
    withheld_tool_values,
    meta_for,
    read_only_tool_names,
    response_view_rules,
)
from null_body_args import NullArgs
from openapi_loader import load_openapi_spec, tool_argument_names
from upstream import build_api_client

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("jobmojito_mcp")

#: Kept in sync with ``pyproject.toml`` and ``server.json``. Directories treat the
#: version as the release identity, so bump all three together.
SERVER_VERSION = "2.7.0"

#: <=100 characters — the hard cap on ``description`` in the official MCP Registry
#: server.json schema, and the tightest length constraint of any listing surface.
#:
#: Names all three products the server exposes. Registry versions are immutable,
#: so a wording change here can only ship with a version bump — which is what
#: 1.2.1 is for. Do not describe this as a hiring-only tool: ``create_persona``
#: builds a recruiter-side simulated persona *or* a self-serve coaching persona
#: depending on ``portal``, and the catalogue tools are coaching-only.
SHORT_DESCRIPTION = (
    "Run AI interviews, simulated personas and coaching sessions on JobMojito."
)

#: Metadata for tools that aren't generated from the OpenAPI spec and therefore
#: don't flow through ``naming.TOOL_META``. Anything omitted here is treated as
#: state-changing (see ``ToolMetadataBackfillMiddleware``) — safe by default.
TOOL_METADATA_OVERRIDES: dict[str, dict] = {
    "jobmojito_configuration": {
        "title": "Choose a JobMojito merchant",
        "readOnlyHint": True,
        "openWorldHint": False,
    },
    "list_my_merchants": {
        "title": "List merchants you can act as",
        "readOnlyHint": True,
        "openWorldHint": False,
    },
    "search_merchants": {
        "title": "Search sub-merchants",
        "readOnlyHint": True,
        "openWorldHint": False,
    },
    "get_tool_reference": {
        "title": "Get a tool's full reference",
        "readOnlyHint": True,
        "openWorldHint": False,
    },
}

INSTRUCTIONS = """\
JobMojito MCP server — run AI-led conversational sessions on the JobMojito
platform, plus search the documentation. Every action runs as the signed-in user,
so results respect that user's own permissions.

THREE PRODUCTS, and they are easy to confuse:
• Interviews — a scored Q&A. `create_interview` (questions generated from a job
  description, or your own list in `questions`).
• Simulated personas — a scored free-form role-play used to assess or screen.
  `create_persona` with `portal="interview"`. Invited, billed and listed exactly
  like an interview.
• Coaching — the same role-play engine for practice. `create_persona` with
  `portal="coaching"` (THE DEFAULT when omitted): the learner starts it from the
  catalogue or an invitation link, it is paid per second in coaching minutes (the
  learner's own, or the company's when the portal's coaching_billing is company_pool;
  get_coaching_balance), and recruiters never see the result. It needs the company's
  coaching portal to be on. The catalogue tools (`*_catalogue_directory`) apply to this one only.

`portal` defaults to "coaching". For ANY hiring, screening or assessment use,
pass `portal="interview"` explicitly — omitting it silently builds the wrong
product, billed to the wrong credits and invisible to the recruiter.

CUSTOM REPORTS: a report is a JSON definition (schema "jobmojito.report/v1")
the user also edits in the admin. Always call `list_report_fields` first and use
only the dataset, dimension and measure ids it returns; check the definition with
`run_report` and a `definition` (nothing is saved) before `save_report`.
New reports are private to the user; they share them from the returned admin_url.
`save_report` with a `report_id` on a shared report saves a draft the owner publishes
in the admin. Built-in reports (the admin's analytics pages) are in `list_reports`
as builtin:<name> and run with `run_report`.

ATS: candidates are one record per company (`get_candidate`, `list_candidates`);
an application is a candidate on a position, moving through the position's steps.
`list_candidates` with `rules` searches like the admin's segment builder (tags,
positions, steps, status, dates, countries, skills...): call `list_candidate_filters`
first for the fields and ids. Changes that reach candidates or cannot be undone
(`merge_candidates`, slot changes, document requests, step settings,
`set_interview_state`) take `dry_run` or a preview first: show the user what would
happen, then run it. A change with neither (`invite_candidates`, `update_interview`,
`request_another_interview_attempt`) needs the user's go-ahead first.
Some tools and fields belong to company features that JobMojito switches on per
company (prospects, meeting_panels...): a 403 naming one means it is off for this
company (update_portal_configuration answers 422 for brands, style settings and CSS
files), so tell the user instead of retrying.

RESPONSIBLE USE (applies to every result this server returns):
JobMojito produces assistive output for hiring workflows. Interview scores,
transcripts, summaries and reports are decision-support material — they are not
hiring decisions. Present them as input for a qualified human reviewer, and never
describe a candidate as accepted, rejected, or ranked as final by this system.
Where a company has switched on automatic decisions for a step (a result's
decision_status ai_accept / ai_reject, pre-screening auto-approve), report that as
the company's configured rule, not as a judgement of yours.
When a user is preparing candidate-facing material, remind them that candidates
should be told AI is used in the process.

AUTHENTICATION:
Capability discovery works without a login, but every tool call requires the user
to have authorized this server. If a call fails with an authentication error (401
/ invalid_token), retry that exact call once — the server answers the retry with
a challenge that makes the client refresh its token, and the call then usually
succeeds without the user doing anything. Only if the second attempt fails too
should you ask the user to reconnect and authorize this server. Never retry an
auth failure with different arguments; it is not an input problem.

HOW TO USE THIS SERVER:
1. To understand how something works — an endpoint, a field, a workflow, what an
   input means — `search_documentation` is usually faster and more reliable than
   experimenting. It's the single docs entry point: one call searches both the
   developer/API reference and the help center in parallel. Then
   `get_documentation(url)` reads a page in full.
2. For a multi-step workflow (create an interview → invite candidates → review
   results), the documentation has step-by-step cookbooks worth following.
   Most tool definitions here are kept short (they end with "Every argument in
   full, with examples: get_tool_reference"): when you need an argument's options,
   its exact format or an example, `get_tool_reference(tool)` returns that tool in
   full (part=result: the fields it returns). The others are complete as listed.
3. The read-only tools (`list_*`, `get_*`) are the safe way to look things up
   before creating or changing anything: they change nothing.
4. Merchant selection: many tools accept a `merchant_id`. When one is needed and
   none has been selected — or the user wants to switch merchants —
   `jobmojito_configuration` renders an interactive searchable picker, which is a
   better experience than asking the user to type a name. `list_my_merchants`
   returns the same options as text for clients that cannot render UI. After a
   merchant is chosen, pass `merchant_id=<chosen id>` on subsequent calls that take
   it; omit it for the user's own account. A tool without `merchant_id` acts on an
   object you name by id (an interview, a step, a slot, a result) and works in that
   object's company.

IDENTIFIERS & ADMIN LINKS:
Ids are easy to mix up. The same interview is `interview_def_set_id` (returned by
create_interview), `position_id` (get_interview_definition, verify_interview, set_interview_state)
and `interview_id` (invite_candidates, generate_interview_url). One candidate is
`candidate_id`, `interview_profile_id` and `profile_interview_id`: all the `id` of a
list_candidates row. To get a result's `interview_result_id` from a
list_interview_results row, take the row's `id` on a single-stage row (its
interview_result_id is null) and its `interview_result_id` on a multi-stage row.
Enum values are exact strings, sent as listed even when they look misspelt
(`name_accending`).
Apart from the `admin_url` the report tools return, no tool builds admin console links.
For the full id-to-field map, where each id comes from, and admin link patterns:
get_documentation("https://developer.jobmojito.com/mcp/identifiers").

TOOLS BY TASK (a description's [label] is the API section it comes from, which can differ):
• Documentation: search_documentation, get_documentation
• Configuration / merchants: jobmojito_configuration (searchable picker),
  list_my_merchants (text equivalent, supports a `search` filter)
• Interview (create/manage): create_interview, get_interview_definition (add
  include=process,slots,team,lifecycle,publishing for a position), update_interview,
  verify_interview (what blocks publishing a draft, with AI suggestions; changes
  nothing), set_interview_state (publication status, vacancy lifecycle),
  request_another_interview_attempt
• Positions: set_position_process (steps of a draft), update_position_step (one
  step's settings), manage_meeting_slot, get_meeting_transcript (a Teams meeting
  the candidate agreed to have transcribed), duplicate_position,
  duplicate_interview (copies a stand-alone interview)
• Candidates: list_candidates, get_candidate, list_candidate_filters,
  add_candidate_note, set_candidate_tags, manage_candidate_tag; duplicates:
  preview_candidate_merge, merge_candidates, dismiss_candidate_duplicate;
  segments: list_segments, manage_segment
• Tasks and documents: list_tasks, save_task, list_document_requests,
  request_candidate_documents, update_document_request
• Reasons: list_reasons, get_reason, save_reason (decision and position status
  reasons; changing them is for owners)
• Booking links: list_booking_links, get_booking_link, save_booking_link
  (recruiters' public pages where candidates book a call in their free time)
• Role-play (simulated persona or coaching persona — chosen with `portal`):
  create_persona
• Coaching catalogue: list_catalogue_directories, get_catalogue_directory,
  save_catalogue_directory; get_coaching_balance (who pays for coaching, the
  company's coaching minutes)
• Invitations: invite_candidates (e-mails each candidate their invitation, the
  same as the admin console; send_email=false returns personal interview links
  only, NO e-mail), generate_interview_url (a signed link to share)
• Results & reports: get_interview_result_details, generate_interview_report,
  list_reports, run_report, get_report, list_report_fields, save_report;
  set_assessment_result (records an external assessment step's result)
• Knowledge base: list_knowledge_base_stores, save_knowledge_base_store (a store an
  interview draws on once create_interview / update_interview set its
  knowledge_base_store_id), upload_knowledge_base_document,
  list_knowledge_base_documents, set_knowledge_base_document_interviews
• Merchant lists (read-only): list_interviews, list_candidates,
  list_interview_results, list_avatars, list_sub_merchants, get_merchant_status,
  list_languages, list_users (the company's users: the profile_id of an assignee,
  a mention, an interviewer, a recruiter; with position_id, who holds which role on
  that position)
• Feedback to JobMojito: submit_feature_request, report_technical_issue (only when
  the user asks)
• Portal configuration: get_portal_configuration, update_portal_configuration
• Career page styles: publish_portal_stylesheet (settings and CSS files are written
  with update_portal_configuration)
• Component styles: get_component_style_guide, generate_component_styles (proposals,
  nothing stored), save_component_style (a named look for one block type, written as a
  draft to its own file, components/<type>/<style>.css; the guide lists the pages each
  style is on)
• Media library: list_media_files, upload_media_file (one call, base64),
  start_media_upload + finish_media_upload (for a client that can send a file to an
  address), manage_media_file (describe, move to a folder, or delete);
  folders: list_media_files include_folders=true, manage_media_folder

Typical flows:
- "Set up an interview for a role" → create_interview (status active, or
  set_interview_state later) → invite_candidates; with send_email=false it returns
  each candidate's personal link to share instead.
- "Invite candidates to an interview" → invite_candidates (sends the invitation
  e-mail; report each row's result as returned). For links the user shares
  themselves: invite_candidates with send_email=false (no e-mail) or
  generate_interview_url.
- "Review a candidate's result" → list_interview_results → get_interview_result_details
  → generate_interview_report.
- "Screen someone with a role-play instead of questions" → create_persona with
  `portal="interview"` → invite_candidates → list_interview_results.
- "Add a practice session learners can start themselves" → create_persona (default
  coaching portal) with `tags` → the catalogue directory whose
  `tags_interview_set_filter` those tags satisfy lists it automatically.
- "Send learners straight into a coaching session" → invite_candidates with the
  coaching session's id and send_email=false: each learner gets a signed link on the
  coaching portal (optional max_duration, expires_in); nothing is e-mailed.
- "Offer a coaching page in several languages" → one session per language
  (create_interview / create_persona with its `mojito_language_code` and a
  language tag such as `sales-sk`) → ONE directory: save_catalogue_directory with
  the default language at the top level and the others in `translations`, each with
  its own `tags_interview_set_filter` → check each language with
  get_catalogue_directory(`mojito_language_code`=…). Never one directory per
  language.
- "Rebrand the portal or edit its pages" → get_portal_configuration (only the
  sections involved) → change only what was asked → update_portal_configuration
  with `dry_run: true` to preview → the same call without it. `publish: true` only
  when the user asked to publish; otherwise pages stay drafts in the admin.
- "Add a picture to a career page" → list_media_files, or upload_media_file → put the
  file's `url` in the block with update_portal_configuration.
- "Change the meeting step of a position" → get_interview_definition
  include=process → update_position_step with expected_updated_at and dry_run=true
  → the same call without dry_run.
- "Find candidates tagged X on position Y" → list_candidate_filters →
  list_candidates with rules.
"""


def _server_icon() -> Icon:
    """The icon advertised to MCP clients.

    ``sizes`` is only emitted when SERVER_ICON_SIZES is set: an incorrect size
    hint is worse than none, since clients use it to pick between variants.
    """
    kwargs: dict = {
        "src": settings.server_icon_url,
        "mimeType": settings.server_icon_mime,
    }
    if settings.server_icon_sizes:
        kwargs["sizes"] = list(settings.server_icon_sizes)
    return Icon(**kwargs)


def _validate_public_identity() -> None:
    """Fail fast / warn loudly when BASE_URL doesn't match the served URL.

    ``BASE_URL`` is not cosmetic: it becomes the OAuth *resource identifier*
    advertised at ``/.well-known/oauth-protected-resource/mcp``. The MCP
    authorization spec — and Anthropic's connector review explicitly — require
    that value to equal the URL the client connected to, character for character.
    If the server moves to a new hostname and BASE_URL is left behind, discovery
    still returns 200 with a stale `resource`, clients fail token validation, and
    nothing in the logs says why. So we say it here.
    """
    if not settings.enable_auth:
        return
    if settings.base_url_looks_local:
        logger.warning(
            "BASE_URL is %s — for a deployed server this MUST be the public base "
            "URL with no /mcp suffix (e.g. https://mcp.jobmojito.com), or OAuth "
            "discovery advertises the wrong resource and clients get 401 "
            "invalid_token.",
            settings.base_url,
        )
        return
    logger.info(
        "Public identity: MCP endpoint=%s | OAuth resource=%s | PRM=%s",
        settings.mcp_endpoint,
        settings.mcp_endpoint,
        f"{settings.base_url}/.well-known/oauth-protected-resource"
        f"{settings.mcp_path}",
    )
    logger.info(
        "Verify after deploy:  curl -s %s/.well-known/oauth-protected-resource%s"
        "   # `resource` must equal %s",
        settings.base_url,
        settings.mcp_path,
        settings.mcp_endpoint,
    )


def _build_auth():
    """Construct the Supabase OAuth provider, or None when auth is disabled."""
    if not settings.enable_auth:
        logger.warning("ENABLE_AUTH=false — server is running WITHOUT authentication.")
        return None
    if not settings.supabase_project_url:
        raise RuntimeError(
            "SUPABASE_PROJECT_URL is required when ENABLE_AUTH=true. "
            "Set it (e.g. https://<ref>.supabase.co) or set ENABLE_AUTH=false for local testing."
        )
    from fastmcp.server.auth.providers.supabase import SupabaseProvider

    from lazy_auth import lazy_auth_provider_class

    logger.info(
        "Configuring Supabase OAuth (project=%s, alg=%s, base_url=%s, lazy_auth=%s)",
        settings.supabase_project_url,
        settings.supabase_jwt_algorithm,
        settings.base_url,
        settings.enable_lazy_auth,
    )

    provider_class = lazy_auth_provider_class(SupabaseProvider)
    scopes = list(settings.oauth_scopes_supported)
    return provider_class(
        project_url=settings.supabase_project_url,
        base_url=settings.base_url,
        algorithm=settings.supabase_jwt_algorithm,
        # Advertised in the RFC 9728 protected-resource metadata so clients can
        # request the right scopes up front instead of guessing.
        scopes_supported=scopes,
        resource_name="JobMojito",
        token_verifier=_build_token_verifier(),
        # --- lazy-auth extras (see lazy_auth.py) ---
        mcp_path=settings.mcp_path,
        advertise_scope=" ".join(scopes) if scopes else None,
        lazy_auth_enabled=settings.enable_lazy_auth,
        resource_metadata_url=settings.protected_resource_metadata_url,
    )


def _build_token_verifier():
    """The token verifier, or None to accept ``SupabaseProvider``'s default.

    Returning a verifier here replaces the stateless ``JWTVerifier`` that
    ``SupabaseProvider`` would build, with one that also checks the Supabase
    *session* behind the JWT — the same thing the JobMojito Edge Functions check.
    Without it, this server accepts tokens the API rejects, and because a tool
    error is an HTTP 200 the client never learns to re-authenticate. See
    ``session_verifier.py`` for the full reasoning and the fail-open posture.

    The JWT parameters below must mirror ``SupabaseProvider.__init__`` exactly;
    they are the contract with Supabase Auth, not tunables.
    """
    if not settings.enable_session_check:
        logger.warning(
            "SUPABASE_SESSION_CHECK=false — tokens are verified statelessly only. "
            "A revoked or signed-out Supabase session will pass this gate and be "
            "rejected by the JobMojito API instead."
        )
        return None

    from session_verifier import SupabaseSessionVerifier

    project_url = settings.supabase_project_url
    logger.info(
        "Supabase session check enabled (ttl=%ss): every token is resolved to a "
        "live session before any tool runs, so a dead session gets a 401 "
        "challenge instead of a 200-wrapped tool error.",
        settings.session_check_ttl_seconds,
    )
    return SupabaseSessionVerifier(
        project_url=project_url,
        anon_key=settings.supabase_anon_key,
        session_ttl_seconds=settings.session_check_ttl_seconds,
        jwks_uri=f"{project_url}/auth/v1/.well-known/jwks.json",
        issuer=f"{project_url}/auth/v1",
        algorithm=settings.supabase_jwt_algorithm,
        audience="authenticated",
    )


def _customize_component(route, component) -> None:
    """Categorize and annotate each generated API tool.

    Three things happen here, and all three are load-bearing for directory review:

    1. The description is prefixed with its OpenAPI category (e.g. "[Interview]")
       and a curated one-line hint, so the model picks the right tool.
    2. A human-readable ``title`` is set (both the top-level MCP ``title`` and
       ``annotations.title`` — clients read one or the other depending on age).
    3. MCP annotations are set from ``naming.TOOL_META``. Anthropic and OpenAI both
       reject servers whose tools lack ``title`` plus ``readOnlyHint``/
       ``destructiveHint``; a read-only tool also runs without a per-call
       confirmation prompt, which is a real UX win for the ``list_*`` tools.

    CAUTION: FastMCP *swallows* exceptions raised in this callback and registers
    the tool uncustomized, with only a log warning. A typo here therefore fails
    silently in production. ``tests/test_listing_readiness.py`` asserts the result
    rather than trusting the logs — keep it that way.
    """
    route_tags = list(getattr(route, "tags", None) or [])
    category = route_tags[0] if route_tags else None
    meta = meta_for(route.method, route.path) or fallback_meta(route.method, route.path)
    existing = (component.description or "").strip()
    # Kept whole for get_tool_reference before anything below shortens it.
    full_description = existing

    prefix_parts = []
    if category:
        prefix_parts.append(f"[{category}]")
    if meta.hint:
        prefix_parts.append(meta.hint)
    prefix = " ".join(prefix_parts)
    if prefix:
        full_description = f"{prefix}\n\n{existing}".strip() if existing else prefix

    # tools/list carries the short version (the curated hint, brief arguments, an
    # output schema without annotations); get_tool_reference the full one. See
    # tool_reference.py: the full definitions were ~73k tokens in every conversation.
    tool_reference.capture(
        component.name,
        title=meta.title,
        description=full_description,
        input_schema=component.parameters,
        output_schema=getattr(component, "output_schema", None),
    )
    # The curated hint is the short description; a tool without one (a new endpoint
    # not yet in naming.TOOL_META) keeps the spec's text, its only explanation.
    short = prefix if meta.hint else full_description
    component.description = f"{short}\n\n{tool_reference.POINTER}".strip()
    # On copies: FastMCP shares nested schema objects ($defs) between tools, so an
    # in-place trim would also shorten the next tool's full definition before it is
    # captured.
    component.parameters = tool_reference.trim_input_schema(copy.deepcopy(component.parameters))
    if getattr(component, "output_schema", None):
        component.output_schema = tool_reference.strip_annotations(copy.deepcopy(component.output_schema))

    if isinstance(component, OpenAPITool):
        component.title = meta.title
        component.annotations = ToolAnnotations(**meta.annotations())
        component.meta = {
            "jobmojito": {
                "category": category or "general",
                "http_method": route.method.upper(),
            }
        }
        # Every tool: a null the model passes stays out of the request unless the
        # endpoint opts in. See null_body_args.py.
        component._director = NullArgs(component._director, meta.null_body_args)

    component.tags.add("jobmojito-api")
    for tag in route_tags:
        component.tags.add(tag)


def _ignored_paths() -> set[str]:
    """Endpoints excluded from the MCP: built-in list + IGNORED_TOOL_PATHS env."""
    paths = set(IGNORED_PATHS)
    extra = os.environ.get("IGNORED_TOOL_PATHS", "")
    paths |= {p.strip() for p in extra.split(",") if p.strip()}
    return paths


def build_server() -> FastMCP:
    _validate_public_identity()

    spec = load_openapi_spec()
    client = build_api_client()
    auth = _build_auth()

    ignored = _ignored_paths()
    # Exclude ignored endpoints and single ignored operations first, then map
    # everything else to a Tool.
    route_maps = (
        [RouteMap(pattern=rf"^{re.escape(p)}$", mcp_type=MCPType.EXCLUDE) for p in sorted(ignored)]
        + [
            RouteMap(methods=[m], pattern=rf"^{re.escape(p)}$", mcp_type=MCPType.EXCLUDE)
            for m, p in sorted(IGNORED_OPERATIONS)
        ]
        + [RouteMap(mcp_type=MCPType.TOOL)]
    )

    mcp = FastMCP.from_openapi(
        openapi_spec=spec,
        client=client,
        # --- Branding (reported to clients in the MCP `initialize` response) ---
        name="JobMojito",
        version=SERVER_VERSION,
        website_url=settings.marketing_site_url,
        icons=[_server_icon()],
        instructions=INSTRUCTIONS,
        auth=auth,
        # Expose every endpoint (incl. GET lists) as Tools, except ignored ones.
        route_maps=route_maps,
        mcp_component_fn=_customize_component,
        tags={"jobmojito"},
        # Output validation stays ON so the agent gets typed results. The spec's
        # response fields are relaxed to nullable in openapi_loader (the API returns
        # null for some non-nullable-declared strings), so real responses validate.
        validate_output=True,
    )
    if ignored:
        logger.info("Excluded %d endpoint(s) from tools: %s", len(ignored), ", ".join(sorted(ignored)))

    if settings.server_icon_url.endswith(".ico"):
        logger.warning(
            "SERVER_ICON_URL is a .ico (%s). MCP clients accept it, but the "
            "Anthropic and OpenAI directories want a square PNG/SVG logo "
            "(>=48px, ideally 512x512). Publish one and set SERVER_ICON_URL / "
            "SERVER_ICON_MIME before submitting a listing.",
            settings.server_icon_url,
        )

    # --- Middleware. Order matters: registration order is execution order, so the
    # logger wraps everything and records failures the guards raise. ---
    from middleware import (
        ArgumentShapeMiddleware,
        WithheldValuesMiddleware,
        CuratedDefaultsMiddleware,
        OutputValidationErrorMiddleware,
        ReauthChallengeMiddleware,
        ResponseViewMiddleware,
        ResultSizeGuardMiddleware,
        SecuritySchemesMiddleware,
        ToolCallLoggingMiddleware,
        ToolMetadataBackfillMiddleware,
        UpstreamErrorMiddleware,
    )

    # What ChatGPT needs to offer sign-in: each tool's scheme in tools/list, and the
    # challenge on an error caused by a dead sign-in. First, so outermost.
    if auth is not None:
        from lazy_auth import PUBLIC_TOOL_CALLS, invalid_token_challenge

        scopes = list(settings.oauth_scopes_supported)
        mcp.add_middleware(
            ReauthChallengeMiddleware(
                invalid_token_challenge(
                    settings.protected_resource_metadata_url, " ".join(scopes) or None
                )
            )
        )
        mcp.add_middleware(
            SecuritySchemesMiddleware(
                scopes, PUBLIC_TOOL_CALLS if settings.enable_lazy_auth else frozenset()
            )
        )
    # Server-side tool-call logging (name + arg keys + outcome/timing). Helps
    # diagnose app-level failures incl. output-schema validation (-32602). It does
    # NOT see transport-layer 400/404s (missing/expired Mcp-Session-Id), which are
    # rejected before any tool runs.
    mcp.add_middleware(ToolCallLoggingMiddleware())
    # Put curated page sizes on the wire. FastMCP only sends arguments the model
    # supplied, so an OpenAPI `default` is advertised but never transmitted —
    # without this, list_avatars would still fetch the API's 50 rows and blow the
    # result limit on a plain call. Registered first so the logged arguments and
    # the size guard both see the values actually used.
    mcp.add_middleware(CuratedDefaultsMiddleware(curated_defaults()))
    # interview_id / position_id on a tool that takes only the other, and a JSON-string
    # argument sent as an object (naming.JSON_STRING_ARGS)
    mcp.add_middleware(ArgumentShapeMiddleware(tool_argument_names(spec), json_string_tool_args()))
    # values a tool does not offer though the API takes them (naming.WITHHELD_VALUES)
    mcp.add_middleware(WithheldValuesMiddleware(withheld_tool_values()))
    # Turns raw "HTTP error 403: Forbidden - {...}" into a cause + next step, so the
    # model stops permuting arguments against a permissions problem.
    mcp.add_middleware(UpstreamErrorMiddleware())
    # Keep oversized results from being silently truncated by the client: re-run
    # a read-only paginated call with a page size that fits, and refuse anything
    # else with guidance naming the argument to narrow (`limit`, or `view` for a
    # single wide record — the view rules are passed in so the advice can tell
    # those two cases apart).
    mcp.add_middleware(
        ResultSizeGuardMiddleware(
            settings.max_tool_result_chars,
            views=response_view_rules(),
            auto_narrow=settings.auto_narrow_oversized_results,
            retryable=read_only_tool_names(),
        )
    )
    # Rewrites the SDK's path-less "Output validation error: <msg>" into one that
    # names the offending field(s), so an agent knows exactly what didn't match.
    # Registered after logging so the logger still records the failed call.
    mcp.add_middleware(OutputValidationErrorMiddleware())
    # Serves the MCP-only `view` argument on endpoints that declare projections
    # (naming.ToolMeta.views): strips it before the upstream request is built and
    # prunes the response afterwards. Registered LAST of the result-handling
    # middleware, which makes it the innermost — so the size guard and the output
    # validator above both see the pruned payload the client will actually get.
    mcp.add_middleware(ResponseViewMiddleware(response_view_rules()))
    # Safety net: any tool registered outside the OpenAPI path (docs tools, the
    # merchant picker, future MCP App providers) still gets a title and safety
    # hints, so one forgotten registration can't fail a directory review.
    mcp.add_middleware(ToolMetadataBackfillMiddleware(overrides=TOOL_METADATA_OVERRIDES))

    # Documentation tools (live, single-source). A single `search_documentation`
    # tool queries the help center (Featurebase) and developer docs (Mintlify
    # semantic search) in parallel — no separate developer-docs tool is mounted,
    # which also avoids exposing the Mintlify skill resource.
    docs_tools.register(mcp)

    # Merchant selection (list_my_merchants + clickable picker for UI clients).
    merchants.register(mcp)

    # Candidate invitations through /invite-users with candidate rows only (that
    # endpoint is otherwise excluded: its `type` also creates staff accounts).
    invitations.register(mcp)

    # The media library's one-call upload: start, send the bytes, finish.
    media_upload.register(mcp)

    # Who pays for coaching and the company's coaching minutes (GET /merchant-status, SQL 511).
    coaching_balance.register(mcp)

    # The full definitions behind the short ones in tools/list (no token needed:
    # lazy_auth serves it anonymously, it reads nothing but the spec).
    tool_reference.register(mcp)

    # Unauthenticated operational + directory-verification routes.
    wellknown.register(mcp, version=SERVER_VERSION, description=SHORT_DESCRIPTION)

    if settings.developer_docs_mcp_url:
        logger.info(
            "Developer-docs search via Mintlify at %s (%s).",
            settings.developer_docs_mcp_url,
            "client-credentials auth" if settings.developer_docs_uses_auth else "public, no auth",
        )

    # The OAuth consent screen is handled entirely by Supabase / the JobMojito app
    # (Supabase Site URL = app.jobmojito.com + OAUTH_CONSENT_PATH). This MCP server
    # is only the OAuth resource server and does not serve a consent page.
    logger.info(
        "OAuth consent handled by Supabase at %s%s.",
        settings.site_url,
        settings.oauth_consent_path,
    )

    api_ops = sum(
        1
        for path, item in spec.get("paths", {}).items()
        if isinstance(item, dict) and path not in ignored
        for method in item
        if method.lower() in {"get", "post", "put", "patch", "delete"}
    )
    logger.info(
        "JobMojito MCP server built successfully: %d API tools + documentation "
        "tools (search_documentation, get_documentation).",
        api_ops,
    )

    # PostHog MCP analytics + exception reporting. Deliberately last: the adapter
    # wraps the tool manager and the list_tools handler, so every tool (OpenAPI,
    # docs, merchants) must already be registered. No-op without POSTHOG_API_KEY.
    import posthog_analytics

    posthog_analytics.install(
        mcp,
        api_key=settings.posthog_api_key,
        host=settings.posthog_host,
        debug=settings.posthog_debug,
        enable_intent=settings.posthog_enable_intent,
    )

    return mcp


mcp = build_server()


if __name__ == "__main__":
    # Local dev convenience (honors $PORT). Horizon ignores this block and serves
    # the `mcp` object directly via its own runner.
    import os

    port = int(os.environ.get("PORT", "8000"))
    mcp.run(transport="http", host="0.0.0.0", port=port)
