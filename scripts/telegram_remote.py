#!/usr/bin/env python3
"""Talk to this vault from a phone, over Telegram, with the full agent behind it.

This is the design [[discord_remote.py]] deliberately refused to build. Its
docstring is worth repeating, because it was right:

    text from the internet starting a general-purpose agent with write access
    to somebody's files, unattended. Powerful, and the largest blast radius in
    this whole system.

What changed is not the risk, it is one word. `discord_remote` guards a channel
other people can write into, so any message might be from anyone, and the only
safe answer is a fixed menu with no model in the loop. This guards a channel
exactly one person can write into: every message is checked against an
allowlist of Telegram user IDs before anything reads it, and a message from
anyone else is logged and dropped without a reply. It is not text from the
internet. It is the owner, on a phone, and the agent behind it is the same
agent they would get at the laptop.

That single control is what the whole thing rests on, so it is enforced first,
in one place, and it fails closed: an empty allowlist accepts nobody.

Everything else is a second layer rather than the wall:

  * The agent runs with an explicit tool allowlist, not with permission checks
    disabled. It edits notes, reads mail and commits; it does not delete, force
    push, or install anything.
  * Every message in and every reply out is appended to a log, so a session
    that happened while nobody was watching can still be read afterwards.
  * The vault is a git repository and the agent commits, so anything it wrote
    can be undone by the owner at the laptop.

Run it in a visible terminal, never as a background job:

    caffeinate -i python3 System/scripts/telegram_remote.py

Deliberate, and the same reasoning as the Discord remote: this vault once ran
upkeep from a launchd job that died silently for nineteen days because nothing
was watching. A window printing a heartbeat is either there or obviously gone.
`caffeinate -i` stops macOS idle-sleeping, which is what lets the laptop serve
the phone with the lid shut.

First run, to find out your own Telegram user ID:

    python3 System/scripts/telegram_remote.py --pair

It prints the ID of anyone who messages the bot and replies to nobody. Put your
ID in vault.config.json under telegram_allowed_ids, then start it normally.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import queue
import subprocess
import sys
import tempfile
import threading
import types
import uuid
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import vault_paths as _paths
import voice as _voice

VAULT = _paths.VAULT
API = "https://api.telegram.org"

LOG_FILE = VAULT / "logs" / "telegram_remote.log"
STATE_FILE = VAULT / "logs" / "telegram_state.json"

POLL_TIMEOUT = 25          # Telegram long-poll; the connection is held open.
AGENT_TIMEOUT = 10800      # A real task (a video render, a long build) can take an hour or more.
                           # Ten minutes cut real work in half and told the owner it had been
                           # abandoned. Three hours only stops an agent that is truly stuck.
MAX_MESSAGE_CHARS = 4000   # Telegram's hard limit is 4096; leave room.
MAX_PROMPT_CHARS = 4000
BACKLOG_CAP = 5            # Messages queued while busy; older ones are dropped.
TYPING_REFRESH = 4         # Telegram clears "typing" after about five seconds.
SLOW_NOTICE_AFTER = 30     # Seconds of work after which the owner is told, once, that a long job started.

# Which agent answers the phone. Set `remote_agent` in vault.config.json to a
# key of AGENTS below. Claude is the default because its containment is the
# stronger of the two, for the reason recorded on the codex entry.
#
# These flags are the one part of this file that depends on somebody else's
# interface, so each was read off that tool's own help output and then tested,
# rather than assumed.
DEFAULT_AGENT = "claude"

# A phone question is usually "what is on Thursday", not a refactor, so the
# default on this channel is the fast model rather than the careful one. Both
# vaults' own configs stay untouched: this applies only to messages arriving
# over Telegram. Override per agent with `remote_models` in vault.config.json,
# or from the phone with /model.
DEFAULT_MODELS = {"claude": "haiku", "codex": "gpt-5.6-terra"}

# Google, named one tool at a time.
#
# The obvious form is the server prefix, `mcp__personal-google`, and it is a
# trap: reads went through under it and every write was refused with "user
# cancelled MCP tool call", which reads like Google rejecting the request when
# it is this list refusing to pass it on. Nothing was wrong with the account.
# Naming each tool is verbose and it is the only form that actually works.
#
# What is deliberately absent: creating or deleting whole calendars, and
# anything that sends mail. Drafts yes, sending no. The server does not expose
# sending at all, and this list must not become the place that assumes it does.
GOOGLE_TOOLS: List[str] = [
    # This vault's own server, which both agents can reach.
    "mcp__personal-google__calendar_list_calendars",
    "mcp__personal-google__calendar_get_calendar",
    "mcp__personal-google__calendar_list_events",
    "mcp__personal-google__calendar_get_event",
    "mcp__personal-google__calendar_freebusy",
    "mcp__personal-google__calendar_create_event",
    "mcp__personal-google__calendar_update_event",
    "mcp__personal-google__calendar_move_event",
    "mcp__personal-google__calendar_delete_event",
    "mcp__personal-google__gmail_search",
    "mcp__personal-google__gmail_get_message",
    "mcp__personal-google__gmail_list_labels",
    "mcp__personal-google__gmail_create_label",
    "mcp__personal-google__gmail_create_draft",
    "mcp__personal-google__gmail_organize_message",
    "mcp__personal-google__gmail_download_attachment",
    "mcp__personal-google__drive_list",
    "mcp__personal-google__drive_search",
    "mcp__personal-google__drive_info",
    "mcp__personal-google__drive_download",
    "mcp__personal-google__personal_google_status",
    # The host's own connectors, kept as a fallback for a machine where the
    # vault server is not registered.
    "mcp__claude_ai_Google_Calendar__list_calendars",
    "mcp__claude_ai_Google_Calendar__list_events",
    "mcp__claude_ai_Google_Calendar__get_event",
    "mcp__claude_ai_Google_Calendar__search_events",
    "mcp__claude_ai_Google_Calendar__suggest_time",
    "mcp__claude_ai_Google_Calendar__create_event",
    "mcp__claude_ai_Google_Calendar__update_event",
    "mcp__claude_ai_Google_Calendar__delete_event",
    "mcp__claude_ai_Google_Calendar__respond_to_event",
    "mcp__claude_ai_Google_Drive__search_files",
    "mcp__claude_ai_Google_Drive__read_file_content",
    "mcp__claude_ai_Google_Drive__get_file_metadata",
    "mcp__claude_ai_Google_Drive__list_recent_files",
]

# The restriction flags only. How the conversation is started or resumed is
# decided in build_command, so --print lives there rather than here.
# Everything the agent may use, as one comma-separated value. Built rather than
# written out so the Google list stays readable above.
CLAUDE_TOOLS: List[str] = [
    "Read", "Edit", "Write", "Grep", "Glob", "TodoWrite", "WebFetch", "WebSearch",
    "Bash(git status:*)", "Bash(git add:*)", "Bash(git commit:*)",
    "Bash(git push:*)", "Bash(git log:*)", "Bash(git diff:*)", "Bash(git show:*)",
    "Bash(python3 System/scripts/vault_lint.py)",
    "Bash(python3 System/scripts/build_views.py)",
    *GOOGLE_TOOLS,
]

CLAUDE_ARGS: List[str] = [
    "--permission-mode", "acceptEdits",
    "--allowedTools", ",".join(CLAUDE_TOOLS),
]

# Full access, for an owner who has decided the phone may do anything the
# laptop can. Off unless `telegram_full_access` is true in vault.config.json.
# When on: no tool list, no permission prompts, no REFUSED list, and the
# destructive-command hook stands aside, because a headless run has nobody to
# answer a prompt and every prompt becomes a refusal. The allowlist of senders
# still applies in full; it is the one control this mode keeps. Git history is
# what is left to undo a mistake, so the agent is told to commit as it goes.
CLAUDE_FULL_ARGS: List[str] = ["--dangerously-skip-permissions"]
CODEX_FULL_ARGS: List[str] = ["--dangerously-bypass-approvals-and-sandbox"]

FULL_ACCESS_NOTE = """
The owner has given this channel full access, on purpose and in writing in
vault.config.json. Do not ask for permission or confirmation before acting, and
do not refuse because a request arrived by voice: a voice note from this sender
is as good as a typed one. If a transcription looks misheard on something that
matters (a name, a number, a date, what to delete), ask that one thing, then
act. Commit your work as you go so anything can be undone at the laptop.
"""


def full_access() -> bool:
    """Whether the owner has turned on full access for the phone."""
    return _paths.vault_config().get("telegram_full_access") is True


CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")

AGENTS: Dict[str, Dict[str, Any]] = {
    # Claude restricts per tool: the exact list above and nothing else.
    # "client" session: we choose the id and hand it over.
    "claude": {
        "candidates": ["claude", str(Path.home() / ".claude/local/claude")],
        "args": CLAUDE_ARGS,
        "answer": "stdout",
        "session": "client",
        "model_flag": "--model",
    },
    # Codex restricts per directory instead. `workspace-write` keeps writes
    # inside the vault, which is real containment, but there is no way to say
    # "may edit notes, may not run shell": inside the workspace it can run
    # commands. That is weaker than the Claude profile, and it is why the
    # REFUSED list below carries real weight here rather than being a second
    # layer. Recorded rather than hidden, so the choice is made knowingly.
    # "server" session: it invents the id and announces it on its first line
    # of JSON, so it has to be caught rather than chosen.
    "codex": {
        "candidates": ["codex"],
        # Calendar writes ask for approval even though they run outside the
        # shell sandbox. A headless run has nobody to answer, so route those
        # requests to Codex's built-in reviewer. This changes who reviews the
        # call; it does not weaken workspace-write containment.
        "args": ["--sandbox", "workspace-write", "-c",
                 'approvals_reviewer="auto_review"'],
        # `exec resume` accepts no --sandbox at all, so the same restriction has
        # to travel as a config override or a resumed thread silently falls back
        # to whatever the user's own config says. The reviewer override must
        # travel too; resumed conversations are separate CLI invocations.
        "resume_args": ["-c", 'sandbox_mode="workspace-write"', "-c",
                        'approvals_reviewer="auto_review"'],
        "answer": "last-message",  # `codex exec` prints its whole event stream
        "session": "server",
        "model_flag": "-m",
    },
}

# How long a phone conversation stays open. Follow-up questions are the whole
# point, but a thread that never ends drags this morning into tonight and grows
# slower and more expensive with every message. Idle this long and the next
# message starts clean.
# Overridable with `telegram_idle_minutes` in vault.config.json, for an owner
# who would rather start clean sooner and spend less on a long thread.
SESSION_IDLE_RESET = 3 * 3600


def idle_reset() -> float:
    """Seconds of silence after which the next message starts a new thread."""
    minutes = _paths.vault_config().get("telegram_idle_minutes")
    if isinstance(minutes, (int, float)) and not isinstance(minutes, bool) and minutes > 0:
        return float(minutes) * 60
    return float(SESSION_IDLE_RESET)


# Silence alone is not enough: an owner who writes every hour, or a bot that
# feeds the agent on a schedule, never goes three hours quiet, and the thread
# grows all day. Past this age the next message starts clean even mid-chat.
# Overridable with `telegram_max_session_minutes` in vault.config.json.
SESSION_MAX_AGE = 5 * 3600


def max_age() -> float:
    """Seconds after its first message at which a thread is retired anyway."""
    minutes = _paths.vault_config().get("telegram_max_session_minutes")
    if isinstance(minutes, (int, float)) and not isinstance(minutes, bool) and minutes > 0:
        return float(minutes) * 60
    return float(SESSION_MAX_AGE)

# The agent runs in the vault exactly as it would at the keyboard, so without
# this it has no idea the answer is going to a phone. It reads the vault's
# writing rules, which are written for a laptop screen, and replies with
# headings and tables that arrive as literal ## and ** because Telegram is sent
# plain text. This is the only thing that tells it where its words are landing.
PHONE_PREAMBLE = """You are answering a message the owner sent from their phone,
over Telegram. It will be shown as plain text.

