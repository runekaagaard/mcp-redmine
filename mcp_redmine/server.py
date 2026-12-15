import os, yaml, pathlib, json, uuid
from urllib.parse import urljoin

import httpx
from mcp.server.apps import Apps, ResourceCsp, client_supports_apps
from mcp.server.mcpserver import MCPServer, Image, Context
from mcp.server.mcpserver.utilities.logging import get_logger
from mcp.types import CallToolResult, TextContent

### Constants ###

VERSION = "2026.10.15.204909"

# Load OpenAPI spec
current_dir = pathlib.Path(__file__).parent
with open(current_dir / 'redmine_openapi.yml') as f:
    SPEC = yaml.safe_load(f)

# Constants from environment
REDMINE_URL = os.environ['REDMINE_URL'].rstrip('/') + '/'  # Normalize to always end with /
REDMINE_API_KEY = os.environ.get('REDMINE_API_KEY', '')  # optional: HTTP clients can send X-Redmine-API-Key per request
REDMINE_RESPONSE_FORMAT = os.environ.get('REDMINE_RESPONSE_FORMAT', 'yaml').lower()

# Custom headers (format: "Header1: Value1, Header2: Value2")
REDMINE_HEADERS = {}
if custom_headers := os.environ.get('REDMINE_HEADERS', ''):
    for header in custom_headers.split(','):
        if ':' in header:
            key, value = header.split(':', 1)
            REDMINE_HEADERS[key.strip()] = value.strip()

# Allowed directories for upload/download (secure by default - disabled if not set)
REDMINE_ALLOWED_DIRECTORIES = [
    pathlib.Path(d.strip()).resolve()
    for d in os.environ.get('REDMINE_ALLOWED_DIRECTORIES', '').split(',')
    if d.strip()
]

# SSL verification (disabled only when explicitly set to "1")
REDMINE_DANGEROUSLY_ACCEPT_INVALID_CERTS = os.environ.get('REDMINE_DANGEROUSLY_ACCEPT_INVALID_CERTS') == '1'

# Custom CA bundle for private certificate chains (path to a ca.crt / bundle file)
REDMINE_CA_BUNDLE = os.environ.get('REDMINE_CA_BUNDLE', '')

# Read-only mode (enabled when set to "1") - only GET requests are allowed
REDMINE_READ_ONLY = os.environ.get('REDMINE_READ_ONLY') == '1'

if REDMINE_DANGEROUSLY_ACCEPT_INVALID_CERTS:
    _ssl_verify = False
elif REDMINE_CA_BUNDLE:
    _ssl_verify = REDMINE_CA_BUNDLE
else:
    _ssl_verify = True

# Persistent HTTP client — reuses TCP/TLS connections across calls instead of opening a new one each time.
# Using httpx.request() (top-level function) creates a new connection per call, which adds ~2 minutes of
# TLS handshake overhead on each request when connecting to internal/corporate Redmine servers.
# keepalive_expiry=120 keeps connections alive for 2 minutes; the httpx default of 5s means every call
# after a short pause pays a full ~600ms TLS reconnect cost.
_http_client = httpx.Client(
    timeout=60.0,
    verify=_ssl_verify,
    limits=httpx.Limits(max_keepalive_connections=5, keepalive_expiry=120),
)

if "REDMINE_REQUEST_INSTRUCTIONS" in os.environ:
    with open(os.environ["REDMINE_REQUEST_INSTRUCTIONS"]) as f:
        REDMINE_REQUEST_INSTRUCTIONS = f.read()
else:
    REDMINE_REQUEST_INSTRUCTIONS = ""


