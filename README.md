# txtflow-cli

A local command-line tool and MCP stdio server for sending **single, approved SMS messages** through TxtFlow and checking their delivery status. TxtFlow sends SMS through the owner's paired Android phone.

This package is intentionally small and guarded: preview first, one recipient per send, a stable idempotency key, and read-only status checks.

## Scope and limitations (v1)

- **Send and status only.** The client uses only:
  - `POST /v1/messages`
  - `GET /v1/messages/{id}`
  - `GET /api/health` (public, no auth, for `doctor`)
- **Single approved sends only.** There is no bulk or batch sending, scheduling, contacts, threads, replies, templates, webhooks, usage endpoint, or retry endpoint. No automatic resend; send retries reuse the same idempotency key.
- **No silent delivery claims.** Statuses are `queued`, `fetched`, `sent`, `delivered`, `failed`. `sent` only means Android handed the SMS to the radio, not that it was delivered.
- **No interactive prompts.** The CLI never asks for confirmation mid-command and never sends without an explicit `send` invocation.
- Built with the official MCP Python SDK (`mcp` 2.x). In SDK 2.x the FastMCP server class was renamed to `MCPServer` (`mcp.server.mcpserver`), which this repo uses.

## Requirements

- Python 3.12 or newer
- `uv` (recommended) or `pip`

## Install

```bash
cd txtflow-cli
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]"
```

Or with `pip`:

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

This installs two console scripts in the virtual environment:

- `txtflow` — Typer CLI
- `txtflow-mcp` — MCP stdio server

Activate the environment or call `.venv/bin/txtflow` and `.venv/bin/txtflow-mcp` directly.

## Configuration

| Variable | Required | Meaning |
| --- | --- | --- |
| `TXTFLOW_BASE_URL` | Yes for `send`, `status`, `doctor` | Public origin of your own TxtFlow instance, for example `https://sms.example.com`. `http://` and `https://` only; no credentials, query string, or fragment. A trailing slash is removed. |
| `TXTFLOW_API_KEY` | Yes for `send`, `status`, `doctor` | API key from **TxtFlow Dashboard -> API keys**, starting with `tf_live_`. Needs `messages:write` for sends and `messages:read` for status. |

- `preview` needs no environment variables and makes no network call.
- Configuration is read from the process environment. The CLI does not load `.env` files automatically; use `set -a; source .env; set +a` (or export the variables) if you keep a local `.env`. `.env` is gitignored; `.env.example` contains placeholders only.
- The API key is stored in memory only, hidden from object representations, never printed, and never included in errors, logs, or MCP results. Do not pass the key as a command-line argument.
- HTTP requests use a fixed 15 second timeout and do not follow redirects. Set `TXTFLOW_BASE_URL` to the final URL (for example, the `https://` origin rather than an `http://` redirect).
- TxtFlow's default public send rate limit is 60 requests per minute per API key. Carrier and Android SMS limits apply separately.

## CLI usage

```text
txtflow [--json] COMMAND [ARGS]...
```

`--json` is a global option that emits machine-readable JSON on stdout. **Exact placement:** put it before the command (`txtflow --json send ...`) or after the command name (`txtflow send ... --json`); both work. Errors always go to stderr as plain `Error: ...` text, even with `--json`, and exit with code 1. Usage errors from Typer exit with code 2. Successful commands exit 0.

Only these commands exist: `version`, `doctor`, `preview`, `send`, `status`.

### `txtflow version`

```bash
txtflow version
# txtflow-cli 0.1.0

txtflow --json version
# {"name": "txtflow-cli", "version": "0.1.0"}
```

### `txtflow doctor`

Checks configuration, public connectivity, and API key acceptance without sending an SMS.

```bash
TXTFLOW_BASE_URL=https://sms.example.com \
TXTFLOW_API_KEY=tf_live_replace_with_your_key \
txtflow doctor
```

Checks performed:

1. **Config:** both variables are present and valid.
2. **Health:** `GET {TXTFLOW_BASE_URL}/api/health` with no auth header; expects HTTP 200 and `{"status":"ok"}`.
3. **Auth:** read-only `GET {TXTFLOW_BASE_URL}/v1/messages/00000000-0000-0000-0000-000000000000` with the Bearer key. `404` (probe message not found) or `200` means the key was accepted; `401`/`403`/other statuses fail. No message is ever created.