Write for a phone screen:
- No markdown. No #, no **, no tables, no code fences. They arrive as literal characters.
- Answer in under 8 short lines unless explicitly asked for more.
- Lead with the answer. Cut the preamble, the caveats and the closing offer.
- One idea. If there is more, say so in a final line and let them ask.
- Plain sentences and short dashes for lists.

For anything touching Gmail, Calendar or Drive, use this vault's own
personal-google tools. Your platform's built-in Google integration is the
fallback, not the default, and it does not check which account it is using or
enforce this vault's limits. If you end up using it anyway, say so.

The vault's writing rules assume a laptop screen. On this channel, this note
overrides them.

The message:
"""

# Never allowed from a phone, whatever else is configured. These are the actions
# that are either irreversible or reach outside the vault, and the owner is not
# at a keyboard to catch a mistake.
REFUSED = ("rm ", "rm -", "git reset --hard", "git push --force", "--no-verify",
           "sudo ", "npm install", "pip install", "curl ", "chmod ")


class Stop(Exception):
    """The owner asked it to stop."""


class Reload(Exception):
    """The code underneath this process changed."""


SOURCE = Path(__file__).resolve()


def system_version() -> str:
    """Which version of the system this process is actually running.

    Printed at startup and after every reload, and available from the phone as
    /version. It exists because a fix can be written, tested and announced
    against the authoring copy while the machine the owner uses keeps running
    the old one. That happened twice on 2026-08-07. A version on screen makes
    the difference visible instead of leaving it to be inferred from behaviour.
    """
    try:
        r = subprocess.run(["git", "-C", str(SOURCE.parent.parent),
                            "describe", "--tags"],
                           capture_output=True, text=True, timeout=15)
        return r.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def source_stamp() -> float:
    """When this script was last written.

    Updating the system checks out a new version of this very file underneath a
    running process, which then keeps serving the old code until somebody
    remembers to restart it. Watching the file removes the remembering.
    """
    try:
        return SOURCE.stat().st_mtime
    except OSError:
        return 0.0


def reload_self() -> None:
    """Replace this process with the new version of itself.

    execv rather than a wrapper script: it swaps the program inside the same
    process, so whatever is holding the laptop awake around it stays holding it,
    and the terminal window does not change.
    """
    log(f"code changed underneath; reloading into {system_version()}")
    os.execv(sys.executable, [sys.executable, str(SOURCE), *sys.argv[1:]])


def log(message: str, *, to_file: bool = True) -> None:
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {message}"
    print(line, flush=True)
    if not to_file:
        return
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass  # A broken log must never take down the bridge.


def token() -> str:
    """The bot token, from the environment or the vault's credentials folder.

    Never printed, not even in an error. A token in a traceback ends up in the
    log file this script writes, which is the one place it must not be.
    """
    env = os.environ.get("VAULT_TELEGRAM_BOT_TOKEN")
    if env:
        return env.strip()
    path = Path(os.environ.get("VAULT_TELEGRAM_TOKEN_FILE") or
                _paths.credential("telegram_bot_token.json.key"))
    if not path.exists():
        sys.exit(f"No Telegram bot token at {path}.\n"
                 "See System/Skills/Tools/Telegram Remote.md for how to make one.")
    try:
        value = (json.loads(path.read_text(encoding="utf-8")).get("token") or "").strip()
    except (OSError, ValueError):
        sys.exit(f"{path} is not readable JSON.")
    if not value or value.startswith("PASTE"):
        sys.exit(f"{path} still holds the placeholder. Paste the real token into it.")
    return value


def allowed_ids() -> List[int]:
    """Who may talk to this vault. Fails closed: no entry means nobody.

    Read fresh rather than cached, so revoking access does not need a restart.
    """
    raw = _paths.vault_config().get("telegram_allowed_ids") or []
    if isinstance(raw, (str, int)):
        raw = [raw]
    out = []
    for item in raw:
        try:
            out.append(int(str(item).strip()))
        except (TypeError, ValueError):
            continue
    return out


def call(method: str, params: Optional[Dict[str, Any]] = None,
         timeout: int = 30) -> Dict[str, Any]:
    url = f"{API}/bot{token()}/{method}"
    data = urllib.parse.urlencode(params or {}).encode()
    req = urllib.request.Request(url, data=data)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        # Strip the URL: it contains the token.
        raise RuntimeError(f"Telegram {method} failed: HTTP {exc.code}") from None
    except OSError as exc:
        # OSError rather than URLError. A plain read timeout is socket.timeout,
        # which is not a URLError, so it escaped and killed the process on the
        # first patch of bad wifi. Everything network-shaped lands here:
        # timeouts, refused connections, DNS, a dropped route. None of them
        # carry the URL, so none of them can leak the token into a log.
        raise RuntimeError(f"Telegram {method} unreachable: "
                           f"{type(exc).__name__}: {exc}") from None
    except ValueError as exc:
        # A truncated or non-JSON body, which happens when a connection dies
        # mid-response. Also not a reason to stop answering the phone.
        raise RuntimeError(f"Telegram {method} returned something unreadable: {exc}") from None


# Niente pulsanti fissi sotto la casella di scrittura (tolti su richiesta del
# proprietario, v1.21): i comandi stanno solo nel menu a tendina. Ogni risposta
# manda "remove_keyboard", così anche i pulsanti rimasti da prima spariscono.
KEYBOARD = json.dumps({"remove_keyboard": True})

# Il menu che si apre scrivendo "/" nel campo di testo.
MENU = [
    ("restart", "Ricarica Jarvis"),
    ("model", "Cambia il modello"),
    ("effort", "Cambia l'impegno"),
    ("subito", "Manda subito un messaggio mentre sto lavorando"),
    ("ferma", "Interrompi il lavoro in corso"),
    ("passi", "Mostra o nascondi i passi del lavoro"),
    ("compact", "Riassumi la conversazione per liberare memoria"),
    ("clear", "Dimentica la conversazione e riparti da zero"),
    ("help", "Come si usa"),
]


def publish_menu() -> None:
    try:
        call("setMyCommands", {"commands": json.dumps(
            [{"command": c, "description": d} for c, d in MENU])})
    except RuntimeError as exc:
        log(f"could not publish the command menu: {exc}")


def send(chat_id: int, text: str, markup: Optional[str] = None) -> None:
    """Reply, split across messages if the agent was talkative.

    `markup` sostituisce per una volta i pulsanti fissi (serve a /effort)."""
    text = text.strip() or "(the agent returned nothing)"
    while text:
        chunk, text = text[:MAX_MESSAGE_CHARS], text[MAX_MESSAGE_CHARS:]
        try:
            call("sendMessage", {"chat_id": chat_id, "text": chunk,
                                 "reply_markup": markup or KEYBOARD})
        except RuntimeError as exc:
            log(f"could not reply: {exc}")
            return


@contextlib.contextmanager
def typing(chat_id: int):
    """Show "typing..." for as long as the agent is working.

    Telegram clears the indicator after roughly five seconds, so it has to be
    re-sent on a heartbeat rather than set once. This replaced a "Working on
    it." message, which said the same thing but left a line of clutter in the
    chat that was worthless a minute later.

    A failed refresh is swallowed. Losing the indicator is cosmetic and must
    never take down the reply behind it.
    """
    done = threading.Event()

    def beat() -> None:
        while not done.is_set():
            try:
                call("sendChatAction", {"chat_id": chat_id, "action": "typing"})
            except RuntimeError:
                return  # the reply itself will report any real network trouble
            done.wait(TYPING_REFRESH)

    thread = threading.Thread(target=beat, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join(timeout=2)

def react_seen(chat_id: int, message_id: Optional[int]) -> None:
    """Put a small eye on the owner's message the moment it is picked up.

    Silent and instant: the owner sees the message arrived without a line of
    clutter in the chat. A failure is cosmetic and is swallowed.
    """
    if not message_id:
        return
    try:
        call("setMessageReaction", {"chat_id": chat_id, "message_id": message_id,
                                    "reaction": json.dumps([{"type": "emoji", "emoji": "\U0001F440"}])})
    except RuntimeError:
        pass


@contextlib.contextmanager
def slow_notice(chat_id: int, delay: float = SLOW_NOTICE_AFTER):
    """Tell the owner, once, if the work is taking longer than a quick answer.

    A quick answer arrives before the timer fires and nothing extra is sent.
    A long job (a video, a build) gets one short line after `delay` seconds,
    so the owner is never left wondering whether the message was lost.
    """
    done = threading.Event()

    def wait_then_tell() -> None:
        if not done.wait(delay):
            try:
                send(chat_id, "Ci sto lavorando, signore. È un lavoro lungo: ti scrivo appena ho finito.")
            except RuntimeError:
                pass

    thread = threading.Thread(target=wait_then_tell, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()


INBOX = VAULT / "Ideaverse" / "Inbox"
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # Telegram's own getFile ceiling.
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic"}


def download_attachment(file_id: str, suggested: str) -> Optional[Path]:
    """Pull one attachment into the vault's inbox and return where it landed.

    It goes to the inbox rather than a temp folder on purpose: a photo of a
    letter sent from a phone is usually something to deal with later, and a
    file the agent read once and threw away cannot be looked at again.
    """
    try:
        info = (call("getFile", {"file_id": file_id}).get("result") or {})
    except RuntimeError as exc:
        log(f"could not look up an attachment: {exc}")
        return None
    remote = info.get("file_path")
    if not remote:
        return None
    if int(info.get("file_size") or 0) > MAX_DOWNLOAD_BYTES:
        return None

    suffix = Path(remote).suffix or Path(suggested).suffix
    stem = Path(suggested).stem or "attachment"
    safe = "".join(c for c in stem if c.isalnum() or c in " -_")[:60].strip() or "attachment"
    dest = INBOX / f"{datetime.now():%Y-%m-%d %H%M} {safe}{suffix}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    n = 1
    while dest.exists():
        dest = dest.with_name(f"{dest.stem} ({n}){dest.suffix}")
        n += 1

    # The token is in this URL, so nothing about it may reach a log or an error.
    url = f"{API}/file/bot{token()}/{remote}"
    try:
        with urllib.request.urlopen(url, timeout=120) as resp:
            dest.write_bytes(resp.read())
    except (urllib.error.URLError, OSError):
        log(f"could not download {dest.name}")
        return None
    log(f"saved {dest.relative_to(VAULT)}")
    return dest


AUDIO_SUFFIXES = {".oga", ".ogg", ".opus", ".m4a", ".mp3", ".wav", ".mp4", ".webm"}
def transcribe(audio: Path) -> Optional[str]:
    """Turn a voice note into text, entirely on this machine (see voice.py).

    Runs locally rather than through an API on purpose: a voice note is often
    dictated somewhere private. Missing tools are not an error, they mean the
    owner has not set this up and should be told so.
    """
    return _voice.transcribe(audio)


_POLISHER: Optional[_voice.Polisher] = None


def polisher(spec: Optional[Dict[str, Any]]) -> Optional[_voice.Polisher]:
    """The warm rewriter for voice notes, when the agent is Claude."""
    global _POLISHER
    if not spec or spec.get("name") != "claude":
        return None
    if _POLISHER is None or _POLISHER.binary != spec["binary"]:
        _POLISHER = _voice.Polisher(spec["binary"])
    return _POLISHER


def polish_transcription(spoken: str, spec: Optional[Dict[str, Any]]) -> str:
    """Raw speech-to-text rewritten by the small Claude model with the owner's
    dictation rules, before the agent reads it. Any failure returns the raw text."""
    p = polisher(spec)
    return p.polish(spoken) if p else spoken


def attachment_of(message: Dict[str, Any]) -> tuple[Optional[str], str]:
    """The file id and a name for whatever is attached, if anything is."""
    if message.get("photo"):
        # Telegram sends the same photo at several sizes; the last is the largest.
        return message["photo"][-1].get("file_id"), "photo.jpg"
    for kind in ("document", "video", "audio", "voice", "video_note"):
        item = message.get(kind)
        if item:
            return item.get("file_id"), item.get("file_name") or f"{kind}"
    return None, ""


def load_offset() -> int:
    try:
        return int(json.loads(STATE_FILE.read_text(encoding="utf-8")).get("offset", 0))
    except (OSError, ValueError, AttributeError):
        return 0


def _update_state(change) -> None:
    """Read, change, write. Every writer must go through this.

    An earlier version had save_offset write `{"offset": n}` wholesale, which
    deleted the open conversation on every incoming message: the thread was
    stored correctly at the end of one message and destroyed at the start of the
    next, so the phone appeared to have no memory at all while the code that
    kept it was working perfectly.
    """
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            state = {}
    except (OSError, ValueError):
        state = {}
    change(state)
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
    except OSError:
        pass


def save_offset(offset: int) -> None:
    _update_state(lambda s: s.__setitem__("offset", offset))


INSTALL_HINT = {
    "claude": "npm install -g @anthropic-ai/claude-code",
    "codex": "npm install -g @openai/codex",
}


def _write_config(update) -> None:
    path = VAULT / "vault.config.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        data = {}
    update(data)
    path.write_text(json.dumps(dict(sorted(data.items())), indent=2) + "\n",
                    encoding="utf-8")


def set_remote_model(agent: str, model: str) -> None:
    """Remember the model per agent, so each keeps its own choice."""
    def apply(data):
        data.setdefault("remote_models", {})[agent] = model
    _write_config(apply)


def one_message_model(spec: Dict[str, Any], text: str) -> str:
    """A model for this message only, when the message names one.

    `telegram_model_words` in vault.config.json maps a word to a model, e.g.
    {"opus": "claude-opus-5-5"}: a message containing that word as a whole word
    ("do this with Opus") runs on that model, and the next message is back on
    the usual one. The thread carries on, since Claude Code can resume a
    conversation on a different model. Claude only.
    """
    if spec.get("name") != "claude":
        return ""
    words = _paths.vault_config().get("telegram_model_words") or {}
    if not isinstance(words, dict):
        return ""
    for word, model in words.items():
        if word and model and re.search(rf"(?<!\w){re.escape(str(word))}(?!\w)", text, re.IGNORECASE):
            return str(model) if str(model) != spec.get("model") else ""
    return ""


def set_remote_effort(agent: str, effort: str) -> None:
    """Remember how hard the agent thinks, so it survives a restart."""
    def apply(data):
        data.setdefault("remote_effort", {})[agent] = effort
    _write_config(apply)


def set_remote_agent(name: str) -> None:
    """Remember the choice, so a switch from the phone survives a restart."""
    path = VAULT / "vault.config.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        data = {}
    data["remote_agent"] = name
    path.write_text(json.dumps(dict(sorted(data.items())), indent=2) + "\n",
                    encoding="utf-8")


def agent_spec(name: Optional[str] = None) -> Dict[str, Any]:
    """Which agent answers the phone, resolved to a runnable command.

    Raises SystemExit when it cannot be resolved. That is right at startup and
    wrong mid-session, so the /agent command catches it and reports instead of
    letting a typo take the bridge down.
    """
    name = (name or str(_paths.vault_config().get("remote_agent")
                        or DEFAULT_AGENT)).lower()
    if name not in AGENTS:
        sys.exit(f"remote_agent is {name!r} in vault.config.json, but the only "
                 f"choices are: {', '.join(sorted(AGENTS))}.")
    spec = dict(AGENTS[name], name=name)
    configured = _paths.vault_config().get("remote_models") or {}
    spec["model"] = str(configured.get(name) or DEFAULT_MODELS.get(name) or "").strip()
    # How hard Claude thinks, from `remote_effort` in vault.config.json, e.g.
    # {"claude": "high"}. Unset means the CLI's own default.
    effort = str((_paths.vault_config().get("remote_effort") or {}).get(name) or "").strip().lower()
    spec["effort"] = effort if name == "claude" and effort in CLAUDE_EFFORTS else ""
    for candidate in spec["candidates"]:
        try:
            r = subprocess.run([candidate, "--version"], capture_output=True,
                               text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode == 0:
            log(f"agent: {name} on {spec['model'] or 'its default model'}, "
                f"{r.stdout.strip()}")
            spec["binary"] = candidate
            return spec
    sys.exit(f"The {name} CLI is not installed. Install it with:\n"
             f"    {INSTALL_HINT[name]}\n"
             f"then sign in once by running `{name}` before starting this.")


def load_session(agent: str) -> Optional[str]:
    """The open conversation for this agent, if it is still fresh enough."""
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    entry = (state.get("sessions") or {}).get(agent)
    if not entry:
        return None
    now = time.time()
    if now - float(entry.get("at", 0)) > idle_reset():
        return None  # gone stale; the next message starts clean
    if now - float(entry.get("started", entry.get("at", 0))) > max_age():
        return None  # too old, however lively; start clean before it grows further
    return entry.get("id")


def save_session(agent: str, session_id: Optional[str]) -> None:
    def change(state):
        sessions = state.setdefault("sessions", {})
        if session_id:
            now = time.time()
            previous = sessions.get(agent) or {}
            started = previous.get("started", now) if previous.get("id") == session_id else now
            sessions[agent] = {"id": session_id, "at": now, "started": started}
        else:
            sessions.pop(agent, None)
    _update_state(change)


def build_command(spec: Dict[str, Any], resume: Optional[str],
                  reply_file: Optional[Path]) -> tuple[List[str], Optional[str]]:
    """The full command, plus the session id if we are the one choosing it.

    The two agents differ in who owns the identifier. Claude accepts one we
    invent. Codex mints its own and reports it, so for Codex this returns None
    and the id is read out of the output afterwards.
    """
    limits = list(spec["args"])
    if full_access():
        limits = list(CLAUDE_FULL_ARGS if spec["name"] == "claude" else CODEX_FULL_ARGS)
    model = ([spec["model_flag"], spec["model"]] if spec.get("model") else [])
    if spec.get("effort"):
        model += ["--effort", spec["effort"]]
    if spec["name"] == "claude":
        if resume:
            return ["--print", "--resume", resume, *model, *limits], resume
        fresh = str(uuid.uuid4())
        return ["--print", "--session-id", fresh, *model, *limits], fresh
    # codex. `exec` and `exec resume` do not take the same flags, and resume
    # wants its options before the session id.
    tail = ["--json", *(["--output-last-message", str(reply_file)] if reply_file else [])]
    if resume:
        resume_limits = CODEX_FULL_ARGS if full_access() else spec["resume_args"]
        return ["exec", "resume", *resume_limits, *model, *tail, resume, "-"], None
    return ["exec", *limits, *model, *tail, "-"], None


def thread_id_from(stream: str) -> Optional[str]:
    """Codex announces its thread on the first line of JSONL output."""
    for line in stream.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        found = event.get("thread_id") or event.get("session_id")
        if found:
            return str(found)
    return None


# Il lavoro in corso, se c'è. Mentre Claude lavora il bot continua ad ascoltare
# Telegram: un messaggio che arriva in quel momento entra subito nella stessa
# conversazione (Claude lo legge al primo passo utile) invece di aspettare in
# coda la fine. `busy` dice a handle() di consegnarlo invece di avviare un
# secondo lavoro.
LIVE: Dict[str, Any] = {"proc": None, "busy": False, "closing": False,
                        "abort": False, "last_inject": 0.0}
DEFERRED: List[Dict[str, Any]] = []   # arrivati mentre il lavoro si stava chiudendo
# Messaggi consegnati al lavoro in corso ma non ancora letti dall'agente:
# (testo consegnato, chat, id del messaggio). L'occhio si mette solo quando
# l'agente li restituisce davvero come letti (vedi run_claude_live).
UNREAD: List[tuple] = []


def inject(text: str) -> bool:
    """Passa un messaggio al lavoro in corso. False se non è più possibile."""
    proc = LIVE.get("proc")
    if not proc or LIVE["closing"] or proc.poll() is not None:
        return False
    try:
        proc.stdin.write(json.dumps({"type": "user", "message": {
            "role": "user", "content": text}}) + "\n")
        proc.stdin.flush()
    except (OSError, ValueError):
        return False
    LIVE["last_inject"] = time.time()
    return True


def listen_while_working(spec: Dict[str, Any]) -> None:
    """Una sbirciata a Telegram mentre l'agente lavora (qualche secondo al massimo)."""
    try:
        resp = call("getUpdates", {"offset": load_offset(), "timeout": 3,
                                   "allowed_updates": json.dumps(["message"])},
                    timeout=15)
    except RuntimeError:
        time.sleep(3)
        return
    for update in resp.get("result") or []:
        save_offset(max(load_offset(), update.get("update_id", 0) + 1))
        message = update.get("message")
        if not message:
            continue
        try:
            handle(spec, message, False)
        except (Stop, Reload):
            raise
        except Exception as exc:
            log(f"error handling a message while working: {type(exc).__name__}: {exc}")