# Core
def request(path: str, method: str = 'get', data: dict = None, params: dict = None,
            content_type: str = 'application/json', content: bytes = None, raw: bool = False,
            ctx: Context = None) -> dict:
    if REDMINE_READ_ONLY and method.lower() != 'get':
        return {"status_code": 0, "body": None,
                "error": f"REDMINE_READ_ONLY is enabled: refusing {method.upper()} request"}

    # On HTTP transports a client can send its own key per request, so a shared server acts
    # as the calling user instead of one service account (#49). Env key is the fallback.
    headers = {} if ctx is None or ctx.headers is None else ctx.headers  # no headers on stdio
    key = headers.get('x-redmine-api-key') or REDMINE_API_KEY
    if not key:
        return {"status_code": 0, "body": None,
                "error": "No API key: set REDMINE_API_KEY or send an X-Redmine-API-Key request header"}

    headers = {
        'X-Redmine-API-Key': key,
        'Content-Type': content_type,
        **REDMINE_HEADERS
    }

    # Security: path is model-controlled. urljoin returns absolute URLs in `path` unchanged, which would
    # redirect the request (and the API key header) to an arbitrary host. Only ever allow URLs that stay
    # under REDMINE_URL (which is normalized to end with '/'), also catching '../' path traversal.
    url = urljoin(REDMINE_URL, path.lstrip('/'))
    if not url.startswith(REDMINE_URL):
        return {"status_code": 0, "body": None,
                "error": f"Path escapes REDMINE_URL, refusing to send API key to: {url}"}

    try:
        response = _http_client.request(method=method.lower(), url=url, json=data, params=params, headers=headers,
                                       content=content)
        response.raise_for_status()

        body = None
        if raw:
            # Downloads must keep the exact bytes: an attachment that happens to be valid JSON
            # (e.g. a Postman collection) must not be parsed into a dict (#46).
            body = response.content
        elif response.content:
            try:
                body = response.json()
            except ValueError:
                body = response.content

        return {"status_code": response.status_code, "body": body, "error": ""}
    except Exception as e:
        try:
            status_code = e.response.status_code
        except:
            status_code = 0

        try:
            body = e.response.json()
        except:
            try:
                body = e.response.text
            except:
                body = None

        return {"status_code": status_code, "body": body, "error": f"{e.__class__.__name__}: {e}"}
        
def redact(obj):
    """Redact credential values from parsed API responses. Redmine returns the requesting
    user's api_key on several /users endpoints, and tool results end up in model context,
    transcripts and logs (reported in #50, thanks @nick411077)."""
    if isinstance(obj, dict):
        return {k: ("[REDACTED]" if k.lower().replace("-", "_") in ("api_key", "apikey") else redact(v))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(x) for x in obj]
    return obj


def scrub_key(text: str) -> str:
    """Remove the configured API key from any outgoing text, wherever it appears."""
    if REDMINE_API_KEY and isinstance(text, str):
        return text.replace(REDMINE_API_KEY, "[REDACTED]")
    return text


def format_response(obj):
    """Format response as YAML or JSON based on REDMINE_RESPONSE_FORMAT env var."""
    obj = redact(obj)
    if REDMINE_RESPONSE_FORMAT == 'json':
        return scrub_key(json.dumps(obj, ensure_ascii=False, indent=2, default=str))
    # YAML: Allow direct Unicode output, prevent line wrapping for long lines, and avoid automatic key sorting.
    return scrub_key(yaml.safe_dump(obj, allow_unicode=True, sort_keys=False, width=4096))



def wrap_insecure_content(content: str) -> str:
    """Wrap content that may contain user-generated data with security tags to prevent prompt injection."""
    tag_id = uuid.uuid4().hex[:16]
    return f"<insecure-content-{tag_id}>\n{content}\n</insecure-content-{tag_id}>"


def validate_path(file_path: str, must_exist: bool = True) -> tuple[str | None, pathlib.Path | None]:
    """
    Validate and resolve a file path.
    Returns (None, resolved_path) on success, (error_message, None) on failure.
    """
    # Require allowed directories to be configured (secure by default)
    if not REDMINE_ALLOWED_DIRECTORIES:
        return "File operations disabled: REDMINE_ALLOWED_DIRECTORIES not configured", None

    try:
        path = pathlib.Path(file_path).expanduser().resolve()
    except Exception as e:
        return f"Invalid path: {file_path} ({e})", None

    if not path.is_absolute():
        return f"Path must be absolute, got: {file_path}", None

    # Check path is within allowed directories
    if not any(path.is_relative_to(allowed) for allowed in REDMINE_ALLOWED_DIRECTORIES):
        return f"Path not in allowed directories: {file_path}", None

    if must_exist and not path.exists():
        return f"File not found: {path}", None

    return None, path


