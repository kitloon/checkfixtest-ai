# CheckFixTest AI

Turn a bug report into a reproducible test. Collect feedback, review the evidence, prepare a fix in a separate Git worktree, and rerun the original scenario. For bugs that span repositories, approve access to the linked projects involved.

<p align="center">
  <img src="docs/checkfixtest-ai.gif" width="392" alt="From report to retest, including approval for linked projects and a retry when a fix fails">
</p>

## Quick start

On macOS, install Git and Python 3.9+ with `venv` and `pip`. The first run needs internet access to install dependencies.

```sh
git clone https://github.com/kitloon/checkfixtest-ai.git
cd checkfixtest-ai
sh run.sh
```

Open <http://127.0.0.1:8377> and create your first administrator account. Choose a project, then open the [demo page](http://127.0.0.1:8377/demo) to try the feedback widget. To try the customer view, register a separate account in a private window.

The inbox, board and **Copy for AI** work without an API key or `.env`. The app uses FastAPI, SQLite and vanilla JavaScript. The server listens on localhost. Each clone starts with its own empty database.

- **Restart** with `sh run.sh`. Stop the server with Ctrl+C. For a different port, run `PORT=8378 sh run.sh`.
- **Browser checks** need Chromium. Start with `sh run.sh --browser` to install it and launch the app. See the [browser guide](BROWSER_TESTING.md) for a local example.
- **AI reviews** need a signed-in Codex or Claude Code CLI, or a configured API provider. Choose one in **Project setup → AI connection**. Enable source sharing only for code you can share with that provider.
- **Auto-fix** requires a local Git repository and an authorized CLI. Read the [execution permissions](#fixing-stage-auto-fix) before enabling it. Some local project and sandbox features depend on macOS.

The API and internal modules use the original name **QA Pilot**. See the [API contract](CONTRACT.md) or open the [interactive API docs](http://127.0.0.1:8377/docs) while the server is running.

SQLite data, accounts, sessions, photos, ticket events and jobs live in `data/qa-pilot.sqlite3`. They survive restarts. To back up, stop the server and copy the entire `data` directory. `QA_DATA_DIR` can select a different data directory. Use one server worker: the current job runner coordinates within one process.

## Customer and staff flow

1. Customer submits **What went wrong?**, optional correct outcome and optional photo. Attachment previews can be removed before submission. A retry uses the same submission key to prevent duplicate reports.
2. **My reports** is a hideable left panel, grouped by Malaysia calendar day, newest first. Customers see only their own reports and their current status.
3. Staff use **Inbox** search, unread indicators and status filters. Feedback includes customer wording, images and supplied page/version context. Each new report creates its own ticket.
4. A successful browser reproduction or an AI source review with verified locations can confirm the issue when **(2) Auto-confirm** is on. Staff can also use **Confirm issue** and record evidence. With (2) on, confirmation moves the issue to **Fixing** automatically.
5. Move the issue to **Testing** when the fix is ready. QA Pilot prepares the project environment and verifies the ticket’s requested outcome in the browser. A pass moves the issue to **Fixed**. A failed or inconclusive check stays in **Testing**. Use **Run end-to-end test** to run again, **Record result** to save a manual check, or **Run history** to view results and evidence.

Ticket updates use revision checks. Conflicting writes return 409 and the interface loads current data. Project setup allows business rules, allowed widget origins and account roles. Customer, staff and admin permissions are enforced on the server.

**Copy for AI:** Open Ticket detail and click **Copy for AI** at the top right. It copies a Markdown repair prompt with linked customer reports, recorded execution steps and input values, expected/observed results, the confirmed reproduction baseline, latest retest, build labels and evidence links. It reads the complete history for that ticket, even when its baseline is older than the workspace's latest 100 runs. New, stale, inconclusive and already-Fixed cases are labeled explicitly. It does not call a model or change the ticket. If clipboard access is unavailable, a selectable text dialog opens instead. Give the receiving coding AI access to the repository; attach images separately when it cannot open the local, authenticated evidence links. Test-login credentials and provider configuration are not included.

**AI analysis and project source.** In **Project setup → AI connection**, select Codex or Claude Code and turn on **(1) Auto-check** to start checking new reports and tickets returned to New. Use **Source code → Upload** to select source files or a local project folder. Files are imported into QA Pilot, while a local Mac folder stays linked in place. Turn on **Share source code with AI** when you want to share that source. **Linked projects → Add link** adds an existing project or an uploaded folder as a separate reference that requires approval for each ticket. When the analysis needs browser evidence, QA Pilot can start configured local services in the linked folder and uses the project's browser permissions for the check. **Inbox → AI check** shows progress and the conclusion.

**Linked projects.** Under **Source code folder**, a workspace administrator can link another project with its own source folder and source-sharing setting. Inbox flags requests that need approval, and **AI check** lists the requested projects and why each is needed. **Approve for this ticket** resumes the analysis using read-only source access and labels findings by project. When the approved source establishes a clearly specified change, the report can move to **Confirmed**. Use **Auto-approve** on an individual linked project to approve eligible new read-only requests for that project. A request naming several projects is automatically approved when each of them qualifies. Unlinking a project or changing its source-sharing setup invalidates earlier approvals.

Use **Allow AI fixes** on an individual linked Git project to grant repairs there. When verified ticket evidence identifies that project and **(3) Auto-fix** is enabled, QA Pilot repairs and tests it in its own detached worktree. Turning the linked project's switch off, unlinking it, or changing its source revokes the repair grant.

## Integrate the feedback widget

Try <http://127.0.0.1:8377/demo>. The Member Hub page is only an integration example.

```html
<script src="http://127.0.0.1:8377/widget.js" data-project-id="1" data-version="1.0" defer></script>
```

Copy the install snippet from the target project to get its server URL and project ID. Existing snippets without a project ID continue to use the original project. The widget opens only after **Report issue** is clicked. It sends the host page origin/path and supplied version, without query parameters or fragments. Add the host origin under **Project details → Report issue widget → Advanced widget settings** when it differs from the QA Pilot origin. The widget uses authenticated QA Pilot customer accounts; host-system SSO is not implemented.

Cross-site iframe authentication can be blocked by browser cookie rules; the widget includes **Open in new window**. This fallback retains the host page origin/path and version, validates the origin against project settings, and strips query parameters/fragments from the reported page. For external deployments, configure HTTPS, routing and authentication separately.

Photos accept PNG/JPEG/WebP up to 12 MB and 25 megapixels. They are re-encoded as JPEG, resized to a maximum of 1600 × 1600, and served through authenticated endpoints. Requests are limited to 13 MB even without a Content-Length header.

## Connect reports to external systems

Open **Project setup → Report connections** as a project administrator. Configure either direction independently.

- **Outgoing to Trello** creates one card per new report submitted through Report issue or its widget. Enter the Trello API key and a user token with write access to the destination board, load the available boards, then select a board and a list by name. You can also enter a list's 24-character ID. Save the destination to apply it to new reports. Existing Trello cards stay in their original lists. Each project has its own destination and credentials.

  To get credentials, create or open your integration in [Trello Apps administration](https://trello.com/apps/admin). Open **Trello Auth** to generate an API key. Follow the **Token** link, review the permissions, and copy the token into this project's settings. [Trello authorization guide](https://developer.atlassian.com/cloud/trello/guides/rest-api/api-introduction/)
- **Outgoing to a custom API** sends an HTTPS JSON POST to the configured public endpoint, optionally with an Authorization bearer token. The payload includes `event` (`report.created`), `project_id`, `project_name`, `feedback_id`, `ticket_id`, `description`, `expected`, `page_url`, `app_version` and `created_at`. Use the feedback ID for deduplication. If the company API expects a different format, its adapter can map these fields. **Recent deliveries** shows the result and eligible retries.
- **Incoming from an external system** uses a separate project-specific key. Click **Create intake key**, copy the key when shown, and use the displayed endpoint. Send the following JSON with `Authorization: Bearer YOUR_PROJECT_KEY` and `Content-Type: application/json`:

  ```json
  {"external_id":"CRM-123","description":"Login fails","expected":"Dashboard opens"}
  ```

  The response contains `project_id`, `feedback_id` and `ticket_id`. Retrying the same external ID and content returns the same IDs. Imported feedback appears in Inbox and Board as **New**, attributed to **Project API**. It skips outgoing delivery and automatic browser checks. Revoking the key takes effect immediately.

External services must be able to reach the QA Pilot endpoint to submit incoming reports. A loopback URL is accessible only on the computer running QA Pilot.

## AI configuration and scope

**Codex is the default.** Select **Claude Code** in a project's **AI connection** settings to use the server's Claude Code CLI for **Review with AI**, automatic reviews and model-guided browser checks. Install [Claude Code](https://code.claude.com/docs/en/setup) 2.1.259 or later on the QA Pilot server's `PATH` and sign in as the operating-system user that runs QA Pilot. Use `claude --version` and `claude auth status` to check installation and sign-in. The selected engine receives the evidence that QA Pilot collects according to the project's source and browser settings.

For an optional API provider, select **API provider** in **AI connection**, choose a provider, and save its model and key. Keys are encrypted on the server. The original project's optional API profile can also read `QA_AI_BASE_URL`, `QA_AI_API_KEY` and `QA_AI_MODEL` from the environment.

Jobs are persisted with queued/running/succeeded/failed states, bounded retries and schema validation. Interrupted running jobs become failed on startup; queued work resumes. Results are marked stale when the ticket or project rules change. Automatic confirmation and repair depend on the project permissions described below.

Select the source folder under **AI connection**. New reviews and Testing reuse the project's authorized local startup and browser access. If QA Pilot needs an exact test page or a test login, use the setup action on the ticket. See [BROWSER_TESTING.md](BROWSER_TESTING.md) for setup and limits.

### Connect an external coding tool over MCP

1. Open **Project setup → AI connection → External AI tools** and select **Connect AI tool**. Give the connection a name and create it. Copy the token when it appears.
2. Add the displayed server URL to your coding tool as a **Streamable HTTP** MCP server. Configure the token as `Authorization: Bearer <token>` in that tool's private settings. For a cloud tool, use a QA Pilot HTTPS address reachable by the tool. The default `127.0.0.1` address works on the same machine.
3. Ask the tool to read a ticket, for example, `Read QA-123 from QA Pilot and summarize the reproduction steps.` The MCP tools can read a ticket and fetch its available screenshots. Tokens expire after 30 days and can be revoked in the connection dialog.

Connections use your QA Pilot project access and start read-only. For a text-only tool, use **Copy for AI** and attach any screenshots it needs.

### Submit a fix and retest

1. In **Connect AI tool**, a project administrator can check **Allow submitting fix results** when creating a connection, or use **Allow fix submissions** beside an existing connection. Reconnect the AI tool to refresh its available actions after a permission change. The administrator can remove this access in the same dialog.
2. Confirm the issue with evidence. Choose **Start fixing** if the ticket is still **Confirmed**. Ask your coding tool to read the ticket and submit the fix summary, actual developer tests, build version, and optional pull request URL. The tool calls `get_ticket` for the current revision, then `submit_fix_result`.
3. Move the issue from **Fixing** to **Testing** after the reported build is available. With **(4) Auto-check** enabled in **Project setup → AI connection**, QA Pilot starts the check against the reported build. **AI Test** starts another check against the original ticket goal.

A submission adds a record while the ticket is Fixing. QA Pilot links a test result to the latest submission in the current fixing cycle when the build versions match.

### Fixing stage Auto-fix

Enable **(3) Auto-fix** in **Project setup → AI connection** for a local Git project with source sharing enabled and Codex or Claude Code selected. When a ticket enters **Fixing**, QA Pilot gives the selected AI the same handoff used by **Copy for AI**. The repair uses the committed source in a separate Git worktree and records its code changes, developer tests, and build fingerprint. The worktree stays available for review and merge.

Codex Auto-fix runs the local CLI with Full Access (`danger-full-access`). It starts in the authorized repair worktree and can read files, edit code, and run local commands directly. Full Access grants the CLI process the server account's filesystem and network permissions. QA Pilot instructs Codex to keep the changes local and uncommitted, checks the resulting Git state, and runs the project's developer tests separately. QA Pilot keeps raw CLI output out of repair reports and logs.

**(2) Auto-confirm** confirms new tickets when a check finds sufficient evidence and moves newly confirmed tickets to **Fixing**. **(3) Auto-fix** separately controls whether entering Fixing starts a repair. With (2) off, team members confirm the ticket and start fixing it manually.

When **(4) Auto-check** is enabled, Auto-fix moves a prepared build to **Testing** and starts an independent Codex reviewer on that exact build. It validates the requested outcome with a local runtime check or uses the existing browser workflow when needed. An observed pass moves the ticket to **Fixed**. The developer test result, including an environment blocker, is recorded separately from the independent verification. When automatic testing is off, team members can still move the ticket to **Testing** and record a result.

The workers preserve failed attempts and automatically retry recoverable review, repair, and verification errors with a short backoff. A repair retry receives the actual earlier error. If independent verification reproduces the issue, it sends the ticket back for another repair and verifies the new build. An interrupted or inconclusive verification can be retried on the same build. Retries are bounded, use the project's current authorization, and do not automatically repeat a browser action that may have written test data. Inbox and ticket activity show the last result and recovery status.

## Tests and verification

```sh
.venv/bin/python -m playwright install chromium
.venv/bin/python -m pytest -q
```

The tests use temporary databases and mock model responses. Coverage includes authorization and photo isolation, complete ticket lifecycle, stale writes, concurrent first-admin setup, concurrent idempotent submissions, database reopening, request-size limits, malformed AI responses, job recovery and stale results.

Browser setup: [BROWSER_TESTING.md](BROWSER_TESTING.md).
