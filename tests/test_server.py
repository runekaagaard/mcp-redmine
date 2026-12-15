"""Tests for mcp_redmine.server. Run with: make tests-run"""
import os

# Server module reads config from environment at import time
os.environ.setdefault("REDMINE_URL", "https://redmine.example.org")
os.environ.setdefault("REDMINE_API_KEY", "test-api-key-123")

import pytest

from mcp_redmine import server


class FakeResponse:
    def __init__(self, status_code=200, json_body=None, content=b""):
        self.status_code = status_code
        self._json_body = json_body
        self.content = content if not json_body else b"x"

    def raise_for_status(self):
        pass

    def json(self):
        if self._json_body is None:
            raise ValueError("no json")
        return self._json_body


@pytest.fixture
def capture_requests(monkeypatch):
    """Capture outgoing requests instead of hitting the network."""
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append({"method": method, "url": url, **kwargs})
        return FakeResponse(json_body={"ok": True})

    monkeypatch.setattr(server._http_client, "request", fake_request)
    return calls


# Security: model-controlled `path` must never escape REDMINE_URL (issue #44)

def test_normal_path_stays_on_redmine(capture_requests):
    result = server.request("issues.json")
    assert result["status_code"] == 200
    assert capture_requests[0]["url"] == "https://redmine.example.org/issues.json"


def test_leading_slash_path_stays_on_redmine(capture_requests):
    server.request("/issues.json")
    assert capture_requests[0]["url"] == "https://redmine.example.org/issues.json"


@pytest.mark.parametrize("path", [
    "https://attacker.example/collect",
    "http://attacker.example/collect",
    "https://redmine.example.org.attacker.example/collect",
    "ftp://attacker.example/collect",
])
def test_escaping_paths_are_refused(capture_requests, path):
    result = server.request(path)
    assert result["status_code"] == 0
    assert "escapes REDMINE_URL" in result["error"]
    assert capture_requests == []  # nothing left the building


@pytest.mark.parametrize("path", [
    "//attacker.example/collect",  # neutralized by lstrip('/')
    "../../../collect",  # dot segments resolved by urljoin, can't climb above the host
    "/../collect",
])
def test_tricky_paths_stay_on_redmine_host(capture_requests, path):
    server.request(path)
    assert len(capture_requests) == 1
    assert capture_requests[0]["url"].startswith("https://redmine.example.org/")


def test_api_key_only_sent_to_redmine(capture_requests):
    server.request("issues.json")
    assert capture_requests[0]["headers"]["X-Redmine-API-Key"] == "test-api-key-123"


# Read-only mode (REDMINE_READ_ONLY)

def test_read_only_blocks_writes(capture_requests, monkeypatch):
    monkeypatch.setattr(server, "REDMINE_READ_ONLY", True)
    for method in ["post", "put", "PATCH", "delete"]:
        result = server.request("issues.json", method=method)
        assert result["status_code"] == 0
        assert "REDMINE_READ_ONLY" in result["error"]
    assert capture_requests == []


def test_read_only_allows_get(capture_requests, monkeypatch):
    monkeypatch.setattr(server, "REDMINE_READ_ONLY", True)
    result = server.request("issues.json", method="get")
    assert result["status_code"] == 200
    assert len(capture_requests) == 1


def test_writes_allowed_by_default(capture_requests):
    result = server.request("issues.json", method="post", data={"issue": {}})
    assert result["status_code"] == 200


# Tool plumbing

def test_redmine_request_tool_wraps_insecure_content(capture_requests):
    result = server.redmine_request("issues.json")
    assert "<insecure-content-" in result
    assert "status_code: 200" in result


def test_paths_list_returns_spec_paths():
    result = server.format_response(list(server.SPEC["paths"].keys()))
    assert "/issues.json" in result


def test_attachment_image_rejects_non_image(monkeypatch):
    def fake_request(path, method="get", **kwargs):
        return {"status_code": 200, "error": "",
                "body": {"attachment": {"content_type": "application/pdf", "filename": "a.pdf", "filesize": 10}}}

    monkeypatch.setattr(server, "request", fake_request)
    result = server.redmine_attachment_image(1)
    assert isinstance(result, str) and "not an image" in result