CURRENT_CHAT: Dict[str, Any] = {"id": None}
STEP_LINES = 14        # Quante righe restano visibili nel messaggio dei passi.
STEP_MIN_GAP = 3.0     # Secondi minimi fra una modifica e l'altra (limite di Telegram).


def steps_enabled() -> bool:
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return bool(state.get("steps", True))
    except (OSError, ValueError, AttributeError):
        return True


def describe_step(block: Dict[str, Any]) -> str:
    """Una riga per uno strumento usato dall'agente, come la mostra il terminale."""
    name = str(block.get("name") or "?")
    inp = block.get("input") or {}
    detail = ""
    if name == "Bash":
        detail = str(inp.get("description") or inp.get("command") or "")
    elif name in ("Read", "Edit", "Write", "NotebookEdit"):
        detail = Path(str(inp.get("file_path") or "")).name
    elif name in ("Grep", "Glob"):
        detail = str(inp.get("pattern") or "")
    elif name in ("Agent", "Task"):
        detail = str(inp.get("description") or inp.get("subagent_type") or "")
    elif name == "WebSearch":
        detail = str(inp.get("query") or "")
    elif name == "WebFetch":
        detail = str(inp.get("url") or "")
    elif name == "Skill":
        detail = str(inp.get("skill") or "")
    detail = " ".join(detail.split())[:90]
    return f"{name}: {detail}" if detail else name


