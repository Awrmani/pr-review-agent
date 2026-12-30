# PR review agent

A local agent that watches GitHub for PRs requesting **your** review and gives each one its own
Claude reviewer. Each reviewer comments on the PR, keeps watching it, re-reviews every new push
(or author reply), and pings you on Slack when the PR is ready to approve.

![PR list in the terminal UI](docs/screenshots/list.png)

Run `./prs` to open the terminal UI shown above. It starts the agent in the background if it isn't
already running. More in [Terminal UI](#terminal-ui).

```mermaid
flowchart LR
    GH[(GitHub<br/>review requests)] -->|every 3 min| O[Orchestrator]
    O -->|one per PR| W[PR worker]
    W -->|new commit or<br/>author reply| R["Claude review<br/>(read-only)"]
    J[(Jira ticket)] -.-> R
    R --> C[Review comment<br/>on the PR]
    C --> D{Must-fix or<br/>should-fix left?}
    D -->|yes| W
    D -->|no| S[Slack DM:<br/>ready to approve]
    S -->|keeps watching<br/>for new commits| W
    UI[./prs terminal UI] <-->|status, chat,<br/>re-review / skip / approve| O
```

```
orchestrator (polls `gh search prs --review-requested=@me` every POLL_SECONDS)
 └─ PR worker per PR  (checks the PR every WATCH_SECONDS)
     └─ headless `claude -p` review per new revision, read-only tools, structured output:
        summary / must_fix[] / should_fix[] / suggestions[] / resolved_previous[]
```

## What it does on each PR

1. **New commit** → checks the PR out in an isolated worktree (`~/.pr-review-agent/worktrees`,
   never your own clones) → Claude reviews it with the previous findings and the PR conversation
   as context.
2. **Posts a review comment every time:**
   - 🔴 **Must fix — blocking** → inline comments
   - 🟡 **Should fix — not blocking** → inline comments, author asked to fix or reply with why not
   - 💡 **Optional suggestions** → collapsed section
   - nothing found → a short **✅ LGTM**

   <details><summary>Example review comment</summary>

   > ### 🤖 Automated review — changes needed
   > Adds partial refunds for captured payments. The flow matches the ticket, but the amount sent
   > to Stripe is in the wrong unit.
   >
   > 🎫 **Checked against PAY-219:** covers both acceptance criteria; the "never refund more than
   > captured" rule isn't tested.
   >
   > **🔴 Must fix — blocking (1)**, posted inline:
   > `src/refunds/partial.ts:88`: `amount` is passed to Stripe in dollars, but Stripe expects cents.
   >
   > **🟡 Should fix — not blocking (2)**, posted inline. These won't block the merge, but please
   > address them or reply with why not; I'll re-check after your next push or reply.
   >
   > ▸ 💡 Optional suggestions (1): not blocking, take or leave

   </details>
3. **Jira:** if the branch name, title or description mentions a ticket (`FD-4252`), it reads the
   ticket and checks the PR against it — unmet requirements become should-fix (must-fix if they
   clearly break the intended behaviour), and the comment says `🎫 Checked against FD-4252: …`.
4. **Ready to approve** = no must-fix **and** no should-fix left (author pushed a fix or replied).
   You get a Slack DM + macOS notification; in `approve` mode it also approves.
5. **Keeps watching** after that: new commits are reviewed again and, if still clean, you're
   notified again. It stops when the PR is merged/closed, you `--ignore` it, or nothing has
   happened for `IDLE_TIMEOUT_DAYS`.

## Setup

Requirements: macOS or Linux, Python 3.10+, [`gh`](https://cli.github.com) logged in
(`gh auth login`), and [Claude Code](https://claude.com/claude-code) logged in.

```bash
git clone https://github.com/Awrmani/pr-review-agent.git
cd pr-review-agent
cp config.example.json config.json        # your personal settings (git-ignored)
```

**1. Claude login that doesn't expire.** Interactive logins expire after a while; for an always-on
agent create a 1-year token. Run this in a normal terminal, then paste the token at the prompt
(nothing is shown while you paste):

```bash
claude setup-token
read -rs "T?Paste token: " && printf '%s' "$T" > ~/.pr-review-agent/claude_oauth_token && chmod 600 ~/.pr-review-agent/claude_oauth_token && unset T
```

(`mkdir -p ~/.pr-review-agent` first if it doesn't exist; in bash use `read -rsp "Paste token: " T`.)

**2. Slack notifications (optional).** Slack doesn't notify you about messages you send yourself,
so let a workflow DM you:
Slack → **Workflow Builder** → new workflow → trigger **"From a webhook"** with a text variable
`message` (optional: `pr_url`, `pr`, `title`, `status`) → step **"Send a message to a person"**
→ you → insert `message` → publish. Save the webhook URL:

```bash
read -rs "U?Paste webhook URL: " && printf '%s' "$U" > ~/.pr-review-agent/slack_webhook_url && chmod 600 ~/.pr-review-agent/slack_webhook_url && unset U
```

No webhook? Set `SLACK_CHANNEL` in `config.json` to your self-DM channel id and it posts through
your claude.ai Slack connector instead (no notification sound, though).

**3. Jira (optional).** Ticket context uses your **Atlassian MCP** connector on claude.ai
(Settings → Connectors). Check headless Claude can see it: `claude mcp list | grep -i atlassian`
should show `claude.ai Atlassian MCP … ✔ Connected`. If your connector has a different name, put
its read-only tool names in `JIRA_TOOLS`. Without it, reviews just run without ticket context.

**4. Try it, then run it.**

```bash
python3 pr_review_agent.py --list                          # PRs waiting for your review
python3 pr_review_agent.py --pr owner/repo#123 --mode dry-run   # one review, nothing posted
python3 pr_review_agent.py                                 # run it (Ctrl-C to stop)
```

On the very first start, PRs that are *already* waiting for you are skipped so you don't get a
burst of reviews on old PRs. Set `REVIEW_EXISTING_ON_START: true` to include them, or use `--pr`.

## Terminal UI

```bash
./prs                      # or: python3 pr_review_agent.py --ui
ln -s "$PWD/prs" ~/.local/bin/prs   # optional: run `prs` from anywhere
```

That one command is all you need. If the agent isn't running, `prs` starts it in the background
(through launchd if you installed it, otherwise as a detached process), then opens the UI. Quitting
the UI (`q`) leaves the agent reviewing; `X` stops it. Reopening `prs` later just reconnects. Only one
copy of the agent can run at a time, so this is safe even if you also start it by hand or with launchd.

- `prs --no-agent` opens the UI without starting the agent (or set `"UI_STARTS_AGENT": false`).
- Without the UI: `python3 pr_review_agent.py --start` / `--stop`.
- To have it start at login too, run `./install_launchd.sh` once. launchd restarts it after a crash,
  but not after you stop it on purpose.

The first run installs [Textual](https://textual.textualize.io/) into `./.venv`. The agent itself
stays stdlib-only.

![PR view: latest review on the left, chat with the PR's agent on the right](docs/screenshots/pr-view.png)

**PR list.** It shows every PR the agent is handling: status (⟳ reviewing, ✅ ready, 🔴 must-fix,
🟡 should-fix, 👀 watching, ⚠ error), title, author, open must/should counts, CI and when it was
last reviewed. The top line says whether the agent is running.

| Key | Action |
|---|---|
| `Enter` | Open the PR: its latest review, plus a chat with its agent |
| `r` | Re-review now (also un-skips) |
| `s` | Skip / un-skip (same as `--ignore` / `--unignore`) |
| `A` | Approve on GitHub as you (asks first; warns about open items, unreviewed commits, red CI) |
| `o` | Open on GitHub |
| `a` | Toggle active / all PRs (including merged, closed, skipped) |
| `l` | Live agent log |
| `S` / `X` | Start the agent in the background / stop it |

**PR view.** The latest review is on the left and a chat with that PR's agent is on the right.
The chat runs in the PR's checkout with the reviewer's read-only tools, and already knows the PR,
the review and the linked tickets. Ask why something was flagged, or have it dig into a file.
Follow-up messages continue the same conversation, and the conversation is saved per PR.
- `/approve`, `/rereview`, `/skip`, `/open`: same as the list keys.
- `/claude` (or `ctrl+g`): open this conversation in full interactive Claude Code, in the PR's
  checkout. Exit Claude Code to come back.
- `/clear`: start a new conversation. `Esc` stops a reply, or goes back when idle.

![Approving from the UI: it warns about open must-fix and should-fix items first](docs/screenshots/approve.png)

The screenshots use made-up demo data. Regenerate them with
`.venv/bin/python docs/make_screenshots.py`.

The UI never edits the state of a PR that a worker is handling. It queues a command in
`~/.pr-review-agent/commands/`, and the agent applies it within a few seconds.

## Everyday commands

```bash
python3 pr_review_agent.py --status                        # what every worker is doing
python3 pr_review_agent.py --ignore <PR URL or owner/repo#123>    # stop watching a PR
python3 pr_review_agent.py --unignore owner/repo#123       # watch it again
tail -f ~/.pr-review-agent/logs/agent.log
```

Review history (summaries, findings, cost) is in `~/.pr-review-agent/reviews/*.jsonl`.

## Configuration (`config.json`)

| Key | Default | What it does |
|---|---|---|
| `MODE` | `comment` | `dry-run` (post nothing), `comment` (post reviews, never approve), `approve` (also approve) |
| `SHOULD_FIX_BLOCKS_READY` | `true` | Hold "ready to approve" while should-fix items are open |
| `REQUIRE_GREEN_CI` | `false` | Wait for passing CI before "ready to approve" |
| `REQUEST_CHANGES_ON_MUST_FIX` | `false` | Post must-fix reviews as *Request changes* instead of *Comment* |
| `REVIEW_EXISTING_ON_START` | `false` | Review PRs that were already waiting at first start |
| `REPO_ALLOWLIST` / `REPO_BLOCKLIST` | `[]` | Limit which repos it reviews, e.g. `["HeyRevia/ace"]` |
| `MAX_PARALLEL_REVIEWS` | `2` | Concurrent Claude reviews |
| `MAX_BUDGET_USD` | `5` | Spend cap per review run |
| `MODEL` | `""` | Claude model for reviews (`""` = your Claude Code default) |
| `POLL_SECONDS` / `WATCH_SECONDS` | `180` / `300` | How often to look for new requests / check watched PRs |
| `IDLE_TIMEOUT_DAYS` | `14` | Stop watching a PR after this long without activity |
| `JIRA_ENABLED` | `true` | Read linked Jira tickets and check the PR against them |
| `JIRA_SITE` | `openloophealth.atlassian.net` | Your Jira site (`""` = discover it) |
| `JIRA_PROJECTS` | `[]` | Only treat these prefixes as ticket keys, e.g. `["FD"]` (`[]` = any `ABC-123`) |
| `JIRA_TOOLS` | Atlassian MCP read tools | The only tools the ticket-fetch step may use |
| `JIRA_REFRESH_HOURS` | `12` | Re-read cached tickets after this long |
| `SLACK_CHANNEL` | `""` | Fallback Slack target if no webhook is saved |
| `CHAT_MODEL` / `CHAT_BUDGET_USD` | `""` / `2` | Model (`""` = `MODEL`) and spend cap per chat message in the UI |
| `APPROVE_MESSAGE` | `LGTM` | Body of approvals you make from the UI |

## Run it in the background (macOS launchd)

```bash
./install_launchd.sh            # starts at login, restarts if it dies
./install_launchd.sh uninstall
```

launchd doesn't see shell env vars like `GITHUB_TOKEN`, so `gh` falls back to its keyring login —
check with `env -u GITHUB_TOKEN gh auth status`.

## Troubleshooting

- **"paused: claude is not logged in"** — the Claude login expired. All reviews pause (no PR is
  marked failed) and resume by themselves once it works; set up the token in step 1 to avoid it.
  Review sessions ignore `CLAUDE*`/`ANTHROPIC*` variables from the shell they were started in, so
  starting the agent from the Claude desktop app's terminal is fine.
- **A PR is in `error`** — 5 failed reviews in a row. It's retried automatically after
  `ERROR_RETRY_MINUTES` or when review is re-requested; details are in `--status` and the log.
- **Re-requesting review** on GitHub makes it review the PR again, even with no new commits.

## Safety

- Claude runs with `--strict-mcp-config` (none of your MCP servers) and read-only tools only:
  `Read/Grep/Glob` and `git diff|log|show|blame|merge-base`. No edits, no network, no other shell.
- PR text is passed as data and the prompt tells Claude not to follow instructions in it. An
  approval is still a model's judgement on author-controlled input — use `REPO_ALLOWLIST` to limit
  `approve` mode to repos where that's acceptable.
- Jira tickets are read in a separate short session whose only tools are the read-only ones in
  `JIRA_TOOLS`; the review session itself never gets connector access, and ticket text is passed
  to it as data.
- Your Claude token and Slack webhook live in `~/.pr-review-agent/` (mode 600), never in the repo.
- It never posts on your own PRs.
- The UI chat uses the same read-only sandbox as the reviewer. It can't post or change code;
  approving, re-reviewing and skipping are always your explicit action in the UI.
  `/claude` opens normal interactive Claude Code, where anything beyond the read-only tools asks
  for permission first.
- Only one agent runs at a time: a second `pr_review_agent.py` refuses to start.
