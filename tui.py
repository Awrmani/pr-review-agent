#!/usr/bin/env python3
"""Terminal UI for the PR review agent.

    ./prs            (or: python3 pr_review_agent.py --ui)

A live list of the PRs the agent is reviewing. Open one to read its review and chat with its
agent; re-review, skip or approve from the list or the PR view. The UI is only a client: the
orchestrator keeps running (and reviewing) when you close it.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime, timezone
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, DataTable, Footer, Header, Input, Label, Markdown, RichLog, Static

import pr_review_agent as agent
from pr_chat import PRChat, last_review

HERE = Path(__file__).resolve().parent
UI_CACHE = agent.HOME / "ui_cache.json"

# display status -> (label, style, sort order)
STATUS = {
    "reviewing": ("⟳ reviewing", "bold yellow", 0),
    "ready":     ("✅ ready", "bold green", 1),
    "changes":   ("🔴 must-fix", "bold red", 2),
    "should":    ("🟡 should-fix", "yellow", 3),
    "watching":  ("👀 watching", "cyan", 4),
    "error":     ("⚠ error", "red", 5),
    "approved":  ("✔ approved", "green", 6),
    "ignored":   ("⏭ skipped", "dim", 7),
    "idle":      ("💤 idle", "dim", 8),
    "closed":    ("◼ closed", "dim", 9),
}
CI_LABEL = {"success": ("✓", "green"), "pending": ("…", "yellow"), "failure": ("✗", "red"), "none": ("–", "dim")}
INACTIVE = ("closed", "idle", "ignored")


def ago(iso: str) -> str:
    if not iso:
        return "—"
    try:
        secs = (datetime.now(timezone.utc) - datetime.fromisoformat(iso.replace("Z", "+00:00"))).total_seconds()
    except ValueError:
        return "—"
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= n:
            return f"{int(secs // n)}{unit} ago"
    return "just now"


def display_status(st: agent.PRState, ignored: set) -> str:
    if st.key in ignored:
        return "ignored"
    if st.reviewing_since:
        return "reviewing"
    if st.status == "watching":
        if st.open_must_fix:
            return "changes"
        if st.open_should_fix:
            return "should"
    return st.status if st.status in STATUS else "watching"


def load_states() -> list[agent.PRState]:
    out = []
    for p in agent.STATE_DIR.glob("*.json"):
        try:
            out.append(agent.PRState.from_dict(json.loads(p.read_text())))
        except Exception:  # noqa: BLE001
            continue
    return out


def load_cache() -> dict:
    try:
        return json.loads(UI_CACHE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def review_markdown(st: agent.PRState | None, key: str) -> str:
    r = last_review(key)
    if not r:
        return "_No review yet._" + ("\n\nThe agent is reviewing it now…" if st and st.reviewing_since else "")
    md = [f"### Summary\n{r.get('summary') or '—'}"]
    if r.get("ticket_check"):
        tickets = ", ".join(t.get("key", "") for t in ((st.jira or {}).get("tickets") or [])) if st else ""
        md.append(f"🎫 **Checked against {tickets or 'ticket'}:** {r['ticket_check']}")
    for title, items in (("🔴 Must fix — blocking", r.get("must_fix")),
                         ("🟡 Should fix — not blocking", r.get("should_fix")),
                         ("💡 Optional suggestions", r.get("suggestions"))):
        if items:
            md.append(f"### {title} ({len(items)})")
            for it in items:
                loc = f"`{it.get('file')}:{it.get('line')}`" if it.get("line") else f"`{it.get('file', '')}`"
                md.append(f"- {loc} — {it.get('comment', '')}")
    cost = f" · ${r['_cost_usd']:.2f}" if isinstance(r.get("_cost_usd"), (int, float)) else ""
    md.append(f"\n---\n_Reviewed `{(r.get('sha') or '')[:8]}` {ago(r.get('at', ''))}{cost}_")
    return "\n\n".join(md)


# --------------------------------------------------------------------------- modals
class ConfirmScreen(ModalScreen[bool]):
    BINDINGS = [Binding("y", "yes", "Yes"), Binding("n,escape", "no", "No")]

    def __init__(self, title: str, body: str, yes_label: str = "Yes"):
        super().__init__()
        self.title_text, self.body, self.yes_label = title, body, yes_label

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-box"):
            yield Label(Text(self.title_text, style="bold"))
            yield Static(self.body, id="confirm-body")
            with Horizontal(id="confirm-buttons"):
                yield Button(f"{self.yes_label} (y)", variant="warning", id="yes")
                yield Button("Cancel (n)", id="no")

    @on(Button.Pressed, "#yes")
    def action_yes(self):
        self.dismiss(True)

    @on(Button.Pressed, "#no")
    def action_no(self):
        self.dismiss(False)


class LogScreen(Screen):
    BINDINGS = [Binding("escape,q,l", "app.pop_screen", "Back")]

    def compose(self) -> ComposeResult:
        yield Header()
        yield RichLog(id="log", highlight=True, wrap=False, max_lines=2000)
        yield Footer()

    def on_mount(self):
        self.sub_title = "agent.log"
        self.pos = 0
        path = agent.LOG_DIR / "agent.log"
        if path.exists():
            lines = path.read_text(errors="replace").splitlines()[-400:]
            self.query_one(RichLog).write("\n".join(lines))
            self.pos = path.stat().st_size
        self.set_interval(1.5, self.tail)

    def tail(self):
        path = agent.LOG_DIR / "agent.log"
        if not path.exists():
            return
        size = path.stat().st_size
        if size < self.pos:
            self.pos = 0
        if size > self.pos:
            with path.open("r", errors="replace") as f:
                f.seek(self.pos)
                chunk = f.read()
            self.pos = size
            for line in chunk.splitlines():
                self.query_one(RichLog).write(line)


# --------------------------------------------------------------------------- PR view + chat
class PRScreen(Screen):
    BINDINGS = [
        Binding("escape", "escape", "Back / stop reply"),
        Binding("ctrl+r", "rereview", "Re-review"),
        Binding("ctrl+o", "open", "Open on GitHub"),
        Binding("ctrl+g", "claude_code", "Open in Claude Code"),
    ]
    HELP = ("Type to chat with this PR's agent.  Commands: /approve  /rereview  /skip  /open  "
            "/claude (full Claude Code)  /clear (new chat)  /back")

    def __init__(self, key: str):
        super().__init__()
        self.key = key
        self.chat = PRChat(self.app_cfg(), key)
        self.busy = False
        self._buf: list[str] = []
        self._buf_lock = threading.Lock()
        self._md: Markdown | None = None
        self._md_text = ""
        self._review_at = None
        self._final = ""

    def app_cfg(self) -> dict:
        return agent.load_config(HERE / "config.json")

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(id="detail-head")
        with Horizontal(id="detail-body"):
            with VerticalScroll(id="review-pane"):
                yield Markdown(id="review-md")
            with Vertical(id="chat-pane"):
                yield VerticalScroll(id="chat-log")
                yield Static(self.HELP, id="chat-status")
                yield Input(placeholder="Ask about this PR, or type /approve, /rereview, /skip …", id="chat-input")
        yield Footer()

    def on_mount(self):
        self.sub_title = self.key
        self.query_one("#review-pane").border_title = "Latest review"
        self.query_one("#chat-log").border_title = "Chat with this PR's agent"
        log = self.query_one("#chat-log", VerticalScroll)
        for m in self.chat.messages:
            if m["role"] == "user":
                log.mount(Static(Text("› " + m["text"], style="bold"), classes="user-msg"))
            else:
                log.mount(Markdown(m["text"], classes="bot-msg"))
        log.scroll_end(animate=False)
        self.refresh_view()
        self.set_interval(2, self.refresh_view)
        self.set_interval(0.12, self.flush_stream)
        self.query_one("#chat-input", Input).focus()

    def state(self) -> agent.PRState | None:
        return agent.PRState.load(self.key)

    def refresh_view(self):
        st = self.state()
        ign = agent.load_ignored()
        ds = display_status(st, ign) if st else "watching"
        label, style, _ = STATUS[ds]
        head = Text()
        head.append(f"{self.key}  ", style="bold")
        head.append((st.title if st and st.title else "") + "\n")
        head.append(label, style=style)
        if st:
            head.append(f"  ·  @{st.author or '?'}  ·  CI {st.ci or '?'}  ·  must {len(st.open_must_fix)}"
                        f" / should {len(st.open_should_fix)}  ·  {st.note}", style="dim")
            if st.head_sha and st.last_reviewed_sha and st.head_sha != st.last_reviewed_sha:
                head.append("\nNew commits since the last review.", style="yellow")
        self.query_one("#detail-head", Static).update(head)
        r = last_review(self.key)
        at = (r or {}).get("at") or ("reviewing" if st and st.reviewing_since else None)
        if at != self._review_at:
            self._review_at = at
            self.query_one("#review-md", Markdown).update(review_markdown(st, self.key))

    # ---- chat
    @on(Input.Submitted, "#chat-input")
    def submitted(self, event: Input.Submitted):
        text = event.value.strip()
        event.input.value = ""
        if not text:
            return
        if text.startswith("/"):
            return self.slash(text)
        if self.busy:
            self.notify("Still answering — wait, or press Esc to stop it.", severity="warning")
            return
        log = self.query_one("#chat-log", VerticalScroll)
        log.mount(Static(Text("› " + text, style="bold"), classes="user-msg"))
        self._md, self._md_text = None, ""
        log.scroll_end(animate=False)
        self.busy = True
        self._final = ""
        self.set_status("thinking…")
        self.ask(text)

    def slash(self, text: str):
        cmd = text.split()[0].lower()
        actions = {"/approve": self.action_approve, "/rereview": self.action_rereview, "/re-review": self.action_rereview,
                   "/skip": self.action_skip, "/unskip": self.action_skip, "/open": self.action_open,
                   "/claude": self.action_claude_code, "/clear": self.action_clear, "/back": self.action_back,
                   "/help": lambda: self.notify(self.HELP, timeout=8)}
        fn = actions.get(cmd)
        if fn:
            fn()
        else:
            self.notify(f"Unknown command {cmd}. {self.HELP}", severity="warning", timeout=8)

    @work(thread=True, exclusive=True, group="chat")
    def ask(self, text: str):
        def on_event(kind: str, payload: str):
            if kind == "text":
                with self._buf_lock:
                    self._buf.append(payload)
            elif kind == "tool":
                self.app.call_from_thread(self.add_tool_line, payload)
            elif kind == "error":
                self.app.call_from_thread(self.add_error, payload)
            elif kind == "done":
                self._final = f"done (${float(payload):.3f})   " if payload else "done   "
        try:
            self.chat.ask(text, on_event)
        finally:
            self.app.call_from_thread(self.chat_finished)

    def flush_stream(self):
        with self._buf_lock:
            chunk, self._buf = "".join(self._buf), []
        if not chunk:
            return
        log = self.query_one("#chat-log", VerticalScroll)
        self._md_text += chunk
        if self._md is None:
            # create with its first text: updating a Markdown before it has mounted is lost
            self._md = Markdown(self._md_text, classes="bot-msg")
            log.mount(self._md)
        elif self._md.is_mounted:
            self._md.update(self._md_text)
        else:
            with self._buf_lock:  # not mounted yet: keep the text for the next flush
                self._buf.insert(0, chunk)
            self._md_text = self._md_text[: -len(chunk)]
        log.scroll_end(animate=False)

    def add_tool_line(self, label: str):
        self.flush_stream()
        self._md, self._md_text = None, ""
        log = self.query_one("#chat-log", VerticalScroll)
        log.mount(Static(Text("  ⎿ " + label[:160], style="dim"), classes="tool-line"))
        log.scroll_end(animate=False)
        self.set_status(label[:80] + " …")

    def add_error(self, msg: str):
        self.flush_stream()
        self.query_one("#chat-log", VerticalScroll).mount(Static(Text("⚠ " + msg, style="red")))

    def chat_finished(self):
        self.flush_stream()
        self.busy = False
        self.set_status(self._final + self.HELP)

    def set_status(self, text: str):
        self.query_one("#chat-status", Static).update(Text(text, style="dim"))

    # ---- actions
    def action_back(self):
        self.app.pop_screen()

    def action_escape(self):
        if self.busy:  # like Claude Code: Esc interrupts the reply
            self.chat.cancel()
            self._final = "stopped   "
        else:
            self.app.pop_screen()

    def action_clear(self):
        if self.busy:
            return self.notify("Wait for the reply to finish first.", severity="warning")
        self.chat.clear()
        self.query_one("#chat-log", VerticalScroll).remove_children()
        self.notify("Started a new chat for this PR.")

    def action_rereview(self):
        self.app.rereview(self.key)

    def action_skip(self):
        self.app.toggle_skip(self.key)

    def action_approve(self):
        self.app.approve(self.key)

    def action_open(self):
        self.app.open_pr(self.key)

    def action_claude_code(self):
        if self.busy:
            return self.notify("Wait for the reply to finish first.", severity="warning")
        try:
            cmd, wd = self.chat.claude_code_cmd()
        except Exception as e:  # noqa: BLE001
            return self.notify(f"Couldn't prepare the checkout: {e}", severity="error")
        with self.app.suspend():
            print(f"\nOpening Claude Code in {wd}\n(read-only tools are pre-approved; anything else asks first."
                  " Exit Claude Code to come back.)\n", flush=True)
            subprocess.run(cmd, cwd=wd, env=agent.claude_env())
        self.chat = PRChat(self.app_cfg(), self.key)
        self.notify("Back from Claude Code. Messages you sent there stay in that session.")


# --------------------------------------------------------------------------- main list
class PRListScreen(Screen):
    BINDINGS = [
        Binding("enter", "open_detail", "Open", show=True),
        Binding("r", "rereview", "Re-review"),
        Binding("s", "skip", "Skip/unskip"),
        Binding("A", "approve", "Approve"),
        Binding("o", "open", "GitHub"),
        Binding("a", "toggle_all", "All/active"),
        Binding("l", "logs", "Log"),
        Binding("S", "start_orchestrator", "Start agent"),
        Binding("X", "stop_orchestrator", "Stop agent", show=False),
        Binding("q", "app.quit", "Quit"),
    ]

    def __init__(self):
        super().__init__()
        self.show_all = False
        self._sig = None
        self._fetched: set[str] = set()

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(id="banner")
        yield DataTable(id="prs", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self):
        t = self.query_one(DataTable)
        for label, key, width in (("Status", "status", 14), ("PR", "pr", 34), ("Title", "title", None),
                                  ("Author", "author", 16), ("Must", "must", 4), ("Should", "should", 6),
                                  ("CI", "ci", 3), ("Last review", "last", 11)):
            t.add_column(label, key=key, width=width)
        self.refresh_rows()
        self.set_interval(2, self.refresh_rows)
        t.focus()

    def selected_key(self) -> str | None:
        t = self.query_one(DataTable)
        if not t.row_count:
            return None
        row_key, _ = t.coordinate_to_cell_key(t.cursor_coordinate)
        return row_key.value

    def refresh_rows(self):
        info = agent.orchestrator_info()
        self.update_banner(info)
        ignored = agent.load_ignored()
        cache = load_cache()
        rows = []
        for st in load_states():
            ds = display_status(st, ignored)
            if not self.show_all and ds in INACTIVE:
                continue
            rows.append((STATUS[ds][2], st.last_activity and -datetime.fromisoformat(st.last_activity).timestamp() or 0, st, ds))
        rows.sort(key=lambda r: (r[0], r[1]))
        sig = json.dumps([(st.key, ds, st.title, st.ci, len(st.open_must_fix), len(st.open_should_fix),
                           ago(st.last_activity), cache.get(st.key, {}).get("title")) for _, _, st, ds in rows])
        missing = [st.key for _, _, st, _ in rows if not st.title and st.key not in cache and st.key not in self._fetched]
        if missing:
            self._fetched.update(missing)
            self.fetch_titles(missing)
        if sig == self._sig:
            return
        self._sig = sig
        t = self.query_one(DataTable)
        keep = self.selected_key()
        t.clear()
        for _, _, st, ds in rows:
            label, style, _ = STATUS[ds]
            c = cache.get(st.key, {})
            ci_txt, ci_style = CI_LABEL.get(st.ci or "none", ("–", "dim"))
            dim = "dim" if ds in INACTIVE else ""
            t.add_row(Text(label, style=style), Text(st.key, style=dim), Text(st.title or c.get("title", ""), style=dim),
                      Text("@" + (st.author or c.get("author", "?")), style="dim"),
                      Text(str(len(st.open_must_fix) or ""), style="bold red"),
                      Text(str(len(st.open_should_fix) or ""), style="yellow"),
                      Text(ci_txt, style=ci_style), Text(ago(st.last_activity), style="dim"), key=st.key)
        if keep:
            try:
                t.move_cursor(row=t.get_row_index(keep))
            except Exception:  # noqa: BLE001
                pass
        self.sub_title = f"{len(rows)} PR(s) · {'all' if self.show_all else 'active'}"

    def update_banner(self, info: dict | None):
        b = Text()
        if info:
            b.append("● agent running", style="bold green")
            b.append(f"  pid {info['pid']} · @{info.get('me')} · mode {info.get('mode')} · "
                     f"checked {ago(info.get('last_poll', ''))}", style="dim")
            if info.get("auth_broken"):
                b.append("   ⚠ reviews paused: Claude login expired (run `claude auth login`)", style="bold red")
        elif self.app.agent_starting():
            b.append("◌ starting the agent…", style="bold yellow")
            b.append("  it runs in the background and keeps going after you quit.", style="dim")
        else:
            b.append("○ agent not running", style="bold red")
            b.append("  — nothing is being reviewed. Press S to start it in the background.", style="dim")
        self.query_one("#banner", Static).update(b)

    @work(thread=True, exclusive=True, group="titles")
    def fetch_titles(self, keys: list[str]):
        cache = load_cache()
        for key in keys:
            repo, num = key.rsplit("#", 1)
            try:
                d = agent.gh_json(["pr", "view", num, "-R", repo, "--json", "title,author,url"])
                cache[key] = {"title": d["title"], "author": d["author"]["login"], "url": d["url"]}
            except Exception:  # noqa: BLE001
                cache[key] = {"title": "", "author": "?"}
        UI_CACHE.write_text(json.dumps(cache, indent=1))
        self.app.call_from_thread(self.refresh_rows)

    @on(DataTable.RowSelected)
    def row_selected(self, event: DataTable.RowSelected):
        self.app.push_screen(PRScreen(event.row_key.value))

    def action_open_detail(self):
        if key := self.selected_key():
            self.app.push_screen(PRScreen(key))

    def action_rereview(self):
        if key := self.selected_key():
            self.app.rereview(key)

    def action_skip(self):
        if key := self.selected_key():
            self.app.toggle_skip(key)

    def action_approve(self):
        if key := self.selected_key():
            self.app.approve(key)

    def action_open(self):
        if key := self.selected_key():
            self.app.open_pr(key)

    def action_toggle_all(self):
        self.show_all = not self.show_all
        self._sig = None
        self.refresh_rows()

    def action_logs(self):
        self.app.push_screen(LogScreen())

    def action_start_orchestrator(self):
        if agent.agent_running():
            return self.notify("The agent is already running.")
        self.app.start_agent()

    def action_stop_orchestrator(self):
        info = agent.orchestrator_info()
        if not info:
            return self.notify("The agent isn't running.")

        def done(ok: bool | None):
            if ok:
                os.kill(int(info["pid"]), signal.SIGTERM)
                self.notify("Stopping the agent…")
        self.app.push_screen(ConfirmScreen("Stop the agent?", f"pid {info['pid']}: no PRs are reviewed until "
                                           "you start it again (S, or just reopen prs).", "Stop"), done)


# --------------------------------------------------------------------------- app
class PRAgentApp(App):
    TITLE = "PR Review Agent"
    CSS = """
    #banner { height: auto; padding: 0 1; background: $boost; }
    #prs { height: 1fr; }
    #detail-head { height: auto; padding: 0 1; background: $boost; }
    #detail-body { height: 1fr; }
    #review-pane { width: 1fr; border: round $primary; padding: 0 1; }
    #chat-pane { width: 1fr; }
    #chat-log { height: 1fr; border: round $accent; padding: 0 1; }
    #chat-status { height: auto; max-height: 2; padding: 0 1; color: $text-muted; }
    .user-msg { margin-top: 1; color: $accent; }
    .bot-msg { margin: 0; }
    .tool-line { color: $text-muted; }
    ConfirmScreen { align: center middle; }
    #confirm-box { width: 76; height: auto; border: thick $warning; background: $surface; padding: 1 2; }
    #confirm-body { margin: 1 0; }
    #confirm-buttons { height: auto; align-horizontal: right; }
    #confirm-buttons Button { margin-left: 2; }
    """

    def __init__(self, autostart: bool = True):
        super().__init__()
        self.cfg = agent.load_config(HERE / "config.json")
        self._me = ""
        self.autostart = autostart
        self.starting_until = 0.0  # monotonic deadline while a just-started agent is booting

    def on_mount(self):
        for d in (agent.STATE_DIR, agent.CMD_DIR, agent.CHAT_DIR, agent.LOG_DIR):
            d.mkdir(parents=True, exist_ok=True)
        self.push_screen(PRListScreen())
        if self.autostart and not agent.agent_running():
            self.start_agent()

    def start_agent(self):
        """Start the orchestrator detached from the UI: quitting the UI leaves it reviewing."""
        try:
            how = agent.start_background()
        except Exception as e:  # noqa: BLE001
            return self.notify(f"Couldn't start the agent: {e}", severity="error", timeout=10)
        self.starting_until = time.monotonic() + 20
        self.notify(f"Agent {how}. It keeps reviewing after you quit (q); X stops it.", timeout=6)
        self.set_timer(20, self._check_started)

    def _check_started(self):
        if agent.agent_running():
            return
        tail = ""
        try:
            tail = (agent.LOG_DIR / "agent.out.log").read_text().strip().splitlines()[-1][:300]
        except (OSError, IndexError):
            pass
        self.notify("The agent didn't start. " + (tail or "Press l for the log."), severity="error", timeout=15)

    def agent_starting(self) -> bool:
        return time.monotonic() < self.starting_until and not agent.agent_running()

    def me(self) -> str:
        if not self._me:
            info = agent.orchestrator_info()
            self._me = (info or {}).get("me") or agent.run(["gh", "api", "user", "--jq", ".login"]).strip()
        return self._me

    def command(self, key: str, action: str, **extra) -> bool:
        """Route a command to the running agent, or apply it here if none is running.
        Returns True if a running agent will act on it."""
        if agent.orchestrator_info():
            agent.send_command(key, action, **extra)
            return True
        st = agent.PRState.load(key) or agent.PRState(key=key)
        agent.apply_command(st, {"action": action, **extra})
        st.save()
        return False

    def rereview(self, key: str):
        ign = agent.load_ignored()
        if key in ign:
            ign.discard(key)
            agent.save_ignored(ign)
        live = self.command(key, "rereview")
        self.notify(f"{key}: re-review queued." + ("" if live else " The agent isn't running — press S to start it."),
                    severity="information" if live else "warning")

    def toggle_skip(self, key: str):
        ign = agent.load_ignored()
        if key in ign:
            ign.discard(key)
            agent.save_ignored(ign)
            self.command(key, "unskip")
            self.notify(f"{key}: watching again.")
        else:
            ign.add(key)
            agent.save_ignored(ign)
            self.command(key, "skip")
            self.notify(f"{key}: skipped — the agent stops watching it (s again to undo).")

    def open_pr(self, key: str):
        st = agent.PRState.load(key)
        repo, num = key.rsplit("#", 1)
        webbrowser.open((st and st.url) or f"https://github.com/{repo}/pull/{num}")

    def approve(self, key: str):
        st = agent.PRState.load(key)
        if not st:
            return
        warn = []
        if st.author and st.author == self.me():
            return self.notify("That's your own PR — GitHub doesn't let you approve it.", severity="error")
        if st.open_must_fix:
            warn.append(f"⚠ {len(st.open_must_fix)} must-fix item(s) are still open.")
        if st.open_should_fix:
            warn.append(f"• {len(st.open_should_fix)} should-fix item(s) are still open.")
        if st.head_sha and st.last_reviewed_sha and st.head_sha != st.last_reviewed_sha:
            warn.append("⚠ There are new commits the agent hasn't reviewed yet.")
        if not st.last_reviewed_sha:
            warn.append("⚠ The agent hasn't reviewed this PR yet.")
        if st.ci == "failure":
            warn.append("⚠ CI is failing.")
        body = (f"{st.title}\n\nThis posts an APPROVE review on GitHub as @{self.me()} "
                f"with the message “{self.cfg.get('APPROVE_MESSAGE', 'LGTM')}”.")
        if warn:
            body += "\n\n" + "\n".join(warn)

        def done(ok: bool | None):
            if ok:
                self.do_approve(key, st.head_sha or st.last_reviewed_sha)
        self.push_screen(ConfirmScreen(f"Approve {key}?", body, "Approve"), done)

    @work(thread=True, group="approve")
    def do_approve(self, key: str, sha: str):
        repo, num = key.rsplit("#", 1)
        try:
            agent.run(["gh", "pr", "review", num, "-R", repo, "--approve",
                       "-b", self.cfg.get("APPROVE_MESSAGE", "LGTM")], timeout=120)
        except Exception as e:  # noqa: BLE001
            self.call_from_thread(self.notify, f"Approve failed: {str(e)[:300]}", severity="error", timeout=10)
            return
        self.command(key, "approved", sha=sha)
        self.call_from_thread(self.notify, f"✔ Approved {key}. The agent keeps watching for new commits.")


def main():
    import argparse
    ap = argparse.ArgumentParser(description="Terminal UI for the PR review agent")
    ap.add_argument("--no-agent", action="store_true",
                    help="don't start the agent if it isn't running (just browse)")
    args = ap.parse_args()
    PRAgentApp(autostart=not args.no_agent and agent.load_config(HERE / "config.json").get("UI_STARTS_AGENT", True)).run()


if __name__ == "__main__":
    main()