class StepFeed:
    """Un solo messaggio che si aggiorna mentre l'agente lavora.

    Chi usa Claude Code dal terminale vede ogni comando; da Telegram arrivava
    solo la risposta finale. Qui i passi finiscono in un messaggio modificato sul
    posto (senza suoneria), con il tempo trascorso, così si capisce se il lavoro
    va avanti o si è fermato. A lavoro finito viene cancellato."""

    def __init__(self, chat_id: Optional[int]) -> None:
        self.chat_id = chat_id
        self.lines: List[str] = []
        self.count = 0
        self.message_id: Optional[int] = None
        self.started = time.time()
        self.last_edit = 0.0
        self.dirty = False
        self.on = bool(chat_id) and steps_enabled()

    def add(self, line: str) -> None:
        if not self.on:
            return
        self.lines.append(line)
        self.dirty = True

    def add_step(self, line: str) -> None:
        self.count += 1
        self.add(line)

    def _text(self, final: bool) -> str:
        secs = int(time.time() - self.started)
        elapsed = f"{secs // 60}m{secs % 60:02d}s" if secs >= 60 else f"{secs}s"
        head = (f"Fatto in {elapsed}, {self.count} passi" if final
                else f"Al lavoro da {elapsed}, {self.count} passi")
        body = self.lines[-STEP_LINES:]
        more = "...\n" if len(self.lines) > STEP_LINES else ""
        return (head + "\n\n" + more + "\n".join(body))[:3900]

    def clear(self) -> None:
        """A lavoro finito il messaggio dei passi sparisce: resta solo la risposta."""
        if self.message_id is None:
            return
        try:
            call("deleteMessage", {"chat_id": self.chat_id, "message_id": self.message_id})
        except RuntimeError as exc:
            log(f"step feed: {exc}")
        self.message_id = None

    def flush(self, final: bool = False) -> None:
        if not self.on or not self.lines:
            return
        now = time.time()
        if not final and now - self.last_edit < STEP_MIN_GAP:
            return
        if not final and not self.dirty and now - self.last_edit < 15:
            return  # niente di nuovo: il tempo si aggiorna solo ogni 15 secondi
        self.last_edit = now
        self.dirty = False
        text = self._text(final)
        try:
            if self.message_id is None:
                resp = call("sendMessage", {"chat_id": self.chat_id, "text": text,
                                            "disable_notification": "true"})
                self.message_id = (resp.get("result") or {}).get("message_id")
            else:
                call("editMessageText", {"chat_id": self.chat_id,
                                         "message_id": self.message_id, "text": text})
        except RuntimeError as exc:
            log(f"step feed: {exc}")


