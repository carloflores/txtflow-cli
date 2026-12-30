---
name: txtflow-messaging
description: Send one owner-approved SMS and check its delivery status through TxtFlow using the txtflow CLI or txtflow-mcp tools. Preview first, get explicit per-call owner approval of the exact previewed values, then send. Use only for single, explicitly approved sends and status polling; stop for bulk, scheduled, or marketing without consent, or requests to read replies, contacts, or threads.
---

# TxtFlow messaging: single approved SMS only

Use this skill to send **one** SMS through the owner's paired Android phone (TxtFlow) and to read its delivery status. TxtFlow's public API v1 and this CLI/MCP support single sends and status reads only; they cannot read replies, contacts, or threads (TxtFlow itself can receive inbound SMS and dashboard replies).

## Hard guardrails

- **Preview first, then explicit approval of the exact values.** Run preview before every send. Show the approving owner the normalized recipient, exact message body, idempotency key, metadata, and device (or "any available gateway"), then obtain explicit per-call approval of those exact values. If recipient, body, key, metadata, or device changes, run preview again and obtain approval again. If approval is missing, make a preview only.
- **One recipient, one message.** Do not bulk-send, loop over recipients, schedule, or resend automatically. Never use one send for multiple people.
- **STOP, opt-out, consent, and quiet hours are checked outside this CLI/MCP.** TxtFlow itself can receive inbound SMS and dashboard replies, but this CLI/MCP and TxtFlow's public API v1 cannot read replies, contacts, or threads, and this tool cannot enforce consent, suppression, or quiet hours. Before preview or send, check an operator-maintained suppression list (STOP/opt-out requests) and the recipient's local quiet hours outside this CLI/MCP. For marketing, require documented consent and a working opt-out path. If no reliable external check exists, stop and ask the owner. Record any STOP or opt-out manually in the operator's list immediately and never send to that recipient again. No unsolicited marketing.
- **No server-side templates.** Rewrite bodies containing `{var}`, `{{var}}`, or `[var]` placeholders before preview. TxtFlow substitutes them on the server, so an exact preview is impossible and the client rejects them.
- **Protect secrets and content.** Never put the API key or message body in logs, errors, tickets, unrelated chat, or broad channels. Show the body only to the approving owner in the required preview. Treat preview output, CLI `--json` output, and MCP output as sensitive. Never ask the owner to paste the API key or password into chat. Do not run `txtflow connect` or `txtflow disconnect` from this messaging workflow; they are owner-run setup commands (CLI-only, not MCP tools). If configuration is missing or read-only, tell the owner.
- **No invented endpoints or tools.** Use only the CLI commands or MCP tools below. Do not call other TxtFlow endpoints, build raw HTTP requests, or change recipient/body/key between preview and send.
- **Respect read-only mode.** If `TXTFLOW_READ_ONLY` is truthy, or the saved profile uses a read-only key (`messages:read` only, the `txtflow connect` default), sends are blocked locally before HTTP. An environment-supplied read-only key is sent to the server and rejected there with `403` without `messages:write`. Do not try to work around it; preview, status, and doctor still work.
- **Stop for out-of-scope needs.** TxtFlow's public API v1 and this CLI/MCP have no replies, contacts, threads, templates, webhooks, scheduling, bulk sending, or retry endpoints. TxtFlow itself can receive inbound SMS and dashboard replies, but this CLI/MCP cannot read them. Tell the owner that the request is outside v1 and stop.

## Configuration

Runtime commands read configuration from the process environment where the CLI or MCP server runs, or from the single saved profile created by the owner with `txtflow connect`:

