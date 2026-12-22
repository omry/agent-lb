from __future__ import annotations

import os
import subprocess
import time
from datetime import date
from urllib.parse import quote

from app.core import rails_ask
from app.core.browser_profiles import BrowserProfile, user_data_dir
from app.core.profile_theme import profile_name
from app.core.thread_delivery import send

ASKER = "factory"
ASK_GAP_S = 24 * 3600

WHY = {
    "stuck:password": "it stopped at a password prompt",
    "stuck:code": "it stopped at a verification code prompt",
    "stuck:passkey": "it stopped at a passkey prompt",
    "stuck:captcha": "it stopped at a captcha",
    "stuck:verify": "Google asked to verify it's you",
    "stuck:email_login": "claude.ai wants an emailed sign-in code",
    "stuck:signed_out": "the window is signed out of claude.ai",
    "stuck:google_signed_out": "the window is signed out of Google",
    "stuck:wrong_account": "the window is signed in as a different account",
    "stuck:identity_unknown": "it could not confirm which account the consent page was for",
    "stuck:repeat": "the same page kept coming back",
    "stuck:unknown": "it reached a page it does not know",
    "stuck:timeout": "the sign-in did not finish in three minutes",
    "bind_not_live": "automatic renewal waits for the next agent-lb restart",
    "lapsed:google": "the weekly check found its Google session signed out",
    "lapsed:claude": "the weekly check found its claude.ai session signed out",
}


def _dashboard_url() -> str:
    for var in ("AGENT_LB_REAUTH_ORIGIN", "AGENT_LB_DASHBOARD_URL"):
        value = os.getenv(var, "").strip().rstrip("/")
        if value.startswith("https://"):
            return value
    return os.getenv("AGENT_LB_DASHBOARD_URL", "http://127.0.0.1:2455").strip().rstrip("/")


def _card_title(email: str) -> str:
    title = f"Renew Claude session for {email}"
    if len(title) <= 64:
        return title
    return f"Renew Claude: {email}"[:64]


def owner_card(email: str, account_id: str, kind: str, profile: BrowserProfile) -> dict:
    window = profile_name(user_data_dir(profile)) or profile.label or email
    url = f"{_dashboard_url()}/reauth/{quote(account_id, safe='')}"
    reason = WHY.get(kind, "it stopped")
    return {
        "title": _card_title(email),
        "floor": "account",
        "context": {
            "why": f"Automatic Claude renewal stopped for {email}: {reason}.",
            "blocks": f"Claude capacity for {email} stays paused until this session is renewed.",
            "on_tap": f'Opens the isolated "{window}" profile page so you can renew the Claude session.',
        },
        "payload": {
            "kind": "physical_step",
            "physical_only": "account_settings",
            "instruction": (
                f'Open the isolated server profile "{window}" for {email} and complete the Claude account renewal. '
                "If Claude blocks the server IP, follow the private renewal instructions on that page."
            ),
            "launch": {"label": "Open renewal page", "href": url},
            "confirm_label": "Session renewed",
        },
    }


def signin_lane() -> str | None:
    return os.getenv("AGENT_LB_SIGNIN_LANE", "").strip() or None


def ask_hold(entry: dict, kind: str, now: float) -> str | None:
    if entry.get("askId"):
        return f"ask already open ({entry['askId']})"
    if kind in entry.get("closedCauses", []):
        return "the owner cleared this ask; no new one until the account changes"
    if now - float(entry.get("askedAt") or 0) < ASK_GAP_S:
        return "asked in the last day"
    return None


def file_ask(entry: dict, email: str, account_id: str, kind: str, profile: BrowserProfile, *, dry_run: bool) -> str:
    now = time.time()
    if hold := ask_hold(entry, kind, now):
        return hold
    card = owner_card(email, account_id, kind, profile)
    if dry_run:
        entry["askId"] = "dry-run"
        entry["askKind"] = kind
        where = f"floor account; lane {signin_lane() or 'none'}"
        return f"would file ask: {card['title']} ({WHY.get(kind, kind)}; {where})"
    landed = rails_ask.ask_owner(ASKER, floor="account", lane=signin_lane(), card=card)
    if not landed.get("landed"):
        return f"ask not filed: {landed.get('detail')}"
    entry["askId"] = landed["askId"]
    entry["askKind"] = kind
    entry["askedAt"] = now
    return f"{'kept open' if landed.get('repeat') else 'filed'} ask {landed['askId']}"


def closure(entry: dict) -> str | None:
    ask_id = entry.get("askId")
    if not ask_id or ask_id == "dry-run":
        return None
    ask = rails_ask.ask_state(ASKER, ask_id)
    if ask is None or rails_ask.is_open(ask):
        return None
    entry.pop("askId", None)
    kind = entry.pop("askKind", None)
    causes = entry.setdefault("closedCauses", [])
    if kind and kind not in causes:
        causes.append(kind)
    answer = ask.get("answer") if isinstance(ask.get("answer"), dict) else {}
    return "answered" if answer.get("choice") and not answer.get("not_needed") else "cleared"


def changed(entry: dict, *, lapsed: bool) -> None:
    causes = [cause for cause in entry.get("closedCauses", []) if cause.startswith("lapsed:") != lapsed]
    if causes:
        entry["closedCauses"] = causes
    else:
        entry.pop("closedCauses", None)


def withdraw_ask(entry: dict, *, dry_run: bool) -> str | None:
    ask_id = entry.get("askId")
    if not ask_id:
        return None
    if dry_run or ask_id == "dry-run":
        entry.pop("askId", None)
        entry.pop("askKind", None)
        return f"would withdraw ask {ask_id}"
    withdrawn = rails_ask.withdraw(ASKER, ask_id)
    if withdrawn:
        entry.pop("askId", None)
        entry.pop("askKind", None)
    return f"withdrew ask {ask_id}" if withdrawn else f"could not withdraw ask {ask_id}"


def note_error(entry: dict, message: str, *, dry_run: bool) -> str:
    today = date.today().isoformat()
    if entry.get("errorNotedOn") == today:
        return "error already noted today"
    if dry_run:
        return "would note the error to Factory"
    try:
        result = send(ASKER, f"agent-lb auto-reauth error: {message}", mode="queue")
        landed = result.returncode == 0
    except (OSError, ValueError, subprocess.TimeoutExpired):
        landed = False
    if landed:
        entry["errorNotedOn"] = today
    return "noted the error to Factory" if landed else "could not reach Factory's thread"