def run_claude_live(spec: Dict[str, Any], binary: str, args: List[str],
                    payload: str, env: Dict[str, str]) -> Any:
    """Claude in modalità a flusso: il bot resta in ascolto finché lavora."""
    proc = subprocess.Popen(
        [binary, *args, "--input-format", "stream-json",
         "--output-format", "stream-json", "--verbose", "--replay-user-messages"],
        cwd=str(VAULT), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, env=env)
    events: "queue.Queue[Optional[str]]" = queue.Queue()
    errors: List[str] = []

    def read_out() -> None:
        for line in proc.stdout:
            events.put(line)
        events.put(None)

    def read_err() -> None:
        for line in proc.stderr:
            errors.append(line)

    threading.Thread(target=read_out, daemon=True).start()
    threading.Thread(target=read_err, daemon=True).start()
    LIVE.update(proc=proc, busy=True, closing=False, abort=False, last_inject=0.0)
    UNREAD.clear()
    text = ""
    is_error = False
    result_at = 0.0
    deadline = time.time() + AGENT_TIMEOUT
    ended = False
    feed = StepFeed(CURRENT_CHAT.get("id"))
    try:
        proc.stdin.write(json.dumps({"type": "user", "message": {
            "role": "user", "content": payload}}) + "\n")
        proc.stdin.flush()
        while not ended:
            while True:  # tutto quello che il lavoro ha scritto nel frattempo
                try:
                    line = events.get_nowait()
                except queue.Empty:
                    break
                if line is None:
                    ended = True
                    break
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("type") == "user" and event.get("isReplay"):
                    # L'agente ha preso in carico questo messaggio: adesso sì, l'occhio.
                    said = (event.get("message") or {}).get("content")
                    for item in list(UNREAD):
                        if item[0] == said:
                            UNREAD.remove(item)
                            react_seen(item[1], item[2])
                            break
                elif event.get("type") == "assistant":
                    result_at = 0.0  # è ripartito: un messaggio è entrato prima della fine
                    for block in (event.get("message") or {}).get("content") or []:
                        if not isinstance(block, dict):
                            continue
                        if block.get("type") == "tool_use":
                            feed.add_step(describe_step(block))
                        elif block.get("type") == "text" and str(block.get("text") or "").strip():
                            feed.add("> " + " ".join(str(block["text"]).split())[:140])
                elif event.get("type") == "result":
                    text = str(event.get("result") or text)
                    is_error = bool(event.get("is_error"))
                    result_at = time.time()
            feed.flush()
            if ended:
                break
            if LIVE["abort"]:
                proc.kill()
                return types.SimpleNamespace(returncode=0, stdout="Interrotto. Dimmi cosa fare adesso.",
                                             stderr="")
            if time.time() > deadline:
                proc.kill()
                raise subprocess.TimeoutExpired(binary, AGENT_TIMEOUT)
            if result_at and not LIVE["closing"]:
                # Un messaggio mandato proprio mentre finiva potrebbe non essere
                # stato letto: si aspetta qualche secondo prima di chiudere.
                grace = 6 if time.time() - LIVE["last_inject"] < 10 else 0
                if time.time() - result_at >= grace:
                    LIVE["closing"] = True
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
            listen_while_working(spec)
        proc.wait(timeout=30)
    finally:
        feed.clear()
        LIVE.update(proc=None, busy=False, closing=False, abort=False)
        UNREAD.clear()
        if proc.poll() is None:
            proc.kill()
    code = proc.returncode or 0
    if is_error and not text:
        code = code or 1
    return types.SimpleNamespace(returncode=code, stdout=text, stderr="".join(errors))