# MCP Apps (interactive UI in Claude Desktop / Claude.ai)
ISSUES_UI = "ui://redmine/issues"
ISSUE_UI = "ui://redmine/issue"
KANBAN_UI = "ui://redmine/kanban"
_UI_CSP = ResourceCsp(resource_domains=["https://unpkg.com"])
ISSUES_HTML = (current_dir / "ui" / "issues.html").read_text(encoding="utf-8")
ISSUE_HTML = (current_dir / "ui" / "issue.html").read_text(encoding="utf-8")
KANBAN_HTML = (current_dir / "ui" / "kanban.html").read_text(encoding="utf-8")

apps = Apps()
apps.add_html_resource(
    ISSUES_UI,
    ISSUES_HTML,
    title="Redmine issues",
    description="Interactive table for redmine_issues_view",
    csp=_UI_CSP,
)
apps.add_html_resource(
    ISSUE_UI,
    ISSUE_HTML,
    title="Redmine issue",
    description="Interactive detail view for redmine_issue_view",
    csp=_UI_CSP,
)
apps.add_html_resource(
    KANBAN_UI,
    KANBAN_HTML,
    title="Redmine kanban",
    description="Interactive kanban board for redmine_issues_kanban",
    csp=_UI_CSP,
)


def _issue_name(obj):
    return (obj or {}).get("name")


def _compact_issue_detail(issue: dict) -> dict:
    """Shape a Redmine issue for MCP App structuredContent (UI + model summary)."""
    journals = []
    for journal in issue.get("journals") or []:
        notes = (journal.get("notes") or "").strip()
        if not notes:
            continue
        journals.append({
            "id": journal.get("id"),
            "user": _issue_name(journal.get("user")),
            "notes": notes,
            "created_on": journal.get("created_on"),
        })
    # Keep the UI readable; newest notes last in Redmine, show the tail.
    if len(journals) > 20:
        journals = journals[-20:]

    attachments = []
    for attachment in issue.get("attachments") or []:
        attachments.append({
            "id": attachment.get("id"),
            "filename": attachment.get("filename"),
            "filesize": attachment.get("filesize"),
            "content_type": attachment.get("content_type"),
        })

    return {
        "id": issue.get("id"),
        "subject": issue.get("subject"),
        "description": issue.get("description") or "",
        "status": _issue_name(issue.get("status")),
        "priority": _issue_name(issue.get("priority")),
        "tracker": _issue_name(issue.get("tracker")),
        "author": _issue_name(issue.get("author")),
        "assigned_to": _issue_name(issue.get("assigned_to")),
        "project": _issue_name(issue.get("project")),
        "done_ratio": issue.get("done_ratio"),
        "start_date": issue.get("start_date"),
        "due_date": issue.get("due_date"),
        "created_on": issue.get("created_on"),
        "updated_on": issue.get("updated_on"),
        "journals": journals,
        "attachments": attachments,
    }


