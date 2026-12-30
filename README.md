# txtflow-cli

A local command-line tool and MCP stdio server for sending **single, approved SMS messages** through TxtFlow and checking their delivery status. TxtFlow sends SMS through the owner's paired Android phone.

This package is intentionally small and guarded: preview first, one recipient per send, a stable idempotency key, and read-only status checks.

## Scope and limitations (v1)

- **Send and status only.** The client uses only:
  - `POST /v1/messages`
  - `GET /v1/messages/{id}`
  - `GET /api/health` (public, no auth, for `doctor`)
- **Single approved sends only.** TxtFlow's public API v1 and this CLI/MCP have no bulk or batch sending, scheduling, contacts, threads, replies, webhooks, usage endpoint, or retry endpoint. TxtFlow itself can receive inbound SMS and dashboard replies, but this CLI/MCP and TxtFlow's public API v1 cannot read replies, contacts, or threads. No automatic resend; send retries reuse the same idempotency key.
- **No template placeholders in message bodies.** TxtFlow's public send endpoint substitutes `{var}`, `{{var}}`, and `[var]` placeholders from workspace, contact, and metadata on the server. This client rejects any body matching that pattern so preview matches what is sent; rewrite the message without brace or bracket placeholders. The check applies to `preview`, `send`, the CLI, and MCP tools. It is a client-side guard only: other API clients are not protected.
- **Reserved metadata key.** TxtFlow sets `source=api` internally on public sends and overwrites any client value, so this CLI and MCP reject a client-supplied `source` metadata key before preview or send. Other metadata keys are allowed, and returned messages may include the API-added `source=api`.
- **No silent delivery claims.** Statuses are `queued`, `fetched`, `sent`, `delivered`, `failed`. `sent` only means Android handed the SMS to the radio, not that it was delivered.
- **No consent, reply, or opt-out handling in this tool.** TxtFlow itself can receive inbound SMS and show dashboard replies, but this CLI/MCP and TxtFlow's public API v1 cannot read replies, contacts, or threads, and the tool cannot enforce STOP/opt-out requests or quiet hours. The operator or agent must check an operator-maintained suppression list and recipient-local quiet hours outside this CLI/MCP before preview or send, and stop if no reliable check exists. Record any STOP/opt-out manually and never send to that recipient.
- **No interactive prompts.** The CLI never asks for confirmation mid-command and never sends without an explicit `send` invocation.
- Built with the official MCP Python SDK (`mcp` 2.x). In SDK 2.x the FastMCP server class was renamed to `MCPServer` (`mcp.server.mcpserver`), which this repo uses.

## Requirements

- Python 3.12 or newer
- `uv` (recommended, lockfile available) or `pip`

## Install

With `uv` and the committed `uv.lock`:

```bash
cd txtflow-cli
uv sync --extra dev
```

`uv sync` creates `.venv` from the lockfile and installs the project plus the dev tools. `uv.lock` pins the resolved versions within the dependency ranges in `pyproject.toml` (`httpx>=0.27,<1`, `mcp>=2.4,<3`, `typer>=0.12,<1`, `pytest>=8,<10`, `ruff>=0.6,<1`). Check lockfile freshness with `uv lock --check`. After changing `pyproject.toml`, run `uv lock` and `uv sync --extra dev`.

Or with `pip` (ranges from `pyproject.toml`, not the lockfile):

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

This installs two console scripts in the virtual environment:

- `txtflow`, the Typer CLI
- `txtflow-mcp`, the MCP stdio server

Activate the environment or call `.venv/bin/txtflow` and `.venv/bin/txtflow-mcp` directly.

## Configuration

| Variable | Required | Meaning |
| --- | --- | --- |
| `TXTFLOW_BASE_URL` | Yes for `send`, `status`, `doctor` | Public origin of your own TxtFlow instance, for example `https://sms.example.com`. Must be `https://`, or plain `http://` only for loopback hosts (`localhost`, `127.0.0.1`, `::1`). Remote `http://` is rejected unless `TXTFLOW_ALLOW_INSECURE_HTTP=1` is set for trusted local development. Hostnames and numeric ports `1..65535` are validated; credentials, query strings, and fragments (including a trailing bare `?` or `#`) are rejected. A trailing slash is removed. |
| `TXTFLOW_API_KEY` | Yes for `send`, `status`, `doctor` | API key from **TxtFlow Dashboard -> API keys**, starting with `tf_live_`. Needs `messages:write` for sends and `messages:read` for status and doctor. Printable ASCII without spaces; stored in memory only. |
| `TXTFLOW_READ_ONLY` | No | Shared by CLI and MCP. Truthy values `1`, `true`, `yes`, `on` disable real SMS sends with a safe configuration error before any HTTP request. Falsy values `0`, `false`, `no`, `off`, or empty allow sends. Any other value is rejected as invalid configuration. `preview`, `status`, and `doctor` still work. |
| `TXTFLOW_ALLOW_INSECURE_HTTP` | No | Development-only override. Set to exactly `1` to allow plain `http://` to a non-loopback host. Anything else leaves remote `http://` rejected. Do not use with a real API key. |