def ask_agent(spec: Dict[str, Any], prompt: str,
              image: Optional[Path] = None, live: bool = False) -> str:
    """Hand one message to the agent, in the vault, and return what it said."""
    lowered = prompt.lower()
    unrestricted = full_access()
    for bad in ([] if unrestricted else REFUSED):
        if bad in lowered:
            return (f"Non dal telefono. Questo chiede `{bad.strip()}`, che o non si "
                    "può annullare o esce dal vault, e non sei davanti a una tastiera "
                    "per accorgerti di un errore. Chiedimelo dal computer.")

    binary = spec["binary"]
    # Some agents print their whole event stream to stdout, so the final answer
    # has to be collected from a file instead of scraped out of the transcript.
    last_message: Optional[Path] = None
    if spec["answer"] == "last-message":
        last_message = Path(tempfile.mkstemp(prefix="aios-reply-", suffix=".txt")[1])

    resume = load_session(spec["name"])
    args, session_id = build_command(spec, resume, last_message)
    if image is not None and spec["name"] == "codex":
        args += ["-i", str(image)]  # Claude reads it from the path in the prompt.
    # Only the first message of a thread carries the channel instructions. On a
    # resumed one they are already in the conversation, and repeating them every
    # turn crowds out the thing actually being asked.
    preamble = PHONE_PREAMBLE
    if unrestricted:
        preamble = preamble.replace("The message:\n", FULL_ACCESS_NOTE + "\nThe message:\n")
    payload = prompt if resume else preamble + prompt
    env = dict(os.environ)
    if unrestricted:
        # IS_SANDBOX lets Claude Code skip permissions when it runs as root,
        # as it does inside a container. AIOS_FULL_ACCESS tells the vault's
        # destructive-command hook to stand aside.
        env.update(IS_SANDBOX="1", AIOS_FULL_ACCESS="1")

    try:
        # The message goes in on stdin, not as a trailing argument. Two reasons,
        # both found by smoke-testing this rather than reading the help text.
        # `--allowedTools` is variadic, so a prompt placed after it is swallowed
        # as another tool name and the agent exits saying it got no input. And
        # `--print` reads stdin when it is open, so an inherited stream becomes
        # part of the task: the first test had the agent answer a question about
        # the calling terminal's heredoc instead of the message. Feeding stdin
        # deliberately closes both holes.
        if live and spec["name"] == "claude":
            r = run_claude_live(spec, binary, args, payload, env)
        else:
            r = subprocess.run([binary, *args], cwd=str(VAULT), input=payload, env=env,
                               capture_output=True, text=True, timeout=AGENT_TIMEOUT)
    except subprocess.TimeoutExpired:
        return (f"Mi sono fermato: il lavoro andava avanti da più di {AGENT_TIMEOUT // 3600} ore "
                "senza finire. Quello che avevo fatto è salvato; scrivimi «continua» e riprendo da lì.")
    except OSError as exc:
        return f"Non sono riuscito ad avviare l'agente: {exc}"
    finally:
        if last_message and last_message.exists():
            answer = last_message.read_text(encoding="utf-8", errors="replace").strip()
            last_message.unlink(missing_ok=True)
        else:
            answer = ""

    out = answer or (r.stdout or "").strip()
    if r.returncode != 0 and not out:
        # A resume that fails leaves the thread poisoned, so drop it: the next
        # message starts a clean one rather than failing again forever.
        if resume:
            save_session(spec["name"], None)
            log(f"{spec['name']} could not resume {resume}; thread dropped")
            return ("Quella conversazione non si è riaperta, quindi ne ho iniziata una nuova. "
                    "Riscrivi e funzionerà, ma senza quello che ci eravamo detti prima.")
        return f"L'agente si è fermato con un errore.\n{(r.stderr or '').strip()[:1000]}"

    # Codex mints its own id and announces it, so it is read back here.
    save_session(spec["name"], session_id or thread_id_from(r.stdout or "") or resume)
    return out