- **Env override is atomic:** if either `TXTFLOW_BASE_URL` or `TXTFLOW_API_KEY` is present (even empty), both must be set non-empty and the environment is used exclusively; one set variable or a present-but-empty value is a configuration error, never a fallback, and env values are never mixed with the saved profile. If both are absent, the saved profile is used (server URL, workspace, key id/prefix/scopes, paired device metadata; the raw key lives in the OS keychain or a `0600` file).
- `TXTFLOW_BASE_URL`: public origin of the owner's TxtFlow instance, for example `https://sms.example.com`. Must be `https://`, or plain `http://` only for loopback hosts (`localhost`, `127.0.0.1`, `::1`). Remote `http://` needs `TXTFLOW_ALLOW_INSECURE_HTTP=1` for trusted local development only.
- `TXTFLOW_API_KEY`: API key from `txtflow connect` or TxtFlow Dashboard -> API keys, starting with `tf_live_`. It needs `messages:write` for sends and `messages:read` for status and doctor.
- `TXTFLOW_READ_ONLY` (optional): `1`/`true`/`yes`/`on` disables real sends in CLI and MCP regardless of config source. Falsy or empty (`0`/`false`/`no`/`off`/empty) allows sends unless the saved profile's key is read-only. A saved profile created with `txtflow connect` default (`--scope read`) has only `messages:read`, so sends are blocked locally before HTTP; the server's `403` remains authoritative. Preview, status, and doctor still work.
- `TXTFLOW_CONFIG_DIR` (optional): overrides where the saved profile lives; normally leave it unset.

Preview needs no environment variables and makes no network call; `version` also never reads the profile. `txtflow doctor` reports additive `source` (`environment`, `profile`, or `null`) and `readOnly` fields in JSON and prints the source in human output, never the key. If configuration is missing, read-only, revoked, or broken, ask the owner to run `txtflow connect` (or set both env variables) and never ask for credentials in chat. For MCP, environment inheritance varies by host: the saved profile works automatically when visible to that process, or set both `TXTFLOW_BASE_URL` and `TXTFLOW_API_KEY` explicitly in the MCP server `env` block. Keep real MCP config with secrets untracked and outside the repo.

## Workflow

### 1. Preflight: eligibility, suppression, consent, quiet hours

Completion criterion: a reliable external check shows the recipient is allowed to receive this message now, or you stop.

- Check the operator-maintained suppression list (STOP/opt-out requests). If the recipient is on it, stop and never send.
- Check the recipient's local quiet hours using the recipient's timezone. If now is inside quiet hours, stop and tell the owner.
- For marketing, confirm documented consent and a working opt-out path. Without both, stop.
- TxtFlow itself can receive inbound SMS and dashboard replies, but this CLI/MCP and TxtFlow's public API v1 cannot read replies, contacts, or threads, and this tool cannot enforce consent or quiet hours. If no reliable operator process exists for these checks, stop and ask the owner rather than guessing.
- Confirm the request is for one recipient and one message. Turn a general brief, campaign, or multi-recipient list into a preview-only draft for one recipient and stop.
- Do not guess a country code. Use the recipient number as supplied and check the normalized preview.

### 2. Preview and validate first

Completion criterion: preview succeeds and shows the normalized recipient, exact body, character count, idempotency key, device, and metadata.

CLI:

```bash
txtflow preview \
  --to "+15550100001" \
  --body "Your order is ready for pickup." \
  --idempotency-key "lead-1042-sms-1" \
  --metadata "orderId=1042"
```

Use `--body-file path` instead of `--body` for sensitive bodies to avoid exposing the text in shell history or process arguments. Never pass both. Add `--device-id UUID` to target one gateway. Add `--json` before or after the command.

MCP: `txtflow_preview_message(to, body, idempotency_key, device_id=None, metadata=None)`.

Rules enforced by preview:

- Recipient: all non-digit characters, including letters and extra `+` signs, are discarded; only a single leading `+` is preserved. 7 to 15 digits are required. No country code is added or guessed.
- Body: outer whitespace is trimmed; 1 to 4096 characters are required. Any body containing `{var}`, `{{var}}`, or `[var]` (letters, digits, underscores, dots, optional spaces inside braces/brackets) is rejected because TxtFlow substitutes those placeholders on the server and preview could not match. Rewrite without brace or bracket placeholders. Plain unmatched braces and brackets are allowed. Validation errors never echo the body.
- Idempotency key: 1 to 64 printable ASCII characters, stable for this logical message and its exact payload. Use a generic key such as `lead-1042-sms-1` or `<client>-<record>-sms-1`. Reuse it only for retries of the identical request.
- Device ID: optional UUID of a paired gateway. Omitting it means any available gateway.
- Metadata: optional string `KEY=VALUE` pairs, at most 50 keys and 4 KB of JSON. Duplicate keys are rejected. The key `source` is reserved by TxtFlow and rejected before preview or send without echoing the value; the API adds `source=api` internally.

Preview output contains the exact body. Treat preview stdout, CLI `--json`, and MCP preview results as sensitive; show them only to the approving owner.

### 3. Show the preview and obtain explicit approval

Completion criterion: the owner explicitly approves the exact normalized recipient, exact body, idempotency key, metadata, and device shown in the preview.

- Show the owner: normalized recipient (`to`), exact body, character count, idempotency key, metadata, and device (or "any available gateway").
- Ask for explicit approval of those exact values for this one send. Do not treat a general brief, earlier approval of different wording, or silence as approval.
- If anything changes (recipient, body, key, metadata, or device), go back to step 2, preview the new values, and obtain approval again.
- If approval is not given, stop. Do not call `send` or `txtflow_send_message`.

### 4. Send once with the identical previewed payload

Completion criterion: the send returns a message ID, status, replayed flag, and idempotency key, and you have reported them without echoing the body in broad channels.

CLI:

```bash
txtflow send \
  --to "+15550100001" \
  --body "Your order is ready for pickup." \
  --idempotency-key "lead-1042-sms-1" \
  --metadata "orderId=1042"
```

The recipient, body, key, metadata, and device must exactly match the approved preview. Add `--json` before or after the command for machine-readable output; it includes the full message body, so treat it as sensitive. Never use interactive prompts; none exist.

MCP: `txtflow_send_message(to, body, idempotency_key, device_id=None, metadata=None)`.

- This sends a **real SMS** through the owner's paired Android phone. The phone must be online and have service.
- MCP tool annotations are hints only. The host and agent must require explicit per-call owner approval of the previewed values; the server cannot prove approval happened and does not enforce this skill's preflight checks.
- `TXTFLOW_READ_ONLY` truthy blocks sends with a safe error before any HTTP request.
- `201` / `"replayed": false` means a new message was queued (`queued` is not delivered).
- `200` / `"replayed": true` means the idempotency key matched an existing message and no new SMS was sent. The client verifies the returned message matches the request (direction `outbound`, normalized recipient, exact trimmed body, requested device, every requested metadata pair, known status). The API adds `source=api` internally; clients cannot supply metadata key `source`. If a `200` replay does not match, it fails with `idempotency_key_mismatch`: the key was already used for a different message, no new SMS was sent, and you must not reuse that key. If a `201` response does not match the request, it fails with a response error; check TxtFlow before retrying with the same key.
- HTTP retries for `429`, `5xx`, and timeouts are automatic, bounded to 3 attempts total, and reuse the same key and payload. After automatic retries are exhausted:
  - Exhausted `429` (`RetryExhaustedError`) is a known rate-limit rejection of that attempt, not an ambiguous outcome. Wait before retrying with the exact same idempotency key and payload; do not switch keys.
  - Exhausted `5xx` (`RetryExhaustedError`), a timeout after automatic retries, a post-transmission transport drop or protocol error, and a malformed/unreadable `200`/`201` may have an unknown outcome. Do not switch keys: check status if you have a message ID, or rerun send with the exact same recipient, body, and idempotency key.
  - Known `4xx` responses (`400`, `401`, `403`, `404`, `409`, `422`) and a `200` replay mismatch (`409 idempotency_key_mismatch`) are definite rejections or conflicts, not ambiguous. Do not trigger a new-key resend without first fixing the cause and following the preview and approval rules; never reuse a key after `idempotency_key_mismatch`.