def test_attachment_image_rejects_oversize(monkeypatch):
    def fake_request(path, method="get", **kwargs):
        return {"status_code": 200, "error": "",
                "body": {"attachment": {"content_type": "image/png", "filename": "a.png",
                                        "filesize": server.ATTACHMENT_IMAGE_MAX_BYTES + 1}}}

    monkeypatch.setattr(server, "request", fake_request)
    result = server.redmine_attachment_image(1)
    assert isinstance(result, str) and "too large" in result


def test_attachment_image_returns_image(monkeypatch):
    png_bytes = b"\x89PNG\r\n\x1a\nfakepngdata"

    def fake_request(path, method="get", **kwargs):
        if path.endswith(".json"):
            return {"status_code": 200, "error": "",
                    "body": {"attachment": {"content_type": "image/png", "filename": "a.png", "filesize": 20}}}
        return {"status_code": 200, "error": "", "body": png_bytes}

    monkeypatch.setattr(server, "request", fake_request)
    result = server.redmine_attachment_image(1)
    assert isinstance(result, server.Image)


# Raw downloads (#46): attachments whose content is valid JSON must be saved byte-exact

JSON_BYTES = b'{"info": {"name": "collection"}, "item": []}'


def test_request_raw_returns_bytes_for_json_content(monkeypatch):
    def fake_request(method, url, **kwargs):
        response = FakeResponse(json_body={"info": {"name": "collection"}, "item": []})
        response.content = JSON_BYTES
        return response

    monkeypatch.setattr(server._http_client, "request", fake_request)
    assert server.request("attachments/download/1/collection.json", raw=True)["body"] == JSON_BYTES
    # without raw, the same response is parsed (existing behaviour for API calls)
    assert isinstance(server.request("some.json")["body"], dict)


def test_redmine_download_saves_json_attachment(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "REDMINE_ALLOWED_DIRECTORIES", [tmp_path])

    def fake_request(path, method="get", **kwargs):
        if path.endswith(".json") and not kwargs.get("raw"):
            return {"status_code": 200, "error": "",
                    "body": {"attachment": {"filename": "collection.json"}}}
        assert kwargs.get("raw") is True
        return {"status_code": 200, "error": "", "body": JSON_BYTES}

    monkeypatch.setattr(server, "request", fake_request)
    result = server.redmine_download(1, str(tmp_path / "out.json"))
    assert "saved_to" in result and "error: ''" in result
    assert (tmp_path / "out.json").read_bytes() == JSON_BYTES


# Credential redaction (#50, thanks @nick411077)

def test_api_key_fields_in_responses_are_redacted():
    out = server.format_response(
        {"user": {"login": "admin", "api_key": "sekrit-abc", "mail": "a@b.c"},
         "memberships": [{"apiKey": "sekrit-too"}]})
    assert "sekrit-abc" not in out and "sekrit-too" not in out
    assert out.count("[REDACTED]") == 2
    assert "admin" in out  # everything else untouched


def test_configured_key_is_scrubbed_from_any_text():
    out = server.format_response({"note": "the key is test-api-key-123, do not tell"})
    assert "test-api-key-123" not in out
    assert "[REDACTED]" in out


def test_error_strings_are_scrubbed_too():
    out = server.format_response(
        {"status_code": 0, "body": None, "error": "boom: header test-api-key-123 rejected"})
    assert "test-api-key-123" not in out


def test_redaction_survives_empty_configured_key(monkeypatch):
    monkeypatch.setattr(server, "REDMINE_API_KEY", "")
    out = server.format_response({"user": {"api_key": "sekrit"}})
    assert "sekrit" not in out  # field redaction does not depend on the env key


# Per-connection API key via X-Redmine-API-Key header (#49)

class FakeCtx:
    def __init__(self, headers):
        self.headers = headers


def test_header_key_wins_over_env(capture_requests):
    server.request("issues.json", ctx=FakeCtx({"x-redmine-api-key": "per-user-key"}))
    assert capture_requests[0]["headers"]["X-Redmine-API-Key"] == "per-user-key"


def test_env_key_is_the_fallback(capture_requests):
    for ctx in [None, FakeCtx(None), FakeCtx({})]:
        server.request("issues.json", ctx=ctx)
    assert all(c["headers"]["X-Redmine-API-Key"] == "test-api-key-123" for c in capture_requests)