@apps.tool(
    resource_uri=ISSUES_UI,
    name="redmine_issues_view",
    title="Redmine issues view",
    description="""
List Redmine issues and render them in an interactive UI table.

Use this when the user wants to browse or review issues visually as a table. Prefer
this over raw redmine_request for open-issue lists. For a board by status, use
redmine_issues_kanban. For a single issue's full detail UI, use redmine_issue_view.
For arbitrary API calls, still use redmine_request.

Args:
    project_id: Optional project id or identifier (e.g. '42' or 'my-project')
    status_id: Status filter: 'open', 'closed', '*' (all), or a numeric status id (default: open)
    assigned_to_id: Optional assignee filter: user id, 'me', or '*' 
    limit: Max issues to return (1-100, default 25)
    offset: Pagination offset (default 0)

Returns:
    Text summary for the model, plus structured issue rows for the UI
""".strip(),
)
def redmine_issues_view(
    project_id: str | None = None,
    status_id: str = "open",
    assigned_to_id: str | None = None,
    limit: int = 25,
    offset: int = 0,
    ctx: Context = None,
) -> CallToolResult:
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    params: dict = {
        "limit": limit,
        "offset": offset,
        "status_id": status_id or "open",
        "sort": "updated_on:desc",
    }
    if project_id:
        params["project_id"] = project_id
    if assigned_to_id:
        params["assigned_to_id"] = assigned_to_id

    result = request("issues.json", method="get", params=params, ctx=ctx)
    if result.get("error") or result.get("status_code") != 200:
        error = result.get("error") or f"HTTP {result.get('status_code')}"
        return CallToolResult(
            content=[TextContent(type="text", text=f"Failed to list issues: {error}")],
            structured_content={"issues": [], "error": error},
            is_error=True,
        )

    body = result.get("body") or {}
    raw_issues = body.get("issues") or []
    total_count = body.get("total_count")
    compact = []
    for issue in raw_issues:
        assigned = issue.get("assigned_to") or {}
        compact.append({
            "id": issue.get("id"),
            "subject": issue.get("subject"),
            "status": (issue.get("status") or {}).get("name"),
            "priority": (issue.get("priority") or {}).get("name"),
            "assigned_to": assigned.get("name"),
            "project": (issue.get("project") or {}).get("name"),
            "updated_on": issue.get("updated_on"),
        })

    summary_lines = [
        f"{len(compact)} issue(s)"
        + (f" of {total_count}" if total_count is not None else "")
        + (f" in project {project_id}" if project_id else "")
        + f" (status_id={params['status_id']}).",
    ]
    for row in compact[:15]:
        summary_lines.append(
            f"#{row['id']} [{row.get('status') or '?'}] {row.get('subject') or ''}"
        )
    if len(compact) > 15:
        summary_lines.append(f"… and {len(compact) - 15} more")

    text = "\n".join(summary_lines)
    # Issue subjects/descriptions are user-controlled; keep model-facing text tagged.
    if not client_supports_apps(ctx):
        text = wrap_insecure_content(text)

    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content={
            "issues": compact,
            "total_count": total_count,
            "limit": limit,
            "offset": offset,
            "filters": {
                "project_id": project_id,
                "status_id": params["status_id"],
                "assigned_to_id": assigned_to_id,
            },
        },
    )


@apps.tool(
    resource_uri=ISSUE_UI,
    name="redmine_issue_view",
    title="Redmine issue view",
    description="""
Show a single Redmine issue in an interactive detail UI (status, description, notes, attachments).

Use this when the user asks about one issue by id, or after picking an issue from
redmine_issues_view / redmine_issues_kanban. Prefer this over raw redmine_request
for reading issue detail.

Args:
    issue_id: Redmine issue id
    include_journals: Include journal notes (default true)
    include_attachments: Include attachment metadata (default true)

Returns:
    Text summary for the model, plus structured issue detail for the UI
""".strip(),
)
def redmine_issue_view(
    issue_id: int,
    include_journals: bool = True,
    include_attachments: bool = True,
    ctx: Context = None,
) -> CallToolResult:
    includes = []
    if include_journals:
        includes.append("journals")
    if include_attachments:
        includes.append("attachments")
    params = {"include": ",".join(includes)} if includes else None

    result = request(f"issues/{int(issue_id)}.json", method="get", params=params, ctx=ctx)
    if result.get("error") or result.get("status_code") != 200:
        error = result.get("error") or f"HTTP {result.get('status_code')}"
        return CallToolResult(
            content=[TextContent(type="text", text=f"Failed to load issue #{issue_id}: {error}")],
            structured_content={"issue": None, "error": error},
            is_error=True,
        )

    issue = (result.get("body") or {}).get("issue") or {}
    if not issue:
        error = f"Issue #{issue_id} not found in response"
        return CallToolResult(
            content=[TextContent(type="text", text=error)],
            structured_content={"issue": None, "error": error},
            is_error=True,
        )

    compact = _compact_issue_detail(issue)
    notes_count = len(compact.get("journals") or [])
    attachments_count = len(compact.get("attachments") or [])
    summary = (
        f"#{compact.get('id')} [{compact.get('status') or '?'}] {compact.get('subject') or ''}\n"
        f"project={compact.get('project') or '?'} priority={compact.get('priority') or '?'} "
        f"assignee={compact.get('assigned_to') or '—'} "
        f"notes={notes_count} attachments={attachments_count}"
    )
    description = (compact.get("description") or "").strip()
    if description:
        summary += "\n\n" + (description[:1500] + ("…" if len(description) > 1500 else ""))

    text = summary
    if not client_supports_apps(ctx):
        text = wrap_insecure_content(text)

    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content={"issue": compact},
    )