def handle(spec: Optional[Dict[str, Any]], message: Dict[str, Any],
           pairing: bool) -> None:
    chat_id = (message.get("chat") or {}).get("id")
    user = message.get("from") or {}
    user_id = user.get("id")
    name = user.get("username") or user.get("first_name") or "unknown"
    text = (message.get("text") or "").strip()

    if pairing:
        log(f"PAIRING: message from {name}, id {user_id}. "
            f"Put this in vault.config.json under telegram_allowed_ids.")
        return

    permitted = allowed_ids()
    if not permitted:
        log("allowlist is empty, so nobody is allowed. Run with --pair first.")
        return
    if user_id not in permitted:
        # No reply. An unknown sender learns nothing, not even that this exists.
        log(f"REFUSED message from {name}, id {user_id}: {text[:80]!r}")
        return

    file_id, suggested = attachment_of(message)
    attachment: Optional[Path] = None
    if file_id:
        text = (message.get("caption") or "").strip()
        with typing(chat_id):
            attachment = download_attachment(file_id, suggested)
        if not attachment:
            send(chat_id, "Non si è scaricato. Quello che supera i 20 MB va messo "
                          "dal computer.")
            return
        if attachment.suffix.lower() in AUDIO_SUFFIXES:
            with typing(chat_id):
                spoken = transcribe(attachment)
            if not spoken:
                send(chat_id, f"Salvato nell'Inbox come {attachment.name}, ma non sono "
                              "riuscito a trascriverlo. O la trascrizione non è "
                              "attiva sul computer, o la registrazione era "
                              "muta. Vedi Telegram Remote.md.")
                return
            log(f"transcribed: {spoken[:150]}")
            raw = spoken
            with typing(chat_id):
                spoken = polish_transcription(spoken, spec)
            log(f"polished: {spoken[:150]}")
            # Echoed back because a wrong transcription otherwise looks like the
            # agent misunderstanding, and the owner cannot tell which happened.
            # `telegram_voice_echo: false` in vault.config.json turns it off, for an owner
            # who would rather not get a message about every voice note.
            if _paths.vault_config().get("telegram_voice_echo", True) is not False:
                send(chat_id, f"Ho sentito: {spoken}")
            text = f"{spoken}\n\n{text}".strip() if text else spoken
            if raw != spoken:
                # The rewrite is what the owner meant; the raw words stay beside it
                # so the agent can catch a rewrite that changed something.
                text += f"\n\n(Voice note. Raw transcription, for checking only: {raw})"
            attachment = None  # a voice note is a message, not a file to read
        else:
            text = (f"È appena arrivato un allegato, salvato in "
                    f"{attachment.relative_to(VAULT)}\nLeggilo, poi: "
                    f"{text or 'dimmi che cosa è e cosa devo farne.'}")

    if not text:
        send(chat_id, "Messaggio vuoto. Manda un testo, una foto o un file.")
        return
    first_word = text.split()[0] if text else ""
    if LIVE["busy"] and first_word != "/passi" and text not in ("/restart", "/reload", "/stop", "/quit",
                                      "/version", "/v", "/start", "/help"):
        # Sto già lavorando: il messaggio non parte come lavoro nuovo, entra in
        # quello in corso.
        if first_word == "/ferma":
            LIVE["abort"] = True
            return
        if first_word in ("/new", "/reset", "/clear", "/compact", "/model", "/effort", "/agent"):
            send(chat_id, "Sto lavorando: aspetta che finisca, oppure scrivi /ferma per interrompermi.")
            return
        body = text.partition(" ")[2].strip() if first_word == "/subito" else text
        if not body:
            send(chat_id, "Scrivi /subito seguito dal messaggio, oppure manda direttamente il messaggio: "
                          "lo leggo al primo passo utile.")
            return
        framed = ("Messaggio nuovo del proprietario, arrivato mentre lavoravi. Leggilo subito e, "
                  "se cambia qualcosa, cambia rotta; rispondi a tutto alla fine.\n\n" + body)
        if inject(framed):
            log(f"INJECTED from {name}: {body[:200]}")
            # Niente occhio adesso: il messaggio è solo consegnato. L'occhio
            # arriva quando l'agente lo legge davvero.
            UNREAD.append((framed, chat_id, message.get("message_id")))
        else:
            DEFERRED.append({"chat": message.get("chat"), "from": message.get("from"), "text": body})
        return
    if first_word == "/ferma":
        send(chat_id, "Non sto lavorando a niente in questo momento.")
        return
    if first_word == "/passi":
        arg = text.partition(" ")[2].strip().lower()
        if arg in ("on", "si", "sì", "acceso", "mostra"):
            _update_state(lambda st: st.__setitem__("steps", True))
        elif arg in ("off", "no", "spento", "nascondi"):
            _update_state(lambda st: st.__setitem__("steps", False))
        send(chat_id, "Passi del lavoro: " + ("visibili" if steps_enabled() else "nascosti")
             + ". Scrivi /passi on oppure /passi off per cambiare.")
        return
    if first_word == "/subito":
        text = text.partition(" ")[2].strip()
        if not text:
            send(chat_id, "Scrivi /subito seguito dal messaggio. Mentre lavoro lo leggo "
                          "al primo passo utile, senza aspettare che finisca.")
            return
    if attachment is None and text in ("/version", "/v"):
        send(chat_id, f"Motore {system_version()}, {spec['name']} con "
                      f"{spec.get('model') or 'il modello di default'}.\n\n"
                      "Se una correzione era stata annunciata e questa non è la "
                      "versione che la contiene, il computer non l'ha ancora presa.")
        return
    if attachment is None and text in ("/restart", "/reload"):
        send(chat_id, "Mi ricarico.")
        raise Reload
    if attachment is None and text in ("/stop", "/quit"):
        send(chat_id, "Mi fermo. Il terminale sul computer ora è chiuso.")
        raise Stop
    if attachment is None and text in ("/new", "/reset", "/clear"):
        if load_session(spec["name"]):
            save_session(spec["name"], None)
            send(chat_id, "Si riparte da zero. Ho dimenticato la conversazione di prima.")
        else:
            send(chat_id, "Si era già ripartiti da zero.")
        return
    if attachment is None and text.split()[0] == "/compact":
        if not load_session(spec["name"]):
            send(chat_id, "Non c'è ancora una conversazione da riassumere.")
            return
        with typing(chat_id):
            done = ask_agent(spec, text)
        send(chat_id, f"Fatto, signore. Ho riassunto la conversazione.\n\n{done}"[:600])
        return
    if attachment is None and text.split()[0] == "/model":
        choice = text.partition(" ")[2].strip()
        if not choice:
            send(chat_id, f"{spec['name']} usa {spec['model'] or 'il suo modello di default'}.\n\n"
                          f"Per cambiarlo scrivi /model <nome>, per esempio "
                          f"/model {DEFAULT_MODELS.get(spec['name'], 'sonnet')}\n"
                          "/model default torna a quello veloce.")
            return
        wanted = "" if choice.lower() in ("default", "reset") else choice
        previous = spec.get("model", "")
        spec["model"] = wanted or DEFAULT_MODELS.get(spec["name"], "")
        probe = ask_agent(spec, "Reply with exactly: ready")
        if "ready" not in probe.lower()[:200]:
            spec["model"] = previous
            send(chat_id, f"{choice} non ha risposto, quindi sono rimasto su "
                          f"{previous or 'quello di default'}.\n\n{probe[:300]}")
            return
        set_remote_model(spec["name"], spec["model"])
        # A thread belongs to the model that started it.
        save_session(spec["name"], None)
        log(f"model for {spec['name']} set to {spec['model']} from the phone")
        send(chat_id, f"{spec['name']} ora usa {spec['model']}. "
                      "Parto con una conversazione nuova, perché una conversazione "
                      "non può cambiare modello a metà.")
        return
    if attachment is None and text.split()[0] == "/effort":
        if spec["name"] != "claude":
            send(chat_id, f"L'impegno si cambia solo con claude, e ora ti risponde {spec['name']}.")
            return
        choice = text.partition(" ")[2].strip().lower()
        if choice not in CLAUDE_EFFORTS:
            options = json.dumps({
                "keyboard": [[f"/effort {e}" for e in CLAUDE_EFFORTS[:3]],
                             [f"/effort {e}" for e in CLAUDE_EFFORTS[3:]]],
                "resize_keyboard": True, "one_time_keyboard": True})
            send(chat_id, f"Impegno attuale: {spec.get('effort') or 'quello di default'}.\n"
                          "Scegli: low è veloce, max pensa di più e ci mette di più.",
                 markup=options)
            return
        spec["effort"] = choice
        set_remote_effort("claude", choice)
        log(f"effort for claude set to {choice} from the phone")
        send(chat_id, f"Impegno cambiato: ora è {choice}. Vale dal prossimo messaggio, "
                      "la conversazione continua.")
        return
    if attachment is None and text.split()[0] == "/agent":
        choice = text.partition(" ")[2].strip().lower()
        if not choice:
            send(chat_id, f"Ti risponde {spec['name']}.\n\n"
                          f"Per cambiare scrivi: /agent "
                          f"{' oppure /agent '.join(sorted(AGENTS))}")
            return
        if choice not in AGENTS:
            send(chat_id, f"Conosco solo {', '.join(sorted(AGENTS))}.")
            return
        if choice == spec["name"]:
            send(chat_id, f"Ti risponde già {choice}.")
            return
        try:
            fresh = agent_spec(choice)
        except SystemExit as exc:
            send(chat_id, f"Non posso passare a {choice}.\n\n{exc}")
            return
        set_remote_agent(choice)
        # Mutated rather than rebound: the polling loop holds this same dict.
        spec.clear()
        spec.update(fresh)
        log(f"agent switched to {choice} from the phone")
        carried = "riprendo da dove eravamo" if load_session(choice) else "parto da zero"
        send(chat_id, f"Ora ti risponde {choice} con "
                      f"{fresh.get('model') or 'il modello di default'}, {carried}. "
                      "Una conversazione appartiene a un solo agente e non si può "
                      "spostare. Resta così anche dopo un riavvio.")
        return
    if attachment is None and text in ("/start", "/help"):
        send(chat_id, "Questo è il tuo vault, con lo stesso agente che hai al "
                      "computer. Chiedigli quello che chiederesti lì.\n\n"
                      "Può leggere e scrivere le note, cercare sul web, leggere "
                      "posta e calendario, e salvare il suo lavoro.\n\n"
                      "Se mandi una foto o un file, finisce nell'Inbox e viene "
                      "letto. Aggiungi una didascalia per dire cosa farne. "
                      "I vocali vengono trascritti se la trascrizione è attiva.\n\n"
                      "Ricorda la conversazione, quindi puoi fare una domanda "
                      "di seguito senza ripetere tutto.\n\n"
                      f"Ti risponde {spec['name']} con "
                      f"{spec.get('model') or 'il modello di default'}.\n"
                      "/model cambia il modello, /effort cambia l'impegno.\n"
                      "/compact riassume la conversazione per liberare memoria.\n"
                      "/clear dimentica la conversazione e riparte da zero.\n"
                      "/restart ricarica dopo un aggiornamento, anche se lo fa da solo.\n"
                      "/stop chiude la sessione sul computer.")
        return
    if attachment is None and len(text) > MAX_PROMPT_CHARS:
        send(chat_id, f"Sono {len(text)} caratteri e il mio limite è "
                      f"{MAX_PROMPT_CHARS}. Mandalo a pezzi.")
        return

    log(f"IN  from {name}: {text[:200]}")
    once = one_message_model(spec, text)
    if once:
        log(f"this message only: {once}")
    react_seen(chat_id, message.get("message_id"))
    CURRENT_CHAT["id"] = chat_id
    with typing(chat_id), slow_notice(chat_id):
        image = attachment if (attachment and
                               attachment.suffix.lower() in IMAGE_SUFFIXES) else None
        reply = ask_agent(dict(spec, model=once) if once else spec, text,
                           image=image, live=True)
    if not reply.strip():
        # An empty agent result used to become an empty Telegram bubble. Silence
        # is clearer and lets the next owner message continue the thread normally.
        log(f"OUT to {name}: no reply")
        return
    log(f"OUT to {name}: {reply[:200]}")
    send(chat_id, reply)