Human output:

```text
TxtFlow doctor for https://sms.example.com
  Config: OK - Configuration loaded.
  Health: OK - TxtFlow is healthy.
  Auth: OK - API key accepted (probe message not found).
Result: OK
```

Exit code is 0 only when all checks pass (`ok` is true); otherwise 1. With `--json` (including when config is missing) stdout is still a JSON report:

```json
{
  "ok": true,
  "baseUrl": "https://sms.example.com",
  "config": {"ok": true, "status": null, "skipped": false, "message": "Configuration loaded."},
  "health": {"ok": true, "status": 200, "skipped": false, "message": "TxtFlow is healthy."},
  "auth": {"ok": true, "status": 404, "skipped": false, "message": "API key accepted (probe message not found)."}
}
```

When config is incomplete, `health` and `auth` have `"ok": false, "skipped": true` and their messages say configuration is incomplete. Reader requests are single-attempt: doctor never retries.

### `txtflow preview`

Offline validation and preview. **Makes no network call, reads no API key, and sends nothing.**

```bash
txtflow preview \
  --to "+1 (555) 010-0001" \
  --body "Your order is ready for pickup." \
  --idempotency-key order-1042 \
  --metadata orderId=1042
```

Human output:

```text
Preview only: no message was sent.
  To: +15550100001
  Characters: 31
  Idempotency-Key: order-1042
  Device: (any available gateway)
  Metadata: orderId=1042
  Body:
    Your order is ready for pickup.
```

JSON output (`--json`):

```json
{
  "to": "+15550100001",
  "body": "Your order is ready for pickup.",
  "characters": 31,
  "idempotencyKey": "order-1042",
  "deviceId": null,
  "metadata": {"orderId": "1042"}
}
```

Options:

- `--to` (required): phone number. Spaces/punctuation are stripped, an optional leading `+` is kept, and 7 to 15 digits are required. No country code is guessed or added.
- `--body` or `--body-file` (exactly one required): body text or a UTF-8 file read as the body. Outer whitespace is trimmed; 1 to 4096 characters are required after trimming.
- `--idempotency-key` (required): 1 to 64 printable ASCII characters (outer whitespace trimmed). Use a stable value per logical message and reuse it on retries.
- `--device-id` (optional): gateway device UUID.
- `--metadata KEY=VALUE` (repeatable, optional): string metadata. At most 50 keys and 4 KB of JSON (encoded with ASCII escapes, matching the API's limit). Duplicate keys are rejected. Keys and values are trimmed; use `key=` for an empty value.
- `--json`: emit the JSON shape above.

Invalid input exits with code 1 and a clear message on stderr (never echoing the body). Missing `--body-file` or a directory path is reported by Typer as a usage error (exit code 2).

### `txtflow send`

Sends **one real SMS** through TxtFlow. Use only after explicit owner approval of the exact recipient and exact body.

```bash
TXTFLOW_BASE_URL=https://sms.example.com \
TXTFLOW_API_KEY=tf_live_replace_with_your_key \
txtflow send \
  --to "+1 (555) 010-0001" \
  --body "Your order is ready for pickup." \
  --idempotency-key order-1042 \
  --metadata orderId=1042
```

Options are the same as `preview` (`--to`, `--body` / `--body-file`, `--idempotency-key`, `--device-id`, `--metadata`, `--json`).

Human output (does not print the body or the API key):

```text
Message accepted by TxtFlow.
  ID: cff7636f-7ca3-4c46-b110-c40c25da229c
  To: +15550100001
  Status: queued
  Replayed: no
  Check status: txtflow status cff7636f-7ca3-4c46-b110-c40c25da229c
```

- HTTP `201`: a new message was created and queued (`"replayed": false`, human `Replayed: no`).
- HTTP `200`: the idempotency key matched an existing message (`"replayed": true`, human `Replayed: yes`); no new SMS was sent. Human output starts with `Replayed existing message (no new SMS was sent).`
- JSON output (`--json`): `{"message": {...}, "replayed": false}` where `message` is the full API message object. The JSON output includes the message body returned by the API, so treat stdout as sensitive. Full shape example:

```json
{
  "message": {
    "id": "cff7636f-7ca3-4c46-b110-c40c25da229c",
    "direction": "outbound",
    "status": "queued",
    "phoneNumber": "+15550100001",
    "body": "Your order is ready for pickup.",
    "deviceId": null,
    "deviceName": null,
    "failureCode": null,
    "errorMessage": null,
    "attempts": 0,
    "occurredAt": "2026-12-11T05:05:00+00:00",
    "queuedAt": "2026-12-11T05:05:00+00:00",
    "sentAt": null,
    "deliveredAt": null,
    "failedAt": null,
    "createdAt": "2026-12-11T05:05:00+00:00",
    "updatedAt": "2026-12-11T05:05:00+00:00",
    "retryOfId": null,
    "metadata": {"orderId": "1042", "source": "api"}
  },
  "replayed": false
}
```

Retries for `429`, `5xx`, and timeouts happen automatically inside `send` and always reuse the same idempotency key (see [Error and retry behavior](#error-and-retry-behavior)).

### `txtflow status`

Read-only status lookup. Never sends an SMS.

```bash
txtflow status cff7636f-7ca3-4c46-b110-c40c25da229c
txtflow status cff7636f-7ca3-4c46-b110-c40c25da229c --wait --timeout 120 --interval 5
txtflow status cff7636f-7ca3-4c46-b110-c40c25da229c --json
```

Arguments and options:

- `MESSAGE_ID`: required; must be a valid UUID (canonical lowercase used in the URL).
- `--wait`: poll until status is `delivered` or `failed`, or until `--timeout` expires. `sent` is **not** terminal; polling continues through `sent`.
- `--timeout SECONDS`: default `120`; must be greater than 0 and finite; used with `--wait`.
- `--interval SECONDS`: default `5`; must be greater than 0 and finite; used with `--wait`. The final sleep is shortened to the remaining time, and one last status read happens at the deadline.
- `--json`: emit `{"message": {...}, "timedOut": false}`. With `--wait`, `timedOut` is `true` if the timeout expired before `delivered`/`failed`; `message` is then the last known message.

**Exit code for a wait timeout:** `status --wait` exits 0 when polling finishes normally, including when `timedOut` is `true` (the HTTP reads succeeded). Check `timedOut` in JSON or the printed note. HTTP errors, invalid input, and configuration problems exit 1.

Human output includes ID, status, recipient, attempts, failure code/message when present, and available timestamps. When status is `sent`, it reminds you that `sent` is not a delivery confirmation:

```text
ID: cff7636f-7ca3-4c46-b110-c40c25da229c
Status: sent
To: +15550100001
Attempts: 1
Sent at: 2026-12-11T05:05:05+00:00
Note: "sent" means Android handed the SMS to the radio; it is not a delivery confirmation.
```

For a failed message, `Failure code:` and `Failure message:` lines show `failureCode` and `errorMessage`. For `queued`/`fetched`, a note reminds you the message has not reached `delivered` yet and suggests `--wait`. On timeout, a final line reports `Timed out waiting for a final status; last known status: <status>.`

The first status read happens immediately; then the client sleeps up to `--interval` seconds between reads and repeats until the message is terminal or the deadline is reached.

## JSON shapes

All JSON outputs go to stdout as pretty-printed UTF-8 JSON; errors go to stderr as plain text and exit 1. `message` uses the API's camelCase `MessageOut` shape shown above. `idempotencyKey`/`timedOut`/`baseUrl`/`characters` are the CLI's own keys.

| Command | JSON shape |
| --- | --- |
| `version` | `{"name": "txtflow-cli", "version": "0.1.0"}` |
| `doctor` | `{"ok", "baseUrl", "config": {"ok","status","skipped","message"}, "health": {...}, "auth": {...}}` |
| `preview` | `{"to", "body", "characters", "idempotencyKey", "deviceId", "metadata"}` |
| `send` | `{"message": {...}, "replayed": bool}` |
| `status` | `{"message": {...}, "timedOut": bool}` |

## MCP stdio server

`txtflow-mcp` runs an MCP server over stdio using the same core client. stdout is reserved for MCP JSON-RPC; the server never prints logs or banners to stdout. Do not run it interactively as a normal terminal tool; start it through an MCP client.

MCP client configuration snippet (stdio):

```json
{
  "mcpServers": {
    "txtflow": {
      "command": "/absolute/path/to/txtflow-cli/.venv/bin/txtflow-mcp",
      "args": [],
      "env": {
        "TXTFLOW_BASE_URL": "https://sms.example.com",
        "TXTFLOW_API_KEY": "tf_live_replace_with_your_key"
      }
    }
  }
}
```

Replace the path and values. Use your MCP client's secret interpolation or a local untracked config for the API key; never commit real credentials. Alternatively use `python -m txtflow_cli.mcp_server` with the virtual environment's Python. Config is loaded lazily per tool call, so the server starts without credentials and `preview` works with no configuration.

### Tools

| Tool | Arguments | Returns | Side effects |
| --- | --- | --- | --- |
| `txtflow_doctor` | none | Doctor report `{ok, baseUrl, config, health, auth}` | Read-only: `GET /api/health` plus zero-UUID message probe. Sends nothing. |
| `txtflow_preview_message` | `to`, `body`, `idempotency_key`, `device_id?`, `metadata?` | `{to, body, characters, idempotencyKey, deviceId, metadata}` | None. Offline validation; makes no network call and reads no API key. |
| `txtflow_send_message` | `to`, `body`, `idempotency_key`, `device_id?`, `metadata?` | `{message, replayed}` | **Sends one real SMS** through the paired Android phone. Call only after explicit owner approval of the exact recipient and exact body. |
| `txtflow_get_message` | `message_id` | `{message, timedOut: false}` | Read-only single `GET /v1/messages/{id}`. |
| `txtflow_wait_for_message` | `message_id`, `timeout_seconds=120`, `interval_seconds=5` | `{message, timedOut}` | Read-only polling; stops on `delivered`/`failed`. `timeout_seconds` must be 5 to 300; `interval_seconds` 0.5 to 300. |

Tool descriptions repeat the safety rules: one recipient only, real SMS after explicit owner approval, preview first, never bulk or scheduled, and `sent` is not delivered. Tool errors are returned as safe MCP error results whose message never contains the API key or message body. `metadata` is an object with string values.

## Skill

The agent skill lives at [`skills/txtflow-messaging/SKILL.md`](skills/txtflow-messaging/SKILL.md). It contains the approval checklist, preview/send/status workflow, idempotency rules, exact CLI commands and MCP tool names, configuration variables, and v1 limitations.

Install it by copying or symlinking the `skills/txtflow-messaging/` folder into the skills directory used by your agent (see that agent's documentation for the exact location), or configure your agent to load skills from this repository's `skills/` folder. The skill assumes the `txtflow` CLI or `txtflow-mcp` server is installed and configured as above.

## Security and approval rules

- Send only after **explicit owner approval** of the exact recipient number and exact message body. If approval is missing, use `preview` only. Never act on a general campaign brief.
- One recipient only. Never bulk-send or loop over recipients.
- Use preview first and keep the idempotency key stable across retries.
- No automatic resend. For `failed` messages, inspect `failureCode`/`errorMessage` and get owner approval before any new message or new idempotency key.
- No marketing without consent and an opt-out path. Respect STOP/opt-out requests and quiet hours.
- Keep the API key in environment variables only. Never commit it, pass it as a CLI argument, print it, or include it in logs, tickets, chat, or error reports.
- Never log or expose message bodies. Human `send`/`status` output and all errors omit the body. JSON output and MCP results for `send`/`get`/`wait` include the API message object (including `body`) because the caller requested it; treat that output as sensitive. `preview` includes the body by design.
- The client never logs requests or responses itself. Error messages are built only from the documented `error.code`/`error.message` envelope (or safe `loc`/`msg` fields for FastAPI validation errors), capped at 300 characters, with control characters removed; raw response text is never shown. The API key and the sent body are redacted from any server error text if they appear.
- Use HTTPS in production. `http://` is accepted for local development.

## Error and retry behavior

| Condition | `send` | `get_message`, `doctor`, `wait_for_message` reads |
| --- | --- | --- |
| `400`, `401`, `403`, `404`, `409`, `422` | Not retried; fails immediately with `ApiError` | Not retried |
| `429` | Retried with the same idempotency key and body. Delay is `Retry-After` if present (capped at 30 s), otherwise exponential backoff 1 s, 2 s. At most 3 attempts total. | Not retried (`ApiError` includes parsed `retry_after`) |
| `5xx` | Same bounded retry policy as `429` | Not retried |
| Timeout (15 s per request) | Retried with the same key; backoff 1 s, 2 s; at most 3 attempts total. Final error says to retry with the same idempotency key. | Single attempt; `RequestTimeoutError` |
| Connection error | Not retried; `NetworkError` | Single attempt; `NetworkError` |
| Unexpected redirect or 2xx other than 200/201 | Not retried; fails as an API error | Not retried |
| Invalid JSON or missing `id`/`status` | `ResponseError` with no raw body | `ResponseError` with no raw body |

- `Retry-After` accepts numeric seconds or an HTTP-date; values are clamped to 0 to 30 seconds.
- After retries are exhausted for `429`/`5xx`, `RetryExhaustedError` reports the server's safe message, status code, and attempts (for example, `Gave up after 3 attempts (HTTP 503).`). After a send timeout, the CLI prints a message recommending a retry with the **same** idempotency key.
- Manual recovery after a send timeout or `5xx`: run `send` again with the same idempotency key. TxtFlow returns `200` with the existing message if it was accepted, or `201` if it was not; it never creates a duplicate for the same key.
- `wait_for_message` does not swallow errors from status reads; an error stops the wait and is reported. On timeout, it returns the last message with `timed_out=True`.
- CLI exit codes: `0` success (including `status --wait` timing out), `1` error/HTTP failure/config/validation, `2` Typer usage error (missing required option, unknown command, bad option type, missing `--body-file` path).
- The API has no read-side idempotency; status reads are plain single `GET` requests. Polling uses the configured interval, not tight looping.

## Development, tests, and lint

All tests are offline: HTTP is mocked with `httpx.MockTransport`, waits use an injected clock and sleep, and the optional stdio handshake test starts the real MCP subprocess but calls only offline `preview` / config-error `doctor`. No test uses real credentials or calls the real TxtFlow API.

```bash
cd txtflow-cli
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]"

.venv/bin/pytest
.venv/bin/ruff check .
.venv/bin/ruff format --check .
```

Optional read-only local health smoke (no API key, no send):

```bash
curl -sS http://127.0.0.1:8000/api/health
```

Do **not** call `/v1/messages` against a real API during tests or smoke checks. The test suite is the verification path; `pytest` should report all tests passing.

## Project layout

```text
txtflow-cli/
  pyproject.toml
  README.md
  .gitignore
  .env.example
  skills/txtflow-messaging/SKILL.md
  src/txtflow_cli/
    __init__.py
    py.typed
    config.py        # TXTFLOW_BASE_URL / TXTFLOW_API_KEY loading and validation
    errors.py        # safe error types (no keys or bodies)
    validation.py    # phone/body/key/device/metadata/message-ID rules, SendRequest
    models.py        # Message, SendResult, WaitResult
    client.py        # TxtFlowClient, retry policy, wait_for_message, doctor
    cli.py           # Typer CLI (txtflow)
    mcp_server.py    # MCP stdio server (txtflow-mcp)
  tests/
    support.py
    test_config_and_validation.py
    test_client_send.py
    test_client_status_wait_doctor.py
    test_cli.py
    test_mcp_server.py
    test_mcp_stdio.py
```

## Implementation notes

- **MCP SDK version:** `mcp` 2.4.1 installs cleanly with Python 3.12 and provides `MCPServer`; `mcp.server.fastmcp` from 1.x no longer exists in that release. Using `MCPServer` keeps the server on the current official SDK without pinning an older major version.
- **Body handling:** leading and trailing whitespace is trimmed before validation and sending, matching the TxtFlow service's own body cleaning, so the preview character count matches what is sent.
- **Metadata values:** the public API accepts a JSON object, while this CLI and MCP surface accept string values only (enough for ids and tags, and what `--metadata key=value` can express).
- **Retries:** only `send` retries, and only for `429`, `5xx`, and timeouts, with a fixed 3-attempt bound. Status, wait reads, and doctor checks are single-attempt so read-side errors surface immediately.
- **Idempotency key character set:** printable ASCII only, because it travels in an HTTP header.
- **`status --wait` timeout exit code:** 0, with `timedOut: true` and a human timeout note. This distinguishes a completed polling window from an HTTP/config failure.