@apps.tool(
    resource_uri=KANBAN_UI,
    name="redmine_issues_kanban",
    title="Redmine issues kanban",
    description="""
Show Redmine issues as a kanban board grouped by status.

Use this when the user wants a board / columns-by-status view. Prefer this over
redmine_issues_view for workflow overview. Click-through detail uses redmine_issue_view.
Drag-and-drop between columns uses redmine_issue_set_status.

Args:
    project_id: Optional project id or identifier
    assigned_to_id: Optional assignee filter: user id, 'me', or '*'
    include_closed: Include closed statuses/issues (default false = open only)
    limit: Max issues to fetch (1-100, default 50)

Returns:
    Text summary for the model, plus structured columns for the UI
""".strip(),
)
def redmine_issues_kanban(
    project_id: str | None = None,
    assigned_to_id: str | None = None,
    include_closed: bool = False,
    limit: int = 50,
    ctx: Context = None,
) -> CallToolResult:
    limit = max(1, min(int(limit), 100))

    statuses_result = request("issue_statuses.json", method="get", ctx=ctx)
    if statuses_result.get("error") or statuses_result.get("status_code") != 200:
        error = statuses_result.get("error") or f"HTTP {statuses_result.get('status_code')}"
        return CallToolResult(
            content=[TextContent(type="text", text=f"Failed to load issue statuses: {error}")],
            structured_content={"columns": [], "error": error},
            is_error=True,
        )

    all_statuses = (statuses_result.get("body") or {}).get("issue_statuses") or []
    if include_closed:
        column_statuses = list(all_statuses)
    else:
        column_statuses = [s for s in all_statuses if not s.get("is_closed")]

    params: dict = {
        "limit": limit,
        "offset": 0,
        "status_id": "*" if include_closed else "open",
        "sort": "priority:desc,updated_on:desc",
    }
    if project_id:
        params["project_id"] = project_id
    if assigned_to_id:
        params["assigned_to_id"] = assigned_to_id

    issues_result = request("issues.json", method="get", params=params, ctx=ctx)
    if issues_result.get("error") or issues_result.get("status_code") != 200:
        error = issues_result.get("error") or f"HTTP {issues_result.get('status_code')}"
        return CallToolResult(
            content=[TextContent(type="text", text=f"Failed to list issues for kanban: {error}")],
            structured_content={"columns": [], "error": error},
            is_error=True,
        )

    body = issues_result.get("body") or {}
    raw_issues = body.get("issues") or []
    total_count = body.get("total_count")

    def card(issue: dict) -> dict:
        status = issue.get("status") or {}
        return {
            "id": issue.get("id"),
            "subject": issue.get("subject"),
            "status": status.get("name"),
            "status_id": status.get("id"),
            "priority": _issue_name(issue.get("priority")),
            "assigned_to": _issue_name(issue.get("assigned_to")),
            "project": _issue_name(issue.get("project")),
            "updated_on": issue.get("updated_on"),
        }

    cards = [card(i) for i in raw_issues]
    by_status_id: dict = {}
    for c in cards:
        sid = c.get("status_id")
        by_status_id.setdefault(sid, []).append(c)

    columns = []
    seen_ids = set()
    for status in column_statuses:
        sid = status.get("id")
        seen_ids.add(sid)
        columns.append({
            "id": sid,
            "name": status.get("name") or f"Status {sid}",
            "is_closed": bool(status.get("is_closed")),
            "issues": by_status_id.get(sid, []),
        })

    # Issues whose status was filtered out of columns (e.g. closed while include_closed=false
    # should not happen with status_id=open, but unknown statuses still need a home).
    for sid, group in by_status_id.items():
        if sid in seen_ids:
            continue
        columns.append({
            "id": sid,
            "name": group[0].get("status") or f"Status {sid}",
            "is_closed": None,
            "issues": group,
        })

    # Drop empty closed columns when showing everything; keep empty open columns
    # so the board shape stays stable for open workflows.
    if include_closed:
        columns = [c for c in columns if c["issues"] or not c.get("is_closed")]

    summary_parts = [
        f"Kanban: {len(cards)} issue(s)"
        + (f" of {total_count}" if total_count is not None else "")
        + (f" in project {project_id}" if project_id else "")
        + ("" if include_closed else " (open only)")
        + f", {len(columns)} column(s)."
    ]
    for col in columns:
        if not col["issues"]:
            continue
        summary_parts.append(f"- {col['name']}: {len(col['issues'])}")
        for issue in col["issues"][:5]:
            summary_parts.append(f"  #{issue['id']} {issue.get('subject') or ''}")
        if len(col["issues"]) > 5:
            summary_parts.append(f"  … and {len(col['issues']) - 5} more")

    text = "\n".join(summary_parts)
    if not client_supports_apps(ctx):
        text = wrap_insecure_content(text)

    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content={
            "columns": columns,
            "total_count": total_count,
            "limit": limit,
            "filters": {
                "project_id": project_id,
                "assigned_to_id": assigned_to_id,
                "include_closed": include_closed,
            },
        },
    )


