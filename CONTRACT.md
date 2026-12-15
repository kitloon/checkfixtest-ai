# API contract

Project-scoped workspaces on FastAPI and SQLite, with authenticated cookie sessions and a same-origin frontend. Workspace requests identify a project using X-Project-ID or project_id in the URL. Legacy requests default to the original project. IDs are integers (UI prefixes them FB-/QA-). UTC ISO timestamps. JSON errors use `detail`. Interactive schema: `/docs`.

## Accounts

- `GET /api/health`, `GET /api/auth/status` (`needs_setup`).
- `POST /api/auth/setup {email,password,name}` creates first admin once.
- `POST /api/auth/register {email,password,name}` creates customer.
- `POST /api/auth/login {email,password}`, `POST /api/auth/logout`.
- `GET /api/auth/me` returns authenticated user.
- `PATCH /api/users/{id} {role: customer|staff|admin}` admin only; last admin is protected.

## Read model

`GET /api/state` returns `user`, `feedback`, `tickets`, `project`, `users`, `jobs`, `ai_engine`, `ai_configured`, `browser_verification_configured`. The project engine defaults to `codex`, including when the project has an existing API key.

Customers receive only their own feedback, safe project fields, and empty tickets/users/jobs. Feedback includes ticket status, description, expected outcome, timestamps, customer, protected `photo_url`, `page_url`, `app_version`, and per-staff `unread`. Staff tickets include `version`, status, owner, feedback count, confirmation evidence, retest result/build version and activity history.

## Feedback

- `POST /api/feedback`: multipart `description` and `idempotency_key` required; `expected`, `photo`, `page_url`, `app_version` optional. Creates feedback and New ticket atomically. Same user/key/payload returns original feedback; changed payload returns conflict.
- `GET /api/photos/{id}`: owner or staff only.
- `POST /api/feedback/{id}/read`: staff only, per-user read record.

## Tickets

All mutations below require staff and current integer `version`. Stale revisions return 409.

- `POST /api/tickets/{id}/transition {version,status,evidence?,build_version?}` supports New → Confirmed with evidence, Confirmed → Fixing, Fixing → Testing, and Fixed → Fixing to reopen. With Auto-confirm on, a successful confirmation also moves the ticket to Fixing and returns the resulting ticket. Entering Testing enqueues a browser check or records why it could not start. Testing → Fixing, Confirmed → New, Fixing → Confirmed, and Fixing → New record the move in issue history. Verification is required to reach Fixed.
- `POST /api/tickets/{id}/verify {version,outcome,evidence,build_version}` records a manual test in Testing. `Passed` moves to Fixed, and `Failed` stays in Testing. `fix_version` is an accepted alias for `build_version`.
- `POST /api/tickets/{id}/assign {version,user_id}`: staff/admin owner or null.
- `POST /api/tickets/{id}/comment {version,message}`: activity entry.

## Project and jobs

- `PUT /api/project {version,name,website,rules,allowed_origins}`: admin only. Rules and origins are string arrays. Omitting the legacy website or widget origins preserves the saved value on edit.
- `GET /api/embed-config`: public widget configuration.
- `POST /api/tickets/{id}/analyze` queues a staff-requested analysis using the project's selected engine. Codex and Claude Code use their respective server CLI sign-ins. An incomplete explicitly selected API connection returns 503.
- `PUT /api/ai-settings` accepts an optional `engine` field (`codex`, `claude`, or `api`) alongside the versioned API profiles. Saving profiles without this field preserves the engine. Switching to `api` requires a configured profile.
- `GET` and `POST /api/mcp-connections` let signed-in staff list and create their own project connections. Administrators can list all connections in the project. Creation accepts `label` and optionally sets `allow_fix_result` with administrator access. It returns a 30-day bearer token once. A project administrator can change `allow_fix_result` using `PATCH /api/mcp-connections/{id}`. `DELETE /api/mcp-connections/{id}` revokes an owned connection.
- `/mcp` supports stateless Streamable HTTP with `Authorization: Bearer <token>`. `get_ticket` reads the ticket, its current revision and evidence references. `get_ticket_evidence` retrieves one image by ticket ID, evidence kind and evidence ID. `submit_fix_result` with explicit permission and the current ticket revision records `summary`, `tests`, `build_version` and optional `pr_url` for a Fixing ticket. These tools recheck the owner's current project access.
- A matching-build retest records `repair_result_id` in its verification event when it verifies the latest AI fix result of the current fixing cycle. Only verification can mark the ticket Fixed.
- `GET /api/jobs/{id}`: staff only; status, result, error, attempts and stale flag.

AI output is strictly validated. Fix submissions add history, and verification controls ticket status. Only configured provider endpoints are called. Browser verification resolves the website from the linked folder and supports legacy configurations. See the browser endpoints below.


## Browser runs

- `POST /api/tickets/{id}/browser-runs {version,mode:"reproduce"|"retest",build_version?}`: staff only, 202. Reproduce requires New and AI configuration. Retest requires Testing. A test can first discover or start the owner-authorized local environment. It then replays a usable saved plan or uses the configured AI to check the current build. Generic build labels are supplied by staff or a fix submission. The bundled demo verifies its active build separately.
- Browser run details expose `phase` (`preparing` or `browser`) and `setup_required` to show progress and identify when the ticket needs test information. The ticket report uses the run outcome, summary or error, and available evidence.
- A retest can specify `e2e_goal` to run an administrator-authorized test against the configured local mock checkout. The runner checks authorized environment access before each write and records any attempted transaction before forwarding it.
- `GET /api/browser-runs/{id}` and `GET /api/browser-screenshots/{id}`: staff only.
- `GET /api/demo-config`: public demo mode/build/revision; no customer or private data.
- `POST /api/demo-mode {mode:"buggy"|"fixed"}`: admin only; rejected while browser runs are queued/running.
- State includes `browser_runs`, `browser_config`, `demo_mode`, `demo_config` for staff; customers receive no browser evidence.

A reproduced bug automatically confirms a fresh New ticket. In Testing a pass moves the issue to Fixed, and a failed or inconclusive result stays in Testing. Ticket/project/environment changes and revoked staff privileges prevent stale results from updating state. Results and screenshots are saved transactionally with state changes. Browser runs interrupted or queued at restart become failed and can be rerun in Testing.


## Browser configuration

`GET /api/browser-settings` is staff-only. `PUT /api/browser-settings` is admin-only and requires the current integer `version`.

The simplified settings form omits `target_url` and `allowed_origins`. Existing values for those fields are preserved. API fields include `enabled`, `target_url`, `allowed_origins`, `auth_mode` (`none`/`form`), `login_url`, `username_selector`, `password_selector`, `submit_selector`, `login_success_text`, `allow_writes`, `auto_reproduce`, `max_steps` (1–20), `timeout_seconds` (60–180). Write-only `username`/`password` are optional; blank preserves saved values, explicit `clear_credentials` removes them. Response adds `has_credentials`, `configured`, `credential_revision`. It never contains the password or stored username. Config changes are blocked while a browser run is active.

Staff state includes an automatic review’s `browser_note` alongside its summary and correction prompt. Historical reviews can have an empty note.

Configured generic run snapshots store safe settings/revisions and report/rule context. Runtime credentials are decrypted only immediately before execution. Retest compares target/auth configuration and credential revision with the original plan. The same-plan mutable-field baseline checks require reset test data. Automatic checks are queued in the feedback transaction under the configuring administrator, with unavailable/full-queue cases recorded without rejecting the report.