- MCP send returns `replayed`, `idempotencyKey`, and a minimal message status (no body, metadata, phone number, or device fields). CLI human output omits the body; CLI `--json` includes the full message and `idempotencyKey`.
- Report the message ID, recipient, status, replayed flag, and key to the owner. Do not put the message body, metadata values, or API key in logs, tickets, unrelated chat, or broad channels.

### 5. Check or wait for status

Completion criterion: a final `delivered` or `failed` status is known, or a timeout is reported to the owner with the last known status.

CLI:

```bash
txtflow status <MESSAGE_ID>
txtflow status <MESSAGE_ID> --wait --timeout 120 --interval 5
```

MCP: `txtflow_get_message(message_id)` or `txtflow_wait_for_message(message_id, timeout_seconds=120, interval_seconds=5)`.

- Status values: `queued`, `fetched`, `sent`, `delivered`, `failed`.
- `sent` is **not** delivered. It only means Android handed the SMS to the radio. Keep waiting or polling while a delivery answer matters and time remains.
- Only `delivered` confirms carrier delivery, and not every carrier returns delivery reports.
- `failed` is terminal. Inspect `failureCode` and `errorMessage`, report them, and ask the owner before any new attempt. Do not automatically resend or create a new idempotency key.
- Wait bounds: `--timeout` / `timeout_seconds` 5 to 300 (default 120); `--interval` / `interval_seconds` 2 to 300 (default 5). The timeout is a **polling budget**, not a hard process deadline: the deadline gates sleeps and new poll starts (sleeps are shortened to the remaining budget and no new status read starts once the deadline is reached), and each status read's HTTP timeout is capped to `min(15 s, remaining budget)`. `httpx` applies that timeout per connect, read, write, and pool phase, so a single read and total wall-clock time can exceed the polling budget. CLI `status` without `--wait` ignores `--timeout` and `--interval`.
- MCP host tool-call timeouts: hosts may cancel a tool call at their own timeout. Configure the host tool timeout above the chosen wait budget (maximum 300 s) with margin, or choose a smaller wait budget. A send normally allows about 105 s before small overhead (three 15 s request timeouts, one per attempt, plus two capped 30 s `Retry-After` delays). Each 15 s request timeout applies to each connect, read, write, and pool phase, so slow network phases can push a send beyond 105 s; this is not a hard ceiling. Set the host send-tool timeout above that with generous margin for per-phase overrun. A host-cancelled send is ambiguous: treat the outcome as unknown and use the same-key recovery above.
- `--wait` exits 0 even when it times out; check `timedOut` (`true` means the last status is not final) or the human timeout note. Report the last known status and ask before retrying. If the first status read times out before any status is known, the command exits 1; if a later read times out, the last known message is returned with `timedOut: true`.
- Saved-profile config: if `send` fails with a configuration error saying the saved profile is read-only, do not try to bypass it or switch keys. Tell the owner the profile needs reconnecting with `--scope read-write` (after `txtflow disconnect`) or a read+write env key. If the error mentions a missing/unavailable keychain or saved credentials, tell the owner to repair the keychain or reconnect; do not try to read or print the stored key. A saved keychain-backed profile fails closed if the keychain backend is unavailable or locked, so `txtflow disconnect --local-only --yes` works once the keychain backend is usable (a missing entry is then treated as already removed); if the backend is unusable, delete the local files manually. A plain remote `disconnect` requires readable `config.json`/`pending.json` and exits 1 on corrupt metadata. If `config.json` is unreadable and no usable keychain backend exists, `txtflow disconnect --local-only --yes` removes the files and warns that any keychain entry could not be checked and must be deleted manually (`txtflow-cli` / `default`).
- Status checks never retry automatically and never send an SMS. MCP get/wait return the minimal status DTO without body, metadata, phone number, or device fields. CLI `--json` includes the full message body; treat it as sensitive.