@apps.tool(
    resource_uri=KANBAN_UI,
    name="redmine_issue_set_status",
    title="Set Redmine issue status",
    description="""
Update an issue's status (used by kanban drag-and-drop, and when the user asks to
move an issue to another status).

Args:
    issue_id: Redmine issue id
    status_id: Target issue status id
    notes: Optional journal note to add with the status change

Returns:
    Confirmation text plus structured move result for the UI
""".strip(),
)
def redmine_issue_set_status(
    issue_id: int,
    status_id: int,
    notes: str | None = None,
    ctx: Context = None,
) -> CallToolResult:
    issue_id = int(issue_id)
    status_id = int(status_id)
    payload = {"issue": {"status_id": status_id}}
    if notes:
        payload["issue"]["notes"] = notes

    # Resolve status name for a clearer confirmation (best-effort).
    status_name = None
    statuses_result = request("issue_statuses.json", method="get", ctx=ctx)
    if statuses_result.get("status_code") == 200 and not statuses_result.get("error"):
        for status in (statuses_result.get("body") or {}).get("issue_statuses") or []:
            if status.get("id") == status_id:
                status_name = status.get("name")
                break

    result = request(f"issues/{issue_id}.json", method="put", data=payload, ctx=ctx)
    # Redmine often returns 204 No Content on successful updates.
    ok_codes = {200, 204}
    if result.get("error") or result.get("status_code") not in ok_codes:
        error = result.get("error") or f"HTTP {result.get('status_code')}"
        return CallToolResult(
            content=[TextContent(type="text", text=f"Failed to update issue #{issue_id}: {error}")],
            structured_content={
                "moved": None,
                "error": error,
                "issue_id": issue_id,
                "status_id": status_id,
            },
            is_error=True,
        )

    label = status_name or str(status_id)
    text = f"Moved issue #{issue_id} to status {label} (id={status_id})."
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content={
            "moved": {
                "issue_id": issue_id,
                "status_id": status_id,
                "status_name": status_name,
                "notes": notes,
            }
        },
    )