- `preview` needs no environment variables and makes no network call.
- Configuration is read from the process environment. The CLI does not load `.env` files automatically; use `set -a; source .env; set +a` (or export the variables) if you keep a local `.env`. `.env` is gitignored; `.env.example` contains placeholders only and lists the variables needed for send, status, and doctor, not preview.
- The API key is hidden from object representations, never printed, and never included in errors, logs, or MCP results. Do not pass the key as a command-line argument.
- HTTP requests use a fixed 15 second timeout, applied by `httpx` separately to each connect, read, write, and pool phase, and do not follow redirects. Wait polls use `min(15 seconds, remaining wait budget)` for that per-phase timeout. A send normally allows about 105 seconds before small overhead: three 15 second request timeouts (one per attempt) plus two capped 30 second `Retry-After` delays. Because each 15 second request timeout applies to each connect, read, write, and pool phase, slow network phases can push a send beyond 105 seconds; this is not a hard ceiling. Set `TXTFLOW_BASE_URL` to the final URL (for example, the `https://` origin rather than an `http://` redirect).
- TxtFlow's default public send rate limit is 60 requests per minute per API key. Carrier and Android SMS limits apply separately.
- Configuration is validated when a command or tool needs it. Invalid URLs such as `http://[::1`, `https://127.0.0.1:bad`, or `https://example.com:abc` produce a safe configuration error, not a traceback.

## CLI usage

```text
txtflow [--json] COMMAND [ARGS]...
```

`--json` is a global option that emits machine-readable JSON on stdout. Put it before the command (`txtflow --json send ...`) or after the command name (`txtflow send ... --json`); both work. Ordinary command errors go to stderr as plain `Error: ...` text, even with `--json`, and exit with code 1. Usage errors from Typer exit with code 2. Successful commands exit 0. The exception is `doctor`: its failures are part of the report on stdout (JSON with `--json`) and exit 1 when `ok` is false.

Only these commands exist: `version`, `doctor`, `preview`, `send`, `status`.

### `txtflow version`

```bash
txtflow version
# txtflow-cli 0.1.0

txtflow --json version
# {"name": "txtflow-cli", "version": "0.1.0"}
```

### `txtflow doctor`

Checks configuration, public connectivity, and API key acceptance without sending an SMS. It verifies **read access only** and does not test `messages:write`: a read-only key can pass doctor and still fail `send` with HTTP 403.

```bash
TXTFLOW_BASE_URL=https://sms.example.com \
TXTFLOW_API_KEY=tf_live_replace_with_your_key \
txtflow doctor
```

Checks performed:

1. **Config:** all set variables are valid (including URL, key, read-only flag, and insecure HTTP override).
2. **Health:** `GET {TXTFLOW_BASE_URL}/api/health` with no auth header; expects HTTP 200 and JSON `{"status":"ok"}`.
3. **Auth:** read-only `GET {TXTFLOW_BASE_URL}/v1/messages/00000000-0000-0000-0000-000000000000` with the Bearer key. **Only** HTTP `404` with a valid TxtFlow error envelope (`error.code == "not_found"` and a string `error.message`) is accepted. `200` fails, unparsed or HTML `404` fails, and `401`/`403`/other statuses fail. No message is ever created.

Human output:

```text
TxtFlow doctor for https://sms.example.com
  Config: OK - Configuration loaded.
  Health: OK - TxtFlow is healthy.
  Auth: OK - API key accepted for read access (probe message not found). Doctor does not test messages:write.
Result: OK
```

Exit code is 0 only when all checks pass (`ok` is true); otherwise 1. **Doctor failures report on stdout** (with `--json`, including when config is missing or invalid, stdout is still a JSON report), while ordinary command errors go to stderr:

```json
{
  "ok": true,
  "baseUrl": "https://sms.example.com",
  "config": {"ok": true, "status": null, "skipped": false, "message": "Configuration loaded."},
  "health": {"ok": true, "status": 200, "skipped": false, "message": "TxtFlow is healthy."},
  "auth": {"ok": true, "status": 404, "skipped": false, "message": "API key accepted for read access (probe message not found). Doctor does not test messages:write."}
}
```

When config is missing or invalid, `health` and `auth` have `"ok": false, "skipped": true` and their messages say configuration is incomplete. Doctor reads are single-attempt: doctor never retries. Timeouts, connection failures, decoding errors, and malformed responses are reported in the relevant check with `ok: false`, never as a traceback. `TXTFLOW_READ_ONLY=1` does not block doctor.

### `txtflow preview`

Offline validation and preview. **Makes no network call, reads no API key, and sends nothing.**

```bash
txtflow preview \
  --to "+1 (555) 010-0001" \
  --body "Your order is ready for pickup." \
  --idempotency-key lead-1042-sms-1 \
  --metadata orderId=1042
```

Human output:

```text
Preview only: no message was sent.
  To: +15550100001
  Characters: 31
  Idempotency-Key: lead-1042-sms-1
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
  "idempotencyKey": "lead-1042-sms-1",
  "deviceId": null,
  "metadata": {"orderId": "1042"}
}
```

Preview output includes the exact body because owner approval requires it. **Treat preview stdout (especially `--json`) as sensitive**: show it only to the approving owner, not to logs, tickets, unrelated chat, or broad channels.

Options:

