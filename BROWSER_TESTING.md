# Browser checks in QA Pilot

## Set up a project

1. In **Project setup → AI connection**, select Codex or Claude Code and enable **(1) Auto-check**. Keep the configured local checkout or upload source files or a folder in **Source code**. Enable **Share source code with AI** to include the primary source in reviews. Use **Linked projects → Add link** for separate sources that require approval on individual tickets.
2. When the review needs a browser check, QA Pilot looks for a running web server associated with the folder and can start configured local services automatically. The report's page is the first choice when it belongs to that site. If QA Pilot cannot identify a site, Inbox shows why the browser check could not start. The review can still prepare a source-based prompt.
3. For authenticated checks, open the advanced project settings or use the setup action when a browser check needs more information. Expand **Test account (optional)** and save the login page, username and password. Leave saved credentials blank when editing other settings. **Remove saved test login** clears them.
4. Turn on **Allow changes to test data** if checks may submit forms or update test records on the project site. View-only checks and external link checks do not need this permission.
5. Submit a report. **Inbox** shows analysis progress, the browser result when available and the correction prompt. The widget installation snippet and its allowed embed origins are under **Project details → Report issue widget**.

For a multi-step check, QA Pilot uses fresh browser observations to choose its next action and records the checkpoints it can verify. If the New review needs a specific answer, **Inbox → AI check** shows the latest conclusion and a reply field. Sending an answer resumes the same ticket with its previous browser evidence and replies. Enter credentials only in the test-account settings. A guided submission requires **Allow changes to test data** and an **Isolated test site origin** matching the running test site. QA Pilot checks the outcome before considering another run and avoids replaying a submit that may already have changed data.

For Codex or Claude Code reviews of a linked local checkout on macOS, the AI can choose a focused offline check such as generating an export. It runs with selected project files copied into a disposable directory, with no network access. **Inbox → AI check → Local runtime checks** shows exit codes and observed output, including XLSX cell values when it produces an Excel artifact. The AI can use an error from one attempt to plan another. With **Auto-confirm** on, a reproduction backed by captured output can confirm a New ticket.

A guided review can check a fresh guest session or a saved alternate test account when the current account does not match the scenario. Add the optional alternate account in the test-account settings using the same login page. Both comparison sessions are read-only and keep their own cookies. A guest observation does not verify signed-in behavior. When a browser check cannot answer the original question, the reviewer can continue with approved source files.

Standard username/password forms are supported. The login must offer a detectable success indicator. Flows requiring MFA, CAPTCHA, multi-stage SSO or unsupported controls can return an inconclusive result.

## Start local services from the project folder

With a local checkout configured for the project, enable **(1) Auto-check** in **Project setup → AI connection**. QA Pilot looks for a running project website that serves HTML or redirects to a page on the same site. JSON API listeners are skipped. With dependencies installed, it can start common frontend development scripts from `package.json`. A project with multiple services can define them in `qa-pilot.json` in the selected source folder.

```json
{
  "website": "http://127.0.0.1:5173/",
  "services": [
    {"name": "Backend", "cwd": "backend", "argv": ["python3", "app.py"], "ready": "http://127.0.0.1:8000/health"},
    {"name": "Frontend", "cwd": "frontend", "argv": ["npm", "run", "dev"], "ready": "http://127.0.0.1:5173/"}
  ]
}
```

QA Pilot starts the entries in order and waits for each readiness URL. Use installed runtimes, project-owned startup commands, loopback URLs and directories inside the linked folder. Reports supply QA tasks. The linked folder supplies startup commands. Projects with native-only interfaces need a separate browser-accessible build to use this runner.

When QA Pilot's parent environment provides an embedded Node.js that cannot load the project's native dependencies, set `QA_PROJECT_NODE_DIR` to the `bin` directory of a standalone Node.js installation. QA Pilot uses that Node.js for local service launches.

**(3) Auto-fix** prepares a repair in a separate Git worktree when a ticket enters Fixing. With **(4) Auto-check** enabled, the system enters Testing and an independent Codex reviewer chooses how to verify the repair build. The reviewer can use an offline local check or request the browser when the expected outcome needs it.

## What the agent does

- Opens an isolated Chromium session and signs in using the saved test account. Login secrets are not provided to the model.
- Defines expected/bug observations from explicit report text or business rules **before** exploration. Initial conditions must be satisfied. The model cannot redefine a passing result after seeing what happened.
- Reads visible text and semantic controls, then chooses clicks, field edits, select/check actions, navigation, keys, scrolling, waiting or reloading. Each next action uses a fresh observation. No model-generated JavaScript or shell commands execute.
- Saves successful steps, original field values, fixed assertions and screenshots as a reusable test case. Screenshots mask the configured credentials and known secret inputs; evidence endpoints require staff access.
- Distinguishes Reproduced, Passed and Inconclusive. Missing controls, login failure, blocked requests, ambiguous results and exhausted budgets cannot mark a fix as passed.