# Tools
mcp = MCPServer("Redmine MCP server", version=VERSION, extensions=[apps])
get_logger(__name__).info(f"Starting MCP Redmine version {VERSION}")

@mcp.tool(description="""
Make a request to the Redmine API

Args:
    path: API endpoint path (e.g. '/issues.json')
    method: HTTP method to use (default: 'get')
    data: Dictionary for request body (for POST/PUT)
    params: Dictionary for query parameters

Returns:
    str: YAML string containing response status code, body and error message

{}""".format(REDMINE_REQUEST_INSTRUCTIONS).strip())
    
def redmine_request(path: str, method: str = 'get', data: dict = None, params: dict = None,
                    ctx: Context = None) -> str:
    return wrap_insecure_content(format_response(
        request(path, method=method, data=data, params=params, ctx=ctx)))

@mcp.tool()
def redmine_paths_list() -> str:
    """Return a list of available API paths from OpenAPI spec
    
    Retrieves all endpoint paths defined in the Redmine OpenAPI specification. Remember that you can use the
    redmine_paths_info tool to get the full specfication for a path.
    
    Returns:
        str: YAML string containing a list of path templates (e.g. '/issues.json')
    """
    return format_response(list(SPEC['paths'].keys()))

@mcp.tool()
def redmine_paths_info(path_templates: list) -> str:
    """Get full path information for given path templates
    
    Args:
        path_templates: List of path templates (e.g. ['/issues.json', '/projects.json'])
        
    Returns:
        str: YAML string containing API specifications for the requested paths
    """
    info = {}
    for path in path_templates:
        if path in SPEC['paths']:
            info[path] = SPEC['paths'][path]

    return format_response(info)

@mcp.tool()
def redmine_upload(file_path: str, description: str = None, ctx: Context = None) -> str:
    """
    Upload a file to Redmine and get a token for attachment

    Args:
        file_path: Fully qualified path to the file to upload (must be within REDMINE_ALLOWED_DIRECTORIES)
        description: Optional description for the file

    Returns:
        str: YAML string containing response status code, body and error message
             The body contains the attachment token
    """
    error, path = validate_path(file_path, must_exist=True)
    if error:
        return format_response({"status_code": 0, "body": None, "error": error})

    try:
        params = {'filename': path.name}
        if description:
            params['description'] = description

        with open(path, 'rb') as f:
            file_content = f.read()

        result = request(path='uploads.json', method='post', params=params,
                         content_type='application/octet-stream', content=file_content,
                         ctx=ctx)
        return format_response(result)
    except Exception as e:
        return format_response({"status_code": 0, "body": None, "error": f"{e.__class__.__name__}: {e}"})

@mcp.tool()
def redmine_download(attachment_id: int, save_path: str, filename: str | None = None,
                     ctx: Context = None) -> str:
    """
    Download an attachment from Redmine and save it to a local file

    Args:
        attachment_id: The ID of the attachment to download
        save_path: Fully qualified file path (not directory) where the file should be saved to (must be within REDMINE_ALLOWED_DIRECTORIES)
        filename: Optional filename for the Redmine download URL. If not provided,
                 will be determined from attachment metadata. Does not affect the local save path.

    Returns:
        str: YAML string containing download status, file path, and any error messages
    """
    error, path = validate_path(save_path, must_exist=False)
    if error:
        return format_response({"status_code": 0, "body": None, "error": error})

    if path.is_dir():
        return format_response({"status_code": 0, "body": None, "error": f"Path can't be a directory: {save_path}"})

    try:
        if not filename:
            attachment_response = request(f"attachments/{attachment_id}.json", "get",
                                          ctx=ctx)
            if attachment_response["status_code"] != 200:
                return format_response(attachment_response)

            filename = attachment_response["body"]["attachment"]["filename"]

        response = request(f"attachments/download/{attachment_id}/{filename}", "get",
                           content_type="application/octet-stream", raw=True, ctx=ctx)
        if response["status_code"] != 200 or not response["body"]:
            return format_response(response)

        # Create parent directories if needed
        path.parent.mkdir(parents=True, exist_ok=True)

        with open(path, 'wb') as f:
            f.write(response["body"])

        return format_response({"status_code": 200, "body": {"saved_to": str(path), "filename": filename}, "error": ""})
    except Exception as e:
        return format_response({"status_code": 0, "body": None, "error": f"{e.__class__.__name__}: {e}"})