- `--to` (required): phone number. All non-digit characters, including letters and extra `+` signs, are discarded; only a single leading `+` is preserved. 7 to 15 digits are required. No country code is guessed or added.
- `--body` or `--body-file` (exactly one required): body text or a UTF-8 file read as the body. Outer whitespace is trimmed; 1 to 4096 characters are required after trimming. Bodies containing TxtFlow template placeholders (`{{var}}`, `{var}`, or `[var]`, where `var` is one or more letters, digits, underscores, or dots, with optional spaces inside the braces or brackets) are rejected with a safe error that does not echo the body, because server-side substitution makes an exact preview impossible. Plain unmatched braces and brackets are allowed. Prefer `--body-file` for sensitive bodies to avoid exposing the text in shell history or process arguments.
- `--idempotency-key` (required): 1 to 64 printable ASCII characters (outer whitespace trimmed). Use a stable value per logical message and reuse it only for retries of the exact same request.
- `--device-id` (optional): gateway device UUID.
- `--metadata KEY=VALUE` (repeatable, optional): string metadata. At most 50 keys and 4 KB of JSON (encoded with ASCII escapes, matching the API's limit). Duplicate keys are rejected. The key `source` is reserved by TxtFlow and rejected with a safe validation error that does not echo the value; TxtFlow adds `source=api` internally, so it may appear in returned message metadata even though clients cannot supply it. Keys and values are trimmed; use `key=` for an empty value.
- `--json`: emit the JSON shape above (sensitive: includes body and metadata).

Invalid input exits with code 1 and a clear message on stderr (never echoing the body). Missing `--body-file` or a directory path is reported by Typer as a usage error (exit code 2).

### `txtflow send`

Sends **one real SMS** through TxtFlow. Use only after explicit per-call owner approval of the exact previewed recipient, exact body, idempotency key, device, and metadata. Preview first; if anything changes, preview again and get approval again.

```bash
TXTFLOW_BASE_URL=https://sms.example.com \
TXTFLOW_API_KEY=tf_live_replace_with_your_key \
txtflow send \
  --to "+1 (555) 010-0001" \
  --body "Your order is ready for pickup." \
  --idempotency-key lead-1042-sms-1 \
  --metadata orderId=1042
```

Options are the same as `preview` (`--to`, `--body` / `--body-file`, `--idempotency-key`, `--device-id`, `--metadata`, `--json`). All validation rules, including template placeholder rejection and the reserved metadata key `source`, apply before any HTTP request. When `TXTFLOW_READ_ONLY` is truthy, `send` exits 1 with a safe configuration error and makes no request.

Human output (does not print the body or the API key):

```text
Message accepted by TxtFlow.
  ID: cff7636f-7ca3-4c46-b110-c40c25da229c
  To: +15550100001
  Status: queued
  Replayed: no
  Idempotency-Key: lead-1042-sms-1
  Check status: txtflow status cff7636f-7ca3-4c46-b110-c40c25da229c
```

- HTTP `201`: a new message was created and queued (`"replayed": false`, human `Replayed: no`).
- HTTP `200`: the idempotency key matched an existing message (`"replayed": true`, human `Replayed: yes`); no new SMS was sent. Human output starts with `Replayed existing message (no new SMS was sent).`
- **Replay verification:** TxtFlow returns any existing message for a reused key without comparing request fields, so the client verifies each `200`/`201` response against the request before reporting success: direction must be `outbound`; `phoneNumber` must equal the normalized requested number; `body` must equal the trimmed requested body; a requested `deviceId` must match; every requested metadata key/value must match (the API adds `source=api` internally; clients cannot supply `source`); and status must be one of `queued`, `fetched`, `sent`, `delivered`, `failed`. A `200` mismatch raises a safe conflict error (`IdempotencyConflictError`, status `409`, code `idempotency_key_mismatch`) saying the key was already used for a different message, no new SMS was sent, and not to reuse this key. A `201` mismatch raises a safe `ResponseError` saying the returned message does not match the request and to check TxtFlow before retrying with the same key. These errors never echo the body, recipient, device, or metadata values. This guard protects only this client; other API clients are not protected.
- JSON output (`--json`): `{"message": {...}, "replayed": false, "idempotencyKey": "lead-1042-sms-1"}` where `message` is the full API message object. The JSON output includes the message body and metadata returned by the API, so treat stdout as sensitive. Full shape example:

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
  "replayed": false,
  "idempotencyKey": "lead-1042-sms-1"
}
```

Retries for `429`, `5xx`, and send timeouts happen automatically inside `send` and always reuse the same idempotency key, body, and payload (see [Error and retry behavior](#error-and-retry-behavior)).

### `txtflow status`

Read-only status lookup. Never sends an SMS.

```bash
txtflow status cff7636f-7ca3-4c46-b110-c40c25da229c
txtflow status cff7636f-7ca3-4c46-b110-c40c25da229c --wait --timeout 120 --interval 5
txtflow status cff7636f-7ca3-4c46-b110-c40c25da229c --json
```

Arguments and options:

- `MESSAGE_ID`: required; must be a valid UUID (canonical lowercase used in the URL).
- `--wait`: poll until status is `delivered` or `failed`, or until the wait budget (`--timeout`) is used up. `sent` is **not** terminal; polling continues through `sent`.
- `--timeout SECONDS`: wait budget for `--wait`, default `120`, allowed range `5` to `300` inclusive, finite. Without `--wait`, it is ignored and not range-validated (the option still has to parse as a number).
- `--interval SECONDS`: seconds between polls with `--wait`, default `5`, allowed range `2` to `300` inclusive, finite. Without `--wait`, it is ignored and not range-validated (the option still has to parse as a number).
- `--json`: emit `{"message": {...}, "timedOut": false}`. With `--wait`, `timedOut` is `true` if the budget ran out before `delivered`/`failed`; `message` is then the last known message.

**Wait budget semantics:** `--timeout` is a **polling budget**, not a hard process deadline. The first status read starts immediately. Each status read is single-attempt. The deadline gates sleeps and new poll starts: sleeps are shortened to the remaining budget and **no status read starts once the deadline is reached**. Each status read's HTTP timeout is capped to `min(15 seconds, remaining budget)`, including the first read, but `httpx` applies that timeout per connect, read, write, and pool phase, so a single read and the total wall-clock time can exceed the polling budget. If the overall budget expires while polling and a last known message exists, the result is that last message with `timedOut: true`. If the initial read times out before any status is known, the command exits 1 with a timeout error. If a later poll times out, the last known message is returned with `timedOut: true`. For MCP hosts, see [MCP host tool-call timeouts](#mcp-host-tool-call-timeouts).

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

For a failed message, `Failure code:` and `Failure message:` lines show `failureCode` and `errorMessage`. For `queued`/`fetched`, a note reminds you the message has not reached `delivered` yet and suggests `--wait`. On timeout, a final line reports `Timed out waiting for a final status; last known status: <status>.` Human `status` output never prints the message body.

## JSON shapes and sensitive output

All JSON outputs go to stdout as pretty-printed UTF-8 JSON. Ordinary command errors go to stderr as plain text and exit 1; `doctor` failures are printed as its JSON report on stdout and exit 1. `message` uses the API's camelCase `MessageOut` shape shown above. `idempotencyKey`/`timedOut`/`baseUrl`/`characters` are the CLI's own keys.

| Command | JSON shape |
| --- | --- |
| `version` | `{"name": "txtflow-cli", "version": "0.1.0"}` |
| `doctor` | `{"ok", "baseUrl", "config": {"ok","status","skipped","message"}, "health": {...}, "auth": {...}}` |
| `preview` | `{"to", "body", "characters", "idempotencyKey", "deviceId", "metadata"}` |
| `send` | `{"message": {...}, "replayed": bool, "idempotencyKey": str}` |
| `status` | `{"message": {...}, "timedOut": bool}` |

**Sensitive outputs:** `preview` (human and JSON), `send --json`, and `status --json` include the message body, and JSON outputs also include phone numbers and metadata. Treat them as sensitive: show the body only to the approving owner in the required preview, and do not paste these outputs into logs, tickets, unrelated chat, or broad channels. CLI human `send` and `status` output omit the body. MCP `send`, `get`, and `wait` return a minimal status without body, metadata, phone number, or device fields.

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
        "TXTFLOW_API_KEY": "tf_live_replace_with_your_key",
        "TXTFLOW_READ_ONLY": "1"
      }
    }
  }
}
```