### 6. Handle errors, connectivity, and doctor

Completion criterion: the owner has a clear, safe next step for any failure.

- `txtflow doctor --json` (CLI exit 0 only when all checks pass) or `txtflow_doctor` (MCP) checks config, public health, and read access. It is read-only and never sends an SMS. The auth probe is `GET /v1/messages/00000000-0000-0000-0000-000000000000`; it accepts only HTTP `404` with a valid TxtFlow `not_found` error envelope. HTTP `200` and unparsed/HTML `404` fail.
- Doctor verifies **read access only** and does not test `messages:write`; a read-only key can pass doctor and still fail `send` with `403`.
- Doctor failures are reported in its stdout report (JSON with `--json`) and exit 1 when `ok` is false. Ordinary CLI errors go to stderr. Doctor reads are single-attempt.
- Error envelope: `{"error": {"code": "...", "message": "..."}}`, with `error.fields` on real TxtFlow `422` validation errors. Server text is sanitized, capped at 300 characters, and stripped of echoed API key, body, recipient, and metadata values. Never ask for or print raw response text.
- Do not retry `400`, `401`, `403`, `404`, `409`, or `422` unchanged. These are definite rejections or conflicts, not ambiguous outcomes; fix the input, key, scope, or message ID first and follow preview and approval rules before any new-key resend.
- `429` and `5xx` on send are retried up to 3 total attempts with backoff; `Retry-After` is respected up to 30 seconds. Read/write/pool timeouts on send are retried the same way. Connect failures are not retried and mean no usable response was received.
- Exhausted `429` (`RetryExhaustedError`) tells you to wait before retrying with the exact same idempotency key and payload and not to switch keys; it is a known rate-limit rejection.
- Exhausted `5xx` (`RetryExhaustedError`), a timeout after automatic retries, post-transmission drops or protocol errors, and malformed/unreadable `200`/`201` responses have an unknown outcome; use the same-key recovery steps above.
- `409` with `idempotency_key_mismatch`: the key belongs to a different message. No new SMS was sent. Do not reuse the key; preview and get approval for a new key.
- For `401`, check for a missing, mistyped, or revoked API key. For `403`, check `messages:write` (send) or `messages:read` (status/doctor). For `404`, check the message UUID and workspace/base URL. For `429`, note both the TxtFlow API limit and carrier/Android limits.
- Redirects are not followed; set `TXTFLOW_BASE_URL` to the final `https://` origin. A phone that is offline leaves messages `queued` or `fetched`; do not create a duplicate send.

| Tool | Arguments | Returns | Notes |
| --- | --- | --- | --- |
| `txtflow_doctor` | none | `{ok, baseUrl, source, readOnly, config, health, auth}` | Read-only; no SMS; verifies read access only; never returns the key. `source` is `environment`, `profile`, or `null` on config failure; `readOnly` is true when TXTFLOW_READ_ONLY is truthy or the saved profile key is read-only, including config-failure reports where `source` is `null`. |
| `txtflow_preview_message` | `to`, `body`, `idempotency_key`, `device_id?`, `metadata?` | `{to, body, characters, idempotencyKey, deviceId, metadata}` | Offline; no network call; no config needed. Sensitive: includes exact body for owner approval. |
| `txtflow_send_message` | `to`, `body`, `idempotency_key`, `device_id?`, `metadata?` | `{message: <status DTO>, replayed, idempotencyKey}` | Real SMS after explicit per-call owner approval of the exact previewed values; one recipient only; blocked by `TXTFLOW_READ_ONLY`. |
| `txtflow_get_message` | `message_id` | `{message: <status DTO>, timedOut: false}` | Read-only single status read. |
| `txtflow_wait_for_message` | `message_id`, `timeout_seconds=120`, `interval_seconds=5` | `{message: <status DTO>, timedOut}` | Read-only polling; `timeout_seconds` 5 to 300; `interval_seconds` 2 to 300; stops on `delivered`/`failed`; `timeout_seconds` is a polling budget, not a hard wall-clock deadline. |