The model receives visible page text and report/rule context through the configured provider. Use a test account and test data appropriate for that provider. Screenshot capture is local; model planning in this implementation uses DOM text rather than screenshot vision.

## Retest and state synchronization

Ticket detail shows **Run reproduction** for New tickets when browser testing is ready. With **(2) Auto-confirm** on, a successful reproduction confirms the ticket and moves it to Fixing. **(1) Auto-check** starts when a report arrives or a ticket returns to New. With **(4) Auto-check** enabled in **Project setup → AI connection**, moving a ticket to **Testing** starts an automatic check. **AI Test** uses the same ticket description and expected outcome. The AI chooses its next step from the live page and verifies the final outcome with browser evidence. **Record result** saves a team check. **Run history** opens the result and its evidence.

Testing handles recognizable cookie prompts in its isolated browser session before checking the page. For a report that names a numbered membership card, it can open Membership and inspect that slot. A visibly disabled purchase entry is a failing check. Reaching plan selection is evidence that the entry opened. A purchase outcome requires its own verification.

For a supported purchase in the local mock environment, QA Pilot checks the initial state, the simulated payment, and the result after reloading. It binds the mock payment to the new order and records the attempt before sending a write, so an interrupted run does not create a duplicate order. The sandbox uses `QA_LOCAL_MOCK_WORKFLOW_ORIGIN` for the local Customer page and `QA_LOCAL_MOCK_WORKFLOW_API` for its local mock backend.

The test verifies the required starting state before a simulated write. Use fresh test data if the test requires a different starting state. Opening a fresh browser session keeps the target application’s existing database records.

Passed verification moves Testing → Fixed. Failed and inconclusive checks leave the issue in Testing. Move it back to Fixing if more work is needed. Inbox, Board and customer history read the same ticket status. Changed ticket/project/configuration, changed login credentials or revoked staff permissions prevent stale evidence from changing the workflow.

The generic build label is staff-supplied. A repair from **(3) Auto-fix** is pinned to the fingerprint of its worktree when the ticket enters Testing. If **(4) Auto-check** is enabled, the test uses a local service verified to be running from that worktree. For projects with custom startup or developer tests, use the repository's `qa-pilot.json` with its local `website` and `services` settings. Add a `tests` argument array for the local developer test command. A busy port or a missing test environment leaves the ticket in Testing with the reason available in Run history.

## Credentials and execution boundaries

Credentials are encrypted in SQLite using a local Fernet key at `data/browser-secret.key` (mode 0600). Back up the **entire data directory**, including that key. The key and encrypted database on the same machine protect against accidental plaintext exposure, not a compromised local user account. API responses and validation errors do not return saved credentials; task snapshots never include the runtime credential object.

A browser check can follow an ordinary public HTTP(S) link found on a project page. QA Pilot fetches the destination document and checks redirects using a credential-free connection. External scripts and forms do not run in that preview. Login credentials are used only on the saved login origin. Private external addresses and QA Pilot control endpoints are protected. A project may have its own local development server on loopback. The widget's allowed embed origins control which websites can host the widget.

Runs execute serially, with a queue capped at 25. Automatic checks use the administrator who saved the configuration and stop being queued if that administrator loses access. Interrupted/queued browser runs are marked failed on restart rather than silently replaying writes. Each project uses its selected AI connection for model-guided steps.

## Local setup and verified example

```sh
sh run.sh --browser
```

Codex uses the server’s signed-in CLI by default. Projects can select Claude Code or an API provider under **Project setup → AI connection**.

A separate Account Portal fixture is included to test ordinary login, multiple pages, profile saving and search:

```sh
.venv/bin/python examples/account_portal.py
```

- Target: `http://127.0.0.1:8380/`
- Login: `http://127.0.0.1:8380/login`
- Public fixture username: `qa@example.test`
- Public fixture password: `Local-QA-Example-2026!`
- Login success text: `Workspace`

These credentials belong only to the included local test fixture. Set `data/account-portal-mode.txt` to `buggy` or `fixed` to choose prepared behavior. Restart the fixture to reset the display name to Alex Original. This fixture switch is not an AI-generated fix.

Try changing the profile display name to **Alex Updated**, saving, and reloading. In buggy mode it reverts to **Alex Original**. In fixed mode the new name persists.