def test_no_key_at_all_is_a_clear_error(capture_requests, monkeypatch):
    monkeypatch.setattr(server, "REDMINE_API_KEY", "")
    result = server.request("issues.json", ctx=None)
    assert result["status_code"] == 0
    assert "X-Redmine-API-Key" in result["error"]
    assert capture_requests == []  # nothing sent without a key


# Unknown tool arguments are rejected instead of silently dropped (#52)

def _call(tool, args):
    import anyio
    from mcp.client import Client

    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool(tool, args)
    return anyio.run(go)


def test_misspelled_argument_is_rejected(capture_requests):
    result = _call("redmine_request", {"path": "/issues/1.json", "method": "put", "body": {"issue": {}}})
    assert result.is_error
    assert "body" in result.content[0].text
    assert capture_requests == []  # nothing was sent


def test_schema_forbids_additional_properties():
    import anyio
    from mcp.client import Client

    async def go():
        async with Client(server.mcp) as client:
            return {t.name: t.input_schema.get("additionalProperties") for t in (await client.list_tools()).tools}
    assert all(v is False for v in anyio.run(go).values())


def test_known_arguments_still_work(capture_requests):
    result = _call("redmine_request", {"path": "/checklists/7.json", "method": "put",
                                       "data": {"checklist": {"is_done": 1}}})
    assert not result.is_error
    assert capture_requests[0]["json"] == {"checklist": {"is_done": 1}}


# MCP Apps: interactive issues UI

def test_issues_view_tool_advertises_ui_resource():
    import anyio
    from mcp.client import Client

    async def go():
        async with Client(server.mcp) as client:
            tools = (await client.list_tools()).tools
            by_name = {t.name: t for t in tools}
            assert by_name["redmine_issues_view"].meta["ui"]["resourceUri"] == server.ISSUES_UI
            assert by_name["redmine_issue_view"].meta["ui"]["resourceUri"] == server.ISSUE_UI
            assert by_name["redmine_issues_kanban"].meta["ui"]["resourceUri"] == server.KANBAN_UI
            assert by_name["redmine_issue_set_status"].meta["ui"]["resourceUri"] == server.KANBAN_UI
            resources = (await client.list_resources()).resources
            uris = {r.uri for r in resources}
            assert {server.ISSUES_UI, server.ISSUE_UI, server.KANBAN_UI} <= uris

            issues_html = (await client.read_resource(server.ISSUES_UI)).contents[0]
            assert "text/html;profile=mcp-app" in (issues_html.mime_type or "")
            assert "redmine_issues_view" in issues_html.text
            assert "redmine_issue_view" in issues_html.text  # list drills into detail

            issue_html = (await client.read_resource(server.ISSUE_UI)).contents[0]
            assert "text/html;profile=mcp-app" in (issue_html.mime_type or "")
            assert "redmine_issue_view" in issue_html.text

            kanban_html = (await client.read_resource(server.KANBAN_UI)).contents[0]
            assert "text/html;profile=mcp-app" in (kanban_html.mime_type or "")
            assert "redmine_issues_kanban" in kanban_html.text
            assert "redmine_issue_view" in kanban_html.text
            assert "redmine_issue_set_status" in kanban_html.text
    anyio.run(go)


def test_issues_view_returns_structured_content(monkeypatch):
    def fake_request(path, method="get", **kwargs):
        assert path == "issues.json"
        assert kwargs.get("params", {}).get("status_id") == "open"
        return {
            "status_code": 200,
            "error": "",
            "body": {
                "total_count": 2,
                "issues": [
                    {"id": 10, "subject": "Fix login", "status": {"name": "New"},
                     "priority": {"name": "High"}, "assigned_to": {"name": "Ada"},
                     "project": {"name": "App"}, "updated_on": "2026-01-01T00:00:00Z"},
                    {"id": 11, "subject": "Add chart", "status": {"name": "In Progress"},
                     "priority": {"name": "Normal"}, "assigned_to": None,
                     "project": {"name": "App"}, "updated_on": "2026-01-02T00:00:00Z"},
                ],
            },
        }

    monkeypatch.setattr(server, "request", fake_request)
    result = _call("redmine_issues_view", {"limit": 25})
    assert not result.is_error
    assert result.structured_content["total_count"] == 2
    assert result.structured_content["issues"][0]["id"] == 10
    assert result.structured_content["issues"][0]["assigned_to"] == "Ada"
    assert result.structured_content["issues"][1]["assigned_to"] is None
    assert "#10" in result.content[0].text