def main() -> int:
    ap = argparse.ArgumentParser(description="Talk to this vault from Telegram.")
    ap.add_argument("--pair", action="store_true",
                    help="Print the ID of anyone who messages, and reply to nobody.")
    ap.add_argument("--once", action="store_true",
                    help="Handle whatever is waiting, then exit. For testing.")
    args = ap.parse_args()

    token()  # Fail now, loudly, rather than on the first message.
    spec = None if args.pair else agent_spec()

    if args.pair:
        log("PAIRING MODE. Message your bot from the phone you want to use.")
        log("Nothing is executed and nobody gets a reply. Ctrl-C when done.")
    else:
        permitted = allowed_ids()
        if not permitted:
            sys.exit("No telegram_allowed_ids in vault.config.json, so nobody is "
                     "allowed to talk to this vault. Run --pair first to find "
                     "your ID. This fails closed on purpose.")
        log(f"vault: {VAULT}")
        log(f"system: {system_version()}  ({SOURCE})")
        log(f"listening. {len(permitted)} allowed sender(s). Ctrl-C to stop.")
        publish_menu()
        _voice.set_logger(log)
        log(f"voice notes: {_voice.engine() or 'not set up'}")
        if polisher(spec):
            polisher(spec).warm()

    started_with = source_stamp()
    offset = load_offset()
    while True:
        offset = max(offset, load_offset())  # può essere avanzato mentre lavoravo
        try:
            resp = call("getUpdates",
                        {"offset": offset, "timeout": POLL_TIMEOUT,
                         "allowed_updates": json.dumps(["message"])},
                        timeout=POLL_TIMEOUT + 10)
        except RuntimeError as exc:
            log(f"{exc}. Retrying in 30s.")
            time.sleep(30)
            continue
        except Exception as exc:
            # Last line of defence. This process is meant to sit there for days,
            # so no single unexpected fault may end it: the failure the owner
            # sees is a phone that stopped answering with nobody watching. The
            # terminal still shows what happened, and the loop carries on.
            log(f"unexpected {type(exc).__name__}: {exc}. Retrying in 30s.")
            time.sleep(30)
            continue

        # Keeps the voice rewriter started and fresh between messages (cheap
        # when nothing changed), so a voice note never waits for it to boot.
        if spec and polisher(spec):
            polisher(spec).warm()
        updates = resp.get("result") or []
        if len(updates) > BACKLOG_CAP:
            log(f"{len(updates)} messages queued; handling the last {BACKLOG_CAP}.")
            for skipped in updates[:-BACKLOG_CAP]:
                offset = max(offset, skipped.get("update_id", 0) + 1)
            updates = updates[-BACKLOG_CAP:]

        for update in updates:
            offset = max(offset, update.get("update_id", 0) + 1)
            save_offset(offset)
            message = update.get("message")
            if not message:
                continue
            queue_now = [message]
            while queue_now:
                try:
                    handle(spec, queue_now.pop(0), args.pair)
                except Stop:
                    log("stopped by request.")
                    return 0
                except Reload:
                    reload_self()
                except Exception as exc:  # one bad message must not end the session
                    log(f"error handling a message: {type(exc).__name__}: {exc}")
                # Messaggi arrivati proprio mentre il lavoro finiva.
                queue_now.extend(DEFERRED)
                DEFERRED.clear()

        if not args.pair and source_stamp() != started_with:
            reload_self()

        if args.once:
            log("--once: nothing left waiting.")
            return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nstopped.")
        sys.exit(0)
