<div align="center">

# txtflow-cli

**One approved SMS at a time, from your terminal or AI agent.**

A local command-line tool and MCP stdio server for sending **single, approved SMS messages** through TxtFlow and checking their delivery status. TxtFlow sends SMS through your paired Android phone.

[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![MCP stdio server](https://img.shields.io/badge/MCP-stdio%20server-6E56CF)](https://modelcontextprotocol.io/)
[![Version 0.1.0](https://img.shields.io/badge/version-0.1.0-0F766E)](pyproject.toml)
[![Tests offline](https://img.shields.io/badge/tests-offline%20%C2%B7%20mocked-16A34A)](tests)

**Preview first. Approve once. Send one. Check status.**

</div>

> [!IMPORTANT]
> This tool sends real SMS through your paired phone. Preview the exact message, get explicit per-call approval for that recipient and content, and check status instead of resending. Read [Security and approval rules](#security-and-approval-rules) before your first real send.

## Why txtflow-cli

- **Guarded by design.** `preview` makes no network call and sends nothing. `send` sends one message to one recipient with a stable idempotency key, verifies replays against the original request, and never resends automatically after an unknown outcome.
- **Two interfaces, one core.** Use the `txtflow` CLI directly or connect `txtflow-mcp` to an MCP host. Both share the same client, validation, and configuration.
- **Dashboard-free setup.** `txtflow connect` logs in, creates a scoped API key (read-only by default), pairs a phone with a terminal QR or short code, and stores the key in your OS keychain when available.
- **Honest statuses.** `queued`, `fetched`, `sent`, `delivered`, `failed`. `sent` means Android handed the SMS to the radio, not that it was delivered.

```mermaid
flowchart LR
    A[txtflow CLI] --> C[TxtFlow API]
    B["txtflow-mcp (MCP stdio server)"] --> C
    C --> D[Paired Android phone]
    D --> E[Recipient]
```

## Commands at a glance

| Command | What it does |
| --- | --- |
| `txtflow connect` | Log in, create a scoped API key, pair a phone, save a local profile |
| `txtflow doctor` | Check config, public health, and read access without sending anything |
| `txtflow preview` | Validate and print the exact message offline |
| `txtflow send` | Send **one real SMS** after explicit approval of the exact preview |
| `txtflow status` | Read message status, optionally wait for `delivered` or `failed` |
| `txtflow disconnect` | Revoke the saved key, unpair the device, remove local state |
| `txtflow version` | Print the CLI version |

## Quick start

```bash
# 1. Install from source
git clone https://github.com/carloflores/txtflow-cli.git
cd txtflow-cli
uv sync --extra dev

# 2. Connect your TxtFlow server and paired phone (interactive).
#    Keys are read-only by default; --scope read-write enables sending.
.venv/bin/txtflow connect --server https://sms.example.com --scope read-write

# 3. Preview the exact message (offline, sends nothing)
.venv/bin/txtflow preview \
  --to "+1 (555) 010-0001" \
  --body "Your order is ready for pickup." \
  --idempotency-key lead-1042-sms-1

# 4. After explicit approval of that exact preview, send it
.venv/bin/txtflow send \
  --to "+1 (555) 010-0001" \
  --body "Your order is ready for pickup." \
  --idempotency-key lead-1042-sms-1

# 5. Check status with the returned message ID
.venv/bin/txtflow status <message-id>
```

Prefer environment variables? Set both `TXTFLOW_BASE_URL` and `TXTFLOW_API_KEY` instead of using a saved profile. See [Configuration](#configuration) and [CLI usage](#cli-usage) for every option and output shape.

## Contents

- [Scope and limitations (v1)](#scope-and-limitations-v1)
- [Requirements](#requirements)
- [Install](#install)
- [Configuration](#configuration)
- [CLI usage](#cli-usage)
- [JSON shapes and sensitive output](#json-shapes-and-sensitive-output)
- [MCP stdio server](#mcp-stdio-server)
- [Skill](#skill)
- [Security and approval rules](#security-and-approval-rules)
- [Error and retry behavior](#error-and-retry-behavior)
- [Troubleshooting](#troubleshooting)
- [Development, tests, and lint](#development-tests-and-lint)
- [Project layout](#project-layout)
- [Implementation notes](#implementation-notes)

## Scope and limitations (v1)

- **Send, status, and first-party onboarding only.** Runtime send/status/doctor uses only:
  - `POST /v1/messages`
  - `GET /v1/messages/{id}`
  - `GET /api/health` (public, no auth, for `doctor`)
- **Dashboard-free setup via `txtflow connect` / `txtflow disconnect`.** These two commands use the first-party `/api/cli/v1` onboarding API with a short-lived `tf_cli_...` bearer token: log in with email and password, create a scoped API key (`read` by default, `read-write` optional), pair a phone via terminal QR or code, and save a single local profile. There are no SMS or status routes under `/api/cli/v1`; runtime sends still use the public API key. `connect` and `disconnect` are CLI-only, not MCP tools. An older TxtFlow server without `/api/cli/v1` returns a clear unsupported-server error; use `TXTFLOW_BASE_URL` and `TXTFLOW_API_KEY` instead.
- **Profile storage.** The raw API key is saved in the OS keychain when available, otherwise in a `0600` `credentials.json` file inside a `0700` config directory (`platformdirs`, overridable with `TXTFLOW_CONFIG_DIR`). Non-secret metadata lives in `config.json`; a pending cleanup journal lives in `pending.json`. No password, CLI token, or session cookie is ever stored.
- **Single approved sends only.** TxtFlow's public API v1 and this CLI/MCP have no bulk or batch sending, scheduling, contacts, threads, replies, webhooks, usage endpoint, or retry endpoint. TxtFlow itself can receive inbound SMS and dashboard replies, but this CLI/MCP and TxtFlow's public API v1 cannot read replies, contacts, or threads. No automatic resend; send retries reuse the same idempotency key.
- **No template placeholders in message bodies.** TxtFlow's public send endpoint substitutes `{var}`, `{{var}}`, and `[var]` placeholders from workspace, contact, and metadata on the server. This client rejects any body matching that pattern so preview matches what is sent; rewrite the message without brace or bracket placeholders. The check applies to `preview`, `send`, the CLI, and MCP tools. It is a client-side guard only: other API clients are not protected.
- **Reserved metadata key.** TxtFlow sets `source=api` internally on public sends and overwrites any client value, so this CLI and MCP reject a client-supplied `source` metadata key before preview or send. Other metadata keys are allowed, and returned messages may include the API-added `source=api`.
- **No silent delivery claims.** Statuses are `queued`, `fetched`, `sent`, `delivered`, `failed`. `sent` only means Android handed the SMS to the radio, not that it was delivered.
- **No consent, reply, or opt-out handling in this tool.** TxtFlow itself can receive inbound SMS and show dashboard replies, but this CLI/MCP and TxtFlow's public API v1 cannot read replies, contacts, or threads, and the tool cannot enforce STOP/opt-out requests or quiet hours. The operator or agent must check an operator-maintained suppression list and recipient-local quiet hours outside this CLI/MCP before preview or send, and stop if no reliable check exists. Record any STOP/opt-out manually and never send to that recipient.
- **No send prompts.** `send`, `status`, and `preview` never ask for confirmation and never send without an explicit `send` invocation. `connect` and `disconnect` may prompt for non-secret values, the password (hidden input only), or confirmation; they fail before sending credentials if a required prompt has no terminal. `--yes` skips only the disconnect confirmation; remote `connect` and remote `disconnect` still need an interactive terminal for the password. Only `disconnect --local-only --yes` runs without any prompt.
- Built with the official MCP Python SDK (`mcp` 2.x). In SDK 2.x the FastMCP server class was renamed to `MCPServer` (`mcp.server.mcpserver`), which this repo uses.

## Requirements

- Python 3.12 or newer
- `uv` (recommended, lockfile available) or `pip`

## Install

```bash
git clone https://github.com/carloflores/txtflow-cli.git
cd txtflow-cli
```

With `uv` and the committed `uv.lock` (recommended):

```bash
uv sync --extra dev
```

`uv sync` creates `.venv` from the lockfile and installs the project plus the dev tools. `uv.lock` pins the resolved versions within the dependency ranges in `pyproject.toml` (`httpx>=0.27,<1`, `keyring>=25,<27`, `mcp>=2.4,<3`, `platformdirs>=4,<5`, `segno>=1.6,<2`, `typer>=0.12,<1`, `pytest>=8,<10`, `ruff>=0.6,<1`). Check lockfile freshness with `uv lock --check`. After changing `pyproject.toml`, run `uv lock` and `uv sync --extra dev`.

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
| `TXTFLOW_BASE_URL` | Env mode: yes, together with `TXTFLOW_API_KEY`; otherwise loaded from the saved profile | Public origin of your own TxtFlow instance, for example `https://sms.example.com`. Must be `https://`, or plain `http://` only for loopback hosts (`localhost`, `127.0.0.1`, `::1`). Remote `http://` is rejected unless `TXTFLOW_ALLOW_INSECURE_HTTP=1` is set for trusted local development. Hostnames and numeric ports `1..65535` are validated; credentials, query strings, and fragments (including a trailing bare `?` or `#`) are rejected. A trailing slash is removed. |
| `TXTFLOW_API_KEY` | Env mode: yes, non-empty, together with `TXTFLOW_BASE_URL`; otherwise loaded from the saved profile | API key from `txtflow connect` or **TxtFlow Dashboard -> API keys**, starting with `tf_live_`. Needs `messages:write` for sends and `messages:read` for status and doctor. A read-only key supplied through the environment is sent to the server and rejected on send with `403`; only a **saved profile** whose key is read-only is also blocked locally before HTTP with a safe error. Printable ASCII without spaces. |
| `TXTFLOW_READ_ONLY` | No | Shared by CLI and MCP. Truthy values `1`, `true`, `yes`, `on` disable real SMS sends with a safe configuration error before any HTTP request, regardless of config source. Falsy values `0`, `false`, `no`, `off`, or empty allow sends. Any other value is rejected as invalid configuration. `preview`, `status`, and `doctor` still work. |
| `TXTFLOW_ALLOW_INSECURE_HTTP` | No | Runtime development-only override for `TXTFLOW_BASE_URL`: set to exactly `1` to allow plain `http://` to a non-loopback host. Anything else leaves remote `http://` rejected. Ignored by `connect`/`disconnect` (HTTPS required except loopback). Do not use with a real API key. |
| `TXTFLOW_CONFIG_DIR` | No | Overrides the profile config directory (default from `platformdirs.user_config_dir("txtflow-cli")`, for example `~/Library/Application Support/txtflow-cli` on macOS or `~/.config/txtflow-cli` on Linux). Useful for tests or custom setups. |

- **Configuration sources (atomic, never mixed).** If either `TXTFLOW_BASE_URL` or `TXTFLOW_API_KEY` is present in the process environment (even if set to an empty string), **both must be non-empty** and the environment is used exclusively. A single set variable, or a present-but-empty variable, is a configuration error and does not fall back to the saved profile. If both are absent, `send`, `status`, `doctor`, and MCP load the saved profile from `txtflow connect`. The CLI never combines an env URL with a saved key or an env key with a saved URL. `preview` and `version` never read the profile, keychain, or config directory.
- The config directory also holds non-secret `config.json` (server URL, workspace id/name/role, key id/name/prefix/last four/scopes/secret backend, paired device info, timestamps), non-secret `pending.json` (cleanup journal for an interrupted connect, including the pairing ID and any discovered device), and `connect.lock` (persistent file used with an OS advisory exclusive lock to serialize concurrent `connect`/`disconnect` runs; the kernel releases the lock on exit or crash and it is never taken over by file age or contents; the CLI never deletes it, but manually deleting it while a run holds the lock can let another run start on a new file). The raw key goes to the OS keychain (`service txtflow-cli`, account `default`) when a usable non-null backend is available and passes a write/read round-trip; otherwise `credentials.json` with mode `0600`. Directories are `0700`, files `0600`, writes are atomic in the same directory, and symbolic links are refused (including a symlinked `TXTFLOW_CONFIG_DIR`). A group/world-readable credentials file is refused on load. If `config.json` says `keychain` but the keychain is unavailable or locked, loading fails closed with a safe error instead of switching stores.
- `.env` is still not loaded automatically; use `set -a; source .env; set +a` (or export variables) if you keep one. `.env.example` has placeholders only. The API key is hidden from object representations, never printed by `connect`/`disconnect`/`doctor`/MCP, and never included in errors or logs. Do not pass it as a command-line argument.
- HTTP requests use a fixed 15 second timeout, applied by `httpx` separately to each connect, read, write, and pool phase, and do not follow redirects. Wait polls use `min(15 seconds, remaining wait budget)` for that per-phase timeout. A send normally allows about 105 seconds before small overhead: three 15 second request timeouts (one per attempt) plus two capped 30 second `Retry-After` delays. Because each 15 second request timeout applies to each connect, read, write, and pool phase, slow network phases can push a send beyond 105 seconds; this is not a hard ceiling. Set `TXTFLOW_BASE_URL` to the final URL (for example, the `https://` origin rather than an `http://` redirect).
- TxtFlow's default public send rate limit is 60 requests per minute per API key. Carrier and Android SMS limits apply separately.
- Configuration is validated when a command or tool needs it. Invalid URLs such as `http://[::1`, `https://127.0.0.1:bad`, or `https://example.com:abc` produce a safe configuration error, not a traceback.

## CLI usage

```text
txtflow [--json] COMMAND [ARGS]...
```

`--json` is a global option that emits machine-readable JSON on stdout. Put it before the command (`txtflow --json send ...`) or after the command name (`txtflow send ... --json`); both work. Successful JSON output is the only thing written to stdout, including for `connect` and `disconnect`: interactive prompts, workspace menus, confirmations, warnings, and pairing diagnostics go to stderr. The password always requires an interactive TTY through hidden input and is never read from a pipe or flag. Ordinary command errors go to stderr as plain `Error: ...` text, even with `--json`, and exit with code 1. Usage errors from Typer exit with code 2. Successful commands exit 0. The exception is `doctor`: its failures are part of the report on stdout (JSON with `--json`) and exit 1 when `ok` is false.

Only these commands exist: `version`, `doctor`, `connect`, `disconnect`, `preview`, `send`, `status`.

### `txtflow version`

```bash
txtflow version
# txtflow-cli 0.1.0

txtflow --json version
# {"name": "txtflow-cli", "version": "0.1.0"}
```

### `txtflow doctor`

Checks configuration, public connectivity, and API key acceptance without sending an SMS. It uses the same resolver as other runtime commands: environment variables when both are set non-empty, a configuration error when only one is present or either is present-but-empty, otherwise the saved profile. The report includes `source` (`"environment"`, `"profile"`, or `null` on config failure) and `readOnly` (true when `TXTFLOW_READ_ONLY` is truthy or the saved profile has a read-only scope; config-failure reports still reflect a truthy `TXTFLOW_READ_ONLY`); human output shows the source but never the key. It verifies **read access only** and does not test `messages:write`: a read-only key can pass doctor and still fail `send` with HTTP 403.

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
  Source: environment
  Config: OK - Configuration loaded.
  Health: OK - TxtFlow is healthy.
  Auth: OK - API key accepted for read access (probe message not found). Doctor does not test messages:write.
Result: OK
```

With a saved read-only profile the source line reads `Source: profile (read-only; sends blocked locally)`.

Exit code is 0 only when all checks pass (`ok` is true); otherwise 1. **Doctor failures report on stdout** (with `--json`, including when config is missing or invalid, stdout is still a JSON report), while ordinary command errors go to stderr:

```json
{
  "ok": true,
  "baseUrl": "https://sms.example.com",
  "source": "environment",
  "readOnly": false,
  "config": {"ok": true, "status": null, "skipped": false, "message": "Configuration loaded."},
  "health": {"ok": true, "status": 200, "skipped": false, "message": "TxtFlow is healthy."},
  "auth": {"ok": true, "status": 404, "skipped": false, "message": "API key accepted for read access (probe message not found). Doctor does not test messages:write."}
}
```

When config is missing or invalid, `health` and `auth` have `"ok": false, "skipped": true` and their messages say configuration is incomplete. Doctor reads are single-attempt: doctor never retries. Timeouts, connection failures, decoding errors, and malformed responses are reported in the relevant check with `ok: false`, never as a traceback. `TXTFLOW_READ_ONLY=1` does not block doctor.

### `txtflow connect`

Dashboard-free setup for this CLI. It logs in with your TxtFlow email and password
over `/api/cli/v1`, selects an owner/admin workspace, pairs an Android phone
(unless `--no-pair`), creates a scoped API key last, and saves a single local
profile. **Default scope is read-only** (`messages:read`); pass `--scope read-write`
to create both `messages:read` and `messages:write`.

```bash
txtflow connect \
  --server https://sms.example.com \
  --email owner@example.com \
  --workspace 11111111-1111-4111-8111-111111111111 \
  --scope read \
  --device-name "Kitchen phone"
```

| Option | Meaning |
| --- | --- |
| `--server URL` | TxtFlow server origin. Required with no terminal; `https://`, or `http://` only for loopback. `connect` ignores `TXTFLOW_ALLOW_INSECURE_HTTP`. |
| `--email EMAIL` | Account email. Required with no terminal (otherwise prompted). |
| `--workspace UUID\|NAME` | Owner/admin workspace. Defaults to the personal workspace when eligible; otherwise prompted or required. |
| `--scope read\|read-write` | `read` (default) sends `["messages:read"]`; `read-write` sends both scopes. |
| `--device-name NAME` | Optional device label for pairing. |
| `--no-pair` | Skip pairing and save a key-only profile (`device: null`). |
| `--no-qr` | Print the short code, server URL, and expiry without terminal QR art. |

- **Prompts and secrets.** Password is read only with hidden `getpass` input at an interactive terminal; there is no password flag, env var, piped stdin, or retry. If a required prompt has no terminal, `connect` fails before sending credentials. `--json` is supported and emits only non-secret summary JSON on stdout: server/email/workspace prompts, workspace menus, confirmations, and pairing instructions go to stderr. Interactive JSON mode works because those prompts never touch stdout; the password still requires a TTY.
- **Pairing.** Before polling starts, `connect` writes the non-secret pending journal (server, workspace, scopes, creator user id) and records the pairing ID; it updates the journal after pairing and before key creation, then records the key label. It creates a 10-minute single-use pairing code, shows the short code and the server URL taken from the server's `qrPayload`, and renders a compact Unicode QR to stdout when stdout is a terminal and `--no-qr` is absent. It polls every 2 seconds until the server reports `paired` or `expired`, retrying transient timeouts, network interruptions, and `429`/`5xx` poll errors within the pairing deadline and honoring `Retry-After`. Only a server-confirmed `expired` status clears pending state (exit 1, no key or profile). If polling ends without confirmation (the deadline passes, a non-retryable poll error such as `401`/`403`/`404` occurs, a malformed response is returned, or a `paired` response lacks a usable device), `connect` keeps pending state with its pairing ID and exits 1 with `txtflow disconnect` guidance, so a later phone pairing can still be unpaired or a still-live code cancelled. If interrupted while polling (including during a `Retry-After`/backoff sleep) or after pairing, it queries pairing status when possible, unpairs any paired device, persists its ID when possible, and keeps pending state with the pairing ID so `disconnect` can clean it up. If persisting the device fails and unpairing also fails, the error reports the device name and ID with manual TxtFlow dashboard (Devices) guidance instead of promising automatic cleanup. If the QR does not scan, enter the printed server URL and short code manually in TxtFlow Gateway.
- **Key creation and cleanup.** After pairing, `connect` updates the pending journal and creates an API key labeled `txtflow-cli/<hostname>/<UTC timestamp>/<6 hex>`. Any non-success key-create outcome (a definitive `4xx` rejection, unexpected `2xx`/`3xx`, `408`/`425`, `5xx`, timeout, lost response, or malformed response) runs the full pending-key cleanup: list active keys and match the exact label plus stored scopes and creator user id (no local-clock window), revoke at most one match, and unpair the newly paired device. Zero active matches from a complete list confirms cleanup; one match is revoked; multiple matches or a list failure keeps the pending journal and prints manual guidance. A confirmed cleanup clears pending; otherwise `connect` tells you to run `txtflow disconnect`. If local profile saving fails, the new key is revoked and the device is unpaired.
- `connect` refuses to overwrite an existing profile, leftover credentials/config, or pending state until `txtflow disconnect` cleans it up. It warns on stderr when `TXTFLOW_BASE_URL`/`TXTFLOW_API_KEY` are present because they override the saved profile (a single or present-but-empty variable is a runtime config error). `connect` and `disconnect` take an OS advisory exclusive lock on `connect.lock` in the config directory, held by the kernel for the life of the process and released automatically on normal exit or crash; a live holder is never preempted by file age or content. The CLI never deletes `connect.lock`; manually deleting it while a command is running can let another run start on a new file (POSIX inode), so delete it only when no `connect`/`disconnect` is running. Every login session is logged out best-effort; the `tf_cli_...` token is never stored.

### `txtflow disconnect`

Revokes the saved API key, unpairs the device saved by this connection, revokes any
pending cleanup state, logs out, and deletes the local profile/secret/pending files.

```bash
txtflow disconnect --email owner@example.com --yes
txtflow disconnect --local-only --yes
```

| Option | Meaning |
| --- | --- |
| `--email EMAIL` | Account email for login. Required with no terminal (otherwise prompted). |
| `--yes` | Skip interactive confirmation. |
| `--local-only` | Delete local secret/metadata/pending state without contacting TxtFlow. Warns that the remote key and device remain active and `TXTFLOW_*` env vars are unaffected. |

- Default mode shows the key/device to be revoked and asks for confirmation unless `--yes`; password is the same hidden terminal prompt (so remote `disconnect` still needs a TTY even with `--yes`). Remote deletes are idempotent, so if a step fails partway the local profile/pending state is kept for a safe retry. When pending state has a pairing ID but no recorded device ID, `disconnect` checks pairing status: a still-pending code is cancelled server-side so later pair attempts are rejected, an expired code is cleared, and a code that was consumed into a paired device is resolved and that device is unpaired. If cancellation fails, pending state is kept and the command exits nonzero with safe guidance. If the server reports paired without device metadata, pending state is kept and the command exits nonzero with retry guidance; after checking the TxtFlow dashboard (Devices), run `txtflow disconnect --local-only --yes` to clear local state if the server keeps reporting paired without a device. Only the saved/pending device is unpaired, never other workspace phones.
- Local removal deletes secret material first, then pending state, then `config.json` last; if removal fails, the error lists what remains and a rerun retries cleanup, including leftover-only `credentials.json`/`pending.json`/`config.json`. For a `--local-only` cleanup of unreadable/corrupt metadata with no usable keychain backend, file artifacts are removed with a warning that any keychain entry must be deleted manually. A plain remote `disconnect` requires readable `config.json`/`pending.json` metadata and exits 1 if they are corrupt.
- `disconnect` reads only non-secret metadata before login, so remote revocation still works when the keychain backend is temporarily unavailable; local removal then reports any remaining files and retries after the keychain is unlocked. `--local-only` makes no network call; `--local-only --yes` is the only prompt-free mode.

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

All JSON outputs go to stdout as pretty-printed UTF-8 JSON, and nothing else goes to stdout in a successful JSON run. Prompts, workspace menus, confirmations, warnings, and pairing diagnostics go to stderr; the password always needs an interactive TTY. Ordinary command errors go to stderr as plain text and exit 1; `doctor` failures are printed as its JSON report on stdout and exit 1. `message` uses the API's camelCase `MessageOut` shape shown above. `idempotencyKey`/`timedOut`/`baseUrl`/`characters` are the CLI's own keys.

| Command | JSON shape |
| --- | --- |
| `version` | `{"name": "txtflow-cli", "version": "0.1.0"}` |
| `doctor` | `{"ok", "baseUrl", "source", "readOnly", "config": {"ok","status","skipped","message"}, "health": {...}, "auth": {...}}` |
| `connect` | `{"connected": true, "profile", "serverUrl", "workspace": {"id","name","role"}, "apiKey": {"id","name","prefix","lastFour","scopes","secretBackend"}, "device": {"id","name","pairedAt"} \| null, "createdAt"}` |
| `disconnect` | `{"disconnected": true, "localOnly": bool, "serverUrl", "revokedApiKeys": [...], "unpairedDevices": [...], "pendingCleaned": bool, "removedProfile": bool, "removedPending": bool}` or `{"disconnected": false, "cancelled": true}`. Pending-only cleanup includes the revoked key ID and unpaired device ID in `revokedApiKeys`/`unpairedDevices`; a pending journal without a device ID resolves its pairing ID, cancels still-pending codes, and unpairs paired devices. `--local-only` returns `{"disconnected": true, "localOnly": true, "removedProfile", "removedPending", "warnings": [...]}`. For `--local-only --yes`, leftover local files with no readable metadata or pending journal are cleaned with warnings; corrupt `config.json` with no usable keychain backend removes file artifacts with a warning that any keychain entry could not be checked/removed and must be deleted manually. A plain remote `disconnect` requires readable `config.json`/`pending.json` and exits 1 on corrupt metadata. If a saved keychain-backed profile has an unavailable/unusable or locked backend, or keychain delete cannot be confirmed, removal fails closed and keeps files for retry. |
| `preview` | `{"to", "body", "characters", "idempotencyKey", "deviceId", "metadata"}` |
| `send` | `{"message": {...}, "replayed": bool, "idempotencyKey": str}` |
| `status` | `{"message": {...}, "timedOut": bool}` |

> [!WARNING]
> **Sensitive outputs:** `preview` (human and JSON), `send --json`, and `status --json` include the message body, and JSON outputs also include phone numbers and metadata. Treat them as sensitive: show the body only to the approving owner in the required preview, and do not paste these outputs into logs, tickets, unrelated chat, or broad channels. CLI human `send` and `status` output omit the body. MCP `send`, `get`, and `wait` return a minimal status without body, metadata, phone number, or device fields. `connect`/`disconnect` JSON, doctor output, and human output never include the raw API key, password, CLI token, or session cookie.

## MCP stdio server

`txtflow-mcp` runs an MCP server over stdio using the same core client. stdout is reserved for MCP JSON-RPC; the server never prints logs or banners to stdout. Do not run it interactively as a normal terminal tool; start it through an MCP client.

MCP client configuration snippet (stdio). If you ran `txtflow connect`, no key is needed in the MCP entry; the server loads the saved profile automatically:

```json
{
  "mcpServers": {
    "txtflow": {
      "command": "/absolute/path/to/txtflow-cli/.venv/bin/txtflow-mcp",
      "args": [],
      "env": {
        "TXTFLOW_READ_ONLY": "1"
      }
    }
  }
}
```

- **Same resolver as the CLI.** If `TXTFLOW_BASE_URL` and `TXTFLOW_API_KEY` are both set non-empty in the MCP server environment, they override the saved profile atomically (env values are never mixed with profile values). Setting only one, or setting either to an empty string, is a configuration error instead of falling back to the profile. If both are absent, the saved profile from `txtflow connect` is used. `connect` and `disconnect` are not exposed as MCP tools. A read-only saved profile blocks sends locally with a safe error, just like `TXTFLOW_READ_ONLY`; an env-provided read-only key is sent to the server and rejected there with `403`.
- Replace the path and any values. Keep real MCP config with secrets **untracked and outside the repo**; `.mcp.json`, `mcp.json`, `.mcp/`, `.cursor/`, `.claude/settings.local.json`, `.windsurf/`, and `.continue/` are gitignored here, but prefer a saved profile or secret interpolation outside the repository. Never commit real credentials.
- **Environment inheritance:** MCP hosts differ. Some pass only the `env` block in the server entry, others merge the host process environment. Keep `TXTFLOW_BASE_URL`/`TXTFLOW_API_KEY` either both set or both absent so you do not accidentally override the saved profile; `TXTFLOW_READ_ONLY=1` in either place blocks real sends. Config is loaded lazily per tool call, so the server starts without credentials and `preview` works with no configuration.
- Locally, register the server read-only first (`TXTFLOW_READ_ONLY=1`) and complete review before allowing real sends. Alternatively use `python -m txtflow_cli.mcp_server` with the virtual environment's Python.

### MCP host tool-call timeouts

- MCP hosts may enforce their own per-call timeout and cancel a tool call at that timeout, before the server-side polling budget or retry policy finishes.
- Configure the host tool timeout above the chosen wait budget (maximum 300 seconds) with margin, or choose a wait budget comfortably below the host timeout. `timeout_seconds` is a polling budget, not a hard process deadline; see [Wait budget semantics](#wait-budget-semantics).
- A `txtflow_send_message` call normally allows about 105 seconds before small overhead: three 15 second request timeouts (one per attempt) plus two capped 30 second `Retry-After` delays. Each 15 second request timeout applies to each connect, read, write, and pool phase, so slow network phases can push a send beyond 105 seconds; this is not a hard ceiling. Configure the host send-tool timeout above that with generous margin for per-phase overrun.
- If the host cancels a wait, no SMS is involved; check status again later. If the host cancels a send, treat the outcome as unknown: do not switch keys, check status if you have a message ID, or retry with the exact same recipient, body, and idempotency key.

### Tools

| Tool | Annotations (title; readOnlyHint / destructiveHint / idempotentHint / openWorldHint) | Arguments | Returns | Side effects |
| --- | --- | --- | --- | --- |
| `txtflow_doctor` | `TxtFlow Doctor`; true / false / true / true | none | Doctor report `{ok, baseUrl, source, readOnly, config, health, auth}` | Read-only: `GET /api/health` plus zero-UUID message probe. Only a valid TxtFlow `404 not_found` envelope is accepted. Verifies read access only; does not test `messages:write`. Sends nothing. |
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
- **Protect secrets and content.** Keep the API key out of argv, source control, logs, errors, tickets, unrelated chat, and broad channels. Use the OS keychain/`0600` profile saved by `txtflow connect`, or environment variables (both `TXTFLOW_BASE_URL` and `TXTFLOW_API_KEY`). Never print the key; `connect`/`disconnect` never re-display the raw saved key. Message bodies and metadata belong only in the required preview shown to the approving owner; never put them in logs, errors, tickets, unrelated chat, or broad channels. Human CLI `send`/`status` output and all errors omit the body. `preview` (CLI/MCP), CLI `--json`, and MCP preview results are sensitive because they contain the body; MCP `send`/`get`/`wait` return a minimal status DTO without body, metadata, phone number, or device fields. Prefer `--body-file` for sensitive bodies to avoid command-line exposure.
- **Redaction and safe errors.** The client never logs requests or responses itself. Error messages are built only from the documented `error.code`/`error.message` envelope, real TxtFlow `422` `error.fields` entries (field name plus message), or legacy `detail` `loc`/`msg` fields (never `input`). Text is capped at 300 characters with control characters removed; raw response text is never shown. The API key, message body, normalized and raw recipient input, and all metadata values are replaced with `[redacted]` if a server error echoes them. Replay-mismatch and template-placeholder errors never echo message content.
- **HTTPS and URL safety.** Use HTTPS in production. Plain `http://` is accepted only for loopback hosts (`localhost`, `127.0.0.1`, `::1`) for local development. Remote `http://` is rejected unless `TXTFLOW_ALLOW_INSECURE_HTTP=1` is set explicitly for trusted local development; never combine that override with a real key. Hostnames, ports, and brackets are validated, and invalid URLs produce safe configuration errors.
- **Read-only mode and scopes.** `TXTFLOW_READ_ONLY=1` (or `true`/`yes`/`on`) disables real sends in both CLI and MCP before any HTTP request, regardless of config source. A saved profile whose key has only `messages:read` also blocks `send` locally with a safe error before HTTP; a read-only key supplied through `TXTFLOW_API_KEY` goes to the server and is rejected there with `403`. The server's `403` remains authoritative for other clients. Preview, status, and doctor remain available. `txtflow connect` defaults to a read-only key; use `--scope read-write` only when sends are needed.
- **Onboarding secrets.** `connect`/`disconnect` accept the password only through hidden terminal input, never as a flag, env var, or piped stdin, and never retry login automatically. The `tf_cli_...` CLI token lives only in process memory for the command, is logged out best-effort, and is never saved. The saved API key goes to the OS keychain when available, otherwise a `0600` file in a `0700` directory; `credentials.json` must not be group/world-readable. A keychain-backed profile fails closed if the keychain is unavailable. `txtflow disconnect --local-only` warns that remote key/device remain active.
- **Doctor scope.** Doctor verifies config, public health, and read access only. It does not test `messages:write`; a read-only key can pass doctor and still get HTTP 403 on `send`. Doctor's failures appear in its stdout report and exit 1; ordinary command errors go to stderr. Additive `source` and `readOnly` fields show which configuration source is active and whether local sends are blocked.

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

### CLI onboarding (`connect` / `disconnect`)

- `/api/cli/v1` requests are single-attempt with no automatic retries, except transient network errors, timeouts, and `429`/`5xx` responses on pairing-status polls inside the pairing deadline. Login shares the server's web login rate limits (`429` with `Retry-After`). Onboarding honors the full server `Retry-After` value (numeric seconds or HTTP-date; server limits are 600-3600 seconds) rather than the send delay's 30-second clamp, and shows the wait in seconds. A `404` on login means the server does not support CLI onboarding (`/api/cli/v1`); upgrade the server or use environment variables. Non-envelope HTML/plain error responses use onboarding-specific safe fallbacks that never mention the API key.
- API key creation has no idempotency key because raw keys cannot be recovered. `connect` stores the exact key label, scopes, and creator user id in `pending.json`. On any non-success key-create outcome (`4xx`, unexpected `2xx`/`3xx`, `408`/`425`, `5xx`, timeout, lost response, or malformed response), it runs the full cleanup: lists active keys, matches the exact unique label plus scopes and stored creator user id (no local-clock window, and works from a different owner/admin account), revokes a single match, unpairs the newly paired device, and exits. A successful complete list with zero active matches confirms cleanup and clears pending; one match is revoked; multiple matches or a list failure keeps the non-secret pending journal and tells you to run `txtflow disconnect`. If saving the profile fails after key creation, it revokes the new key and unpairs the device.
- If `connect` is interrupted, stops with a non-retryable pairing-status error, or reaches the polling deadline without a server-confirmed `expired`/`paired` status, `pending.json` keeps the pairing ID (only a confirmed `expired` status or completed cleanup clears it). `pending.json` holds only server URL, workspace, scopes, creator user id, pairing ID, key label, and device id/name, never secrets. `txtflow disconnect` reads that journal, logs in (any owner/admin account works), resolves the pairing ID when no device ID is recorded (cancelling a still-pending code, clearing expired ones, or unpairing a code that was consumed), revokes the matching key, unpairs the device, reports the cleaned IDs in JSON, and clears it. If the server keeps reporting a consumed pairing as paired without device metadata, pending state is kept and `disconnect` exits nonzero with guidance to check the TxtFlow dashboard (Devices) and retry, or clear local state with `txtflow disconnect --local-only --yes`. `logout` failures are ignored (the token expires after the server's default 20 minutes, configurable with `CLI_SESSION_TTL_MINUTES` from 1 to 120); `disconnect` retries are idempotent because server deletes return `204` for already-revoked keys/devices and pairing cancellation is idempotent.
- `disconnect` keeps the local profile/pending state if any remote revoke or unpair fails, reports the failed step, and supports retrying the same command. Only the saved/pending key and device are touched. Local removal deletes the keychain/file secret first, then pending state, then `config.json` last, and refuses a symlinked config directory; if any step fails it reports the remaining files and a rerun retries.

## Troubleshooting

| Symptom | Likely cause | What to do |
| --- | --- | --- |
| `401` unauthorized | Missing, mistyped, revoked, or disabled API key. | Check `TXTFLOW_API_KEY` in the environment where the CLI or MCP server runs, or check the saved profile (`txtflow doctor` shows `source`). Run `txtflow disconnect` and `txtflow connect` again if the saved key was revoked. Doctor reports auth failure. |
| `403` forbidden | Key lacks the required scope. | `send` needs `messages:write`; `status` and `doctor` reads need `messages:read`. Doctor verifies read access only, so a read-only key can pass doctor and still fail send with `403`. Use a key with the right scope. |
| `404` not_found | Message ID is not in this workspace, or wrong base URL/workspace. | Verify the UUID and that `TXTFLOW_BASE_URL` and key belong to the same workspace. A `404` for the zero UUID during doctor is expected when its envelope is valid. |
| `409` conflict / `idempotency_key_mismatch` | Server state conflict, or a `200` replay returned a message that does not match the request. | For `idempotency_key_mismatch`, the key was already used for a different message; no new SMS was sent. Do not reuse that key. Preview the intended message, get new approval, and use a new key. For other `409`, read the safe server message. |
| `429` too many requests | TxtFlow API rate limit (default public send limit is 60 per minute per API key), or carrier/Android SMS limits. | `send` retries up to 3 attempts total and respects `Retry-After` up to 30 seconds. If it still fails, `RetryExhaustedError` is a known rate-limit rejection of that attempt, not an ambiguous outcome: wait before retrying with the exact same idempotency key and payload, and do not switch keys. Carrier/Android limits can also delay or fail delivery even when the API accepts the message; check status rather than creating new sends. |
| Redirect response (`3xx`) | Base URL points at an `http://` or old host that redirects. | Redirects are not followed. Set `TXTFLOW_BASE_URL` to the final `https://` origin. |
| `status --wait` exits `0` with `timedOut: true` | The wait budget expired before `delivered`/`failed`. This is not an HTTP failure. | Read the last known status. Poll again later or report the status to the owner. Do not resend automatically. |
| Message stays `queued` or `fetched` | The paired Android phone is offline, has no service, or the SMS has not been fetched yet. | Bring the phone online and check status again. Do not create a duplicate send. |
| Message stays `sent`, or never reaches `delivered` | `sent` only means Android handed the SMS to the radio. Not every carrier returns delivery reports. | Keep waiting while time remains, then report the last known status to the owner. Do not claim delivery from `sent`. |
| MCP tool cannot see config, or sends are unexpectedly blocked | The MCP host did not pass `TXTFLOW_*` in the server `env` block (env inheritance varies by host) and no saved profile is visible to that host/user, only one env variable is set, or `TXTFLOW_READ_ONLY`/the saved profile is read-only. | Run `txtflow connect` as the same user the MCP host runs as, or set both `TXTFLOW_BASE_URL` and `TXTFLOW_API_KEY` explicitly (never just one). `TXTFLOW_READ_ONLY=1` blocks sends with a safe error while preview, status, and doctor keep working; unset it or set `0` only after approval for real sends. |
| Ambiguous send failure (exhausted `5xx`, timeout after automatic retries, dropped connection or protocol error, malformed/unreadable `200`/`201`) | The request may have reached TxtFlow, but no usable or matching success response arrived; an exhausted `5xx` may still have accepted the message. | The outcome is unknown. Do not switch keys. Check status if you have a message ID, or rerun `send` with the exact same recipient, body, and idempotency key. A `200` replay is verified against the request. |
| Definite rejection or conflict (`400`, `401`, `403`, `404`, `409`, `422`, `200` replay mismatch / `409 idempotency_key_mismatch`) | The request was rejected or the key belongs to a different message. These are not ambiguous outcomes. | Do not automatically resend with a new key. Fix the cause first (input, key, scope, or message ID). For `idempotency_key_mismatch`, never reuse the key; preview the intended message and get new approval before using a new key. |
| Invalid metadata: key `source` | The `source` key is server-owned: TxtFlow overwrites it with `api` on public sends. | Remove `source` from metadata. Other keys are allowed; returned messages may include the API-added `source=api`. |
| MCP wait or send cancelled by the host | The MCP host's own tool-call timeout is shorter than the chosen wait budget or the expected send duration (about 105 seconds before overhead; not a ceiling because each request timeout applies per phase). | Configure the host tool timeout above the chosen wait budget (maximum 300 seconds) with margin, and above the expected send duration with generous margin for per-phase overrun; see [MCP host tool-call timeouts](#mcp-host-tool-call-timeouts). A cancelled send has an unknown outcome; reuse the same key and payload when retrying. |
| Invalid body: template placeholder | Body contains `{var}`, `{{var}}`, or `[var]` that TxtFlow would substitute on the server. | Rewrite the message without brace or bracket placeholders so preview matches what is sent. |
| Invalid URL config error | URL has bad scheme, malformed IPv6 brackets, non-numeric or out-of-range port, bad hostname, credentials, query/fragment (including a trailing bare `?` or `#`), or remote plain `http://`. | Use an `https://` origin. Plain `http://` is allowed only for `localhost`, `127.0.0.1`, or `[::1]`; only set `TXTFLOW_ALLOW_INSECURE_HTTP=1` for trusted local development. |
| Phone number normalized unexpectedly | All non-digit characters, including letters and extra `+` signs, are discarded; only a single leading `+` is preserved. | Check the preview's `To` value before approval. No country code is guessed or added. |
| Doctor exits `1` but stderr is empty | Doctor failures are reported in its stdout report (JSON with `--json`), unlike ordinary command errors. | Read `config`, `health`, and `auth` in the report to find which check failed. |
| `connect` says the server does not support CLI onboarding | Server is older than `/api/cli/v1`. | Upgrade the server, or set `TXTFLOW_BASE_URL` and `TXTFLOW_API_KEY` manually. |
| `connect` refuses because a profile or pending state exists | Only one profile is supported; an interrupted connect leaves `pending.json`. | Run `txtflow disconnect` (or `--local-only --yes` if the server is unreachable). |
| Saved profile says keychain backend is unavailable, or key not found | OS keychain locked/missing or key deleted after profile was saved. | Unlock/repair the keychain and retry, or use env variables. A saved keychain-backed profile fails closed if the keychain backend is unavailable (null/fail) or locked, so `disconnect --local-only --yes` keeps metadata/pending; local-only removal works once the keychain backend is usable (a missing entry is then treated as already removed), or delete the local files manually if the backend is unusable. If `config.json` itself is unreadable and no usable keychain backend exists, `disconnect --local-only --yes` removes the file artifacts and warns that any keychain entry could not be checked and must be deleted manually (`txtflow-cli` / `default` in Keychain Access on macOS); a plain remote `disconnect` still requires readable config and exits 1. The tool never silently falls back to another store when metadata says keychain; a null keyring backend is not considered available during `connect`, so it falls back to the `0600` file. |
| `send` says the saved profile is read-only | `txtflow connect` defaulted to `--scope read` (`messages:read` only). | Run `txtflow disconnect`, then `txtflow connect --scope read-write` (or use a read+write `TXTFLOW_API_KEY`). Preview/status/doctor still work read-only. An env-provided read-only key is not blocked locally; the server returns `403` on send. |
| Env settings do not match saved profile | Any single env variable switches config to env-only mode; both must be set non-empty, and env wins over a saved profile. | Set both `TXTFLOW_BASE_URL` and `TXTFLOW_API_KEY` to non-empty values, or unset both to use the saved profile. A present-but-empty variable is treated as a config error, not as absent. `connect` warns when either is set. |
| `connect` timed out creating the API key / cleanup could not be confirmed | The key may have been created before the response was lost; cleanup by exact label + scopes + creator failed or needs retry. | Run `txtflow disconnect --email you@example.com` (or `--local-only --yes` after manually revoking in TxtFlow). Do not rerun `connect` with a new key until cleaned up. |
| `connect` stops with a pairing-status error or polling deadline | The pairing code may still be active; `connect` could not confirm expiry or pairing, so it keeps `pending.json` with the pairing ID. | Run `txtflow disconnect --email you@example.com` to log in again, cancel any still-pending code, or unpair a phone that paired; then rerun `connect`. |
| `disconnect` reports incomplete and keeps local state | A key revoke, device unpair, keychain delete, or local file removal failed partway. | Fix connectivity/permissions or unlock the keychain, then rerun the same `disconnect` command; remote deletes are idempotent and local removal retries remaining files. The error lists what remains. |
| `connect` or `disconnect` says another run is active | A live `connect`/`disconnect` process holds the OS advisory lock on `connect.lock`. | Wait for the other run to finish; the kernel releases the lock automatically when that process exits or crashes. File age and contents are irrelevant. The CLI never deletes `connect.lock`; manually deleting it while a run holds the lock does not stop that run and can let another run start on a new file, so delete it only when no command is running. |
| QR will not scan in the terminal | Terminal font/size/contrast or `--no-qr` used. | Enter the printed server URL and short code manually in TxtFlow Gateway; the short code and URL in the output come from the server's `qrPayload`. |
| Password prompt refuses to run or says no terminal | Remote `connect` and remote `disconnect` require an interactive terminal for hidden password input; no password flag or stdin pipe exists. Flags do not make them fully non-interactive. | Run interactively; only `disconnect --local-only --yes` runs without any prompt. Pass non-secret flags like `--server`, `--email`, `--workspace` in addition to the TTY. |
| Profile file permission or symlink error | `credentials.json` is group/world-readable, or a config path/directory is a symlink. | `chmod 600` the credentials file / remove the symlink; the tool refuses unsafe secret storage and never follows a symlinked config directory. |

## Development, tests, and lint

All tests are offline: HTTP is mocked with `httpx.MockTransport`, waits use an injected clock and sleep, the keychain is faked, every test gets a temporary `TXTFLOW_CONFIG_DIR`, and the optional stdio handshake test starts the real MCP subprocess but calls only offline `preview` and config-error `send`/`doctor` paths. No test uses real credentials, the real OS keychain, or the real TxtFlow API. Tests cover profile storage (keychain round-trip, null-backend file fallback, delete verification with PasswordDeleteError, permissions/0700/0600, symlink and symlinked-config-dir refusal, atomic writes, fail-closed keychain including metadata keychain with unusable backend, failure-safe ordered removal and leftover files, corrupt-config removal warnings and locked-keychain failure, OS advisory connection lock exclusivity/race/crash release), present-but-empty env handling, read-only send guard and config-error readOnly reporting, onboarding client errors/redaction/Retry-After/large limits and HTML/empty-message fallbacks, pairing-code cancellation request, full connect/disconnect flow, QR/no-QR/no-pair, interactive JSON prompt stdout purity, confirmed expired pairing, 503 pairing retry, pairing poll non-retryable 401/malformed 200/paired-without-device/timeout-to-deadline paths keeping pending for disconnect cancel or late-pair unpair, pairing-ID persistence/recovery on pending-write, interrupt, late-pairing, cancel-failure, and cancel-race paths, key-create non-success recovery with clock skew and different-account pending cleanup, pending-only JSON IDs, save-failure cleanup, disconnect partial failure retry, and MCP profile resolution.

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
    config.py        # env-or-profile resolver, URL/port/host/read-only validation
    profiles.py      # keychain/0600 profile storage, pending journal, atomic writes
    onboarding.py    # /api/cli/v1 onboarding client for connect/disconnect
    qr.py            # terminal QR rendering (segno)
    errors.py        # safe error types (no keys, bodies, recipients, or metadata)
    validation.py    # phone/body/template/key/device/metadata/message-ID/wait rules
    models.py        # Message, minimal status DTO, SendResult, WaitResult
    client.py        # TxtFlowClient, replay verification, retry policy, wait budget, doctor
    cli.py           # Typer CLI (txtflow): connect/disconnect/status/send/preview/doctor
    mcp_server.py    # MCP stdio server (txtflow-mcp)
  tests/
    support.py
    test_profiles.py
    test_onboarding_client.py
    test_connect_disconnect_cli.py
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
- **Onboarding contract:** the CLI relies on TxtFlow's additive `/api/cli/v1` routes (login/logout, workspaces, API keys with explicit `scopes`, devices, and pairing codes including idempotent cancellation) introduced alongside this change. API keys are created read-only by default via the CLI; the dashboard path still creates both scopes. Password reset on the server deletes `cli_sessions` but does not revoke existing API keys; `txtflow disconnect` revokes the saved key explicitly. Pending key recovery matches the exact label, scopes, and stored creator user id, never a local clock window.
- **Single profile:** `profiles.py` stores one profile named `default` (`config.json`, keychain/`credentials.json`, `pending.json`, and a persistent `connect.lock` guarded by an OS advisory lock; the CLI never deletes the lock file, and manual deletion while a run is active can let a second run start). `TXTFLOW_CONFIG_DIR` overrides the platform config directory and must not be a symlink. If either env variable is present (even empty), both must be non-empty and env wins; otherwise the saved profile is used.