`metadata` is an object of string values; the key `source` is reserved by TxtFlow and rejected. The MCP status DTO contains only `id`, `direction`, `status`, `failureCode`, `errorMessage`, `attempts`, `queuedAt`, `sentAt`, `deliveredAt`, `failedAt`, `createdAt`, and `updatedAt`; it omits body, metadata, phone number, device fields, `occurredAt`, and `retryOfId`. MCP send annotations are `readOnlyHint=false`, `destructiveHint=true`, `idempotentHint=true`, `openWorldHint=true`; preview, doctor, get, and wait are read-only hints. Hints do not enforce approval. Tool errors return a safe message without the API key, body, recipient, metadata values, or raw response text.

## Privacy, logs, and outputs

- Never write message bodies, metadata values, recipient numbers, or API keys to logs, error reports, tickets, unrelated chat, or broad channels.
- Show the body, recipient, metadata, and key only to the approving owner as part of the required preview and approval step.
- `preview`, CLI `--json`, and MCP preview output are sensitive. CLI human `send` and `status` omit the body. MCP send, get, and wait return only the minimal status DTO.
- Prefer `--body-file` over `--body` for sensitive text to avoid shell history and process-list exposure. The API key belongs only in the OS keychain/`0600` profile saved by `txtflow connect` or in environment variables; never in argv, source control, logs, tickets, or chat. `connect`/`disconnect` never print the raw saved key, and MCP returns only minimal status DTOs.

## Exit codes and retry summary

| Condition | Send | Status, wait reads, doctor |
| --- | --- | --- |
| `429` exhausted | Retried with the same key and payload, max 3 attempts; `Retry-After` capped at 30 s; then `RetryExhaustedError`. Known rate-limit rejection of that attempt: wait before retrying with the exact same idempotency key and payload; do not switch keys. | Single attempt; `ApiError` (doctor reports it). |
| `5xx` exhausted | Retried with the same key and payload, max 3 attempts; `RetryExhaustedError` says the outcome is unknown, not to switch keys, and to check status or rerun with the exact same recipient, body, and key. | Single attempt; `ApiError` (doctor reports it). |
| Known `400`, `401`, `403`, `404`, `409`, `422` | Not retried; definite rejection or conflict, not ambiguous. Fix the cause and follow preview and approval rules before any new-key resend. | Single attempt; `ApiError` (doctor reports it). |
| Timeout | Read/write/pool timeouts retried same key, max 3 attempts; final `RequestTimeoutError` says outcome unknown and gives same-key recovery. ConnectTimeout is not retried and says no usable response. | Single attempt; `RequestTimeoutError`; wait caps each read's timeout to remaining budget. |
| Connect failure | Not retried; `NetworkError`, no usable response was received. | Single attempt; safe failure. |
| Dropped connection / protocol error after sending | Not retried; `NetworkError`, outcome unknown, do not switch keys, check status or rerun with exact same recipient, body, and key. | Single attempt; safe failure. |
| Malformed/unreadable `200`/`201` | Not retried; `ResponseError`, outcome unknown, same-key recovery. | `ResponseError` without raw body. |
| `200` replay mismatch | Definite conflict; `IdempotencyConflictError` (`409`, `idempotency_key_mismatch`); no new SMS was sent; do not reuse key. | Not applicable. |
| `201` mismatch | `ResponseError`; check TxtFlow before retrying with the same key. | Not applicable. |
| `TXTFLOW_READ_ONLY` enabled | `ConfigError` before HTTP. | Works normally. |

CLI exit codes: `0` success (including `status --wait` timing out), `1` error/HTTP failure/config/validation/doctor not ok, `2` invalid command usage. Errors never include the API key, message body, recipient, or metadata values.
