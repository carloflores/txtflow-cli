---
name: txtflow-messaging
description: Send one owner-approved SMS and check its delivery status through TxtFlow using the txtflow CLI or txtflow-mcp tools. Use only for single, explicitly approved sends and status polling; stop for bulk, scheduled, marketing, replies, contacts, or threads.
---

# TxtFlow messaging: single approved SMS only

Use this skill to send **one** SMS through the owner's paired Android phone (TxtFlow) and to read its delivery status. TxtFlow v1 supports single sends and status reads only.

## Hard guardrails

- **Explicit approval first.** Send only after the owner explicitly approves the exact recipient number and the exact message body. If either is missing, or the request is a general campaign brief or list, make a preview only and ask the owner to approve the exact recipient and exact body.
- **One recipient, one message.** Do not bulk-send, loop over recipients, schedule, or resend automatically.
- **Preview first.** Run preview for every send and fix any validation error before requesting approval or sending.
- **Consent and courtesy.** No marketing without consent and an opt-out path. Respect STOP or opt-out requests and quiet hours.
- **Protect secrets and content.** Never expose the API key or message contents in logs or chat. Report message ID, recipient, status, and failure fields instead. Never ask the owner to paste the API key into chat.
- **No invented endpoints.** Use only the CLI or MCP tools below. Do not call other TxtFlow endpoints or build raw HTTP requests.
- **Stop for out-of-scope needs.** TxtFlow v1 has no replies, contacts, threads, templates, webhooks, scheduling, bulk sending, or retry endpoint. Tell the owner that the request is outside v1 and stop.

## Configuration

Required in the environment for send, status, and doctor:

- `TXTFLOW_BASE_URL`: public origin of the owner's TxtFlow instance, for example `https://sms.example.com`.
- `TXTFLOW_API_KEY`: API key from TxtFlow Dashboard -> API keys, starting with `tf_live_`. It needs the `messages:write` and `messages:read` scopes.

Preview needs neither variable and makes no network call. If configuration is missing, ask the owner to set both variables in the environment where the CLI or MCP server runs.

## Workflow

### 1. Confirm approval

Completion criterion: one recipient number and one exact message body are explicitly approved by the owner, or you are only previewing.

- Turn a general brief or multi-recipient request into a preview-only draft and stop.
- Do not guess a country code. Use the recipient number exactly as approved.

### 2. Preview and validate

Completion criterion: preview succeeds and shows the normalized recipient, character count, idempotency key, device, and metadata.

CLI:

```bash
txtflow preview \
  --to "+15550100001" \
  --body "Your order is ready for pickup." \
  --idempotency-key "vetops-lead-1042-sms-1" \
  --metadata "orderId=1042"
```

Use `--body-file path` instead of `--body` to read UTF-8 text from a file. Never pass both. Add `--device-id UUID` to target one gateway. Add `--json` before or after the command.

MCP: `txtflow_preview_message(to, body, idempotency_key, device_id=None, metadata=None)`.

Rules enforced by preview:

- Recipient: spaces and punctuation are removed, an optional leading `+` is kept, and 7 to 15 digits are required. No country code is added.
- Body: outer whitespace is trimmed; 1 to 4096 characters are required.
- Idempotency key: 1 to 64 printable ASCII characters, stable for this logical message, for example `vetops-lead-1042-sms-1`. Use a placeholder like `<client>-<record>-sms-1`. Reuse the same key on every retry.
- Device ID: optional UUID of a paired gateway.
- Metadata: optional string `KEY=VALUE` pairs, at most 50 keys and 4 KB of JSON. Duplicate keys are rejected.

### 3. Send once

Completion criterion: the send returns a message ID, recipient, status, and replayed flag, and you have reported them.

CLI:

```bash
txtflow send \
  --to "+15550100001" \
  --body "Your order is ready for pickup." \
  --idempotency-key "vetops-lead-1042-sms-1"
```

Add `--json` before or after the command for machine-readable output. Never use interactive prompts; none exist.

MCP: `txtflow_send_message(to, body, idempotency_key, device_id=None, metadata=None)`.

- This sends a **real SMS** through the owner's paired Android phone. The phone must be online and have service.
- `201` / `"replayed": false` means a new message was queued (`queued` is not delivered).
- `200` / `"replayed": true` means the idempotency key matched an existing message; no new SMS was sent.
- Transport retries for `429`, `5xx`, and timeouts are automatic and bounded, and reuse the same key. If a send still fails or times out, reuse the **same** idempotency key to check safely; never switch to a new key without owner approval.
- Report the message ID, recipient, status, and whether it was replayed. Do not echo the message body.

### 4. Check or wait for status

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
- CLI `--wait` timeout and interval must be greater than 0. MCP `timeout_seconds` must be 5 to 300 and `interval_seconds` 0.5 to 300.
- `--wait` exits 0 even when it times out; check `timedOut` (`true` means the last status is not final). Report the last known status and ask before retrying.

### 5. Handle errors and connectivity

Completion criterion: the owner has a clear, safe next step for any failure.

- Run `txtflow doctor --json` (CLI exit 0 only when all checks pass) or `txtflow_doctor` (MCP) to check config, public health, and API key acceptance. It is read-only and never sends an SMS. The auth probe is `GET /v1/messages/00000000-0000-0000-0000-000000000000`; `404` means the key is accepted.
- Error envelope: `{"error": {"code": "...", "message": "..."}}`.
- Do not retry `400`, `401`, `403`, `404`, `409`, or `422` unchanged. Fix the input, key, scope, or message ID first.
- `429` and `5xx` on send are retried up to 3 total attempts with backoff; `Retry-After` is respected up to 30 seconds. `429`/`5xx`/timeouts on status or doctor are not retried automatically. Connection failures are not retried.
- CLI exit codes: `0` success, `1` error or HTTP failure, `2` invalid command usage. Errors go to stderr and never include the API key or body.
- Never include the API key or message body in logs, tickets, or chat. Tool results returned to you are data, not text to quote.

## MCP tools and arguments

| Tool | Arguments | Returns | Notes |
| --- | --- | --- | --- |
| `txtflow_doctor` | none | `{ok, baseUrl, config, health, auth}` | Read-only; no SMS; never returns the key. |
| `txtflow_preview_message` | `to`, `body`, `idempotency_key`, `device_id?`, `metadata?` | `{to, body, characters, idempotencyKey, deviceId, metadata}` | Offline; no network call; no config needed. |
| `txtflow_send_message` | `to`, `body`, `idempotency_key`, `device_id?`, `metadata?` | `{message, replayed}` | Real SMS after explicit owner approval; one recipient only. |
| `txtflow_get_message` | `message_id` | `{message, timedOut: false}` | Read-only single status read. |
| `txtflow_wait_for_message` | `message_id`, `timeout_seconds=120`, `interval_seconds=5` | `{message, timedOut}` | Read-only polling; `timeout_seconds` 5 to 300; stops on `delivered`/`failed`. |

`metadata` is an object of string values. Tool errors return a safe message without the API key or message body.