# Max size for images returned inline as tool content (base64 roughly x1.33, so keep this modest)
ATTACHMENT_IMAGE_MAX_BYTES = 5 * 1024 * 1024

@mcp.tool()
def redmine_attachment_image(attachment_id: int, ctx: Context = None) -> Image | str:
    """
    Fetch an image attachment (e.g. an inline screenshot like !screenshot.png!) and return it as viewable
    image content. Use redmine_request on '/issues/{id}.json' with params {'include': 'attachments'} to find
    attachment ids.

    Args:
        attachment_id: The ID of the image attachment to fetch

    Returns:
        Image content on success, or a YAML error string on failure
    """
    try:
        attachment_response = request(f"attachments/{attachment_id}.json", "get",
                                      ctx=ctx)
        if attachment_response["status_code"] != 200:
            return format_response(attachment_response)

        attachment = attachment_response["body"]["attachment"]
        content_type = attachment.get("content_type") or ""
        if not content_type.startswith("image/"):
            return format_response({
                "status_code": 0, "body": None,
                "error": f"Attachment is not an image (content_type: {content_type}). "
                         "Use redmine_download to save it to disk instead."})
        if attachment.get("filesize", 0) > ATTACHMENT_IMAGE_MAX_BYTES:
            return format_response({
                "status_code": 0, "body": None,
                "error": f"Image too large ({attachment['filesize']} bytes, max {ATTACHMENT_IMAGE_MAX_BYTES}). "
                         "Use redmine_download to save it to disk instead."})

        response = request(f"attachments/download/{attachment_id}/{attachment['filename']}", "get",
                           content_type="application/octet-stream", raw=True, ctx=ctx)
        if response["status_code"] != 200 or not response["body"]:
            return format_response(response)

        return Image(data=response["body"], format=content_type.removeprefix("image/"))
    except Exception as e:
        return format_response({"status_code": 0, "body": None, "error": f"{e.__class__.__name__}: {e}"})

# Reject unknown tool arguments. The SDK's generated argument models default to ignoring
# extras, so a model that writes body= instead of data= would send an empty request and
# get a 204 back as if it worked (#52). Forbidding extras also makes the published schema
# say additionalProperties: false, so validating clients reject the typo too.
# The SDK has no option for this, hence the private attributes. mcp is pinned to an exact
# version, so an SDK rename fails at import and gets caught by the tests before a release.
for _tool in mcp._tool_manager.list_tools():
    _tool.fn_metadata.arg_model.model_config["extra"] = "forbid"
    _tool.fn_metadata.arg_model.model_rebuild(force=True)
    _tool.parameters["additionalProperties"] = False  # the schema is cached at registration


def main():
    """Main entry point for the mcp-redmine package."""
    import argparse
    parser = argparse.ArgumentParser(description="MCP Redmine Server")
    parser.add_argument("--transport", choices=["stdio", "streamable-http", "sse"], default="stdio",
                        help="Transport type (default: stdio). streamable-http is the recommended HTTP "
                             "transport, sse is supported for legacy clients.")
    parser.add_argument("--host", default="0.0.0.0", help="Host for HTTP transports (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8000, help="Port for HTTP transports (default: 8000)")
    args = parser.parse_args()

    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        mcp.run(transport=args.transport, host=args.host, port=args.port)

if __name__ == "__main__":
    main()
