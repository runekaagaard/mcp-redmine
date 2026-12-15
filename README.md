# MCP Redmine

**Status: Maintained, in daily use.**

Let Claude be your Redmine assistant! MCP Redmine connects Claude Desktop to your Redmine instance, allowing it to:

- Search and browse projects and issues
- Create and update issues with full markdown support
- Upload and download file attachments
- Manage and track time entries
- Update issue statuses and fields
- Access comprehensive Redmine API functionality
- **MCP Apps UI** in Claude Desktop: interactive issue table, issue detail, and kanban board (with drag-and-drop status changes)

Uses httpx for API requests and integrates with the Redmine OpenAPI specification for comprehensive API coverage. MCP Apps use the Python SDK `Apps` extension (`ui://` HTML resources) so hosts that support MCP Apps can render UI beside the conversation.

![MCP Redmine in action](https://raw.githubusercontent.com/runekaagaard/mcp-redmine/refs/heads/main/screenshot.png)


## Usage with Claude Desktop
### 1. Installation using `uv`

Ensure you have uv installed.
```bash
uv --version
```

Install uv if you haven't already.

- Linux
  ```bash
  curl -LsSf https://astral.sh/uv/install.sh | sh
  ```

- macOS
  ```zsh
  brew install uv
  ```

- windows
  ```powershell
  powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
  ```

Add to your `claude_desktop_config.json`:
```json
  {
    "mcpServers": {
      "redmine": {
        "command": "uvx",
        "args": ["--from", "mcp-redmine==2026.10.15.204909",
                "--refresh-package", "mcp-redmine", "mcp-redmine"],
        "env": {
          "REDMINE_URL": "https://your-redmine-instance.example.com",
          "REDMINE_API_KEY": "your-api-key",
          "REDMINE_REQUEST_INSTRUCTIONS": "/path/to/instructions.md",
          "REDMINE_ALLOWED_DIRECTORIES": "/tmp,/home/user/uploads"
        }
      }
    }
  }
```

### 2. Installation using `docker`

Ensure you have docker installed. 
```bash
docker --version
```

Pull the published image from GitHub Container Registry:
```bash
docker pull ghcr.io/runekaagaard/mcp-redmine:latest
```

Or build the image yourself:
```bash
git clone git@github.com:runekaagaard/mcp-redmine.git
cd mcp-redmine
docker build -t ghcr.io/runekaagaard/mcp-redmine .
```
Add to your `claude_desktop_config.json`:
  ```json
  {
    "mcpServers": {
      "redmine": {
        "command": "docker",
        "args":  [
            "run",
            "-i",
            "--rm",
            "-e", "REDMINE_URL",
            "-e", "REDMINE_API_KEY",
            "-e", "REDMINE_REQUEST_INSTRUCTIONS",
            "-e", "REDMINE_ALLOWED_DIRECTORIES",
            "-v", "/path/to/instructions.md:/app/INSTRUCTIONS.md",
            "-v", "/path/to/uploads:/app/uploads",
            "ghcr.io/runekaagaard/mcp-redmine:latest"
        ],
        "env": {
          "REDMINE_URL": "https://your-redmine-instance.example.com",
          "REDMINE_API_KEY": "your-api-key",
          "REDMINE_REQUEST_INSTRUCTIONS": "/app/INSTRUCTIONS.md",
          "REDMINE_ALLOWED_DIRECTORIES": "/app/uploads"
        }
      }
    }
  }
  ```

### 3. Other MCP clients and transports

MCP Redmine works with any MCP client (Claude Code, Cursor, IntelliJ-based IDEs, n8n, etc.) - point your
client at the same command and environment variables as above, following your client's documentation for
registering MCP servers.

By default the server speaks stdio. For clients or setups that connect over HTTP, start the server with one
of the HTTP transports:

```bash
# Recommended HTTP transport (serves on http://HOST:PORT/mcp)
mcp-redmine --transport streamable-http --host 0.0.0.0 --port 8000

# Legacy SSE transport, for older clients (serves on http://HOST:PORT/sse)
mcp-redmine --transport sse --host 0.0.0.0 --port 8000
```

### Multi-user HTTP deployments

When running as a shared HTTP server, each client can send its own Redmine API key in an
`X-Redmine-API-Key` request header, so actions are attributed to the calling user instead
of one shared service account. The header takes precedence; `REDMINE_API_KEY` remains the
fallback (and the only option on stdio). Example with Claude Code:

```bash
claude mcp add --transport http --header "X-Redmine-API-Key: <your-personal-key>" \
  redmine http://shared-server:8000/mcp
```

Only do this over trusted networks or TLS - the header carries a credential.

## Environment Variables

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `REDMINE_URL` | Yes | - | URL of your Redmine instance. Subpaths are supported (e.g., `http://localhost/redmine/`) |
| `REDMINE_API_KEY` | Yes* | - | Your Redmine API key (see below for how to get it). *Optional when every client sends `X-Redmine-API-Key` (see Multi-user below) |
| `REDMINE_REQUEST_INSTRUCTIONS` | No | - | Path to a file containing additional instructions for the redmine_request tool. I've found it works great to have the LLM generate that file after a session. ([example1](INSTRUCTIONS_EXAMPLE1.md) [example2](INSTRUCTIONS_EXAMPLE2.md)) |
| `REDMINE_HEADERS` | No | (empty) | Custom HTTP headers to include in all requests. Format: `"Header1: Value1, Header2: Value2"`. Useful for proxies that require additional authentication (e.g., `X-Redmine-Username`) |
| `REDMINE_RESPONSE_FORMAT` | No | `yaml` | Response format: `yaml` or `json`. Controls how API responses are formatted |
| `REDMINE_ALLOWED_DIRECTORIES` | For upload/download | (disabled) | **Required for file operations.** Comma-separated list of directories where upload/download are allowed (e.g., `/tmp,/home/user/uploads`). Upload/download are disabled if not set for security |
| `REDMINE_DANGEROUSLY_ACCEPT_INVALID_CERTS` | No | (disabled) | Set to `1` to disable SSL certificate verification. Use only for self-signed certs in trusted environments |
| `REDMINE_CA_BUNDLE` | No | (system CAs) | Path to a custom CA certificate bundle (e.g. `/path/to/ca.crt`) for Redmine instances using a private certificate chain. Prefer this over disabling verification |
| `REDMINE_READ_ONLY` | No | (disabled) | Set to `1` to only allow GET requests. All writing operations (POST/PUT/DELETE, including uploads and kanban drag-and-drop status changes) are refused |

> **Note**: When running via Docker, the `REDMINE_REQUEST_INSTRUCTIONS` environment variable must point to a **path inside the container**, not a path on the host machine.
> Therefore, if you want to use a local file, you need to **mount it into the container** at the correct location.

> **Security Note**: The `REDMINE_ALLOWED_DIRECTORIES` setting protects against path traversal attacks. Paths containing `../` are resolved before validation, ensuring files can only be accessed within the allowed directories.


## Getting Your Redmine API Key

1. Log in to your Redmine instance
2. Go to "My account" (typically found in the top-right menu)
3. On the right side of the page, you should see "API access key"
4. Click "Show" to view your existing key or "Generate" to create a new one
5. Copy this key for use in your configuration

## MCP Apps UI (Claude Desktop)

Interactive UIs render inside Claude when a host supports [MCP Apps](https://claude.com/docs/connectors/building/mcp-apps/getting-started). Claude Desktop shows the iframe; text-only clients (Claude Code, many IDE agents) still get useful text/`structuredContent` from the same tools.

| UI | Resource | Tool(s) |
|----|----------|---------|
| Issues table | `ui://redmine/issues` | `redmine_issues_view` (click a row → detail) |
| Issue detail | `ui://redmine/issue` | `redmine_issue_view` |
| Kanban board | `ui://redmine/kanban` | `redmine_issues_kanban`, `redmine_issue_set_status` (drag between columns) |

HTML lives under `mcp_redmine/ui/` and loads `@modelcontextprotocol/ext-apps` in the sandboxed frame.

**Try in Claude Desktop** (allow the app when prompted):

```
Use redmine_issues_kanban and show me the open-issues board.
```

```
Use redmine_issues_view to list open issues in the UI.
```

```
Open issue 123 with redmine_issue_view.
```

```
Move issue 123 to In Progress with redmine_issue_set_status.
```

Kanban drag-and-drop calls `PUT /issues/{id}.json`. It is blocked when `REDMINE_READ_ONLY=1`, and Redmine may reject transitions that the workflow does not allow.

## API

### Tools

#### MCP Apps (visual)

- **redmine_issues_view**
  - List issues in an interactive table UI
  - Inputs: `project_id`, `status_id` (default `open`), `assigned_to_id`, `limit` (1–100, default 25), `offset`
  - Returns text summary for the model plus `structuredContent.issues` for the UI
  - UI: `ui://redmine/issues` — click a row to load detail via `redmine_issue_view`

- **redmine_issue_view**
  - Show one issue (description, status, notes, attachments) in a detail UI
  - Inputs: `issue_id`, `include_journals` (default true), `include_attachments` (default true)
  - Returns text summary plus `structuredContent.issue`
  - UI: `ui://redmine/issue`

- **redmine_issues_kanban**
  - Board grouped by Redmine issue statuses
  - Inputs: `project_id`, `assigned_to_id`, `include_closed` (default false), `limit` (1–100, default 50)
  - Returns text summary plus `structuredContent.columns`
  - UI: `ui://redmine/kanban` — drag cards to change status; click for detail

- **redmine_issue_set_status**
  - Update an issue status (kanban drag-and-drop and explicit moves)
  - Inputs: `issue_id`, `status_id`, `notes` (optional journal note)
  - Returns confirmation plus `structuredContent.moved`
  - Shares UI resource `ui://redmine/kanban`

#### Core API

- **redmine_paths_list**
  - Return a list of available API paths from OpenAPI spec
  - No input required
  - Returns a YAML string containing a list of path templates:
  ```
  - /issues.json
  - /projects.json
  - /time_entries.json
  ...
  ```

- **redmine_paths_info**
  - Get full path information for given path templates
  - Input: `path_templates` (list of strings)
  - Returns YAML string containing API specifications for the requested paths:
  ```yaml
  /issues.json:
    get:
      operationId: getIssues
      parameters:
        - $ref: '#/components/parameters/format'
      ...
  ```

- **redmine_request**
  - Make a request to the Redmine API
  - Inputs:
    - `path` (string): API endpoint path (e.g. '/issues.json')
    - `method` (string, optional): HTTP method to use (default: 'get')
    - `data` (object, optional): Dictionary for request body (for POST/PUT)
    - `params` (object, optional): Dictionary for query parameters
  - Returns YAML string containing response status code, body and error message:
  ```yaml
  status_code: 200
  body:
    issues:
      - id: 1
        subject: "Fix login page"
        ...
  error: ""
  ```

- **redmine_upload**
  - Upload a file to Redmine and get a token for attachment
  - **Requires `REDMINE_ALLOWED_DIRECTORIES` to be set**
  - Inputs:
    - `file_path` (string): Fully qualified path to the file to upload (must be within allowed directories)
    - `description` (string, optional): Optional description for the file
  - Returns YAML string with the same format as redmine_request, including upload token:
  ```yaml
  status_code: 201
  body:
    upload:
      id: 7
      token: "7.ed32257a2ab0f7526c0d72c32994c58b131bb2c0775f7aa84aae01ea8397ea54"
  error: ""
  ```

- **redmine_attachment_image**
  - Fetch an image attachment (e.g. an inline screenshot referenced as `!screenshot.png!` in an issue
    description) and return it as viewable image content, letting the LLM actually see it
  - Input: `attachment_id` (integer)
  - Returns image content on success (max 5 MB, images only), or a YAML error string on failure

- **redmine_download**
  - Download an attachment from Redmine and save it to a local file
  - **Requires `REDMINE_ALLOWED_DIRECTORIES` to be set**
  - Inputs:
    - `attachment_id` (integer): The ID of the attachment to download
    - `save_path` (string): Fully qualified file path (not directory) where the file should be saved (must be within allowed directories)
    - `filename` (string, optional): Optional filename for the Redmine download URL (determined automatically from attachment metadata if not provided)
  - Returns YAML string with download results:
  ```yaml
  status_code: 200
  body:
    saved_to: "/path/to/downloaded/file.pdf"
    filename: "file.pdf"
  error: ""
  ```

## Examples

### MCP Apps UI

```
Show me the kanban board of open issues for project "Website".
```

```
List open issues in the visual table, then open issue #123.
```

### Creating a new issue

```
Let's create a new bug report in the "Website" project:

1. Title: "Homepage not loading on mobile devices"
2. Description: "When accessing the homepage from iOS or Android devices, the loading spinner appears but the content never loads. This issue started after the last deployment."
3. Priority: High
4. Assign to: John Smith
```

### Searching for issues

```
Can you find all high priority issues in the "Website" project that are currently unassigned?
```

### Updating issue status

```
Please mark issue #123 as "In Progress" and add a comment: "I've started working on this issue. Expect it to be completed by Friday."
```

### Logging time

```
Log 3.5 hours against issue #456 for "Implementing user authentication" done today.
```

## MCP Directory Listings

MCP Redmine is listed in the following MCP directory sites and repositories:

- [MCP.so](https://mcp.so/server/mcp-redmine)
- [Glama](https://glama.ai/mcp/servers/@runekaagaard/mcp-redmine)

## Developing

First clone the github repository and install the dependencies:

```
git clone git@github.com:runekaagaard/mcp-redmine.git
cd mcp-redmine
uv sync
```

Then set this in claude_desktop_config.json (local checkout, needed to try MCP Apps UI before a release):

```json
{
  "mcpServers": {
    "redmine": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/mcp-redmine", "mcp-redmine"],
      "env": {
        "REDMINE_URL": "https://your-redmine-instance.example.com",
        "REDMINE_API_KEY": "your-api-key"
      }
    }
  }
}
```

MCP Apps UI files: `mcp_redmine/ui/{issues,issue,kanban}.html`. After HTML or tool changes, fully quit and restart Claude Desktop.

```
uv run pytest tests/ -q
```

## My Other LLM Projects

- **[MCP Alchemy](https://github.com/runekaagaard/mcp-alchemy)** - Connect Claude Desktop to databases for exploring schema and running SQL.
- **[MCP Notmuch Sendmail](https://github.com/runekaagaard/mcp-notmuch-sendmail)** - Email assistant for Claude Desktop using notmuch.
- **[MCP Show-on-Kindle](https://github.com/runekaagaard/mcp-show-on-kindle)** - Copy a file to a Kindle running KOReader and open it on screen.
- **[Diffpilot](https://github.com/runekaagaard/diffpilot)** - Multi-column git diff viewer with file grouping and tagging.
- **[Claude Local Files](https://github.com/runekaagaard/claude-local-files)** - Access local files in Claude Desktop artifacts.

## Contributing

Contributions are warmly welcomed! Whether it's bug reports, feature requests, documentation improvements, or code contributions - all input is valuable. Feel free to:

- Open an issue to report bugs or suggest features
- Submit pull requests with improvements
- Enhance documentation or share your usage examples
- Ask questions and share your experiences

The goal is to make Redmine project management with Claude even better, and your insights and contributions help achieve that.

## Acknowledgments

This project builds on the excellent work of others:

- [httpx](https://www.python-httpx.org/) - For handling HTTP requests
- [Redmine OpenAPI Specification](https://github.com/d-yoshi/redmine-openapi) - For the comprehensive API specification
- [Redmine](https://www.redmine.org/) - The flexible project management web application

## License

Mozilla Public License Version 2.0