def test_issues_view_surfaces_api_errors(monkeypatch):
    def fake_request(path, method="get", **kwargs):
        return {"status_code": 401, "error": "HTTPStatusError: 401", "body": None}

    monkeypatch.setattr(server, "request", fake_request)
    result = _call("redmine_issues_view", {})
    assert result.is_error
    assert result.structured_content["error"]
    assert "Failed to list issues" in result.content[0].text


def test_issue_view_returns_structured_detail(monkeypatch):
    def fake_request(path, method="get", **kwargs):
        assert path == "issues/42.json"
        assert "journals" in (kwargs.get("params") or {}).get("include", "")
        return {
            "status_code": 200,
            "error": "",
            "body": {
                "issue": {
                    "id": 42,
                    "subject": "Broken form",
                    "description": "Steps to reproduce…",
                    "status": {"name": "New"},
                    "priority": {"name": "High"},
                    "tracker": {"name": "Bug"},
                    "author": {"name": "Ada"},
                    "assigned_to": {"name": "Grace"},
                    "project": {"name": "Portal"},
                    "done_ratio": 10,
                    "due_date": "2026-02-01",
                    "journals": [
                        {"id": 1, "user": {"name": "Ada"}, "notes": "", "created_on": "2026-01-01T00:00:00Z"},
                        {"id": 2, "user": {"name": "Grace"}, "notes": "Looking into it",
                         "created_on": "2026-01-02T00:00:00Z"},
                    ],
                    "attachments": [
                        {"id": 9, "filename": "shot.png", "filesize": 1200, "content_type": "image/png"},
                    ],
                }
            },
        }

    monkeypatch.setattr(server, "request", fake_request)
    result = _call("redmine_issue_view", {"issue_id": 42})
    assert not result.is_error
    issue = result.structured_content["issue"]
    assert issue["id"] == 42
    assert issue["subject"] == "Broken form"
    assert issue["assigned_to"] == "Grace"
    assert len(issue["journals"]) == 1  # empty notes dropped
    assert issue["journals"][0]["notes"] == "Looking into it"
    assert issue["attachments"][0]["filename"] == "shot.png"
    assert "#42" in result.content[0].text
    assert "Broken form" in result.content[0].text


def test_issue_view_surfaces_api_errors(monkeypatch):
    def fake_request(path, method="get", **kwargs):
        return {"status_code": 404, "error": "HTTPStatusError: 404", "body": None}

    monkeypatch.setattr(server, "request", fake_request)
    result = _call("redmine_issue_view", {"issue_id": 999})
    assert result.is_error
    assert result.structured_content["issue"] is None
    assert "Failed to load issue #999" in result.content[0].text


def test_issues_kanban_groups_by_status(monkeypatch):
    def fake_request(path, method="get", **kwargs):
        if path == "issue_statuses.json":
            return {
                "status_code": 200,
                "error": "",
                "body": {
                    "issue_statuses": [
                        {"id": 1, "name": "New", "is_closed": False},
                        {"id": 2, "name": "In Progress", "is_closed": False},
                        {"id": 3, "name": "Closed", "is_closed": True},
                    ]
                },
            }
        assert path == "issues.json"
        assert kwargs.get("params", {}).get("status_id") == "open"
        return {
            "status_code": 200,
            "error": "",
            "body": {
                "total_count": 3,
                "issues": [
                    {"id": 1, "subject": "A", "status": {"id": 1, "name": "New"},
                     "priority": {"name": "High"}, "assigned_to": {"name": "Ada"},
                     "project": {"name": "App"}, "updated_on": "2026-01-01T00:00:00Z"},
                    {"id": 2, "subject": "B", "status": {"id": 2, "name": "In Progress"},
                     "priority": {"name": "Normal"}, "assigned_to": None,
                     "project": {"name": "App"}, "updated_on": "2026-01-02T00:00:00Z"},
                    {"id": 3, "subject": "C", "status": {"id": 1, "name": "New"},
                     "priority": {"name": "Low"}, "assigned_to": None,
                     "project": {"name": "App"}, "updated_on": "2026-01-03T00:00:00Z"},
                ],
            },
        }

    monkeypatch.setattr(server, "request", fake_request)
    result = _call("redmine_issues_kanban", {"limit": 50})
    assert not result.is_error
    columns = result.structured_content["columns"]
    assert [c["name"] for c in columns] == ["New", "In Progress"]  # closed omitted
    assert [i["id"] for i in columns[0]["issues"]] == [1, 3]
    assert [i["id"] for i in columns[1]["issues"]] == [2]
    assert "Kanban:" in result.content[0].text


