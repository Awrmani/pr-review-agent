#!/usr/bin/env python3
"""Regenerate the README screenshots from made-up demo data (no real PRs, no network).

    .venv/bin/python docs/make_screenshots.py

Writes docs/screenshots/*.png (needs Google Chrome, used headless to rasterise Textual's SVG
screenshots). Everything runs in a throwaway PR_AGENT_HOME with a fake `gh` on PATH.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "screenshots"
DEMO_HOME = Path(tempfile.mkdtemp(prefix="pr-agent-demo-"))
FAKE_BIN = DEMO_HOME / "bin"
SVG = DEMO_HOME / "svg"

# Must be set before importing the agent: it resolves its paths at import time.
os.environ["PR_AGENT_HOME"] = str(DEMO_HOME / "home")
FAKE_BIN.mkdir(parents=True)
(FAKE_BIN / "gh").write_text('#!/bin/bash\n[[ "$1 $2" == "api user" ]] && echo demo-reviewer || echo "[]"\n')
(FAKE_BIN / "gh").chmod(0o755)
os.environ["PATH"] = f"{FAKE_BIN}:{os.environ['PATH']}"
sys.path.insert(0, str(ROOT))

import pr_review_agent as agent  # noqa: E402
from textual.containers import VerticalScroll  # noqa: E402
from textual.widgets import DataTable, Markdown, Static  # noqa: E402
from rich.text import Text  # noqa: E402

import tui  # noqa: E402

NOW = datetime.now(timezone.utc)


def ago(**kw) -> str:
    return (NOW - timedelta(**kw)).isoformat(timespec="seconds")


def item(file, line, comment):
    return {"file": file, "line": line, "comment": comment}


PRS = [
    dict(key="acme/payments-api#482", title="Retry Stripe webhooks with idempotency keys", author="jlee",
         ci="pending", reviewing_since=ago(seconds=40), last_activity=ago(minutes=1), status="watching"),
    dict(key="acme/web#1931", title="Add a dark mode toggle to account settings", author="mpatel",
         ci="success", status="ready", last_activity=ago(minutes=12)),
    dict(key="acme/payments-api#477", title="Refund partial captures (PAY-219)", author="sgarcia", ci="success",
         status="watching", last_activity=ago(minutes=26),
         open_must_fix=[item("src/refunds/partial.ts", 88, "Refund amount is in dollars, Stripe expects cents")],
         open_should_fix=[item("src/refunds/partial.ts", 131, "Retry loop has no backoff"),
                          item("test/refunds.test.ts", 1, "No test for a refund larger than the capture")],
         jira={"keys": ["PAY-219"], "tickets": [{"key": "PAY-219", "summary": "Support partial refunds"}]}),
    dict(key="acme/mobile#310", title="Bump React Native to 0.79", author="tkim", ci="failure",
         status="watching", last_activity=ago(hours=2),
         open_should_fix=[item("ios/Podfile.lock", 1, "Lockfile not regenerated after the bump")]),
    dict(key="acme/infra#88", title="Raise worker memory to 1 GB", author="rnguyen", ci="success",
         status="ready", last_activity=ago(hours=3)),
    dict(key="acme/web#1890", title="Remove the old onboarding experiment", author="mpatel", ci="success",
         status="approved", last_activity=ago(days=1)),
]

REVIEW_477 = {
    "sha": "9f3c2a71d4e8", "at": ago(minutes=26), "_cost_usd": 0.84, "verdict": "changes",
    "summary": "Adds partial refunds for captured payments, with a new `refundPartial()` path and a "
               "migration for the `refunds.amount_cents` column. The flow matches the ticket, but the "
               "amount sent to Stripe is in the wrong unit.",
    "ticket_check": "Covers both acceptance criteria (partial refund, refund history on the order). "
                    "The ticket's \"never refund more than captured\" rule isn't tested.",
    "must_fix": [item("src/refunds/partial.ts", 88,
                      "`amount` is passed to Stripe in dollars (`order.refund.amount`), but Stripe expects "
                      "cents. A $12.50 refund would refund $0.12. Use `amount_cents`.")],
    "should_fix": [item("src/refunds/partial.ts", 131,
                        "The retry loop retries 5 times with no delay, so a Stripe 429 burns all retries "
                        "in a few ms. Add exponential backoff."),
                   item("test/refunds.test.ts", None,
                        "No test for a refund larger than the remaining captured amount.")],
    "suggestions": [item("src/refunds/partial.ts", 40, "`calcRemaining` could live next to `calcCaptured`.")],
}
REVIEW_1931 = {"sha": "41be07c9aa10", "at": ago(minutes=12), "_cost_usd": 0.31, "verdict": "lgtm",
               "summary": "Adds a theme toggle persisted in user settings. Clean, tested.",
               "must_fix": [], "should_fix": [], "suggestions": []}

CHAT_477 = [
    ("user", "Why is the amount one blocking?"),
    ("tool", "Read src/refunds/partial.ts"),
    ("tool", "Grep amount_cents in src/"),
    ("assistant",
     "Line 88 sends `order.refund.amount` to `stripe.refunds.create`. That field is **dollars** "
     "(it's a `Decimal` built in `toDisplayAmount()`), while Stripe's `amount` is an integer in "
     "**cents**.\n\nSo a $12.50 refund goes out as `12`, which Stripe reads as $0.12. Every other "
     "Stripe call in `src/payments/` already uses `amount_cents`, so the fix is a one-word change."),
    ("user", "Is the retry one worth fixing before merge?"),
    ("assistant",
     "Not required, it's non-blocking. But it's cheap: wrap the call in the existing "
     "`withBackoff()` helper from `src/lib/retry.ts`, which the capture path already uses."),
]


def seed():
    for d in (agent.STATE_DIR, agent.REVIEWS_DIR, agent.CHAT_DIR, agent.LOG_DIR, agent.CMD_DIR):
        d.mkdir(parents=True, exist_ok=True)
    for pr in PRS:
        st = agent.PRState(key=pr["key"])
        for k, v in pr.items():
            setattr(st, k, v)
        repo, num = pr["key"].rsplit("#", 1)
        st.url = f"https://github.com/{repo}/pull/{num}"
        st.last_reviewed_sha = st.head_sha = "9f3c2a71d4e8"
        st.save()
    for key, review in (("acme/payments-api#477", REVIEW_477), ("acme/web#1931", REVIEW_1931)):
        (agent.REVIEWS_DIR / (agent.key_slug(key) + ".jsonl")).write_text(json.dumps(review) + "\n")
    msgs = [{"role": r, "text": t} for r, t in CHAT_477 if r != "tool"]
    (agent.CHAT_DIR / (agent.key_slug("acme/payments-api#477") + ".json")).write_text(
        json.dumps({"key": "acme/payments-api#477", "session_id": "demo", "messages": msgs}))
    # a "running" agent: heartbeat pointing at this (live) process
    agent.ORCH_FILE.write_text(json.dumps({"pid": os.getpid(), "me": "demo-reviewer", "mode": "comment",
                                           "started": ago(hours=5), "last_poll": ago(seconds=20),
                                           "workers": [p["key"] for p in PRS[:5]], "auth_broken": False}))


def rebuild_chat(screen):
    """Re-mount the chat in display order, tool lines included (history only stores text)."""
    log = screen.query_one("#chat-log", VerticalScroll)
    log.remove_children()
    for role, text in CHAT_477:
        if role == "user":
            log.mount(Static(Text("› " + text, style="bold"), classes="user-msg"))
        elif role == "tool":
            log.mount(Static(Text("  ⎿ " + text, style="dim"), classes="tool-line"))
        else:
            log.mount(Markdown(text, classes="bot-msg"))


async def shoot():
    OUT.mkdir(parents=True, exist_ok=True)
    SVG.mkdir(parents=True, exist_ok=True)
    app = tui.PRAgentApp(autostart=False)
    app.title = "PR Review Agent"
    async with app.run_test(size=(150, 13)) as pilot:
        await pilot.pause(1.0)
        app.save_screenshot("list.svg", path=str(SVG))
        await pilot.resize_terminal(150, 34)
        await pilot.pause(0.5)

        table = app.screen.query_one(DataTable)
        table.move_cursor(row=table.get_row_index("acme/payments-api#477"))
        await pilot.press("enter")
        await pilot.pause(0.8)
        rebuild_chat(app.screen)
        await pilot.pause(0.8)
        app.save_screenshot("pr-view.svg", path=str(SVG))

        await pilot.press("escape")
        await pilot.resize_terminal(150, 22)
        await pilot.pause(0.5)
        table = app.screen.query_one(DataTable)
        table.move_cursor(row=table.get_row_index("acme/payments-api#477"))
        await pilot.press("A")
        await pilot.pause(0.8)
        app.save_screenshot("approve.svg", path=str(SVG))


def to_png():
    chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    if not chrome.exists():
        sys.exit("Google Chrome not found: it's needed to turn the SVG screenshots into PNGs")
    for svg in sorted(SVG.glob("*.svg")):
        txt = svg.read_text()
        vb = txt.split('viewBox="', 1)[1].split('"', 1)[0].split()
        w, h = int(float(vb[2])), int(float(vb[3]))
        html = DEMO_HOME / (svg.stem + ".html")
        html.write_text(f"<html><body style='margin:0;background:#1e1e1e'>"
                        f"<img src='{svg.as_uri()}' width='{w}' height='{h}'></body></html>")
        png = OUT / (svg.stem + ".png")
        subprocess.run([str(chrome), "--headless=new", "--disable-gpu", "--hide-scrollbars",
                        "--force-device-scale-factor=2", f"--window-size={w},{h}",
                        f"--screenshot={png}", html.as_uri()], capture_output=True, timeout=60)
        print("wrote", png.relative_to(ROOT))


if __name__ == "__main__":
    seed()
    asyncio.run(shoot())
    to_png()
    shutil.rmtree(DEMO_HOME, ignore_errors=True)