- Replace the path and values. Keep real MCP config with secrets **untracked and outside the repo**; `.mcp.json`, `mcp.json`, `.mcp/`, `.cursor/`, `.claude/settings.local.json`, `.windsurf/`, and `.continue/` are gitignored here, but prefer secret interpolation or a config stored outside the repository. Never commit real credentials.
- **Environment inheritance:** MCP hosts differ. Some pass only the `env` block in the server entry, others merge the host process environment. Set `TXTFLOW_*` explicitly in the server entry, or launch the host with those variables, and remember that `TXTFLOW_READ_ONLY=1` in either place blocks real sends. Config is loaded lazily per tool call, so the server starts without credentials and `preview` works with no configuration.
- Locally, register the server read-only first (`TXTFLOW_READ_ONLY=1`) and complete review before allowing real sends. Alternatively use `python -m txtflow_cli.mcp_server` with the virtual environment's Python.

### MCP host tool-call timeouts

- MCP hosts may enforce their own per-call timeout and cancel a tool call at that timeout, before the server-side polling budget or retry policy finishes.
- Configure the host tool timeout above the chosen wait budget (maximum 300 seconds) with margin, or choose a wait budget comfortably below the host timeout. `timeout_seconds` is a polling budget, not a hard process deadline; see [Wait budget semantics](#wait-budget-semantics).
- A `txtflow_send_message` call normally allows about 105 seconds before small overhead: three 15 second request timeouts (one per attempt) plus two capped 30 second `Retry-After` delays. Each 15 second request timeout applies to each connect, read, write, and pool phase, so slow network phases can push a send beyond 105 seconds; this is not a hard ceiling. Configure the host send-tool timeout above that with generous margin for per-phase overrun.
- If the host cancels a wait, no SMS is involved; check status again later. If the host cancels a send, treat the outcome as unknown: do not switch keys, check status if you have a message ID, or retry with the exact same recipient, body, and idempotency key.

### Tools

| Tool | Annotations (title; readOnlyHint / destructiveHint / idempotentHint / openWorldHint) | Arguments | Returns | Side effects |
| --- | --- | --- | --- | --- |
| `txtflow_doctor` | `TxtFlow Doctor`; true / false / true / true | none | Doctor report `{ok, baseUrl, config, health, auth}` | Read-only: `GET /api/health` plus zero-UUID message probe. Only a valid TxtFlow `404 not_found` envelope is accepted. Verifies read access only; does not test `messages:write`. Sends nothing. |
| `txtflow_preview_message` | `Preview TxtFlow Message`; true / false / true / false | `to`, `body`, `idempotency_key`, `device_id?`, `metadata?` | `{to, body, characters, idempotencyKey, deviceId, metadata}` | None. Offline validation; no network call and no API key. Includes exact body for owner approval; **sensitive**. |
| `txtflow_send_message` | `Send TxtFlow SMS`; false / true / true / true | `to`, `body`, `idempotency_key`, `device_id?`, `metadata?` | `{message: <status DTO>, replayed, idempotencyKey}` | **Sends one real SMS** through the paired Android phone. Call only after explicit per-call owner approval of the exact previewed recipient, exact body, key, device, and metadata. Blocked when `TXTFLOW_READ_ONLY` is truthy. |
| `txtflow_get_message` | `Get TxtFlow Message Status`; true / false / true / true | `message_id` | `{message: <status DTO>, timedOut: false}` | Read-only single `GET /v1/messages/{id}`. |
| `txtflow_wait_for_message` | `Wait for TxtFlow Message`; true / false / true / true | `message_id`, `timeout_seconds=120`, `interval_seconds=5` | `{message: <status DTO>, timedOut}` | Read-only polling; stops on `delivered`/`failed`. `timeout_seconds` 5 to 300, `interval_seconds` 2 to 300. `timeout_seconds` is a polling budget, not a hard wall-clock deadline; same deadline gating and per-read timeout cap as CLI `--wait`. Hosts may cancel at their own tool timeout; see [MCP host tool-call timeouts](#mcp-host-tool-call-timeouts). |

**Minimal status DTO** returned by MCP `send`, `get`, and `wait`:

```json
{
  "id": "cff7636f-7ca3-4c46-b110-c40c25da229c",
  "direction": "outbound",
  "status": "sent",
  "failureCode": null,
  "errorMessage": null,
  "attempts": 1,
  "queuedAt": "2026-12-11T05:05:00+00:00",
  "sentAt": "2026-12-11T05:05:05+00:00",
  "deliveredAt": null,
  "failedAt": null,
  "createdAt": "2026-12-11T05:05:00+00:00",
  "updatedAt": "2026-12-11T05:05:05+00:00"
}
```

It omits `body`, `metadata`, `phoneNumber`, `deviceId`, `deviceName`, `occurredAt`, and `retryOfId`. `txtflow_preview_message` still returns the exact body because owner approval requires it.

**Annotations are hints only.** MCP tool annotations (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) help hosts and agents choose tools; they do not enforce anything. The host and agent must independently require explicit per-call owner approval of the exact previewed values before calling `txtflow_send_message`; the server cannot prove approval happened. The server also cannot read replies, contacts, or threads (TxtFlow itself can receive inbound SMS and dashboard replies), and cannot enforce consent, STOP/opt-out suppression, or quiet hours: check an operator-maintained suppression list and quiet hours manually outside this CLI/MCP before preview or send, and stop if no reliable check exists.

Tool descriptions repeat the safety rules: one recipient only, real SMS after explicit per-call owner approval, preview first and re-preview after any change, never bulk or scheduled, template placeholders rejected, the reserved metadata key `source` rejected, `sent` is not delivered, minimal status output, and the wait budget's limits. Tool errors are returned as safe MCP error results whose message never contains the API key, message body, recipient, metadata values, or raw server text. `metadata` is an object with string values; the key `source` is reserved by TxtFlow and rejected. Server-side variables such as `TXTFLOW_READ_ONLY` are read from the server process environment, not from tool arguments.

## Skill

The agent skill lives at [`skills/txtflow-messaging/SKILL.md`](skills/txtflow-messaging/SKILL.md). It contains the approval checklist, STOP/opt-out and quiet-hours preflight, preview-then-approve workflow, idempotency and ambiguous-failure rules, exact CLI commands and MCP tool names, configuration variables, privacy rules, and public API/CLI/MCP v1 limitations.

Install it by copying or symlinking the `skills/txtflow-messaging/` folder into the skills directory used by your agent (see that agent's documentation for the exact location), or configure your agent to load skills from this repository's `skills/` folder. The skill assumes the `txtflow` CLI or `txtflow-mcp` server is installed and configured as above.

## Security and approval rules

- **Approval first, exact values.** Send only after explicit per-call owner approval of the exact previewed recipient, exact message body, idempotency key, device (or "any available gateway"), and metadata. If anything changes, run preview again and get approval again. If approval is missing, use preview only. Never act on a general campaign brief. This applies to CLI and MCP use; MCP annotations and tool descriptions are reminders, not enforcement.
- **One recipient, one message.** Never bulk-send, loop over recipients, or schedule. TxtFlow's public API v1 and this CLI/MCP have no contacts, threads, replies, templates, webhooks, scheduling, bulk sending, or retry endpoints. TxtFlow itself can receive inbound SMS and dashboard replies, but this CLI/MCP and the public API v1 cannot read replies, contacts, or threads. Stop and tell the owner when asked for those.
- **Preview first, stable key.** Preview with the exact proposed key, device, and metadata. Reuse that same key, body, and payload only for retries of that exact request. A changed recipient, body, device, or metadata is a different message and needs a new key and new approval.
- **STOP, opt-out, consent, and quiet hours.** TxtFlow itself can receive inbound SMS and dashboard replies, but this CLI/MCP and TxtFlow's public API v1 cannot read replies, contacts, or threads, and the tool cannot enforce consent or quiet hours. Before preview or send, check an operator-maintained suppression list (STOP/opt-out requests) and recipient-local quiet hours outside this CLI/MCP. For marketing, require documented consent and a working opt-out path. If no reliable check exists, stop. Record any STOP/opt-out manually in the operator's list and never send to that recipient again. No unsolicited marketing.
- **No automatic resend.** After a `failed` message, inspect `failureCode`/`errorMessage` and get owner approval before any new message or new idempotency key. Only a post-transmission transport drop or protocol error, a timeout after automatic retries, a malformed or unreadable `200`/`201`, and an exhausted `5xx` after automatic retries are ambiguous send failures; for those, do not switch keys and follow [Error and retry behavior](#error-and-retry-behavior). An exhausted `429` is a known rate-limit rejection: wait, then retry with the same key and payload. Known `400`, `401`, `403`, `404`, `409`, and `422` responses and a `200` replay mismatch (`409 idempotency_key_mismatch`) are definite rejections or conflicts, not ambiguous; they must not trigger a new-key resend without first fixing the cause and following the preview and approval rules.
- **Protect secrets and content.** Keep the API key in environment variables only. Never commit it, pass it as a CLI argument, print it, or include it in logs, errors, tickets, unrelated chat, or broad channels. Message bodies and metadata belong only in the required preview shown to the approving owner; never put them in logs, errors, tickets, unrelated chat, or broad channels. Human CLI `send`/`status` output and all errors omit the body. `preview` (CLI/MCP), CLI `--json`, and MCP preview results are sensitive because they contain the body; MCP `send`/`get`/`wait` return a minimal status DTO without body, metadata, phone number, or device fields. Prefer `--body-file` for sensitive bodies to avoid command-line exposure.
- **Redaction and safe errors.** The client never logs requests or responses itself. Error messages are built only from the documented `error.code`/`error.message` envelope, real TxtFlow `422` `error.fields` entries (field name plus message), or legacy `detail` `loc`/`msg` fields (never `input`). Text is capped at 300 characters with control characters removed; raw response text is never shown. The API key, message body, normalized and raw recipient input, and all metadata values are replaced with `[redacted]` if a server error echoes them. Replay-mismatch and template-placeholder errors never echo message content.
- **HTTPS and URL safety.** Use HTTPS in production. Plain `http://` is accepted only for loopback hosts (`localhost`, `127.0.0.1`, `::1`) for local development. Remote `http://` is rejected unless `TXTFLOW_ALLOW_INSECURE_HTTP=1` is set explicitly for trusted local development; never combine that override with a real key. Hostnames, ports, and brackets are validated, and invalid URLs produce safe configuration errors.
- **Read-only mode.** `TXTFLOW_READ_ONLY=1` (or `true`/`yes`/`on`) disables real sends in both CLI and MCP before any HTTP request. Preview, status, and doctor remain available. Use it for local review and QA.
- **Doctor scope.** Doctor verifies config, public health, and read access only. It does not test `messages:write`; a read-only key can pass doctor and still get HTTP 403 on `send`. Doctor's failures appear in its stdout report and exit 1; ordinary command errors go to stderr.

## Error and retry behavior

| Condition | `send` | `get_message`, `wait_for_message` reads, doctor checks |
| --- | --- | --- |
| `400`, `401`, `403`, `404`, `409`, `422` | Not retried. Definite rejection or conflict, not an ambiguous outcome. Fails immediately with `ApiError` (or `IdempotencyConflictError` for a `200` replay mismatch). `422` parses `error.fields` and legacy `detail` safely. | Not retried. `ApiError` with parsed `retry_after` when present. Doctor reports the failure in its check. |
| `429` | Retried with the same idempotency key and body. Delay is `Retry-After` when usable (numeric seconds or HTTP-date, clamped to 0 to 30 s), otherwise exponential backoff 1 s, 2 s. At most 3 attempts total, then `RetryExhaustedError` saying the attempt was rate-limited: wait before retrying with the exact same idempotency key and payload, and do not switch keys. Exhausted `429` is a known rate-limit rejection, not an ambiguous outcome. | Not retried. `ApiError` includes parsed `retry_after`. Doctor reports the failure. |
| `5xx` | Same bounded retry policy as `429`; at most 3 attempts total with the same key and body. Final `RetryExhaustedError` shows only safe server text or a status fallback message and appends: `The outcome is unknown. Do not switch keys. Check the message status if you have a message ID, or rerun send with the exact same recipient, body, and idempotency key.` | Not retried. `ApiError`. Doctor reports the failure. |
| Read/write/pool timeout (15 s per phase, per request) | Retried with the same key and body, backoff 1 s then 2 s, at most 3 attempts total. Final `RequestTimeoutError` says the outcome is unknown and to rerun with the exact same recipient, body, and idempotency key, never switching keys. | Single attempt; `RequestTimeoutError`. Wait polls use `min(15 s, remaining budget)` per phase and handle timeouts as described under `status --wait`. |
| Connect failure (`ConnectError`, `ConnectTimeout`) | Not retried. `NetworkError`: could not connect to TxtFlow; no usable response was received. Safe wording, no raw exception text. | Single attempt. `NetworkError` with the same "no usable response" wording; doctor reports the check failed safely. |
| Post-transmission transport error or connection drop (`ReadError`, `RemoteProtocolError`, `WriteError`, other `RequestError`) | Not retried. `NetworkError` states the outcome is unknown, do not switch keys, check status if you have an ID, or rerun send with the exact same recipient, body, and idempotency key. Never labeled "Could not connect". | Single attempt. `NetworkError` says the connection was interrupted before a usable response; never a traceback. Doctor reports the check failed safely. Decoding failures on `GET` are `ResponseError`. |
| Malformed/unreadable `200`/`201` (invalid JSON, decoding error such as bad gzip, or invalid message shape) | Not retried. Safe `ResponseError` stating the outcome is unknown and to check status if you have a message ID or rerun send with the exact same recipient, body, and idempotency key. | `ResponseError` with no raw body. Doctor reports the check failed safely. |
| `200` replay whose message does not match the request | Not retried. Definite conflict, not ambiguous. `IdempotencyConflictError` (status `409`, code `idempotency_key_mismatch`): key was already used for a different message, no new SMS was sent, do not reuse this key. | Not applicable. |
| `201` whose message does not match the request | Not retried. `ResponseError`: check TxtFlow before retrying with the same idempotency key. | Not applicable. |
| Redirect or unexpected `2xx` other than `200`/`201` | Not retried (redirects are not followed). `ApiError` with the HTTP status fallback message. | Not retried. `ApiError`. |
| `TXTFLOW_READ_ONLY` enabled | Not sent. `ConfigError` before any HTTP request. | Preview, status, and doctor still work. |

- `Retry-After` accepts numeric seconds or an HTTP-date; values are clamped to 0 to 30 seconds. Unusable values (garbage, NaN/infinite, out-of-range dates, or date parsing/subtraction overflow) are ignored and exponential backoff is used instead.
- After retries are exhausted for `429`/`5xx`, `RetryExhaustedError` reports the server's safe message, HTTP status code, and attempts (for example, `Gave up after 3 attempts (HTTP 503).`). Exhausted `429` appends guidance to wait before retrying with the exact same idempotency key and payload and not to switch keys; it is a known rate-limit rejection. Exhausted `5xx` appends `The outcome is unknown. Do not switch keys. Check the message status if you have a message ID, or rerun send with the exact same recipient, body, and idempotency key.`
- **Manual recovery after an ambiguous send failure** (a post-transmission transport drop or protocol error, a timeout after automatic retries, a malformed or unreadable `200`/`201`, or an exhausted `5xx` after automatic retries): do not switch idempotency keys. If you have a message ID, check its status with `status`/`txtflow_get_message`. Otherwise run `send` again with the exact same recipient, body, and idempotency key. TxtFlow returns `200` with the existing verified message if it was accepted, or `201` if it was not; the replay check catches a key that belongs to a different message. Never reuse a key for changed content.
- **Not ambiguous:** an exhausted `429` is a known rate-limit rejection; wait before retrying with the same key and payload. Known `400`, `401`, `403`, `404`, `409`, and `422` responses and a `200` replay mismatch (`409 idempotency_key_mismatch`) are definite rejections or conflicts, not ambiguous outcomes, and must not trigger a new-key resend without first fixing the cause and following the preview and approval rules. A `201` mismatch fails safely; check TxtFlow before retrying with the same idempotency key.
- `wait_for_message` does not swallow API errors from status reads; an error stops the wait and is reported. On timeout, it returns the last known message with `timed_out=True`.
- CLI exit codes: `0` success (including `status --wait` timing out), `1` error/HTTP failure/config/validation (and `doctor` when `ok` is false), `2` Typer usage error (missing required option, unknown command, bad option type, missing `--body-file` path).
- The API has no read-side idempotency; status reads are plain single `GET` requests. Polling uses the configured interval, not tight looping.

## Troubleshooting

| Symptom | Likely cause | What to do |
| --- | --- | --- |
| `401` unauthorized | Missing, mistyped, revoked, or disabled API key. | Check `TXTFLOW_API_KEY` in the environment where the CLI or MCP server runs. Create a new key in TxtFlow Dashboard if revoked. Doctor reports auth failure. |
| `403` forbidden | Key lacks the required scope. | `send` needs `messages:write`; `status` and `doctor` reads need `messages:read`. Doctor verifies read access only, so a read-only key can pass doctor and still fail send with `403`. Use a key with the right scope. |
| `404` not_found | Message ID is not in this workspace, or wrong base URL/workspace. | Verify the UUID and that `TXTFLOW_BASE_URL` and key belong to the same workspace. A `404` for the zero UUID during doctor is expected when its envelope is valid. |
| `409` conflict / `idempotency_key_mismatch` | Server state conflict, or a `200` replay returned a message that does not match the request. | For `idempotency_key_mismatch`, the key was already used for a different message; no new SMS was sent. Do not reuse that key. Preview the intended message, get new approval, and use a new key. For other `409`, read the safe server message. |
| `429` too many requests | TxtFlow API rate limit (default public send limit is 60 per minute per API key), or carrier/Android SMS limits. | `send` retries up to 3 attempts total and respects `Retry-After` up to 30 seconds. If it still fails, `RetryExhaustedError` is a known rate-limit rejection of that attempt, not an ambiguous outcome: wait before retrying with the exact same idempotency key and payload, and do not switch keys. Carrier/Android limits can also delay or fail delivery even when the API accepts the message; check status rather than creating new sends. |
| Redirect response (`3xx`) | Base URL points at an `http://` or old host that redirects. | Redirects are not followed. Set `TXTFLOW_BASE_URL` to the final `https://` origin. |
| `status --wait` exits `0` with `timedOut: true` | The wait budget expired before `delivered`/`failed`. This is not an HTTP failure. | Read the last known status. Poll again later or report the status to the owner. Do not resend automatically. |
| Message stays `queued` or `fetched` | The paired Android phone is offline, has no service, or the SMS has not been fetched yet. | Bring the phone online and check status again. Do not create a duplicate send. |
| Message stays `sent`, or never reaches `delivered` | `sent` only means Android handed the SMS to the radio. Not every carrier returns delivery reports. | Keep waiting while time remains, then report the last known status to the owner. Do not claim delivery from `sent`. |
| MCP tool cannot see config, or sends are unexpectedly blocked | The MCP host did not pass `TXTFLOW_*` in the server `env` block (env inheritance varies by host), or `TXTFLOW_READ_ONLY` is truthy. | Set `TXTFLOW_BASE_URL`, `TXTFLOW_API_KEY`, and `TXTFLOW_READ_ONLY` explicitly in the MCP server entry. `TXTFLOW_READ_ONLY=1` blocks sends with a safe error while preview, status, and doctor keep working; unset it or set `0` only after approval for real sends. |
| Ambiguous send failure (exhausted `5xx`, timeout after automatic retries, dropped connection or protocol error, malformed/unreadable `200`/`201`) | The request may have reached TxtFlow, but no usable or matching success response arrived; an exhausted `5xx` may still have accepted the message. | The outcome is unknown. Do not switch keys. Check status if you have a message ID, or rerun `send` with the exact same recipient, body, and idempotency key. A `200` replay is verified against the request. |
| Definite rejection or conflict (`400`, `401`, `403`, `404`, `409`, `422`, `200` replay mismatch / `409 idempotency_key_mismatch`) | The request was rejected or the key belongs to a different message. These are not ambiguous outcomes. | Do not automatically resend with a new key. Fix the cause first (input, key, scope, or message ID). For `idempotency_key_mismatch`, never reuse the key; preview the intended message and get new approval before using a new key. |
| Invalid metadata: key `source` | The `source` key is server-owned: TxtFlow overwrites it with `api` on public sends. | Remove `source` from metadata. Other keys are allowed; returned messages may include the API-added `source=api`. |
| MCP wait or send cancelled by the host | The MCP host's own tool-call timeout is shorter than the chosen wait budget or the expected send duration (about 105 seconds before overhead; not a ceiling because each request timeout applies per phase). | Configure the host tool timeout above the chosen wait budget (maximum 300 seconds) with margin, and above the expected send duration with generous margin for per-phase overrun; see [MCP host tool-call timeouts](#mcp-host-tool-call-timeouts). A cancelled send has an unknown outcome; reuse the same key and payload when retrying. |
| Invalid body: template placeholder | Body contains `{var}`, `{{var}}`, or `[var]` that TxtFlow would substitute on the server. | Rewrite the message without brace or bracket placeholders so preview matches what is sent. |
| Invalid URL config error | URL has bad scheme, malformed IPv6 brackets, non-numeric or out-of-range port, bad hostname, credentials, query/fragment (including a trailing bare `?` or `#`), or remote plain `http://`. | Use an `https://` origin. Plain `http://` is allowed only for `localhost`, `127.0.0.1`, or `[::1]`; only set `TXTFLOW_ALLOW_INSECURE_HTTP=1` for trusted local development. |
| Phone number normalized unexpectedly | All non-digit characters, including letters and extra `+` signs, are discarded; only a single leading `+` is preserved. | Check the preview's `To` value before approval. No country code is guessed or added. |
| Doctor exits `1` but stderr is empty | Doctor failures are reported in its stdout report (JSON with `--json`), unlike ordinary command errors. | Read `config`, `health`, and `auth` in the report to find which check failed. |

## Development, tests, and lint

All tests are offline: HTTP is mocked with `httpx.MockTransport`, waits use an injected clock and sleep, and the optional stdio handshake test starts the real MCP subprocess but calls only offline `preview` and config-error `send`/`doctor` paths. No test uses real credentials or calls the real TxtFlow API.

```bash
cd txtflow-cli
uv sync --extra dev
uv lock --check

.venv/bin/pytest
.venv/bin/ruff check .
.venv/bin/ruff format --check .
```

Optional build check: `uv build` creates wheel and sdist in `dist/` (gitignored). Optional read-only local health smoke (no API key, no send): `curl -sS http://127.0.0.1:8000/api/health`.

Do **not** call `/v1/messages` against a real API during tests or smoke checks. The test suite is the verification path; `pytest` should report all tests passing.

## Project layout

```text
txtflow-cli/
  pyproject.toml
  uv.lock
  README.md
  .gitignore
  .env.example
  skills/txtflow-messaging/SKILL.md
  src/txtflow_cli/
    __init__.py
    py.typed
    config.py        # TXTFLOW_* loading, URL/port/host/read-only validation
    errors.py        # safe error types (no keys, bodies, recipients, or metadata)
    validation.py    # phone/body/template/key/device/metadata/message-ID/wait rules
    models.py        # Message, minimal status DTO, SendResult, WaitResult
    client.py        # TxtFlowClient, replay verification, retry policy, wait budget, doctor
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

- **MCP SDK version:** `mcp` 2.4.1 provides `MCPServer` at `mcp.server.mcpserver`; `mcp.server.fastmcp` from 1.x no longer exists in 2.x. Every tool has official `ToolAnnotations` with a title and the four hint flags.
- **Body handling:** leading and trailing whitespace is trimmed before validation and sending, matching the TxtFlow service's own body cleaning, so the preview character count and replay verification compare what is actually sent. Brace/bracket template placeholders are rejected using TxtFlow's pattern; plain unmatched braces and brackets are allowed.
- **Metadata values:** the public API accepts a JSON object, while this CLI and MCP surface accept string values only (enough for ids and tags, and what `--metadata key=value` can express). The key `source` is reserved and rejected client-side without echoing its value; TxtFlow adds `source=api` internally, and replay verification ignores that server-owned key while checking every requested key/value.
- **Retries:** only `send` retries, and only for `429`, `5xx`, and read/write/pool timeouts, with a fixed 3-attempt bound and the same key and payload. Connection failures and post-transmission transport drops are not retried automatically. Status, wait reads, and doctor checks are single-attempt so read-side errors surface immediately.
- **Idempotency key character set:** printable ASCII only, because it travels in an HTTP header.
- **Wait bounds:** timeout 5 to 300 seconds (default 120) and interval 2 to 300 seconds (default 5), shared by CLI `--wait` and MCP wait. CLI `status` without `--wait` ignores those options. `timeout_seconds` is a polling budget, not a hard process deadline: the deadline gates sleeps and new poll starts (no read starts at or after the deadline), and each status read's timeout is capped to `min(15 s, remaining budget)`. `httpx` applies that timeout per connect/read/write/pool phase, so wall-clock time can exceed the polling budget, especially when a read times out. MCP hosts may cancel a tool call at their own timeout; configure the host tool timeout above the chosen wait budget (maximum 300 seconds) with margin.
- **`status --wait` timeout exit code:** 0, with `timedOut: true` and a human timeout note. This distinguishes a completed polling window from an HTTP/config failure.
- **Client-side guards:** replay verification and template placeholder rejection happen in this client only; they do not change TxtFlow and do not protect other API clients.