def test_issues_kanban_can_include_closed(monkeypatch):
    def fake_request(path, method="get", **kwargs):
        if path == "issue_statuses.json":
            return {
                "status_code": 200,
                "error": "",
                "body": {"issue_statuses": [
                    {"id": 1, "name": "New", "is_closed": False},
                    {"id": 5, "name": "Done", "is_closed": True},
                ]},
            }
        assert kwargs.get("params", {}).get("status_id") == "*"
        return {
            "status_code": 200,
            "error": "",
            "body": {
                "total_count": 1,
                "issues": [
                    {"id": 9, "subject": "Done task", "status": {"id": 5, "name": "Done"},
                     "priority": {"name": "Normal"}, "assigned_to": None,
                     "project": {"name": "App"}, "updated_on": "2026-01-01T00:00:00Z"},
                ],
            },
        }

    monkeypatch.setattr(server, "request", fake_request)
    result = _call("redmine_issues_kanban", {"include_closed": True})
    assert not result.is_error
    names = [c["name"] for c in result.structured_content["columns"]]
    assert "New" in names and "Done" in names
    done = next(c for c in result.structured_content["columns"] if c["name"] == "Done")
    assert done["issues"][0]["id"] == 9


def test_issues_kanban_surfaces_status_errors(monkeypatch):
    def fake_request(path, method="get", **kwargs):
        return {"status_code": 500, "error": "boom", "body": None}

    monkeypatch.setattr(server, "request", fake_request)
    result = _call("redmine_issues_kanban", {})
    assert result.is_error
    assert "Failed to load issue statuses" in result.content[0].text


def test_issue_set_status_puts_update(monkeypatch):
    calls = []

    def fake_request(path, method="get", **kwargs):
        calls.append({"path": path, "method": method, **kwargs})
        if path == "issue_statuses.json":
            return {
                "status_code": 200,
                "error": "",
                "body": {"issue_statuses": [
                    {"id": 1, "name": "New"},
                    {"id": 2, "name": "In Progress"},
                ]},
            }
        assert path == "issues/42.json"
        assert method == "put"
        assert kwargs.get("data") == {"issue": {"status_id": 2, "notes": "shipping it"}}
        return {"status_code": 204, "error": "", "body": None}

    monkeypatch.setattr(server, "request", fake_request)
    result = _call("redmine_issue_set_status", {
        "issue_id": 42, "status_id": 2, "notes": "shipping it",
    })
    assert not result.is_error
    assert result.structured_content["moved"]["issue_id"] == 42
    assert result.structured_content["moved"]["status_id"] == 2
    assert result.structured_content["moved"]["status_name"] == "In Progress"
    assert "In Progress" in result.content[0].text
    assert any(c["method"] == "put" for c in calls)


def test_issue_set_status_surfaces_errors(monkeypatch):
    def fake_request(path, method="get", **kwargs):
        if path == "issue_statuses.json":
            return {"status_code": 200, "error": "", "body": {"issue_statuses": []}}
        return {"status_code": 422, "error": "HTTPStatusError: 422", "body": {"errors": ["Invalid"]}}

    monkeypatch.setattr(server, "request", fake_request)
    result = _call("redmine_issue_set_status", {"issue_id": 1, "status_id": 9})
    assert result.is_error
    assert result.structured_content["moved"] is None
    assert "Failed to update issue #1" in result.content[0].text


def test_issue_set_status_respects_read_only(monkeypatch):
    monkeypatch.setattr(server, "REDMINE_READ_ONLY", True)
    result = _call("redmine_issue_set_status", {"issue_id": 1, "status_id": 2})
    assert result.is_error
    assert "REDMINE_READ_ONLY" in result.content[0].text
