#!/usr/bin/env python3
"""Herdr Pocket protocol v1. One bounded JSON request over SSH stdin."""
import copy
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import shlex
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import stat as stat_module
from urllib.parse import quote as uri_quote, unquote as uri_unquote
from contextlib import closing

VERSION = "0.6.0"
LIMIT = 65536


# Keys the phone may press in an agent pane. "shift+tab" is Herdr's name for Back-Tab (ESC [ Z).
# The confirm panel's raw keys, plus Shift+Tab (mode) and Shift+← (Codex's own hint for opening a
# queued follow-up question: "shift+← to answer").
AGENT_KEYS = ("up", "down", "left", "right", "enter", "esc", "ctrl+c", "shift+tab", "shift+left")

# Any agent kind Herdr detects (claude, codex, opencode, gemini, pi, …) is listed, read, prompted,
# interrupted and closed the same generic way. Extras need an understood format:
#  · TRANSCRIPT_PROVIDERS: kinds whose own conversation files this bridge can read (history,
#    glance, sub-agents, modes). Extension point: a new kind needs transcript_roots(), its row
#    reader in history_page/glance_tail and resolve_agent_history evidence before it goes here.
#  · AGENT_PROCESS_NAMES: executable names of a kind when it is not the kind itself (process-tree
#    checks; interpreters such as node are looked through to the script name).
TRANSCRIPT_PROVIDERS = ("claude", "codex", "agy")
AGENT_PROCESS_NAMES = {"cursor": ("cursor-agent", "cursor"), "agy": ("agy", "antigravity"), "kiro": ("kiro-cli", "kiro"),
                       "qodercli": ("qodercli", "qoder"), "copilot": ("copilot", "github-copilot"), "kilo": ("kilo", "kilocode")}
SCRIPT_HOSTS = ("node", "bun", "deno", "python", "python3")
SHIFT_TAB_HINT = re.compile(r"(?i)shift\s*\+\s*tab|⇧\s*⇥|⇧tab")


def agent_names(kind):
    names = AGENT_PROCESS_NAMES.get(kind, (kind,)) if isinstance(kind, str) and kind else ()
    return {n for name in names for n in (name, name + ".exe")}


def is_agent_process(argv, kind):
    """The agent's own process: its executable, or a script host (node …/gemini) running it."""
    if not argv or not argv[0]: return False
    names = agent_names(kind)
    if Path(argv[0]).name in names: return True
    return Path(argv[0]).name in SCRIPT_HOSTS and len(argv) > 1 and Path(argv[1]).name in names


def agent_provider(agent):
    """The conversation provider behind a Herdr row. Herdr 0.8.2 lists a ch pane as agent "ch"
    with display_agent "claude"/"codex"; transcript history, sub-agents and remote reads are the
    displayed agent's, while the transport (prompts, keys) stays the pane's own kind."""
    kind = agent.get("agent")
    shown = agent.get("display_agent")
    return shown if kind == "ch" and shown in TRANSCRIPT_PROVIDERS else kind


class BridgeError(Exception):
    pass


class HerdrRejected(BridgeError):
    """Herdr answered with a structured error code instead of performing the request."""
    def __init__(self, code, message):
        super().__init__((code + ": " + message)[:2000])
        self.code, self.detail = code, message


# Herdr checks these before writing anything to the pane, so the input was not sent.
NOT_SENT = {
    "agent_blocked": "没发出去：Agent 正停在一个提问或授权框上，先处理它（看不清就点“用按键操作”看屏幕）",
    "agent_not_found": "没发出去：这个窗格里找不到这个 Agent 了，回到列表刷新一下",
    "agent_not_ready": "没发出去：Agent 还没准备好，等它空闲了再发",
    "pane_not_found": "没发出去：这个窗格已经不在了，回到列表刷新一下",
}
# A question or approval dialog Herdr still calls idle: typed text plus Enter would pick an option.
MENU_ON_SCREEN = "没发出去：它正停在一个提问或选择框上（电脑那边还显示它空闲），这时打字回车会直接选中选项。先回答它，或点“用按键操作”看屏幕"
# Codex holding typed messages above its composer (a question put aside): what is pasted joins that
# queue instead of the box, so Enter would only hand it to the queue. The person answers it with the
# key its own screen names ("shift+← to answer"); the phone's confirm panel offers that key.
QUEUED_ON_SCREEN = "没发出去：它把一个提问放在一边了（屏幕上是「Queued follow-up inputs · shift+← to answer」），这时打进去的字会排进它自己的队列、不会进输入框。先按 Shift+← 回答那个问题，再点继续"
# Text already in a Claude / Codex input box is replaced by the new message (box_send); these are the
# cases where that cannot be done safely. Nothing of the new message was submitted in any of them.
BOX_NOT_SENT = {
    "draft": "没发出去：它输入框里原来的字没能清干净，这条还没发。请在「终端」检查输入框，再点继续",
    "unclear": "没发出去：它的输入框里有字，可这台电脑上看不清它的屏幕颜色，没法确认清干净了。在「终端」里清一下再发",
    "pasting": "没发出去：它还在处理上一次粘贴（屏幕上是「Pasting…」），等它好了再发",
    "late": "没发出去：粘贴以后它一直显示「Pasting…」，字还没进输入框，所以没按回车（Claude 读剪贴板卡住时会这样）。之后再发会先清掉输入框",
    "missing": "没发出去：粘贴以后输入框里一直没出现这条，所以没按回车。之后再发会先清掉输入框",
    "other": "没发出去：粘贴以后输入框里的字和这条对不上，所以没按回车。之后再发会先清掉输入框",
    "gone": "没发出去：粘贴以后它的输入框不见了（可能弹出了提问或选择框），所以没按回车。在「终端」里看一眼",
    "enter": "没发出去：字进了它的输入框，可按了两次回车都没发出去。之后再发会先清掉输入框",
}


def herdr_error(raw):
    try: value = json.loads(raw).get("error")
    except (ValueError, AttributeError): return None
    if isinstance(value, dict) and isinstance(value.get("code"), str):
        return HerdrRejected(value["code"], str(value.get("message", "")))
    return None


HERDR_MISSING = "电脑上没找到 Herdr（这个 SSH 用户的 PATH 和 ~/.local/bin 里都没有）。装好 Herdr 再刷新。"


class HerdrMissing(BridgeError):
    """No herdr executable: every Herdr op fails with this, before anything runs."""


def call(args, timeout=20):
    binary = shutil.which("herdr") or str(Path.home() / ".local/bin/herdr")
    env = {k: v for k, v in os.environ.items() if not k.startswith("HERDR_")}
    try:
        result = subprocess.run([binary, *args], capture_output=True, text=True,
                                timeout=timeout, env=env)
    except subprocess.TimeoutExpired as exc:
        raise BridgeError("Herdr timeout; mutation outcome may be unknown. Do not resend blindly.") from exc
    except OSError as exc:
        # Not installed (or not executable): a clean refusal, nothing ran.
        raise HerdrMissing(HERDR_MISSING) from exc
    if result.returncode:
        raise herdr_error(result.stdout) or herdr_error(result.stderr) or BridgeError((result.stderr or result.stdout or "Herdr command failed")[:2000])
    # Herdr 0.8.x agent read emits plain text, while list/control emit JSON.
    command_args = args[2:] if args[:1] == ["--session"] else args
    if command_args[:2] in (["agent", "read"], ["pane", "read"]):
        return {"text": result.stdout}
    # Herdr 0.8.x pane input commands succeed silently: exit 0 and no output. Reading that as a
    # failure marked delivered messages "outcome unknown" (the text had already reached the pane).
    if command_args[:2] in (["pane", "run"], ["pane", "send-text"], ["pane", "send-keys"]) and not result.stdout.strip():
        return {"type": "ok"}
    try:
        data = json.loads(result.stdout)
    except ValueError as exc:
        raise BridgeError("Herdr returned non-JSON output; check CLI compatibility.") from exc
    if data.get("error"):
        raise herdr_error(result.stdout) or BridgeError(str(data["error"])[:2000])
    return data.get("result", data)


def identity(agent):
    # 绑定具体终端及 Agent 会话，避免面板换人后把消息发错。
    fields = {k: agent.get(k) for k in ("terminal_id", "agent", "agent_session")}
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def herdr_binary():
    found = shutil.which("herdr")
    if found: return found
    fallback = Path.home() / ".local/bin/herdr"
    return str(fallback) if fallback.is_file() and os.access(fallback, os.X_OK) else None


def doctor():
    """Read-only first-run check: is Herdr installed for this user, is any session running, and is
    tmux there (a computer without Herdr is used for its tmux sessions only)?"""
    import platform
    result = {"python": platform.python_version(), "herdr": herdr_binary() is not None, "running": None,
              "tmux": tmux_binary() is not None}
    if result["herdr"]:
        try: result["running"] = sum(1 for s in sessions() if s.get("running"))
        except BridgeError as exc: result["error"] = str(exc)[:300]
        # The default session's server: running / mismatch (another version) / stopped (herdrHealth).
        st = guard_module()["status"](herdr_binary(), 8)
        if st: result["server"] = {"state": ("mismatch" if st.get("compatible") is False else "running") if st.get("running") else "stopped",
                                   "version": st.get("version")}
    return result


def sessions():
    return call(["session", "list", "--json"]).get("sessions", [])


def select_session(request):
    name = request.get("session")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", name):
        raise BridgeError("Invalid session name")
    # --session can create a session: only invoke it after checking an existing live session.
    if not any(s.get("name") == name and s.get("running") for s in sessions()):
        raise BridgeError("Session is offline or no longer exists")
    return ["--session", name]


def agents(prefix, include_history=False, screens=False, links=None):
    """Herdr's agents with an identity digest. `screens`: also look at idle/done Claude / Codex
    screens for a dialog Herdr missed (mark_screen_menus); a state folder there keeps its notes.
    `links` (a LinkStore): remembered history links per pane run (settle_history)."""
    found = call(prefix + ["agent", "list"]).get("agents", [])
    result = [dict(a, identity=identity(a)) for a in found]
    if screens is not False: mark_screen_menus(prefix, result, screens if isinstance(screens, Path) else None)
    if not include_history: return result
    global _remote_deadline
    _remote_deadline = time.monotonic() + 25
    _remote_results.clear()
    live = [a for a in result if agent_provider(a) in TRANSCRIPT_PROVIDERS]
    probes = probe_panes(live, prefix)
    prefetch_remote([(probes[a["pane_id"]]["route"], agent_provider(a)) for a in live if probes[a["pane_id"]]["route"]])
    catalog = transcript_catalog() if live else []
    codex_index = (codex_thread_names(), codex_loaded_threads()) if any(agent_provider(a) == "codex" for a in live) else None
    for agent in live:
        probe = probes[agent["pane_id"]]
        ref = with_record(resolve_agent_history(agent, prefix, catalog, codex_index, probe), catalog)
        agent["history_ref"] = settle_history(agent, prefix, ref, probe, links, catalog)
        # A ch pane: the command that attaches it again (`create` with `resume`, kind ch).
        ch = probe.get("ch_resume"); route = history_route(probe)
        if ch and route and Path(route["workspace"]).name == ch["session"]: agent["ch_resume"] = ch
        # The ch session id, as ch's approval queue names it: the open chat shows its own requests.
        session = ch_route_session(route)
        if session: agent["ch_session"] = session
    return result


def probe_panes(live, prefix):
    """probe_pane for each agent. Each one waits for its own Herdr call, so with many agents they
    run side by side."""
    if len(live) < 2: return {a["pane_id"]: probe_pane(a, prefix, agent_provider(a)) for a in live}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(8, len(live))) as pool:
        return dict(zip([a["pane_id"] for a in live], pool.map(lambda a: probe_pane(a, prefix, agent_provider(a)), live)))


def ch_route_session(route):
    """ch keeps each session in a workspace folder named by its id."""
    name = Path(route["workspace"]).name if route and isinstance(route.get("workspace"), str) else ""
    return name if CH_APPROVAL_ID.fullmatch(name) else None


# ─── Remembered history links ────────────────────────────────────────────────
# Per pane run (Herdr session + pane + terminal + agent kind, checked against the run mark of
# probe_pane), ~/.local/state/herdr-pocket/links-v1.json keeps
#   auto:   the last conversation the evidence confirmed, shown again (marked `stale`) while the
#           evidence cannot be read for a moment (network drop, ch reconnecting, Herdr busy);
#   manual: the person's own pick (`link`), which stands until the agent process changes or
#           strong evidence (native-process / title / open-file) names the conversation.
# Only record metadata (ids, title, cwd) is stored, never conversation content.
LINKS_MAX = 300
LINK_DAYS = 60
LINK_KEY = re.compile(r"[a-f0-9]{32}")
STRONG_SOURCES = ("native-process", "title", "open-file")


def link_key(prefix, agent):
    fields = [prefix[1] if len(prefix) > 1 else "default", agent.get("pane_id"), agent.get("terminal_id"), agent.get("agent")]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()[:32]


class LinkStore:
    def __init__(self, path=None):
        self.path, self.items, self.changed = path, None, {}

    def read(self):
        if not self.path: return {}
        try:
            if self.path.is_symlink(): return {}
            value = json.loads(self.path.read_text()).get("links")
        except (OSError, ValueError, AttributeError): return {}
        return {k: v for k, v in value.items() if LINK_KEY.fullmatch(str(k)) and isinstance(v, dict)} if isinstance(value, dict) else {}

    def get(self, key):
        if self.items is None: self.items = self.read()
        return self.items.get(key)

    def put(self, key, value):
        self.get(key)
        if value is None: self.items.pop(key, None)
        else: self.items[key] = value
        self.changed[key] = value

    def save(self):
        """Merge this request's changes into the file under a lock (several bridge requests run at once)."""
        if not self.path or not self.changed: return
        import fcntl
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.path.with_name(".links.lock"), os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                items = self.read()
                for key, value in self.changed.items():
                    if value is None: items.pop(key, None)
                    else: items[key] = value
                now = time.time()
                fresh = sorted(((k, v) for k, v in items.items() if now - float(v.get("at") or 0) < LINK_DAYS * 86400),
                               key=lambda kv: float(kv[1].get("at") or 0), reverse=True)[:LINKS_MAX]
                temp = self.path.with_name("." + os.urandom(6).hex() + ".part")
                with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out: json.dump({"v": 1, "links": dict(fresh)}, out)
                os.replace(temp, self.path)
            self.changed.clear()
        except (OSError, ValueError, TypeError):
            try: temp.unlink()
            except (OSError, UnboundLocalError): pass


def links_for(state_dir):
    return LinkStore(state_dir / "links-v1.json" if isinstance(state_dir, Path) else None)


def link_record(record, agent, prefix, probe):
    """A remembered record as it applies now: a remote one only on the same route, with the
    pane's current context; None when it no longer fits."""
    if not isinstance(record, dict) or not isinstance(record.get("id"), str) or record.get("provider") != agent.get("agent"): return None
    route = history_route(probe)
    if record["id"].startswith("remote:"):
        if not route or not record["id"].startswith("remote:" + route["key"] + ":"): return None
        return dict(record, remote=remote_context(agent, prefix))
    return None if route else record


def linked_ref(record, source, **extra):
    ref = {"status": "matched", "source": source, "record_id": record["id"], "thread": record.get("thread"), "record": record}
    if record.get("remote"): ref["remote"] = record["remote"]
    return dict(ref, **extra)


def settle_history(agent, prefix, ref, probe, links, catalog=None):
    """Apply the remembered links to a fresh resolution (see LinkStore). Never invents a link:
    `auto` only stands in while the evidence is unreadable, `manual` only where the evidence
    names nothing better."""
    if links is None: return ref
    key = link_key(prefix, agent)
    entry = links.get(key)
    run = probe.get("run")
    if entry and run and entry.get("run") and entry["run"] != run:
        links.put(key, None); entry = None   # another agent process: what was linked is not this one
    entry = dict(entry or {})
    status, source = ref.get("status"), ref.get("source")
    if status == "matched" and ref.get("record") and source not in ("manual",) and not ref.get("stale"):
        auto = {"record": ref["record"], "source": source}
        # Written when the conversation (or the run) changes, not on every new line in it.
        last = entry.get("auto") or {}
        changed = (last.get("record") or {}).get("id") != ref["record"]["id"] or last.get("source") != source or bool(run and entry.get("run") != run)
        if source in STRONG_SOURCES and entry.get("manual"): entry.pop("manual"); changed = True
        if changed: links.put(key, dict(entry, auto=auto, run=run or entry.get("run"), pane=agent.get("pane_id"), at=time.time()))
        if source in STRONG_SOURCES or not entry.get("manual"): return ref
    manual = link_record((entry.get("manual") or {}).get("record"), agent, prefix, probe)
    if manual and catalog and not manual.get("remote") and all(x["id"] != manual["id"] for x in catalog): manual = None
    if manual:
        return linked_ref(manual, "manual", auto_status=status, **({"reason": ref["reason"]} if ref.get("reason") else {}))
    if ref.get("transient"):
        last = entry.get("auto") or {}
        record = link_record(last.get("record"), agent, prefix, probe)
        if record: return linked_ref(record, last.get("source") or "native-process", stale=True, transient=True, reason=ref.get("reason") or "")
    return ref


def panes(prefix, details=False):
    """Ordinary panes (no agent Herdr recognises) of every workspace. `details` (the 会话 list asks
    with `agents` / `status` + `panes: true`) adds each pane's tab label and what runs in front:
    `foreground` (the process name only, never its arguments) and `kind` (pane_kind)."""
    found = []
    workspaces = call(prefix + ["workspace", "list"]).get("workspaces", [])
    tabs = {}
    if details:
        try: tabs = {t.get("tab_id"): t for t in call(prefix + ["tab", "list"]).get("tabs", []) if isinstance(t, dict)}
        except BridgeError: tabs = {}
    for workspace in workspaces:
        for pane in call(prefix + ["pane", "list", "--workspace", workspace["workspace_id"]]).get("panes", []):
            if pane.get("agent") or not pane.get("terminal_id"): continue
            entry = dict(pane, identity=identity(pane), workspace_label=workspace.get("label", ""))
            tab = tabs.get(pane.get("tab_id"))
            if tab and isinstance(tab.get("label"), str): entry["tab_label"] = tab["label"][:80]
            found.append(entry)
    if details and found:
        def look(pane):
            try: return call(prefix + ["pane", "process-info", "--pane", pane["pane_id"]]).get("process_info", {})
            except (BridgeError, OSError, ValueError): return None
        if len(found) > 1:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(8, len(found))) as pool: infos = list(pool.map(look, found))
        else: infos = [look(found[0])]
        for pane, info in zip(found, infos):
            kind = pane_kind(info)
            if kind: pane.update(kind)
    return found


# What runs in front of an ordinary pane, for the 会话 list: `shell` (its prompt), `run` (a command),
# `ssh` (ssh / mosh to elsewhere), `tmux` (a tmux client), `ch` (ch's relay or SSH attach whose agent
# Herdr does not list right now, e.g. while it reconnects) or `herdr` (a Herdr client in a pane).
PANE_SHELLS = {"bash", "zsh", "sh", "fish", "dash", "ksh", "tcsh", "csh", "login", "nu", "xonsh", "elvish"}


def pane_kind(info):
    procs = (info or {}).get("foreground_processes") if isinstance(info, dict) else None
    if not isinstance(procs, list) or not procs: return None
    names = []
    kind = None
    for proc in procs[:8]:
        if not isinstance(proc, dict): continue
        argv = [x for x in proc.get("argv") or [] if isinstance(x, str)]
        name = Path(argv[0]).name if argv else str(proc.get("name") or "")
        name = name.lstrip("-")
        if not name: continue
        names.append(name)
        if ch_relay_route(argv) or ch_ssh_route(argv) or name in ("ch", "ch.route") or \
                (name in SCRIPT_HOSTS and len(argv) > 1 and Path(argv[1]).name in ("ch", "ch.route")): kind = "ch"
        elif name == "herdr" and kind != "ch": kind = "herdr"
    if not names: return None
    first = names[0]
    if not kind:
        kind = "shell" if all(n in PANE_SHELLS for n in names) else "tmux" if first == "tmux" else \
            "ssh" if first in ("ssh", "mosh", "mosh-client") else "run"
    # Only the process name: arguments can hold anything (tokens, paths); the title already says what the shell shows.
    shown = next((n for n in names if n not in PANE_SHELLS), first)
    return {"kind": kind, "foreground": shown[:40]}


def relay_pane(agent, prefix):
    """A ch pane: the agent runs on another computer behind a local relay, so the pane's foreground
    process is the relay, not the agent. Herdr's agent commands refuse such a pane (agent_not_ready:
    "no longer the pane foreground process") although it lists the agent; input has to go to the
    pane itself. Decided before anything is written, from the process tree only."""
    if not agent.get("agent"): return False
    # Probe as the displayed agent, never "ch": the ch executable itself would look like the pane's
    # native agent and make a relay pane look local (which broke its input fallback).
    probe = probe_pane(agent, prefix, agent_provider(agent))
    return bool(probe["ok"] and probe["route"] and not probe.get("native"))


def read_screen(prefix, agent, lines, ansi=False):
    """The agent's screen. A blocked full-screen agent (a ch pane's remote Claude, for one) cannot have
    its history scrolled back, and Herdr says so (agent_not_idle): the visible screen holds the menu
    anyway. A ch pane that Herdr's agent commands refuse is read at the pane level.

    `ansi` asks for the colored visible screen (Herdr 0.8.2 `--format ansi` returns the visible rows
    only, whatever the source), through the same fallbacks."""
    target = agent["pane_id"]
    def read(kind, source):
        args = prefix + [kind, "read", target, "--source", source]
        if source != "visible": args += ["--lines", str(lines)]
        return call(args + ["--format", "ansi"] if ansi else args)
    first = "visible" if ansi else "recent-unwrapped"
    try: return read("agent", first)
    except HerdrRejected as exc:
        if exc.code == "agent_not_idle" and first != "visible": return read("agent", "visible")
        if exc.code == "agent_not_ready" and relay_pane(agent, prefix):
            try: return read("pane", first)
            except HerdrRejected:
                if first == "visible": raise
                return read("pane", "visible")
        raise


# Colored screens for the phone: only SGR (colors and text styles) survives; every other escape,
# OSC title, cursor move and control character is dropped so nothing but styling reaches the UI.
SGR = re.compile(r"\x1b\[[0-9;:]{0,80}m")
TERMINAL_JUNK = re.compile(
    r"(\x1b\[[0-9;:]{0,80}m)"                         # 1: SGR, kept
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"           # OSC (titles, hyperlinks)
    r"|\x1b[P^_X][^\x1b]*(?:\x1b\\)?"                 # DCS / PM / APC / SOS strings
    r"|\x1b\[[0-?]*[ -/]*[@-~]?"                     # any other CSI
    r"|\x1b[ -/]*[0-~]?"                              # two-byte escapes
    r"|[\x00-\x08\x0b-\x1f\x7f-\x9f]")              # other control characters (keeps \t \n)
ANSI_LIMIT = 200_000
SCROLL_LINES = 200


def clean_ansi(raw):
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    return TERMINAL_JUNK.sub(lambda m: m.group(1) or "", text)


def strip_sgr(text):
    return SGR.sub("", text)


def ansi_with_scrollback(text, screen):
    """The colored screen with the plain lines above it. Herdr colors only the visible rows; the
    plain read (`text`, unwrapped) has the history. The screen is found inside it by its characters
    with all whitespace ignored, so wrapped rows still match their unwrapped line, and the part of
    `text` before that point (down to a partly visible line's head) goes on top, uncolored."""
    rows = screen.split("\n")
    while rows and not strip_sgr(rows[-1]).strip(): rows.pop()
    visible = "".join("".join(strip_sgr(r).split()) for r in rows)
    lines = text.split("\n")
    if not visible: return "\n".join(rows)
    chars, where = [], []
    for i, line in enumerate(lines):
        for j, ch in enumerate(line):
            if not ch.isspace(): chars.append(ch); where.append((i, j))
    joined = "".join(chars)
    pos = joined.rfind(visible)
    if pos < 0: pos = joined.rfind(visible[:200])
    if pos < 0: return "\n".join(rows)
    i, j = where[pos]
    head = lines[:i] + ([lines[i][:j]] if lines[i][:j].strip() else [])
    while head and not head[0].strip(): head.pop(0)
    return "\n".join(head[-SCROLL_LINES:] + rows)


def colored_screen(prefix, agent, text):
    """`ansi` for a read that asked for color, or None when Herdr cannot give it (older Herdr, an
    oversized screen): the phone then shows the plain text."""
    try: raw = read_screen(prefix, agent, 0, ansi=True).get("text", "")
    except (BridgeError, HerdrRejected): return None
    screen = clean_ansi(raw)
    if not strip_sgr(screen).strip() or len(screen) > ANSI_LIMIT: return None
    merged = ansi_with_scrollback(text, screen)
    return merged if len(merged) <= ANSI_LIMIT else screen


def herdr_box(prefix, agent):
    """The input box of a Herdr Claude / Codex before a prompt (box_view, read-only), or None when it
    cannot be told (another kind of agent, an unreadable screen, no colours from this Herdr): the
    prompt then goes as before and Herdr's own state is what lets it through.

    `menu` instead of a box when the box is not on screen but a question / approval dialog is.
    Herdr can call such an agent idle or done: in a narrow pane the dialog's footer wraps ("Esc to"
    / "cancel", seen with Herdr 0.8.2 at 46 columns) and Herdr no longer recognises it. Typed text
    and Enter would then tick or pick an option instead of sending a message."""
    kind = agent.get("agent")
    if kind not in ("claude", "codex", "agy"): return None
    view = box_before(lambda: read_screen(prefix, agent, 0, ansi=True).get("text", ""), kind)
    # A blind view is normally dropped (text there cannot be told from the placeholder), but a
    # queued follow-up screen is certain from plain text and must refuse the prompt either way.
    if view and view.get("blind") and not view["menu"] and not view.get("queued"): return None
    return view


# ─── The agent's input box: replaced, then a checked submit ─────────────────
# Claude Code / Codex keep text in their own input box (an interrupted prompt comes back there, the
# person may have typed something on the computer). A message from the phone replaces it: the box
# is emptied and checked empty on screen first, never joined to the new text. The message then goes
# in as one bracketed paste, Enter waits until the box shows it, and the box is read again after
# Enter: it only counts as sent once the box has emptied.
#
# Why (seen live, Claude Code 2.1.268): a paste ending in a picture name that is not a local file
# (the ch route's "[图片 · ch-local fetch] ch-file://….png" line, before CH_IMAGE_NOTE; Claude checks
# every line) makes Claude
# read the clipboard first (`xclip … || wl-paste`); meanwhile it shows "Pasting…" under an empty box
# and drops any Enter. The text landed in the box afterwards, unsent, and stayed there. Herdr's
# `agent prompt` and the relay path both pressed Enter about 0.15 s after the paste. Other pastes
# can still take a moment (a long one, a local picture path Claude turns into "[Image #1]").
#
# Clearing: one round of BOX_CLEAR (end of line, delete to the line start, on the now empty line
# delete the line break after it, then the one before it) removes one line wherever the cursor is;
# chips such as "[Pasted text #1 +30 lines]" or "[Image #1]" go with their line. Checked live on
# Claude Code 2.1.268 and Codex 0.163 (Herdr pane send-keys and tmux send-keys), and that an empty
# box ignores all four. Never Esc (Claude: twice on an empty box opens rewind; Codex: arms "edit
# previous message"; both: interrupt a turn), Ctrl+C (interrupt, or exit on an empty box), Ctrl+D
# (exit), Up / Down (history) or Delete (Herdr has no such key).
BOX_CLEAR = ("ctrl+e", "ctrl+u", "ctrl+k", "backspace")
BOX_CLEAR_LINES = 40           # rounds of BOX_CLEAR sent at most before the box is read again
BOX_CLEAR_TRIES = 3
BOX_STEP = 0.25                # between screen reads
BOX_PASTING_WAIT = 3.0         # before a prompt: an earlier "Pasting…" still running
BOX_LAND_WAIT = 8.0            # after the paste: until the box shows it
BOX_SUBMIT_WAIT = 5.0          # after Enter: until the box is empty
BOX_SAME_READS = 3             # unchanged reads after Enter before it counts as not taken
CLAUDE_PASTING = re.compile(r"^\s*Pasting(?:…|\.\.\.)\s*$")
# What the agents draw in place of pasted content: Claude "[Pasted text #1 +30 lines]", "[Image #1]",
# Codex "[Pasted Content 1501 chars]", "[image …]".
BOX_CHIP = re.compile(r"\[(?:Pasted text #\d+(?: \+\d+ lines?)?|Image #\d+|Pasted Content \d+ chars|image[^\]\n]{0,120})\]")


def box_reads(seconds):
    return max(1, int(seconds / BOX_STEP + 0.5))


def box_view(raw, kind):
    """{box, menu, pasting} of a Claude / Codex screen: the text in its input box ("" when empty,
    None when the box is not on screen), the dialog parsed while there is no box, and whether Claude
    shows "Pasting…" (a paste it has not put into the box yet). Without colours an empty box's
    placeholder cannot be told from typed text: `blind` is then set. None for a non-text read."""
    if not isinstance(raw, str): return None
    plain, colored = screen_pair(raw)
    box = claude_draft(plain, colored) if kind == "claude" else agy_draft(plain, colored) if kind == "agy" else codex_draft(plain, colored)
    tail = [x for x in plain.split("\n") if x.strip()][-4:]
    view = {"box": box, "menu": parse_menu(plain, kind) if box is None else None,
            "pasting": kind == "claude" and any(CLAUDE_PASTING.match(x) for x in tail)}
    if kind == "codex" and codex_queued_inputs(plain.split("\n")): view["queued"] = True
    if "\x1b[" not in raw: view["blind"] = True
    return view


def box_before(read, kind):
    """The box before a prompt (read-only). While Claude still shows "Pasting…" from an earlier paste,
    wait up to BOX_PASTING_WAIT for it to land. None when the screen cannot be read."""
    view = None
    for i in range(box_reads(BOX_PASTING_WAIT)):
        if i: time.sleep(BOX_STEP)
        try: view = box_view(read(), kind)
        except (BridgeError, OSError, ValueError): return None
        if not view or not view["pasting"]: return view
    return view


def box_squash(text):
    return "".join(str(text or "").split())


def box_holds(box, text):
    """The box shows `text`: the same characters once whitespace (wrapping, indents) is ignored; or,
    where the agent drew chips for pasted content or pictures (it may also move a picture's chip and
    drop its path), every other character it shows appears in `text`, in order."""
    shown, want = box_squash(box), box_squash(text)
    if not shown: return False
    if shown == want: return True
    if not BOX_CHIP.search(box): return False
    rest = iter(want)
    return all(c in rest for c in box_squash(BOX_CHIP.sub(" ", box)))


def box_text(text):
    """The prompt as it is pasted: CRLF as LF, and no ESC (an ESC[201~ inside would end the paste early)."""
    return text.replace("\r\n", "\n").replace("\x1b", "")


class BoxIO:
    """One agent's input box: `read` returns its raw coloured screen; `keys` presses BOX_CLEAR keys,
    `paste` writes a bracketed paste (no Enter), `enter` presses Enter."""
    def __init__(self, kind, read, keys, paste, enter):
        self.kind, self.read, self.keys, self.paste, self.enter = kind, read, keys, paste, enter

    def look(self):
        try: view = box_view(self.read(), self.kind)
        except (BridgeError, OSError, ValueError): return None
        return None if not view or view.get("blind") else view


class BoxNotSent(BridgeError):
    """Nothing of this message was submitted (Enter was never pressed, or the box still holds it)."""
    def __init__(self, code):
        super().__init__(BOX_NOT_SENT[code])
        self.code = code


def box_clear(io, view):
    """Empty the box (BOX_CLEAR rounds); True only once a fresh read shows it empty."""
    for _ in range(BOX_CLEAR_TRIES):
        io.keys(list(BOX_CLEAR) * min(BOX_CLEAR_LINES, view["box"].count("\n") + 2))
        for _ in range(box_reads(1.5)):
            time.sleep(BOX_STEP)
            view = io.look()
            if not view or view["box"] is None: return False
            if view["box"] == "": return True
            if view["pasting"]: continue
    return False


def box_landed(io, text):
    """After the paste: ("ours", view) once two reads in a row show the box holding it. Otherwise
    "unreadable" (screen read failed), "gone" (no box any more), "other" (something else, steady),
    "late" (still "Pasting…" or empty at the end) or "missing" (empty, no "Pasting…")."""
    last, view, pasting = None, None, False
    for i in range(box_reads(BOX_LAND_WAIT)):
        if i: time.sleep(BOX_STEP)
        view = io.look()
        if view is None: return "unreadable", None
        box = view["box"]
        if box is None: return "gone", view
        pasting = view["pasting"]
        if pasting or not box: last = None; continue
        holds = box_holds(box, text)
        # Typed text may show up a few characters at a time: a beginning of it is still arriving.
        if not holds and box_squash(text).startswith(box_squash(box)): last = None; continue
        if box == last: return ("ours" if holds else "other"), view
        last = box
    if last is not None: return "other", view
    return ("late" if pasting else "missing"), view


def box_taken(io, before):
    """After Enter: "sent" once the box is empty; "unsent" when it still shows exactly what it showed
    before Enter after one more Enter (the agent never took it: submitting empties the box);
    "unknown" when the screen cannot tell (unreadable, no box, other text). Returns (state, retried)."""
    retried, same = False, 0
    for _ in range(box_reads(BOX_SUBMIT_WAIT)):
        time.sleep(BOX_STEP)
        view = io.look()
        if view is None or view["box"] is None: return "unknown", retried
        if view["box"] == "" and not view["pasting"]: return "sent", retried
        if view["pasting"]: same = 0; continue
        if box_squash(view["box"]) != box_squash(before): return "unknown", retried
        same += 1
        if same < BOX_SAME_READS: continue
        if retried: return "unsent", retried
        # Exactly our text, unchanged: Enter was dropped. One more, never a second paste.
        io.enter(); retried, same = True, 0
    return ("unsent" if retried and same else "unknown"), retried


def box_send(io, text, view):
    """Replace whatever is in the agent's input box with `text` and submit it (after the receipt).
    `view` is the box as read just before (box_view, with colours). Returns {verified, replaced
    [, retried]}: verified False when the screen could not confirm it left the box (it may well
    have gone; never resent). Raises BoxNotSent when nothing of it can have been submitted (Enter
    not pressed, or the box still holds it); any other failure after the first write leaves the
    outcome unknown."""
    replaced = False
    if view["box"]:
        if not box_clear(io, view): raise BoxNotSent("draft")
        replaced = True
    text = box_text(text)
    io.paste(text)
    state, seen = box_landed(io, text)
    if state == "unreadable":
        # The screen stopped answering: as before this check existed, Enter after a short pause.
        time.sleep(0.3); io.enter()
        return {"verified": False, "replaced": replaced}
    if state != "ours": raise BoxNotSent(state)
    io.enter()
    taken, retried = box_taken(io, seen["box"])
    if taken == "unsent": raise BoxNotSent("enter")
    result = {"verified": taken == "sent", "replaced": replaced}
    if retried: result["retried"] = True
    return result


def herdr_box_io(prefix, agent):
    """Pane-level Herdr input for the box: the same for a local agent and a ch relay pane (whose
    foreground is the relay, so Herdr's agent commands refuse it)."""
    pane = agent["pane_id"]
    return BoxIO(agent["agent"],
                 lambda: call(prefix + ["pane", "read", pane, "--source", "visible", "--format", "ansi"]).get("text", ""),
                 lambda names: call(prefix + ["pane", "send-keys", pane, *names]),
                 lambda text: call(prefix + ["pane", "send-text", pane, "\x1b[200~" + text + "\x1b[201~"]),
                 lambda: call(prefix + ["pane", "send-keys", pane, "enter"]))


def box_attempt(io, text, view):
    """box_send with its failures sorted for the receipt: (result, None) when it went (or may have
    gone), (stored refusal, BridgeError) when nothing was submitted. Raises when the outcome is
    unknown (a write failed once Enter may have been pressed)."""
    pressed = []
    enter = io.enter
    def press():
        pressed.append(True)
        enter()
    io.enter = press
    try: return box_send(io, text, view), None
    except BoxNotSent as exc:
        return {"sent": False, "rejected": exc.code}, exc
    except BridgeError as exc:
        # Before the first Enter nothing can have been submitted: the paste is bracketed, so its
        # line breaks stay text. A refusal or a broken write there means "not sent".
        if pressed: raise
        message = NOT_SENT.get(getattr(exc, "code", None)) or "没发出去：往它的输入框里写字时出错了（%s），没按回车" % str(exc)[:200]
        return {"sent": False, "rejected": getattr(exc, "code", None) or "write"}, BridgeError(message)
    finally:
        io.enter = enter


def screen_input(raw, kind):
    """{box, menu[, queued]} of a Claude / Codex visible screen: the text in its input box ("" when
    empty, None when the box is not on screen) and, only while the box is not there, the dialog
    parsed instead. `queued`: Codex's composer is there but holds its own queue (a put-aside question)."""
    plain, colored = screen_pair(raw)
    box = claude_draft(plain, colored) if kind == "claude" else agy_draft(plain, colored) if kind == "agy" else codex_draft(plain, colored)
    view = {"box": box, "menu": parse_menu(plain, kind) if box is None else None}
    if kind == "codex" and codex_queued_inputs(plain.split("\n")): view["queued"] = True
    return view


def screen_dialog(menu, kind):
    """A dialog that waits for the person: an approval (Claude permission or folder trust, Codex
    approval, Antigravity permission), the answer review, a Claude / Antigravity question
    (AskUserQuestion / ask_question: tabs, a text row, a "Chat about this" row or checkboxes), or
    a picker drawn in place of the input box (menu.picker).

    Pickers count whoever opened them. Codex 0.163 puts up "Approaching rate limits / Switch to …?"
    on its own after a turn and Herdr calls the agent done; a /model the person opened looks the
    same on screen (no title, footer or row tells them apart). Either way the input box is gone, a
    message cannot go in, and the phone's queue has to wait: the answer card is the way out."""
    if not menu: return False
    if menu["kind"] in ("approval", "review") or menu.get("picker"): return True
    return kind in ("claude", "agy") and menu["kind"] == "question" and bool(
        menu["tabs"] or menu["multi"] or any(o["input"] or o["chat"] for o in menu["options"]))


SCREEN_SETTLE = 3.0
SCREEN_MEMO = "screens-v1.json"


def mark_screen_menus(prefix, found, state_dir):
    """Herdr can call a Claude / Codex / Antigravity idle or done while a question or approval dialog is up: in a
    narrow pane the dialog's footer wraps and Herdr 0.8.2 no longer recognises it. Such an agent is
    reported "blocked" (with `screen: "menu"`, or "queued" for Codex's own held queue, and Herdr's
    own `herdr_status`), so the phone shows the answer card, holds queued messages and can answer it
    through the usual checked path.

    Only idle/done Claude / Codex / Antigravity agents are read (their visible screen, one read each). One whose
    input box was on screen at least SCREEN_SETTLE seconds after Herdr's last state change for it
    is not read again until Herdr's state changes (a dialog only comes up after the agent worked);
    that note lives in the state folder. A failed read changes nothing."""
    want = [a for a in found if agent_provider(a) in ("claude", "codex", "agy") and a.get("agent_status") in ("idle", "done")
            and isinstance(a.get("terminal_id"), str)]
    path = state_dir / SCREEN_MEMO if state_dir else None
    memo = {}
    if path:
        try:
            memo = json.loads(path.read_text())
            if not isinstance(memo, dict): memo = {}
        except (OSError, ValueError): memo = {}
    before = json.dumps(memo, sort_keys=True)
    now = time.time()
    todo = []
    for agent in want:
        mark = [agent.get("state_change_seq"), agent.get("agent_status")]
        entry = memo.get(agent["terminal_id"])
        if not isinstance(entry, dict) or entry.get("mark") != mark:
            entry = memo[agent["terminal_id"]] = {"mark": mark, "since": now}
        if isinstance(entry.get("box"), (int, float)) and entry["box"] - entry.get("since", now) >= SCREEN_SETTLE: continue
        todo.append((agent, entry))
    def look(agent):
        try: raw = read_screen(prefix, agent, 0, ansi=True).get("text", "")
        except (BridgeError, OSError, ValueError): return None
        return screen_input(raw, agent_provider(agent)) if isinstance(raw, str) and raw.strip() else None
    if len(todo) > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(8, len(todo))) as pool: seen = list(pool.map(lambda t: look(t[0]), todo))
    else: seen = [look(t[0]) for t in todo]
    for (agent, entry), result in zip(todo, seen):
        if not result: continue
        if result.get("queued"):
            # Codex's composer is on screen but takes typed text into its own queue: a dialog in
            # effect. Nothing settles here; every poll looks again until the queue is gone.
            entry.pop("box", None)
            agent.update(herdr_status=agent["agent_status"], agent_status="blocked", screen="queued")
        elif result["box"] is not None: entry["box"] = now
        else:
            entry.pop("box", None)
            if screen_dialog(result["menu"], agent_provider(agent)):
                agent.update(herdr_status=agent["agent_status"], agent_status="blocked", screen="menu")
                if result["menu"].get("picker"): agent["picker"] = True
    # Forget terminals that are gone (the list is the whole session's).
    live = {a.get("terminal_id") for a in found}
    memo = {k: v for k, v in memo.items() if k in live}
    if path and json.dumps(memo, sort_keys=True) != before:
        try:
            state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".%d.tmp" % os.getpid())
            tmp.write_text(json.dumps(memo)); os.replace(tmp, path)
        except OSError: pass
    return found


def screen_memo_forget(state_dir, terminal_id):
    """Drop the "box settled" note for a terminal, so the next status reads its screen again: after
    a prompt or key went in (a "/model" opens a picker and Herdr's state stays idle; seen live with
    Codex 0.163), and when a prompt found a dialog where the box used to be (a picker the person
    opened on the computer). One more screen read; it settles again once the box is back."""
    if not state_dir or not isinstance(terminal_id, str): return
    path = state_dir / SCREEN_MEMO
    try:
        memo = json.loads(path.read_text())
        if not isinstance(memo, dict) or not isinstance(memo.get(terminal_id), dict) or "box" not in memo[terminal_id]: return
        memo[terminal_id].pop("box", None)
        tmp = path.with_name(path.name + ".%d.tmp" % os.getpid())
        tmp.write_text(json.dumps(memo)); os.replace(tmp, path)
    except (OSError, ValueError): pass


def relay_prompt(prefix, pane_id, text):
    """Type a prompt into a relay pane. One line: `pane run` (text, then Enter). Several lines go in
    as one bracketed paste, so the agent's input box keeps the line breaks, then Enter submits."""
    if "\n" not in text and "\r" not in text: return call(prefix + ["pane", "run", pane_id, text])
    call(prefix + ["pane", "send-text", pane_id, "\x1b[200~" + box_text(text) + "\x1b[201~"])
    time.sleep(0.3)
    return call(prefix + ["pane", "send-keys", pane_id, "enter"])


def mutate(request, prefix, agent, state_dir):
    op = request["op"]
    req_id = request.get("id", "")
    if not isinstance(req_id, str) or not re.fullmatch(r"[a-f0-9-]{36}", req_id):
        raise BridgeError("Mutation requires a UUID request id")
    digest = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
    # A Claude blocked on a foreground sub-agent reads "working" in Herdr, but its input box takes a
    # message (Claude queues it for after the current turn). Only then is the box read while working.
    waiting_kid = False
    if op == "prompt" and agent.get("agent_status") == "working" and agent_provider(agent) == "claude":
        path = claude_agent_transcript(agent)
        waiting_kid = bool(path and claude_waiting_on_kid(path))
    # The input box is read before the receipts database is locked (a screen read may take a while);
    # it only refuses below, after a request already handled has answered from its receipt.
    view = herdr_box(prefix, agent) if op in ("prompt", "exitAgent") and (
        agent.get("agent_status") in ("idle", "done") or waiting_kid) else None
    menu_up = bool(view and view["box"] is None and view["menu"])
    # Codex's composer is on screen but takes typed text into its own queue (a put-aside question).
    queued_up = bool(view and view.get("queued"))
    # The box is on screen (with colours): it is replaced and the submit is checked (box_send).
    boxed = bool(view and isinstance(view["box"], str))
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(state_dir / "receipts.sqlite", timeout=5)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS receipts (id TEXT PRIMARY KEY, digest TEXT, result TEXT)")
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT digest, result FROM receipts WHERE id=?", (req_id,)).fetchone()
        if previous:
            db.rollback()
            if previous[0] != digest:
                raise BridgeError("Request id reused with different content")
            if previous[1] is None:
                raise BridgeError("Previous command outcome is unknown; inspect the agent before proceeding")
            return json.loads(previous[1])
        text = request.get("text")
        key = request.get("key")
        if op == "prompt":
            if agent.get("screen") == "queued": raise BridgeError(QUEUED_ON_SCREEN)
            if agent.get("screen") == "menu": raise BridgeError(MENU_ON_SCREEN)
            # A parent waiting on a sub-agent is the one exception to "only idle/done takes a
            # prompt"; its visible input box is required (no dialog, nothing unreadable).
            if agent.get("agent_status") not in ("idle", "done") and not (waiting_kid and boxed):
                raise BridgeError("Agent is busy or waiting for confirmation; refresh and inspect it first")
            images = request.get("images")
            files = request.get("files")
            if not isinstance(text, str) or (not text.strip() and not images and not files) or len(text.encode()) > 15000 or "\x00" in text:
                raise BridgeError("Prompt must contain 1–15000 UTF-8 bytes without NUL")
            # Before the receipt: a refusal here sent nothing.
            if menu_up or queued_up:
                screen_memo_forget(state_dir, agent.get("terminal_id"))
                raise BridgeError(QUEUED_ON_SCREEN if queued_up and not menu_up else MENU_ON_SCREEN)
            if boxed and view["pasting"]: raise BridgeError(BOX_NOT_SENT["pasting"])
            if images is not None or files is not None:
                # Checked and (for ch routes) shared before the receipt: a failure here sent nothing.
                text = compose_prompt(text, (prompt_images(images, request, prefix, agent) if images is not None else [])
                                      + (prompt_files(files, request, prefix, agent) if files is not None else []))
            args = ["agent", "prompt", agent["pane_id"], text]
        elif op == "key":
            if key not in AGENT_KEYS:
                raise BridgeError("Unsupported key")
            if key == "shift+tab":
                # Shift+Tab switches the agent's own mode. On a permission dialog Claude takes it as
                # "yes, and don't ask again", so it is only sent while no question or approval waits.
                if not agent.get("agent"):
                    raise BridgeError("没发出去：这个窗格里没有 Agent")
                if agent.get("agent_status") not in ("idle", "done", "working"):
                    raise BridgeError("没发出去：Agent 正等你确认，这时按 Shift+Tab 可能直接批准；先处理完再切换")
                # Other agents: only when their own screen offers Shift+Tab (a footer hint); what it
                # does there is theirs to say, so it is never sent blind.
                if agent["agent"] not in ("claude", "codex", "agy") and not shift_tab_offered(read_screen(prefix, agent, 40).get("text", "")):
                    raise BridgeError("没发出去：这个 Agent 的画面上没提到 Shift+Tab，不确定它会做什么")
            args = ["agent", "send-keys", agent["pane_id"], key]
        elif op == "exitAgent":
            # The command is chosen here from the agent kind; the phone sends none.
            if set(request) - CLOSE_KEYS: raise BridgeError("没发出去：请求里有不认识的字段")
            command = EXIT_COMMANDS.get(agent.get("agent"))
            if not command: raise BridgeError("没发出去：不认识这个 Agent，没法让它自己退出")
            if agent.get("agent_status") not in ("idle", "done") or menu_up or queued_up:
                raise BridgeError("没发出去：Agent 还在干活或在等确认，先中断它再结束")
            args = ["agent", "prompt", agent["pane_id"], command]
        elif op == "answer":
            if agent.get("agent_status") != "blocked":
                raise BridgeError("Agent is not waiting on a menu; refresh and inspect it first")
            validate_answer(request)
            args = None
        elif op in ("paneRun", "paneText", "paneKey"):
            if agent.get("agent"):
                raise BridgeError("Pane now contains an Agent; reload before sending input")
            if op == "paneKey":
                if not term_key(key): raise BridgeError("Unsupported key")
                keyed = herdr_key_args(key)
                if keyed is None: raise BridgeError(TERM_KEY_REFUSED)
                args = ["pane", keyed[0], agent["pane_id"], keyed[1]]
            else:
                if not isinstance(text, str) or not text or len(text.encode()) > 16000 or "\x00" in text:
                    raise BridgeError("Terminal input must contain 1–16000 UTF-8 bytes without NUL")
                args = ["pane", "run" if op == "paneRun" else "send-text", agent["pane_id"], text]
        else:
            raise BridgeError("Unsupported mutation")
        # 在写入终端之前持久化请求；中断后相同 ID 也不能再次执行。
        db.execute("INSERT INTO receipts VALUES (?, ?, NULL)", (req_id, digest))
        db.commit()
        if boxed and op == "prompt":
            # Pane-level input, the same for a local agent and a ch relay pane.
            value, refusal = box_attempt(herdr_box_io(prefix, agent), args[-1], view)
            if refusal:
                db.execute("UPDATE receipts SET result=? WHERE id=?", (json.dumps(value), req_id))
                db.commit()
                raise refusal
            result = dict({"sent": True, "receipt": req_id, "result": {"type": "ok"}}, **value)
            if request.get("images") is not None or request.get("files") is not None: result["text"] = text
            db.execute("UPDATE receipts SET result=? WHERE id=?", (json.dumps(result), req_id))
            db.commit()
            # What was typed may open a picker without a Herdr state change ("/model"): look again.
            screen_memo_forget(state_dir, agent.get("terminal_id"))
            return result
        if boxed and op == "exitAgent" and view["box"]:
            # /exit (/quit) joined to a draft would go out as one message: the box is emptied first.
            try: cleared = box_clear(herdr_box_io(prefix, agent), view)
            except HerdrRejected as exc:
                if exc.code not in NOT_SENT: raise
                cleared = False
            if not cleared:
                db.execute("UPDATE receipts SET result=? WHERE id=?", (json.dumps({"sent": False, "rejected": "draft"}), req_id))
                db.commit()
                raise BridgeError(BOX_NOT_SENT["draft"])
        try:
            try: value = answer_question(request, herdr_answer_io(prefix, agent)) if op == "answer" else call(prefix + args)
            except HerdrRejected as exc:
                # Herdr refused before writing anything. A ch pane (see relay_pane) takes the same
                # input at the pane level instead: still the one and only write for this receipt.
                if not (exc.code == "agent_not_ready" and op in ("prompt", "key", "answer", "exitAgent")
                        and relay_pane(agent, prefix)): raise
                if op == "answer": value = answer_question(request, herdr_answer_io(prefix, dict(agent, relay=True)))
                elif op == "key": value = call(prefix + ["pane", "send-keys", agent["pane_id"], key])
                else: value = relay_prompt(prefix, agent["pane_id"], args[-1])
        except HerdrRejected as exc:
            if exc.code not in NOT_SENT: raise
            # Rejected before any input reached the pane: record why, and say it can be resent.
            db.execute("UPDATE receipts SET result=? WHERE id=?", (json.dumps({"sent": False, "rejected": exc.code}), req_id))
            db.commit()
            raise BridgeError(NOT_SENT[exc.code]) from exc
        result = {"sent": True, "receipt": req_id, "result": value}
        if op in ("prompt", "key"): screen_memo_forget(state_dir, agent.get("terminal_id"))
        if op == "exitAgent": result["command"] = args[-1]
        if op == "prompt" and (request.get("images") is not None or request.get("files") is not None): result["text"] = text
        db.execute("UPDATE receipts SET result=? WHERE id=?", (json.dumps(result), req_id))
        db.commit()
        return result
    finally:
        db.close()


# Read-only, allow-listed transcript adapters. Never reads provider credentials.
def transcript_roots():
    return [("codex", Path.home() / ".codex/sessions"), ("claude", Path.home() / ".claude/projects"),
            ("agy", Path.home() / ".gemini/antigravity-cli/brain")]



def process_snapshot(pid):
    """Only process identity, argv and FD links; never environment or file contents."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0: return None
    root = Path("/proc") / str(pid)
    try:
        before = (root / "stat").read_text().rsplit(") ", 1)[1].split()[19]
        argv = (root / "cmdline").read_bytes()[:65536].decode(errors="replace").split("\0")
        children = [int(x) for x in (root / "task" / str(pid) / "children").read_text().split()]
        paths, active_threads, agy_threads = [], [], []
        for fd in list((root / "fd").iterdir())[:256]:
            try:
                target = fd.readlink()
                if target.suffix == ".jsonl": paths.append(target)
                # Claude keeps its current native session task directory open.
                # Read the FD link only; never open task files or process environ.
                if (len(target.parts) >= 6 and target.parts[:3] == ("/", "tmp", "claude-"+str(os.getuid()))
                        and target.name == "tasks" and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", target.parent.name)):
                    active_threads.append(target.parent.name)
                # Antigravity CLI keeps its active conversation's presence lock open.
                if (target.suffix == ".lock" and target.parent.name == "presence"
                        and target.parent.parent.name == "antigravity-cli"
                        and re.fullmatch(UUID_RE, target.stem)):
                    agy_threads.append(target.stem)
            except OSError: pass
        after = (root / "stat").read_text().rsplit(") ", 1)[1].split()[19]
        return {"argv": argv, "children": children, "paths": paths, "cwd": str((root / "cwd").readlink()), "start": before,
                "active_threads": active_threads, "agy_threads": agy_threads} if before == after else None
    except (OSError, ValueError, IndexError): return None


def explicit_session_ids(argv, provider):
    """Accept native CLI session switches, not UUIDs from arbitrary commands/prompts."""
    if provider not in TRANSCRIPT_PROVIDERS or not is_agent_process(argv, provider): return set()
    switches = {"resume"} if provider == "codex" else {"--conversation"} if provider == "agy" else {"--resume", "-r", "--session-id"}
    ids = set()
    for i, arg in enumerate(argv):
        value = argv[i + 1] if arg in switches and i + 1 < len(argv) else ""
        if provider == "claude" and arg.startswith(("--resume=", "--session-id=")): value = arg.split("=", 1)[1]
        if provider == "agy" and arg.startswith("--conversation="): value = arg.split("=", 1)[1]
        if re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", value): ids.add(value)
    return ids


UUID_RE = r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}"


def codex_thread_names():
    """Thread id -> latest user-visible name; names only, never conversation content."""
    names, path = {}, Path.home() / ".codex/session_index.jsonl"
    try:
        with path.open("rb") as stream:
            stream.seek(max(0, path.stat().st_size - 4_000_000))
            for line in stream:
                try: row = json.loads(line)
                except (ValueError, UnicodeError): continue
                if isinstance(row, dict) and isinstance(row.get("id"), str) and isinstance(row.get("thread_name"), str):
                    names[row["id"]] = row["thread_name"].strip()
    except OSError: pass
    return names


def codex_loaded_threads():
    """Threads the Codex app-server currently has open (lock file names only)."""
    try: return {x.stem for x in (Path.home() / ".codex/thread-writer-locks").glob("*.lock") if re.fullmatch(UUID_RE, x.stem)}
    except OSError: return set()


def codex_title_threads(agent, candidates, names, loaded):
    """Codex TUI titles are "<thread name> | <cwd name>"; match only unique, open, root threads."""
    title = (agent.get("terminal_title_stripped") or agent.get("terminal_title") or "").strip()
    if not title: return set()
    base = Path(agent.get("foreground_cwd") or agent.get("cwd") or "").name
    roots = {x["thread"] for x in candidates if not x.get("parent")}
    hits = {t for t, name in names.items() if name and t in roots and title in (name + " | " + base, name)}
    open_hits = hits & loaded
    return open_hits or (hits if len(hits) == 1 else set())


def run_mark(pid, snapshot):
    """Which process run this is: pid plus its start time (a reused pid has another start)."""
    return "%d:%s" % (pid, snapshot["start"]) if snapshot and snapshot.get("start") else None


def probe_pane(agent, prefix, provider):
    """Walk the pane's process tree once; read argv, cwd and FD link names only.

    `route` is a live ch SSH attach (the only route input may go through); `relay_route` is the
    route ch's relay names in its own argv, which stays while the relay reconnects (no ssh child
    for a few seconds after a network drop). `run` marks the process the agent runs as (the
    native agent, or the ch relay / ssh attach): a remembered history link is kept while it stays."""
    found = {"ids": set(), "paths": set(), "active": set(), "route": None, "relay_route": None, "cwd": "", "remote": False,
             "ok": False, "run": None}
    try: info = call(prefix + ["pane", "process-info", "--pane", agent["pane_id"]]).get("process_info", {})
    except BridgeError: return found
    found["ok"] = True
    queue = [(p.get("pid"), p.get("argv", [])) for p in info.get("foreground_processes", [])]
    seen = set()
    while queue and len(seen) < 64:
        pid, initial_argv = queue.pop(0)
        if not isinstance(pid, int) or pid in seen: continue
        seen.add(pid)
        snapshot = process_snapshot(pid)
        argv = snapshot["argv"] if snapshot else initial_argv
        found["remote"] = found["remote"] or bool(argv and Path(argv[0]).name in ("ssh", "mosh", "mosh-client"))
        if not found["route"]:
            found["route"] = ch_ssh_route(argv)
            if found["route"] and not found["relay_route"]: found["run"] = run_mark(pid, snapshot)
        if not found["relay_route"]:
            found["relay_route"] = ch_relay_route(argv)
            # The relay outlives every reconnect: it is the run, not the ssh child of the moment.
            if found["relay_route"]: found["run"] = run_mark(pid, snapshot)
        found["ch_resume"] = found.get("ch_resume") or ch_resume_in_argv(argv)
        native = is_agent_process(argv, provider)
        found["native"] = found.get("native", False) or native
        if native:
            if not found["run"]: found["run"] = run_mark(pid, snapshot)
            found["ids"].update(explicit_session_ids(argv, provider))
            if snapshot:
                found["cwd"] = found["cwd"] or snapshot.get("cwd", "")
                found["paths"].update(snapshot["paths"])
                if provider == "claude": found["active"].update(snapshot.get("active_threads", []))
                elif provider == "agy": found["active"].update(snapshot.get("agy_threads", []))
            # A nested agent belongs to its parent, not to this pane.
            continue
        if snapshot: queue.extend((child, []) for child in snapshot["children"])
    return found


def history_route(probe):
    """The ch route whose computer holds this pane's history: the live attach, or the one the relay
    is reconnecting (then nothing can be read there for the moment, but it is still that computer)."""
    return probe.get("route") or probe.get("relay_route")


def reconnecting(route, context):
    return {"status": "remote_error", "transient": True, "remote": context, "reason": "ch 正在重新连接远端电脑"}


def matched(entry, source):
    return {"status": "matched", "record_id": entry["id"], "thread": entry["thread"], "source": source}


def resolve_agent_history(agent, prefix, catalog, codex_index=None, probe=None):
    """Strongest evidence first; a weaker source never overrides a stronger one."""
    provider = agent_provider(agent)
    candidates = [x for x in catalog if x["provider"] == provider]
    roots = {}
    for x in candidates:  # catalog is newest first; keep the newest rollout per thread
        if not x.get("parent"): roots.setdefault(x["thread"], x)
    probe = probe or probe_pane(agent, prefix, provider)
    value = (agent.get("agent_session") or {}).get("value")
    herdr = {x["thread"] for x in candidates if value and (x["thread"] == value or str(x["_path"]) == value)}
    title = codex_title_threads(agent, candidates, *(codex_index or ({}, set()))) if provider == "codex" else set()
    fds = {x["thread"] for x in candidates if x["_path"] in probe["paths"]}
    conflict = set()
    for source, threads in (("native-process", probe["active"]), ("title", title), ("open-file", fds),
                            ("herdr", herdr), ("process", probe["ids"])):
        if len(threads) == 1:
            thread = next(iter(threads))
            if thread in roots: return matched(roots[thread], source)
            if source == "native-process" and not history_route(probe):
                return {"status": "pending", "thread": thread, "source": source, "reason": "会话刚开始，历史文件还没写出"}
        elif len(threads) > 1:
            conflict = conflict or threads
            if source in ("native-process", "title"): break
    route = history_route(probe)
    if route:
        context = remote_context(agent, prefix)
        # The relay is between two SSH connections (network drop): say so, never guess locally.
        if not probe["route"]: return reconnecting(route, context)
        return remote_resolution(route, context)
    if not probe["ok"] and not conflict and not value:
        # Herdr did not answer the process lookup this time: nothing was decided, ask again.
        return {"status": "retry", "transient": True, "reason": "这次没读到窗格的进程信息"}
    cwd = probe["cwd"] or agent.get("foreground_cwd") or agent.get("cwd") or ""
    if conflict:
        status, pool = "ambiguous", [roots[t] for t in conflict if t in roots]
    else:
        status = "remote" if probe["remote"] else "missing" if value or probe["ids"] else "unavailable"
        pool = [x for x in roots.values() if cwd and x["cwd"] == cwd]
    reason = {"remote": "这个窗格通过 SSH 连到别的电脑，无法定位那边的历史",
              "ambiguous": "找到多段可能的会话，请选择正确的一段",
              "missing": "会话标识已知，但没找到对应的历史文件",
              "unavailable": "没有能唯一确认的会话标识，请从同目录的历史里选择" if pool else "没有能确认的会话标识"}[status]
    return {"status": status, "query": cwd, "candidates": [public_record(x) for x in pool][:12], "reason": reason}


def remote_context(agent, prefix):
    return {"session": prefix[1] if len(prefix) > 1 else "default", "target": agent["pane_id"],
            "identity": agent.get("identity", identity(agent)), "provider": agent_provider(agent)}


def ch_relay_route(argv):
    """ch's relay (a script host, the pane's foreground process) carries its SSH attach and
    reconnect commands as JSON argv items. Read as data only, never run: the route when every
    such command names the same one, else None."""
    if not argv or Path(argv[0]).name not in SCRIPT_HOSTS: return None
    keys, first = set(), None
    for item in argv[1:8]:
        if not isinstance(item, str) or not item.startswith("[") or len(item) > 8192: continue
        try: value = json.loads(item)
        except ValueError: continue
        if not isinstance(value, list) or not value or not all(isinstance(x, str) for x in value): continue
        route = ch_ssh_route(value)
        if route: keys.add(route["key"]); first = first or route
    return first if len(keys) == 1 else None


def ch_ssh_route(argv):
    """Extract only an existing live ch-cli SSH attach; never execute its command."""
    argv = [x for x in argv if x]
    if not argv or Path(argv[0]).name != "ssh": return None
    options, i = [], 1
    while i < len(argv) and argv[i].startswith("-"):
        arg = argv[i]
        if arg in ("-T", "-t", "-tt", "-N", "-n"): i += 1; continue
        if arg not in ("-p", "-i", "-S", "-l", "-J", "-o") or i+1 >= len(argv): return None
        value = argv[i+1]
        if arg != "-o" or value.split("=",1)[0].lower() in ("identitiesonly", "serveraliveinterval", "serveralivecountmax", "connectionattempts"):
            options.extend([arg,value])
        i += 2
    if len(argv) != i+2 or not argv[i] or argv[i].startswith("-"): return None
    try: command = shlex.split(argv[i+1])
    except ValueError: return None
    if command and command[0] == "exec": command = command[1:]
    if not command or Path(command[0]).name not in ("ch", "ch.route"): return None
    if len(command) == 3: command = [command[0], "--state", "~/.local/share/ch", *command[1:]]
    if len(command) != 5 or command[1] != "--state" or command[3] not in ("__native-attach", "__native-reconnect"): return None
    if not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}",command[4]): return None
    state = Path(command[2].replace("$HOME/", "~/", 1))
    if not state.parts or (not state.is_absolute() and state.parts[0] != "~") or ".." in state.parts: return None
    route = {"ssh":options+[argv[i]], "workspace":str(state / "workspaces" / command[4])}
    route["key"] = hashlib.sha256(json.dumps(route,sort_keys=True).encode()).hexdigest()[:24]
    return route


def ch_resume_in_argv(argv):
    """ch's relay (the pane's foreground process) carries the command that attaches the same ch
    session again as a JSON argv item: ["ch", "--host", <host>, "resume", <session uuid>]. Read as
    data only, never run here; {host, session} when exactly that shape, else None."""
    if not argv or Path(argv[0]).name not in SCRIPT_HOSTS: return None
    for item in argv[1:8]:
        if not isinstance(item, str) or not item.startswith("[") or len(item) > 4096: continue
        try: value = json.loads(item)
        except ValueError: continue
        if (isinstance(value, list) and len(value) == 5 and all(isinstance(x, str) for x in value)
                and Path(value[0]).name == "ch" and value[1] == "--host" and value[3] == "resume"
                and CH_HOST.fullmatch(value[2]) and RESUME_ID.fullmatch(value[4])):
            return {"host": value[2], "session": value[4]}
    return None


_remote_results = {}
_remote_deadline = None



def route_binding_metadata(workspace):
    """Select non-secret ch route locator fields; never select full config/info."""
    workspace = Path(workspace).expanduser()
    route_id = workspace.name
    if not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", route_id):
        raise BridgeError("Invalid route id")
    state = workspace.parent.parent.resolve()
    directory = state / "sessions" / route_id
    path = directory / "session.sqlite"
    if path.is_symlink() or not path.resolve().is_relative_to(state / "sessions"):
        raise BridgeError("Route metadata path is not allowed")
    fields = ("socket", "session", "pane", "pid", "start")
    expressions = ["json_extract(config, '$."+kind+"."+field+"')" for kind in ("native_route", "imported_tmux") for field in fields]
    try:
        with closing(sqlite3.connect("file:"+uri_quote(str(path))+"?mode=ro&immutable=1", uri=True, timeout=1)) as db:
            row = db.execute("SELECT "+", ".join(expressions)+" FROM session WHERE singleton=1").fetchone()
    except sqlite3.Error as exc: raise BridgeError("ch 路由定位元数据不可用") from exc
    if not row: raise BridgeError("ch 路由定位元数据缺失")
    native, imported = dict(zip(fields,row[:5])), dict(zip(fields,row[5:]))
    # ch's migration overlay contains route locators, not provider credentials.
    overlay = directory / "native-route.json"
    if overlay.exists():
        if overlay.is_symlink() or not overlay.resolve().is_relative_to(state / "sessions"):
            raise BridgeError("Route overlay path is not allowed")
        try:
            with overlay.open("rb") as stream: raw = stream.read(65537)
            if len(raw)>65536: raise ValueError()
            value=json.loads(raw).get("native_route")
            if isinstance(value,dict): native={key:value.get(key) for key in fields}
        except (OSError,ValueError,AttributeError) as exc: raise BridgeError("ch 路由定位覆盖文件异常") from exc
    binding = native if native.get("socket") else imported
    if not binding.get("socket") or not binding.get("session"): raise BridgeError("ch 路由没有原生 tmux 定位信息")
    return binding


def resume_path_in_argv(argv):
    """Claude started on a transcript file (`--resume <path>.jsonl`, what ch runs after moving a
    conversation over): that path, else None. A session id is not a path."""
    for i, arg in enumerate(argv):
        value = argv[i + 1] if arg in ("--resume", "-r") and i + 1 < len(argv) else arg.split("=", 1)[1] if arg.startswith("--resume=") else ""
        if value.startswith("/") and value.endswith(".jsonl") and len(value) < 4096: return value
    return None


def active_threads_in_pane(pid, provider, expected_pid=None, expected_start=None, extra=None):
    """The one native agent's live session id in this pane (None when it is not certain). `extra`
    (a dict) also gets `resume_path`: the transcript file that agent was started on, if any."""
    queue=[pid]; seen=set(); candidates=[]; verified=expected_pid is None; resumes=[]
    while queue and len(seen)<128:
        current=queue.pop(0)
        if current in seen: continue
        seen.add(current); snapshot=process_snapshot(current)
        if not snapshot: continue
        if current==expected_pid:
            if str(snapshot.get("start"))!=str(expected_start): raise BridgeError("导入的原生进程已更换")
            verified=True
        argv=snapshot["argv"]
        if is_agent_process(argv, provider):
            # Runtime directory / presence lock beats startup --resume/--conversation after in-app switch.
            ids=set(snapshot.get("active_threads",[])) if provider=="claude" else set(snapshot.get("agy_threads",[])) if provider=="agy" else set()
            if not ids: ids=explicit_session_ids(argv,provider)
            candidates.append(ids)
            resumes.append(resume_path_in_argv(argv) if provider=="claude" else None)
            # Nested agents belong to this parent, not the selected tmux pane.
            continue
        queue.extend(snapshot["children"])
    if not verified: raise BridgeError("导入的原生进程不再属于这个分屏")
    if extra is not None and len(resumes)==1 and resumes[0]: extra["resume_path"]=resumes[0]
    if len(candidates)!=1 or len(candidates[0])!=1: return None
    return next(iter(candidates[0]))


def remote_active_history(workspace, provider="claude"):
    try:
        binding=route_binding_metadata(workspace)
        socket=Path(binding["socket"])
        info=socket.lstat()
        if not socket.is_absolute() or not stat_module.S_ISSOCK(info.st_mode) or info.st_uid!=os.getuid():
            raise BridgeError("tmux 路由 socket 身份不符")
        session=binding["session"]
        if not isinstance(session,str) or any(c in session for c in ("\n","\r","\0")): raise BridgeError("Invalid tmux session")
        output=subprocess.run(["tmux","-S",str(socket),"list-panes","-s","-t","="+session,"-F","#{pane_id}\t#{pane_pid}\t#{pane_dead}\t#{pane_active}\t#{window_active}"],capture_output=True,text=True,timeout=3)
        if output.returncode: raise BridgeError("远端 tmux 分屏已不可用")
        panes=[]
        for line in output.stdout.splitlines():
            fields=line.split("\t")
            if len(fields)!=5 or fields[2]!="0": continue
            if binding.get("pane"):
                if fields[0]!=binding["pane"]: continue
            elif fields[3:] != ["1","1"]: continue
            try: panes.append(int(fields[1]))
            except ValueError: continue
        if len(panes)!=1: raise BridgeError("远端活跃分屏定位不唯一")
        extra={}
        thread=active_threads_in_pane(panes[0],provider,binding.get("pid"),binding.get("start"),extra)
        return dict({"status":"matched" if thread else "unavailable", "thread":thread, "source":"native-process"}, **extra)
    except (BridgeError,OSError,subprocess.TimeoutExpired) as exc:
        return {"status":"unavailable","reason":str(exc)[:200]}



def catalog_entry(kind, root, path, summaries=None):
    if path.is_symlink() or not path.resolve().is_relative_to(root): return None
    stat = path.stat(); meta = record_meta(path, kind, summaries=summaries) if summaries is not None else record_meta(path, kind)
    if not meta: return None
    key = hashlib.sha256((kind + ":" + str(path.relative_to(root))).encode()).hexdigest()
    return dict(meta, id=key, modified=stat.st_mtime, size=stat.st_size, _path=path)


def safe_entry(kind, root, path, summaries=None):
    try: return catalog_entry(kind, root, path, summaries=summaries)
    except (OSError, ValueError, TypeError, AttributeError): return None


def provider_root(provider):
    root = dict(transcript_roots())[provider].resolve()
    return root if root.is_dir() else None


def claude_project_dir(root, cwd):
    # Claude names each project directory after its cwd with non-alphanumerics as "-".
    return root / re.sub(r"[^A-Za-z0-9]", "-", str(Path(cwd).expanduser()))


def with_children(kind, root, parents):
    entries = list(parents)
    for parent in parents:
        path = parent["_path"]
        for child in (path.parent / path.stem / "subagents").glob("*.jsonl"):
            value = safe_entry(kind, root, child)
            if value: entries.append(value)
    return sorted({x["id"]: x for x in entries}.values(), key=lambda x: x["modified"], reverse=True)


def catalog_for_history(record_id, provider, active_thread=None):
    # Locate by opaque digest / exact native id without reparsing unrelated chats.
    if provider == "agy":
        root = provider_root(provider)
        if not root: return []
        summaries = agy_summaries(root)
        selected = []
        for path in root.glob("*/.system_generated/logs/transcript.jsonl"):
            key = hashlib.sha256((provider + ":" + str(path.relative_to(root))).encode()).hexdigest()
            if key != record_id and (not active_thread or path.parents[2].name != active_thread): continue
            value = safe_entry(provider, root, path, summaries=summaries)
            if value: selected.append(value)
        if selected:
            parent_ids = {x["thread"] for x in selected}
            for cid, info in summaries.items():
                if info.get("parent") in parent_ids:
                    child = safe_entry(provider, root, root / cid / ".system_generated/logs/transcript.jsonl", summaries=summaries)
                    if child: selected.append(child)
        return sorted({x["id"]: x for x in selected}.values(), key=lambda x: x["modified"], reverse=True)
    if provider != "claude": return transcript_catalog(write_cache=False)
    root = provider_root(provider)
    selected = []
    for path in root.rglob("*.jsonl") if root else ():
        key = hashlib.sha256((provider + ":" + str(path.relative_to(root))).encode()).hexdigest()
        if key != record_id and (not active_thread or path.stem != active_thread): continue
        value = safe_entry(provider, root, path)
        if value: selected.append(value)
    found = with_children(provider, root, selected) if root else []
    return found + ch_transfer_catalog(record_id)


# ─── ch transfers ────────────────────────────────────────────────────────────
# Moving a conversation to this computer, ch copies the Claude transcript to
# ~/.local/share/ch/transfers/<id>/<session>.jsonl and starts `claude --resume <that file>
# --fork-session`. Claude writes the fork's own transcript (under ~/.claude/projects) only with
# the first new turn; until then the copy is exactly the conversation on screen. Only these
# files (and their sub-agent files) are read, only for ch route panes.
CH_TRANSFER_SPACE = "claude:ch-transfer:"


def ch_transfers_root():
    root = Path.home() / ".local/share/ch/transfers"
    return root.resolve() if root.is_dir() and not root.is_symlink() else None


def ch_transfer_key(root, path):
    return hashlib.sha256((CH_TRANSFER_SPACE + str(path.relative_to(root))).encode()).hexdigest()


def ch_transfer_record(root, path):
    """A transfer copy as a catalog entry: a real, non-symlinked file of this user, a root record."""
    try:
        if path.is_symlink() or not path.resolve().is_relative_to(root): return None
        rel = path.relative_to(root)
        if len(rel.parts) != 2 or not re.fullmatch(UUID_RE, rel.parts[0]) or not re.fullmatch(UUID_RE, path.stem): return None
        info = path.lstat()
        if not stat_module.S_ISREG(info.st_mode) or info.st_uid != os.getuid(): return None
        meta = record_meta(path, "claude")
        if not meta or meta.get("parent"): return None
        return dict(meta, id=ch_transfer_key(root, path), modified=info.st_mtime, size=info.st_size, _path=path)
    except (OSError, ValueError, TypeError, AttributeError): return None


def ch_transfer_entry(path):
    """The transfer copy a live agent was started on (`resume_path`), else None."""
    root = ch_transfers_root()
    if not root or not isinstance(path, str) or not path.startswith("/"): return None
    return ch_transfer_record(root, Path(path))


def ch_transfer_catalog(record_id):
    """Find a transfer copy, or a sub-agent of one, by its record id; reads no other file."""
    root = ch_transfers_root()
    if not root or not isinstance(record_id, str): return []
    for path in root.glob("*/*.jsonl"):
        try: rel = str(path.relative_to(root))
        except ValueError: continue
        if hashlib.sha256((CH_TRANSFER_SPACE + rel).encode()).hexdigest() == record_id:
            entry = ch_transfer_record(root, path)
            return with_children("claude", root, [entry]) if entry else []
    for path in root.glob("*/*/subagents/*.jsonl"):
        try: key = hashlib.sha256(("claude:" + str(path.relative_to(root))).encode()).hexdigest()
        except ValueError: continue
        if key != record_id: continue
        parent = ch_transfer_record(root, path.parent.parent.with_suffix(".jsonl"))
        return with_children("claude", root, [parent]) if parent else []
    return []


# ─── ch approval console ─────────────────────────────────────────────────────
# ch-cli's `ch control` keeps its approval queue and its authority in <state>/control. This
# bridge reads the queue directly (read-only, for the phone's list and badge) and sends every
# action to the resident `ch __control-serve` process over a private Unix socket. That process
# holds the ports lock and re-checks every target against this machine's own records; nothing
# here runs a command or trusts a path from the phone.
CH_APPROVAL_ID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}\Z")
CH_APPROVAL_TEXT = 16000
CH_APPROVAL_MAX = 50
CH_CONSOLE_PROTOCOL = 1
CH_CONSOLE_TIMEOUT = 12.0


def ch_state_bases():
    """Where ch keeps its state, in the order ch itself would look. Local only: the control
    queue belongs to the computer running ch, never to the far side of an SSH route."""
    bases = []
    env = os.environ.get("CH_STATE_DIR")
    if env and os.path.isabs(env): bases.append(Path(env))
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg and os.path.isabs(xdg): bases.append(Path(xdg) / "ch")
    home = Path.home()
    bases.append(home / ".local/share/ch")
    if sys.platform == "darwin": bases.append(home / "Library/Application Support/ch")
    out, seen = [], set()
    for base in bases:
        try: key = os.path.realpath(base)
        except OSError: continue
        if key in seen: continue
        seen.add(key); out.append(base)
    return out


def ch_control_dir(base):
    """ch's own rule: an account state under accounts/<hash> shares the root's console."""
    base = Path(base)
    return base.parent / "control" if base.parent.name == "accounts" else base / "control"


def ch_control_dirs():
    out, seen = [], set()
    for base in ch_state_bases():
        control = ch_control_dir(base)
        try: key = os.path.realpath(control)
        except OSError: continue
        if key in seen: continue
        seen.add(key); out.append(control)
    return out


def ch_private_read(path, limit=1024 * 1024):
    """A small private regular file of this user, without following a symlink."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try: fd = os.open(path, flags)
    except OSError: return None
    try:
        info = os.fstat(fd)
        if not stat_module.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > limit: return None
        chunks, total = [], 0
        while total <= limit:
            chunk = os.read(fd, min(65536, limit + 1 - total))
            if not chunk: break
            chunks.append(chunk); total += len(chunk)
        data = b"".join(chunks)
        return data if len(data) <= limit else None
    except OSError: return None
    finally:
        try: os.close(fd)
        except OSError: pass


def ch_pid_alive(pid):
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0: return False
    try:
        os.kill(pid, 0); return True
    except OSError: return False


def ch_paused(control):
    try: os.lstat(Path(control) / "paused"); return "paused"
    except FileNotFoundError: return "running"
    except OSError: return "unknown"


def ch_decision(control, approval_id):
    """A decision can exist before the bridge consumes the pending file; `ch` hides those too."""
    raw = ch_private_read(Path(control) / "decisions" / approval_id, 8)
    if raw == b"allow": return "allow"
    if raw == b"deny": return "deny"
    return None


def ch_bridge_state(control, socket_path):
    """`open`, `paused`, `closed` or `unknown`; anything but a clear answer refuses approval."""
    if not isinstance(socket_path, str) or not socket_path: return "open"
    try: key = hashlib.sha256(os.fsencode(socket_path)).hexdigest()
    except (TypeError, ValueError): return "unknown"
    def flag(name):
        try: os.lstat(Path(control) / "bridge-state" / (key + "." + name)); return True
        except FileNotFoundError: return False
        except OSError: return None
    closed, paused = flag("closed"), flag("paused")
    if closed is None or paused is None: return "unknown"
    if closed: return "closed"
    if paused: return "paused"
    return "open"


def ch_pending(control):
    """Live requests in one control directory, oldest first (ch's own order). Read-only:
    expired or dead entries are filtered, never deleted (the ch console owns cleanup)."""
    try: entries = list(os.scandir(Path(control) / "pending"))
    except OSError: return []
    now, items = int(time.time()), []
    for entry in entries:
        name = entry.name
        if not name.endswith(".json"): continue
        approval_id = name[:-5]
        if not CH_APPROVAL_ID.fullmatch(approval_id): continue
        if ch_decision(control, approval_id) is not None: continue
        raw = ch_private_read(entry.path)
        if raw is None: continue
        try: item = json.loads(raw)
        except (ValueError, UnicodeDecodeError): continue
        if not isinstance(item, dict) or item.get("id") != approval_id: continue
        try:
            expires, pid = int(item.get("expires_at")), int(item.get("pid"))
            queued = int(item.get("queued_ms") or 0)
        except (TypeError, ValueError): continue
        if expires < now or not ch_pid_alive(pid): continue
        session, text = item.get("session"), item.get("text")
        if not isinstance(session, str) or not isinstance(text, str): continue
        ports = item.get("ports")
        ports = [p for p in ports if isinstance(p, int) and not isinstance(p, bool) and 0 < p < 65536][:16] if isinstance(ports, list) else []
        project = item.get("project") if isinstance(item.get("project"), str) else None
        account = item.get("account") if isinstance(item.get("account"), str) else None
        asks = item.get("asks") if isinstance(item.get("asks"), str) else ""
        items.append({"id": approval_id, "expires_at": expires, "queued_ms": queued, "session": session,
                      "text": text, "ports": ports, "account": account, "asks": asks,
                      "_project": project, "_socket": item.get("socket") if isinstance(item.get("socket"), str) else None,
                      "_standing": ch_standing(item.get("standing"))})
    items.sort(key=lambda x: (x["expires_at"], x["queued_ms"], x["id"]))
    return items


def ch_standing(raw):
    """The persistent-rule part of a request, with the remote's text bounded and plain."""
    if not isinstance(raw, dict): return None
    out = {}
    ports = raw.get("ports")
    if isinstance(ports, list):
        ports = [p for p in ports if isinstance(p, int) and not isinstance(p, bool) and 0 < p < 65536][:16]
        if ports: out["ports"] = ports
    for field, limit in (("ssh", 255), ("resolved", 1024), ("reason", 2000), ("folder", 4096)):
        value = raw.get(field)
        if isinstance(value, str) and value: out[field] = value[:limit]
    if raw.get("write") is True: out["write"] = True
    # These two pick a mode instead of a path: without them the phone sends a plain `decide`,
    # which ch refuses for every standing ask ("常开规则要用确认接口批准").
    if raw.get("full") is True: out["full"] = True
    if raw.get("workspace") is True: out["workspace"] = True
    return out or None


CH_MODE_KINDS = {"guardian": "看护", "full": "完全访问", "workspace": "工作区 git"}
CH_MODE_LIMIT = 20


def ch_modes(control):
    """Read-only fallback for legacy consoles without native mode management."""
    raw = ch_private_read(Path(control) / "standing.json", 1024 * 1024)
    if raw is None: return []
    try: data = json.loads(raw)
    except (ValueError, UnicodeDecodeError): return []
    modes = data.get("modes") if isinstance(data, dict) else None
    if not isinstance(modes, list): return []
    now, out = time.time() * 1000, []
    for item in modes[:CH_MODE_LIMIT]:
        if not isinstance(item, dict): continue
        kind, mode_id = item.get("kind"), item.get("id")
        if kind not in CH_MODE_KINDS or not isinstance(mode_id, str) or not CH_APPROVAL_ID.fullmatch(mode_id): continue
        target = item.get("target") if isinstance(item.get("target"), dict) else {}
        expires = item.get("expires_at")
        if expires is not None:
            if not isinstance(expires, int) or isinstance(expires, bool): continue
            if expires <= now: continue
        approved = item.get("approved_at")
        if not isinstance(approved, int) or isinstance(approved, bool): approved = None
        project = target.get("project") if isinstance(target.get("project"), str) else None
        account = target.get("account") if isinstance(target.get("account"), str) else None
        session = target.get("session") if isinstance(target.get("session"), str) else None
        out.append({"id": mode_id, "kind": kind, "name": CH_MODE_KINDS[kind],
                    "session": session[:128] if session else None,
                    "project": project[:4096] if project else None,
                    "project_name": Path(project).name if project else None,
                    "account": account[:200] if account else None,
                    "expires_at_ms": expires, "approved_at": approved})
    return out


def ch_source(control):
    """An opaque token for one control directory; the phone never sends a path back."""
    try: return hashlib.sha256(os.path.realpath(control).encode()).hexdigest()[:16]
    except (OSError, TypeError): return ""


def ch_approval_item(item, control, paused):
    text, truncated = item["text"], False
    if len(text) > CH_APPROVAL_TEXT:
        text, truncated = text[:CH_APPROVAL_TEXT], True
    bridge = ch_bridge_state(control, item["_socket"])
    why = None
    if paused == "paused": why = "已暂停，不能批准"
    elif paused == "unknown": why = "读不到暂停状态，不能批准"
    elif bridge != "open": why = "这个桥已暂停或关闭，不能批准"
    elif truncated: why = "内容太长，请到电脑上的 ch control 查看"
    project = item["_project"]
    return {"id": item["id"], "session": item["session"], "expires_at": item["expires_at"],
            "queued_ms": item["queued_ms"], "account": item["account"], "project": project,
            "project_name": Path(project).name if project else None, "asks": item["asks"],
            "text": text, "truncated": truncated, "ports": item["ports"], "standing": item["_standing"],
            "bridge_state": bridge, "approvable": why is None, "approve_reason": why,
            "source": ch_source(control)}


def ch_approvals():
    """The read-only list, also usable on a ch without the headless service."""
    controls = ch_control_dirs()
    available = any(os.path.isdir(control) for control in controls)
    paused_states = [ch_paused(control) for control in controls]
    paused = "paused" if "paused" in paused_states else "unknown" if "unknown" in paused_states else "running"
    items = []
    for control in controls:
        for item in ch_pending(control): items.append(ch_approval_item(item, control, paused))
    items.sort(key=lambda x: (x["expires_at"], x["queued_ms"], x["id"]))
    server = any(os.path.exists(Path(control) / "control.sock") for control in controls)
    modes = [mode for control in controls for mode in ch_modes(control)]
    return {"available": available, "paused": paused, "approvals": items[:CH_APPROVAL_MAX],
            "count": len(items), "truncated": len(items) > CH_APPROVAL_MAX,
            "modes": modes[:CH_MODE_LIMIT], "server": server, "now": int(time.time())}


def ch_summary():
    """Cheap enough for every status poll: the phone's badge and the background reminder."""
    controls = ch_control_dirs()
    available = any(os.path.isdir(control) for control in controls)
    if not available:
        return {"available": False, "paused": "running", "count": 0, "expires_at": None, "server": False}
    paused_states = [ch_paused(control) for control in controls]
    paused = "paused" if "paused" in paused_states else "unknown" if "unknown" in paused_states else "running"
    items = []
    for control in controls: items.extend(ch_pending(control))
    items.sort(key=lambda x: (x["expires_at"], x["queued_ms"], x["id"]))
    server = any(os.path.exists(Path(control) / "control.sock") for control in controls)
    return {"available": True, "paused": paused, "count": len(items),
            "first": items[0]["id"] if items else None,
            # Which sessions wait (ids only): an open chat then knows whether one is its own.
            "waiting": [{"id": x["id"], "session": x["session"][:128]} for x in items[:CH_APPROVAL_MAX]],
            "expires_at": items[0]["expires_at"] if items else None, "server": server}


def ch_status_summary():
    try: return ch_summary()
    except (OSError, ValueError, TypeError, KeyError): return None


def with_ch_summary(result):
    """Best-effort: approval discovery never breaks an agent list or a status poll."""
    summary = ch_status_summary()
    if summary is not None: result["ch"] = summary
    return result


def ch_console_target():
    """The state root and control directory whose console this phone should talk to."""
    bases = ch_state_bases()
    for base in bases:
        control = ch_control_dir(base)
        if os.path.isdir(control): return base, control
    base = bases[0]
    return base, ch_control_dir(base)


def ch_console_binary():
    # Optional dedicated build for hosts that keep a different interactive ch.
    override = Path.home() / ".herdr-pocket/bin/ch-control"
    if override.is_file() and os.access(override, os.X_OK):
        return str(override)
    return find_executable("ch")


def ch_console_spawn(base):
    ch = ch_console_binary()
    if not ch: raise BridgeError("电脑上没找到 ch：先在电脑上装好 ch，再试")
    home = Path.home()
    log = subprocess.DEVNULL
    try:
        folder = home / ".herdr-pocket"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = folder / "ch-console.log"
        log = open(path, "ab", buffering=0)
        try: os.chmod(path, 0o600)
        except OSError: pass
    except OSError: pass
    try:
        child = subprocess.Popen([ch, "--state", str(base), "__control-serve"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                                 cwd=str(home), start_new_session=True, close_fds=True)
    except OSError as exc:
        raise BridgeError("手机控制台没有启动：" + str(exc)[:200]) from exc
    finally:
        if log is not subprocess.DEVNULL:
            try: log.close()
            except OSError: pass
    return child


def ch_console_probe():
    """Does the installed ch have the headless service? The probe creates no socket."""
    ch = ch_console_binary()
    if not ch: return False
    base, _ = ch_console_target()
    try:
        done = subprocess.run([ch, "--state", str(base), "__control-serve", "--probe"],
                              capture_output=True, text=True, timeout=5)
        if done.returncode: return False
        value = json.loads(done.stdout)
        return isinstance(value, dict) and value.get("protocol") == CH_CONSOLE_PROTOCOL
    except (OSError, ValueError, subprocess.TimeoutExpired): return False


def ch_console_connect(control, timeout=2.5):
    """A private Unix socket of this user; never a path the phone chose."""
    path = Path(control) / "control.sock"
    deadline = time.monotonic() + timeout
    while True:
        try:
            info = os.lstat(path)
            if not stat_module.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise BridgeError("手机控制台的 socket 不是本机私有的 socket")
            stream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            stream.settimeout(min(CH_CONSOLE_TIMEOUT, 6.0))
            stream.connect(str(path))
            stream.settimeout(CH_CONSOLE_TIMEOUT)
            return stream
        except BridgeError: raise
        except OSError as exc:
            try: stream.close()
            except (OSError, UnboundLocalError): pass
            if time.monotonic() >= deadline: raise BridgeError("手机控制台没有回应：" + str(exc)[:200]) from exc
            time.sleep(0.05)


def ch_console_call(command, request_id, retry=False):
    """One request to `ch __control-serve`. Mutations are never retried after they were sent."""
    base, control = ch_console_target()
    stream = None
    for attempt in (0, 1) if retry else (0,):
        try:
            try: stream = ch_console_connect(control)
            except BridgeError:
                child = ch_console_spawn(base)
                try:
                    stream = ch_console_connect(control)
                except BridgeError as exc:
                    # Distinguish "old ch" from "it did not start": the probe has no side effect.
                    if not ch_console_probe():
                        raise BridgeError("电脑上的 ch 还没有手机控制台，更新 ch 后再试") from exc
                    raise
                finally:
                    if stream is None and child.poll() is None:
                        try: child.terminate()
                        except OSError: pass
            payload = json.dumps({"v": CH_CONSOLE_PROTOCOL, "id": request_id, "command": command},
                                 ensure_ascii=False).encode()
            stream.sendall(payload + b"\n")
            data = b""
            while b"\n" not in data and len(data) <= 2_000_000:
                chunk = stream.recv(65536)
                if not chunk: break
                data += chunk
            line, _, _ = data.partition(b"\n")
            if not line: raise BridgeError("手机控制台没有回答")
            reply = json.loads(line)
            if not isinstance(reply, dict) or reply.get("v") != CH_CONSOLE_PROTOCOL:
                raise BridgeError("手机控制台的协议版本不匹配")
            return reply
        except socket.timeout:
            # The request may have been performed. Only a read is safe to send again.
            if retry and attempt == 0: continue
            return {"v": CH_CONSOLE_PROTOCOL, "id": request_id, "ok": False, "code": "unknown",
                    "error": "结果未知：控制台没有回答，回列表刷新后看实际状态"}
        except BridgeError:
            raise
        except (OSError, ValueError) as exc:
            if retry and attempt == 0: continue
            raise BridgeError("手机控制台没有回应：" + str(exc)[:200]) from exc
        finally:
            if stream is not None:
                try: stream.close()
                except OSError: pass
                stream = None
    raise BridgeError("手机控制台没有回应")
def ch_console_request(request):
    """Actions from the phone. Only opaque ids and fixed fields reach the service."""
    action = request.get("action")
    if action == "status": action = "list"
    # The envelope id is separate from an action's own `id` (a port or rule id).
    request_id = request.get("request_id")
    if not isinstance(request_id, str) or not (1 <= len(request_id) <= 80): request_id = os.urandom(8).hex()
    if action in ("list", "hello", "pause", "resume", "ports_close_all", "ports_extend_all", "shutdown"):
        command = {"op": action}
        reply = ch_console_call(command, request_id, retry=action in ("list", "hello"))
        # Older servers omit modes. Keep the native status (including inactive grants)
        # on newer ones and never substitute raw file contents for a failed validation.
        if (action == "list" and reply.get("ok") and isinstance(reply.get("result"), dict)
                and reply["result"].get("session_modes") is not True):
            standing = reply["result"].get("standing")
            if not isinstance(standing, dict):
                standing = {"rules": [], "error": None}
                reply["result"]["standing"] = standing
            standing["modes"] = ch_modes(ch_console_target()[1])
        return reply
    def uuid(name):
        value = request.get(name)
        if not isinstance(value, str) or not CH_APPROVAL_ID.fullmatch(value):
            raise BridgeError("无效的 " + name)
        return value
    def key(name, length):
        value = request.get(name)
        if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{%d}" % length, value):
            raise BridgeError("无效的 " + name)
        return value
    if action in ("decide", "decide_and_open", "decide_standing"):
        command = {"op": action, "approval_id": uuid("approval_id")}
        if action == "decide":
            if request.get("decision") not in ("allow", "deny"): raise BridgeError("无效的答复")
            command["decision"] = request["decision"]
    elif action in ("mode_add", "mode_remove"):
        kind = request.get("kind")
        if not isinstance(kind, str) or kind not in CH_MODE_KINDS or request.get("confirmed") is not True:
            raise BridgeError("需要确认会话模式")
        command = {"op": action, "session": uuid("ch_session"), "kind": kind}
        if action == "mode_remove":
            command["id"] = uuid("id")
        else:
            minutes = request.get("minutes")
            allowed = (0, 15, 60, 360) if kind == "full" else (0,)
            if type(minutes) is not int or minutes not in allowed:
                raise BridgeError("无效的授权时长")
            command.update(candidate=key("candidate", 32), minutes=minutes)
    elif action == "ports_open":
        ports = request.get("ports")
        if not isinstance(ports, list) or not (1 <= len(ports) <= 16) or not all(
                isinstance(p, int) and not isinstance(p, bool) and 0 < p < 65536 for p in ports):
            raise BridgeError("无效的端口")
        command = {"op": "ports_open", "candidate": key("candidate", 32), "ports": ports}
    elif action in ("ports_close", "ports_extend", "ports_extend_session", "ports_close_session", "standing_remove"):
        command = {"op": action, "id": uuid("id")}
    elif action == "bridge_action":
        if request.get("bridge_do") not in ("pause", "resume", "close", "reopen"): raise BridgeError("未知的 bridge 操作")
        command = {"op": "bridge_action", "bridge": key("bridge", 64), "action": request["bridge_do"]}
    elif action == "standing_add":
        kind = request.get("kind")
        if kind not in ("port", "ssh"): raise BridgeError("未知的规则类型")
        command = {"op": "standing_add", "candidate": key("candidate", 32), "kind": kind}
        if kind == "port":
            port = request.get("port")
            if not isinstance(port, int) or isinstance(port, bool): raise BridgeError("缺少端口")
            command["port"] = port
        else:
            host = request.get("host")
            if not isinstance(host, str) or not (1 <= len(host) <= 255): raise BridgeError("缺少主机名")
            command["host"] = host
        # A reason typed on the phone is not a remote reason; it is never forwarded.
    else:
        raise BridgeError("不支持的 ch 控制台操作")
    return ch_console_call(command, request_id)


def scoped_records(provider, workspace, limit=12):
    """Root conversations started in this workspace; never parses other projects."""
    root = provider_root(provider)
    if provider != "claude" or not root: return []
    cwd = str(Path(workspace).expanduser())
    directory = claude_project_dir(root, cwd)
    try: files = sorted(directory.glob("*.jsonl"), key=lambda x: x.stat().st_mtime, reverse=True)[:limit * 2]
    except OSError: return []
    records = [x for x in (safe_entry(provider, root, f) for f in files) if x and not x.get("parent")]
    return records[:limit]


def locate_thread(provider, thread, workspace):
    root = provider_root(provider)
    if not root or not re.fullmatch(UUID_RE, thread or ""): return None
    if provider == "agy":
        path = root / thread / ".system_generated/logs/transcript.jsonl"
        if path.is_file():
            value = safe_entry(provider, root, path)
            if value and not value.get("parent"): return value
        return None
    if provider != "claude": return None
    preferred = claude_project_dir(root, workspace) / (thread + ".jsonl")
    for path in [preferred, *root.glob("*/" + thread + ".jsonl")]:
        if path.is_file():
            value = safe_entry(provider, root, path)
            if value and not value.get("parent"): return value
    return None


def remote_resolve(items):
    """Remote side: map each ch workspace to its live native session and record."""
    out = {}
    for item in items[:32]:
        workspace, provider = item.get("workspace"), item.get("provider", "claude")
        if not isinstance(workspace, str) or provider not in TRANSCRIPT_PROVIDERS: continue
        active = remote_active_history(workspace, provider)
        record = locate_thread(provider, active.get("thread"), workspace) if active.get("status") == "matched" else None
        source = "native-process"
        candidates = [] if record else scoped_records(provider, workspace)
        # No live session id yet: the agent was started on a ch transfer copy. When nothing of this
        # route has been written since (no transcript in its own project folder), that copy is
        # what the pane shows; otherwise it is only one more candidate.
        transfer = None if record or active.get("status") == "matched" else ch_transfer_entry(active.get("resume_path"))
        if transfer and not candidates: record, source, transfer = transfer, "ch-transfer", None
        if transfer: candidates.append(transfer)
        out[workspace] = {"active": public_active(active), "record": public_record(record) if record else None, "source": source,
                          "candidates": [public_record(x) for x in candidates]}
    return out


def public_active(active):
    """The remote live-session result without the transcript file path it was started on."""
    return {k: v for k, v in active.items() if k != "resume_path"}


def remote_catalog_records(provider, workspace):
    """The route's own project conversations, plus the transfer copy its agent was started on."""
    records = scoped_records(provider, workspace, 100)
    transfer = ch_transfer_entry(remote_active_history(workspace, provider).get("resume_path")) if provider == "claude" else None
    if transfer and all(x["id"] != transfer["id"] for x in records): records.append(transfer)
    return records


def remote_history_page(request, catalog=None):
    active=remote_active_history(request["workspace"],request.get("provider","claude"))
    if catalog is None: catalog=catalog_for_history(request["record_id"],request.get("provider","claude"),active.get("thread"))
    matches=[x for x in catalog if x["provider"]==request.get("provider","claude") and x["thread"]==active.get("thread") and not x.get("parent")]
    current=matches[0] if active.get("status")=="matched" and matches else None
    follow=request.get("follow_active",False)
    if not isinstance(follow,bool): raise BridgeError("Invalid follow_active")
    selected=dict(request)
    if follow and "before" not in request and current: selected["record_id"]=current["id"]
    result=attach_kids(history_page(selected,catalog),catalog,selected)
    result["active_status"]=public_active(active)
    if current: result["active_record"]=public_record(current)
    result["active_changed"]=selected["record_id"]!=request["record_id"]
    return result

# ─── Remote reads over a ch route ────────────────────────────────────────────
# A ch pane's history lives on the other computer. Measured on a 275 ms link, a fresh SSH
# login costs ~4 s and shipping the ~100 KB adapter another ~1 s, while the remote work
# itself takes ~10 ms. So reads (1) reuse one SSH connection through the bridge's OWN control
# socket (never the user's) for up to REMOTE_PERSIST idle seconds (an open chat polls far more
# often), and (2) run a content-addressed copy of the adapter kept in the remote user's
# ~/.herdr-pocket/bridge/, checked against its SHA-256 before every run. When that copy is
# missing or different, the adapter is shipped on stdin once and stored. Requests travel on
# stdin, never in the command.
REMOTE_PERSIST = 300
REMOTE_HELPER_KEEP = 3
REMOTE_HELPER_LIMIT = 4_000_000
# The only remote command for reads. argv[1] is the adapter's hex SHA-256; stdin is "<n>\n" or
# "0 <code>\n", then n adapter bytes (n=0: use the stored copy), then one JSON request line.
# Compiling the adapter takes far longer than most reads (~130 ms, much more on a busy computer),
# so the compiled form is kept next to it. `code` is the SHA-256 of that form, as the other
# computer reported it right after compiling the verified source and as this computer remembers it
# (remote_code). It executes nothing whose hash is neither argv[1] nor `code`.
REMOTE_LOADER = (
    'import sys,os,stat,json,hashlib,marshal\n'
    'from importlib.util import MAGIC_NUMBER as m\n'
    'h=sys.argv[1];b=sys.stdin.buffer;n,_,c=b.readline().decode().strip().partition(" ");n=int(n);s=b.read(n) if n else b""\n'
    'p=os.path.join(os.path.expanduser("~"),".herdr-pocket","bridge",h+".py");q=p[:-2]+m.hex()+".bin"\n'
    'def get(f):\n'
    ' try:\n'
    '  with open(os.open(f,os.O_RDONLY|os.O_NOFOLLOW),"rb") as r:\n'
    '   t=os.fstat(r.fileno())\n'
    '   if stat.S_ISREG(t.st_mode) and t.st_uid==os.getuid() and not t.st_mode&0o022: return r.read(%d)\n'
    ' except OSError: pass\n'
    ' return b""\n'
    'ok=not n and len(h)==64 and not h.strip("0123456789abcdef")\n'
    'k=get(q) if ok and len(c)==64 else b"";new=None\n'
    'if k and hashlib.sha256(k).hexdigest()==c: k=marshal.loads(k)\n'
    'else:\n'
    ' if ok: s=get(p)\n'
    ' if hashlib.sha256(s).hexdigest()!=h:\n'
    '  print(json.dumps({"helper_missing":True}));sys.exit()\n'
    ' k=compile(s,p,"exec");new=(q,marshal.dumps(k))\n'
    'exec(k,{"__name__":"herdr_pocket_remote","HELPER_INSTALL":(p,s) if n else None,"HELPER_CODE":new})\n'
) % REMOTE_HELPER_LIMIT
REMOTE_COMMAND = "python3 -I -c '" + REMOTE_LOADER + "'"
_remote_program = None


def remote_program():
    """The adapter that runs on the other computer: this file's functions plus remote_main()."""
    global _remote_program
    if _remote_program is None:
        source = Path(__file__).read_text().rsplit('\nif __name__ == "__main__":', 1)[0]
        program = (source + "\nremote_main()\n").encode()
        _remote_program = (program, hashlib.sha256(program).hexdigest())
    return _remote_program


def route_ssh_options(route):
    """The route's own ssh options minus -S: a control socket is only ever the bridge's own."""
    options, out = list(route["ssh"]), []
    while options:
        arg = options.pop(0)
        if arg == "-S" and len(options) > 1: options.pop(0); continue
        out.append(arg)
    return out


def ssh_control_dir():
    """~/.herdr-pocket/ssh (0700, owned by us, no symlinks), or None to connect without reuse."""
    base = Path.home() / ".herdr-pocket"; folder = base / "ssh"
    try:
        for path in (base, folder):
            try: path.mkdir(mode=0o700)
            except FileExistsError: pass
            info = path.lstat()
            if not stat_module.S_ISDIR(info.st_mode) or info.st_uid != os.getuid(): return None
        if folder.lstat().st_mode & 0o077: os.chmod(folder, 0o700)
    except OSError: return None
    # A unix socket path is limited to ~104 bytes; ssh adds a 17-byte suffix while binding.
    return folder if len(str(folder)) + 44 + 18 <= 104 else None


def remote_ssh_args(route, reuse=True):
    folder = ssh_control_dir() if reuse else None
    control = ["-o", "ControlMaster=auto", "-o", "ControlPath=" + str(folder) + "/cm-%C", "-o", "ControlPersist=%d" % REMOTE_PERSIST] \
        if folder else ["-o", "ControlMaster=no", "-o", "ControlPath=none"]
    return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ClearAllForwardings=yes",
            "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3", *control, *route_ssh_options(route)]


def remote_ssh_reset(route):
    """Ends our shared connection for this route (e.g. after a timeout) so the next read starts fresh."""
    folder = ssh_control_dir()
    if not folder: return
    try: subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ControlPath=" + str(folder) + "/cm-%C", "-O", "exit", *route_ssh_options(route)],
                        capture_output=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired): pass


def remote_exec(route, payload, digest, deadline, reuse=True):
    remaining = deadline - time.monotonic()
    if remaining <= 0: raise BridgeError("远端历史读取达到本次时限，请刷新重试")
    try: return subprocess.run([*remote_ssh_args(route, reuse), REMOTE_COMMAND + " " + digest], input=payload, capture_output=True, timeout=remaining)
    except subprocess.TimeoutExpired as exc:
        # A wedged shared connection must not stall the next read as well.
        if reuse: remote_ssh_reset(route)
        raise BridgeError("远端电脑响应超时") from exc
    except OSError as exc: raise BridgeError("无法启动 SSH 连接远端电脑") from exc


def remote_code_path(): return Path.home() / ".local/state/herdr-pocket/remote-code-v1.json"


def remote_code_all():
    try: known = json.loads(remote_code_path().read_text())
    except (OSError, ValueError): return {}
    return known if isinstance(known, dict) else {}


def remote_code(route, digest, learned=None):
    """The compiled adapter's SHA-256 on that computer (see REMOTE_LOADER), or None; `learned` stores it."""
    key = hashlib.sha256(json.dumps([route_ssh_options(route), digest]).encode()).hexdigest()[:32]
    known = remote_code_all()
    if learned is None:
        value = known.get(key)
        return value if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) else None
    if not isinstance(learned, str) or not re.fullmatch(r"[a-f0-9]{64}", learned) or known.get(key) == learned: return None
    known.pop(key, None); known[key] = learned
    try:
        import tempfile
        path = remote_code_path(); path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
            stream.write(json.dumps(dict(list(known.items())[-40:]))); temp = stream.name
        os.replace(temp, path)
    except OSError: pass
    return None


def remote_read(route, request, limit=None):
    # Reads only: the remote entry points read the two authorized history roots. No provider
    # credentials, shell input or process environment; see SECURITY.md.
    # resolve is the first cold read (SSH login, remote Python, directory scan); 20 s lets a
    # waking link finish, and the list retries transient answers anyway.
    limit = limit or (25 if request["op"] == "history" else 20)
    deadline = time.monotonic() + (limit if _remote_deadline is None else min(limit, _remote_deadline - time.monotonic()))
    program, digest = remote_program()
    line = json.dumps(request).encode() + b"\n"
    reuse, code = True, remote_code(route, digest)
    stored = b"0 " + code.encode() + b"\n" if code else b"0\n"
    result = remote_exec(route, stored + line, digest, deadline)
    if result.returncode == 255 and deadline - time.monotonic() > 4:
        # ssh itself failed (stale shared socket, session limit…). Reads are safe to repeat once
        # over a fresh, unshared connection.
        remote_ssh_reset(route); reuse = False
        result = remote_exec(route, stored + line, digest, deadline, reuse)
    if not result.returncode and result.stdout.startswith(b'{"helper_missing"'):
        result = remote_exec(route, str(len(program)).encode() + b"\n" + program + line, digest, deadline, reuse)
    if result.returncode: raise BridgeError("连不上远端电脑：SSH 认证、网络或 Python 环境不可用")
    if len(result.stdout) > 2_000_000: raise BridgeError("远端历史响应过大")
    try: data = json.loads(result.stdout)
    except ValueError as exc: raise BridgeError("远端历史返回格式异常") from exc
    if not isinstance(data, dict) or data.get("helper_missing"): raise BridgeError("远端历史返回格式异常")
    learned = data.pop("helper_code", None)
    if learned: remote_code(route, digest, learned)
    if data.get("error"):
        # The remote adapter's own message (e.g. "历史记录已不存在") is safer to show than a guess.
        raise BridgeError(str(data["error"])[:200] if isinstance(data["error"], str) and "exceeds" not in data["error"] else "远端历史读取失败或响应超过 2 MB")
    return data


def remote_dispatch(request):
    """Runs on the other computer: the allowed read entry points only."""
    op = request.get("op")
    if op == "resolve": return {"routes": remote_resolve(request.get("items", []))}
    if op == "history": return remote_history_page(request)
    if op == "image":
        try: return remote_transcript_image(request)
        except BridgeError as exc: return {"image_error": str(exc)[:200]}
    if op == "catalog": return {"records": [public_record(x) for x in remote_catalog_records(request.get("provider", "claude"), request["workspace"])]}
    if op == "kids": return remote_kids_main(request.get("items"))
    if op == "bgOutput": return bg_output_main(request)
    if op == "fileView": return view_file(request.get("path"), request.get("cwd"), view_roots(request.get("record_id"), request.get("provider", "claude"), request.get("workspace")))
    return {"error": "unknown remote op"}


def remote_install_helper(path, data):
    """Runs on the other computer: store the verified adapter as ~/.herdr-pocket/bridge/<sha256>.py
    (folders 0700, file 0600, no symlinks, atomic) and keep only the newest few versions."""
    folder = Path(path).parent
    for part in (folder.parent, folder):
        try: part.mkdir(mode=0o700)
        except FileExistsError: pass
        info = part.lstat()
        if not stat_module.S_ISDIR(info.st_mode) or info.st_uid != os.getuid(): return
    remote_store(path, data)
    helpers = sorted((p for p in folder.iterdir() if re.fullmatch(r"[a-f0-9]{64}\.py", p.name) and p.is_file() and not p.is_symlink()),
                     key=lambda p: p.stat().st_mtime, reverse=True)
    for old in helpers[REMOTE_HELPER_KEEP:]:
        if old.name != Path(path).name: old.unlink()
    for code in folder.iterdir():   # compiled forms go with their adapter
        if re.fullmatch(r"[a-f0-9]{64}\.[a-f0-9]{8}\.bin", code.name) and not (folder / (code.name[:64] + ".py")).exists(): code.unlink()


def remote_store(path, data):
    temp = Path(path).parent / ("." + os.urandom(8).hex() + ".part")
    try:
        with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600), "wb") as out: out.write(data)
        os.replace(temp, path)
    finally:
        try: temp.unlink()
        except FileNotFoundError: pass


def remote_main():
    """Runs on the other computer under REMOTE_LOADER: one JSON request on stdin, one JSON line out."""
    os.umask(0o077)
    install = globals().get("HELPER_INSTALL")
    if install:
        try: remote_install_helper(*install)
        except OSError: pass
    try: result = remote_dispatch(json.loads(sys.stdin.buffer.readline(LIMIT + 1)))
    except (BridgeError, ValueError, KeyError, TypeError) as exc: result = {"error": str(exc)[:200]}
    made = globals().get("HELPER_CODE")
    if made:
        # Next to an adapter that is stored there; without one (its folder was refused) nothing is kept.
        try:
            if os.path.isfile(made[0][:-len(".00000000.bin")] + ".py"):
                remote_store(*made); result["helper_code"] = hashlib.sha256(made[1]).hexdigest()
        except OSError: pass
    encoded = json.dumps(result, ensure_ascii=False)
    print(encoded if len(encoded.encode()) <= 2_000_000 else '{"error":"history response exceeds 2 MB"}', flush=True)


def prefetch_remote(pairs):
    """One SSH round trip per remote account, all accounts in parallel."""
    from concurrent.futures import ThreadPoolExecutor
    groups = {}
    for route, provider in pairs:
        key = json.dumps(route["ssh"])
        group = groups.setdefault(key, {"route": route, "items": {}})
        group["items"][route["workspace"]] = provider
    def run(group):
        items = [{"workspace": w, "provider": p} for w, p in group["items"].items()]
        try: return remote_read(group["route"], {"op": "resolve", "items": items}).get("routes", {})
        except BridgeError as exc: return exc
    with ThreadPoolExecutor(max_workers=max(1, min(8, len(groups)))) as pool:
        for key, value in zip(groups, pool.map(run, groups.values())):
            _remote_results[key] = value


def remote_resolution(route, context):
    key = json.dumps(route["ssh"])
    if key not in _remote_results: prefetch_remote([(route, context["provider"])])
    data = _remote_results.get(key)
    # The other computer did not answer this time (network, SSH, time limit): nothing was decided.
    if isinstance(data, BridgeError): return {"status": "remote_error", "transient": True, "reason": str(data), "remote": context}
    item = (data or {}).get(route["workspace"])
    if not item: return {"status": "remote_error", "transient": True, "reason": "远端没有返回这个窗格的结果", "remote": context}
    active = item.get("active") or {}
    if item.get("record"):
        record = wrap_remote_record(item["record"], route, context)
        source = item.get("source") if item.get("source") in ("native-process", "ch-transfer") else "native-process"
        return {"status": "matched", "source": source, "record_id": record["id"], "thread": record["thread"], "record": record, "remote": context}
    candidates = [wrap_remote_record(x, route, context) for x in item.get("candidates", [])]
    if active.get("status") == "matched":
        return {"status": "pending", "thread": active.get("thread"), "remote": context, "candidates": candidates,
                "reason": "远端会话刚开始，历史文件还没写出"}
    return {"status": "remote_candidates" if candidates else "remote_missing", "remote": context, "candidates": candidates,
            "reason": active.get("reason") or "远端会话没有公开可核实的会话标识"}


def wrap_remote_record(record, route, context):
    return dict(record, id="remote:"+route["key"]+":"+record["id"], remote=context)


def remote_catalog(route, context):
    data = remote_read(route, {"op": "catalog", "workspace": route["workspace"], "provider": context.get("provider", "claude")})
    return [wrap_remote_record(x, route, context) for x in data.get("records", [])]


def route_for_context(context, memo=None):
    if not isinstance(context,dict): raise BridgeError("Invalid remote history context")
    # memo: one Herdr session check and agent list for many panes of one request.
    if memo is None: memo = {}
    name = json.dumps(context.get("session"))
    if name not in memo:
        prefix = select_session(context); memo[name] = (prefix, agents(prefix))
    prefix, found = memo[name]
    agent = next((a for a in found if a.get("pane_id")==context.get("target") and a["identity"]==context.get("identity")),None)
    if not agent: raise BridgeError("远端窗格已改变，请刷新会话列表")
    info = call(prefix+["pane","process-info","--pane",agent["pane_id"]]).get("process_info",{})
    relay = {}
    route=route_from_process_info(info, relay)
    if route: return route
    # ch's relay is still there and reconnecting: a moment, not a lost link.
    if relay.get("route"): raise BridgeError("ch 正在重新连接远端电脑，稍后自动重试")
    raise BridgeError("远端 SSH 路由已断开，请刷新会话列表")


def route_from_process_info(info, relay=None):
    """The live ch SSH attach in this process tree. `relay` (a dict) gets the relay's own route
    when there is no live attach right now."""
    queue = [(p.get("pid"),p.get("argv",[])) for p in info.get("foreground_processes",[])]; seen=set()
    while queue and len(seen)<64:
        pid, initial = queue.pop(0)
        if not isinstance(pid,int) or pid in seen: continue
        seen.add(pid); snapshot=process_snapshot(pid); argv=snapshot["argv"] if snapshot else initial
        route=ch_ssh_route(argv)
        if route: return route
        if relay is not None and not relay.get("route"): relay["route"]=ch_relay_route(argv)
        if snapshot: queue.extend((child,[]) for child in snapshot["children"])
    return None


def remote_history_request(request):
    global _remote_deadline
    _remote_deadline = None
    context=request["remote"]; route=route_for_context(context)
    if request["op"]=="catalog":
        records=remote_catalog(route,context)
        query=request.get("query",""); thread=request.get("thread")
        if not isinstance(query,str) or len(query)>200: raise BridgeError("Invalid search")
        if query: records=[x for x in records if query.lower() in (x["title"]+" "+x["thread"]).lower()]
        if thread: records=[x for x in records if x["thread"]==thread]
        offset=request.get("offset",0)
        if not isinstance(offset,int) or isinstance(offset,bool) or offset<0: raise BridgeError("Invalid catalog offset")
        return {"records":records[offset:offset+100],"total":len(records),"next":offset+100 if len(records)>offset+100 else None}
    key=request.get("record_id",""); prefix="remote:"+route["key"]+":"
    if not isinstance(key,str) or not key.startswith(prefix) or not re.fullmatch(r"[a-f0-9]{64}",key[len(prefix):]): raise BridgeError("Invalid remote history record")
    data={"op":"history","record_id":key[len(prefix):],"workspace":route["workspace"],"provider":context.get("provider","claude"),"follow_active":request.get("follow_active",False)}
    if "before" in request: data["before"]=request["before"]
    result=remote_read(route,data)
    result["record"]=wrap_remote_record(result["record"],route,context)
    if result.get("active_record"): result["active_record"]=wrap_remote_record(result["active_record"],route,context)
    result["children"]=[wrap_remote_record(x,route,context) for x in result["children"]]
    if isinstance(result.get("kids"),dict) and isinstance(result["kids"].get("items"),list):
        result["kids"]["items"]=[wrap_remote_record(x,route,context) if x.get("id") else x for x in result["kids"]["items"] if isinstance(x,dict)]
    return result

def text_content(value):
    if isinstance(value, str): return value
    if isinstance(value, list):
        return "\n".join(str(b.get("text", "")) if b.get("type") in ("text", "input_text", "output_text")
                         else "[图片附件]" if b.get("type") in ("image", "input_image") else ""
                         for b in value if isinstance(b, dict)).strip()
    return ""


AGY_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>")
AGY_META_TAG_RE = re.compile(r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>[\s\S]*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>")


def agy_user_text(raw):
    """Extract the person's own prompt text from an Antigravity CLI USER_INPUT record."""
    if not isinstance(raw, str): return ""
    found = AGY_USER_REQ_RE.search(raw)
    if found: return found.group(1).strip()
    return AGY_META_TAG_RE.sub("", raw).strip()


def agy_unwrap_args(args):
    """Antigravity compact transcript.jsonl encodes each tool arg value as a JSON string;
    decode JSON-encoded strings back to native values so tools render identically to full logs."""
    if not isinstance(args, dict): return {}
    out = {}
    for k, v in args.items():
        if isinstance(v, str) and v and (v[0] in '"[{tfn0123456789-' and len(v) <= 200_000):
            try: out[k] = json.loads(v); continue
            except ValueError: pass
        out[k] = v
    return out


def agy_summaries(brain_root):
    """Read-only metadata from ~/.gemini/antigravity-cli/conversation_summaries.db: title, workspace
    cwd, parent conversation id, role and run status. Never fails when the DB is missing or locked."""
    db_path = Path(brain_root).parent / "conversation_summaries.db"
    if not db_path.is_file() or db_path.is_symlink(): return {}
    out = {}
    try:
        with closing(sqlite3.connect("file:" + uri_quote(str(db_path)) + "?mode=ro", uri=True, timeout=0.5)) as db:
            for cid, title, uris, parent, role, status in db.execute(
                    "SELECT conversation_id, title, workspace_uris, parent_conversation_id, agent_name, status FROM conversation_summaries"):
                if not isinstance(cid, str) or not cid: continue
                cwd = ""
                try:
                    parsed = json.loads(uris) if isinstance(uris, str) and uris else []
                    first = parsed[0] if isinstance(parsed, list) and parsed and isinstance(parsed[0], str) else ""
                    if first.startswith("file://"): cwd = uri_unquote(first[7:])
                    elif first.startswith("/"): cwd = first
                except ValueError: pass
                out[cid] = {"title": str(title or "").strip()[:100], "cwd": cwd,
                            "parent": str(parent or "").strip() or None, "role": str(role or "").strip()[:60],
                            "status": str(status or "").strip()}
    except (sqlite3.Error, OSError): pass
    return out


def record_meta(path, provider, summaries=None):
    meta = {"provider": provider, "thread": path.stem, "parent": None, "cwd": "", "title": "", "role": ""}
    if provider == "agy":
        thread = path.parents[2].name if len(path.parents) >= 3 else path.stem
        meta["thread"] = thread
        info = (summaries if summaries is not None else agy_summaries(path.parents[3] if len(path.parents) >= 4 else path.parent)).get(thread) or {}
        if info:
            meta["cwd"] = info.get("cwd", "")
            meta["parent"] = info.get("parent")
            meta["role"] = info.get("role", "")
            meta["title"] = info.get("title", "")
        if not meta["title"]:
            read = 0
            with path.open("rb") as stream:
                for _ in range(96):
                    line = stream.readline(2_000_001); read += len(line)
                    if not line or len(line) > 2_000_000 or read > 4_000_000: break
                    try: row = json.loads(line)
                    except (ValueError, UnicodeError): continue
                    if isinstance(row, dict) and row.get("type") == "USER_INPUT":
                        title = agy_user_text(row.get("content", ""))
                        if title:
                            meta["title"] = glance_line(title, 100) or title[:100]
                            break
        meta["title"] = meta["title"] or meta["role"] or ("对话 · " + (Path(meta["cwd"]).name or str(meta["thread"])[:8]))
        return meta
    read = 0
    seen_meta = False
    start = 0
    with path.open("rb") as stream:
        for _ in range(96):
            line = stream.readline(2_000_001); read += len(line)
            if len(line) > 2_000_000 or read > 4_000_000: break
            try: row = json.loads(line)
            except (ValueError, UnicodeError): continue
            if not isinstance(row,dict): continue
            # A forked Codex sub-agent copies its parent's history (including the parent's
            # session_meta) before its own work starts; only the first session_meta is ours.
            if provider == "codex" and row.get("type") == "session_meta" and not seen_meta:
                seen_meta = True
                value = row.get("payload", {})
                source = value.get("source", {})
                sub = source.get("subagent", {}) if isinstance(source, dict) else {}
                # Internal guard/review workers are not user conversations.
                if isinstance(sub, dict) and sub.get("other") in ("guardian", "review"):
                    return None
                spawn = sub.get("thread_spawn", {}) if isinstance(sub, dict) else {}
                agent_path = value.get("agent_path") or spawn.get("agent_path") or ""
                meta.update(thread=value.get("id", path.stem), cwd=value.get("cwd", ""),
                            parent=value.get("parent_thread_id") or spawn.get("parent_thread_id"),
                            role=agent_path.rstrip("/").rsplit("/", 1)[-1] or value.get("agent_nickname") or value.get("agent_role") or
                                 (sub.get("other", "") if isinstance(sub, dict) else ""))
                start = value.get("subagent_history_start_ordinal") or 0
                if isinstance(start, int) and start > 0: meta["start"] = start
                continue
            if provider == "codex" and start and isinstance(row.get("ordinal"), int) and row["ordinal"] < start:
                continue
            if provider == "codex" and row.get("type") == "response_item":
                message = row.get("payload", {})
                if message.get("role") == "user" and not meta["title"]:
                    title = text_content(message.get("content", []))
                    if title and not title.startswith(("<", "# AGENTS")):
                        meta["title"] = title[:100]
            # Normal sessions are identified within 32 lines; forks may need to skip a copied prefix.
            if meta["title"] and _ >= 31: break
            if provider == "claude":
                meta["cwd"] = row.get("cwd", meta["cwd"])
                if "subagents" in path.parts:
                    meta["parent"] = path.parent.parent.name
                    meta["thread"] = path.stem.removeprefix("agent-")
                    if not meta["role"]: meta.update(claude_subagent_label(path))
                else: meta["thread"] = row.get("sessionId", path.stem)
                if row.get("type") == "user" and not row.get("isMeta") and not meta["title"]:
                    title = text_content(row.get("message", {}).get("content", ""))
                    if title and not title.startswith(("<", "# AGENTS")): meta["title"] = title[:100]
    if meta.get("label"): meta["title"] = meta.pop("label")
    meta["title"] = meta["title"] or meta["role"] or ("对话 · " + (Path(meta["cwd"]).name or str(meta["thread"])[:8]))
    return meta


def claude_subagent_label(path):
    """Claude writes <agent>.meta.json beside a sub-agent transcript with its short description."""
    side = path.with_name(path.stem + ".meta.json")
    try:
        if side.is_symlink() or side.stat().st_size > 65536: return {"role": "subagent"}
        value = json.loads(side.read_text())
        label = str(value.get("description") or "").strip()[:100]
        return {"role": str(value.get("agentType") or "subagent")[:60], **({"label": label} if label else {})}
    except (OSError, ValueError, AttributeError):
        return {"role": "subagent"}


def transcript_files(provider, root):
    """(path, path below root, stat) of every transcript file. Links are never followed, neither
    files nor folders, so everything found lies under root. An open chat asks for this every few
    seconds and a busy computer has thousands of files: one scandir pass, no per-file resolve."""
    if provider == "agy":
        for path in root.glob("*/.system_generated/logs/transcript.jsonl"):
            try:
                if path.is_symlink() or not path.resolve().is_relative_to(root): continue
                yield str(path), str(path.relative_to(root)), path.stat()
            except (OSError, ValueError): continue
        return
    folders = [(str(root), "")]
    while folders:
        folder, below = folders.pop()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False): folders.append((entry.path, below + entry.name + os.sep))
                        elif entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False):
                            yield entry.path, below + entry.name, entry.stat(follow_symlinks=False)
                    except OSError: continue
        except OSError: continue


def transcript_catalog(write_cache=True):
    cache_path = Path.home() / ".local/state/herdr-pocket/catalog-v4.json"
    try:
        cache = json.loads(cache_path.read_text())
        if not isinstance(cache, dict): cache = {}
    except (OSError, ValueError): cache = {}
    entries, new_cache = [], {}
    for provider, root in transcript_roots():
        root = root.resolve()
        if not root.is_dir(): continue
        summaries = agy_summaries(root) if provider == "agy" else None
        for name, below, stat in transcript_files(provider, root):
            try:
                path = Path(name)
                key = hashlib.sha256((provider + ":" + below).encode()).hexdigest()
                saved = cache.get(key, {})
                if provider == "agy":
                    info = summaries.get(path.parents[2].name) or {}
                    stamp = [stat.st_mtime_ns, stat.st_size, info.get("title", ""), info.get("cwd", ""), info.get("parent") or ""]
                else:
                    stamp = [stat.st_mtime_ns, stat.st_size]
                if saved.get("stamp") == stamp: meta = saved.get("meta")
                else: meta, saved = record_meta(path, provider, summaries=summaries) if summaries is not None else record_meta(path, provider), None
                if not meta: continue
                new_cache[key] = saved or {"stamp": stamp, "meta": meta}
                entries.append(dict(meta, id=key, modified=stat.st_mtime, size=stat.st_size, _path=path))
            except (OSError, ValueError, TypeError, AttributeError): continue
    entries.sort(key=lambda x: x["modified"], reverse=True)
    # Written only when something changed: most polls find the same files.
    if not write_cache or new_cache == cache: return entries
    try:
        import tempfile
        cache_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=cache_path.parent, delete=False) as stream:
            stream.write(json.dumps(new_cache)); temp = stream.name
        os.replace(temp, cache_path)
    except OSError: pass
    return entries


def public_record(value):
    return {k: v for k, v in value.items() if not k.startswith("_")}


def readable_output(value):
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, (dict, list)): return readable_output(parsed)
        except ValueError: pass
        return value
    if isinstance(value, list):
        return "\n".join(readable_output(x) for x in value)
    if isinstance(value, dict):
        for field in ("text", "output", "content", "stdout"):
            if field in value:
                text = readable_output(value[field])
                if value.get("exit_code") is not None: text += "\nExit code: " + str(value["exit_code"])
                return text
        return json.dumps(value, ensure_ascii=False, indent=2)
    return str(value)


ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


def slash_record_text(content):
    """Claude slash commands in a transcript: `<command-name>/x</command-name>…` and the
    `<local-command-stdout>` that follows. Returned as-is (minus terminal colour codes) so the
    phone can show them as a command card; the caveat and other local rows stay hidden."""
    if not isinstance(content, str): return ""
    text = content.strip()
    if text.startswith(("<command-name>", "<command-message>")) and "<command-name>" in text:
        return ANSI_RE.sub("", text)
    if text.startswith(("<local-command-stdout>", "<local-command-stderr>")):
        return ANSI_RE.sub("", text)
    return ""


def normalize_record(row, provider, offset):
    timestamp = row.get("timestamp") or row.get("created_at") or ""; result = []
    def add(kind, text, title="", call_id="", phase=""):
        if not text: return
        item = {"id": str(offset) + ":" + str(len(result)), "kind": kind,
                "text": text.encode("utf-8")[:16000].decode("utf-8", errors="ignore"), "title": title, "call_id": call_id,
                "timestamp": timestamp, "truncated": len(text.encode("utf-8")) > 16000}
        # Codex / Antigravity mark progress notes ("commentary") vs the turn's reply ("final_answer");
        # the UI folds the former and highlights the latter.
        if phase: item["phase"] = phase
        result.append(item)
    if provider == "agy":
        kind = row.get("type")
        step = row.get("step_index")
        if kind == "USER_INPUT":
            text = agy_user_text(row.get("content", ""))
            media = row.get("media") if isinstance(row.get("media"), list) else []
            pictures = [i for i, m in enumerate(media) if isinstance(m, dict) and str(m.get("mime_type", "")).startswith("image/") and isinstance(m.get("uri"), str) and m.get("uri")]
            if text: add("user", text)
            if pictures: attach_images(result, "user", pictures, add)
        elif kind == "PLANNER_RESPONSE":
            # Private thinking is omitted (same rule as Claude/Codex).
            calls = row.get("tool_calls") if isinstance(row.get("tool_calls"), list) else []
            content = row.get("content")
            if isinstance(content, str) and content.strip():
                add("assistant", content, phase="commentary" if calls else "final_answer")
            for idx, tc in enumerate(calls):
                if not isinstance(tc, dict): continue
                name = str(tc.get("name") or "工具调用")
                args = agy_unwrap_args(tc.get("args"))
                cid = ("agy:%d" % (step + 1 + idx)) if isinstance(step, int) and not isinstance(step, bool) else ""
                cmd = args.get("CommandLine") if name == "run_command" and isinstance(args.get("CommandLine"), str) else None
                add("tool", cmd if cmd is not None else json.dumps(args, ensure_ascii=False, indent=2), name, cid)
            if not calls and not (isinstance(content, str) and content.strip()) and isinstance(row.get("error"), str) and row["error"].strip():
                add("result", row["error"].strip(), "执行失败")
        elif kind == "GENERIC" and row.get("source") == "MODEL":
            cid = ("agy:%d" % step) if isinstance(step, int) and not isinstance(step, bool) else ""
            text = str(row.get("content") or "")
            err = str(row.get("error") or "").strip()
            if err and err not in text: text = (text.rstrip() + "\n" + err).strip() if text.strip() else err
            failed = bool(err) or row.get("status") == "ERROR"
            add("result", text, "执行失败" if failed else "执行结果", cid)
        elif kind == "ERROR_MESSAGE" and isinstance(row.get("error"), str) and row["error"].strip():
            add("result", row["error"].strip(), "执行失败")
        return result
    if provider == "codex":
        if row.get("type") != "response_item": return []
        value = row.get("payload", {}); kind = value.get("type")
        if kind == "message" and value.get("role") in ("user", "assistant"):
            if value.get("channel") not in ("analysis", "summary"):
                content = value.get("content", [])
                pictures = [i for i, b in enumerate(content) if embedded_image(b)] if isinstance(content, list) and value.get("role") == "user" else []
                if pictures:
                    # Codex wraps each pasted picture in <image name=…> … </image> text blocks.
                    content = [b for i, b in enumerate(content) if i not in pictures and not (
                        isinstance(b, dict) and re.fullmatch(r"\s*(<image\b[^>]*>|</image>)\s*", str(b.get("text", ""))))]
                text = text_content(content)
                # Codex appends machine-readable memory citations to replies; they are not for people.
                if value.get("role") == "assistant": text = re.sub(r"\s*<oai-mem-citation>.*?</oai-mem-citation>\s*", "\n", text, flags=re.S).strip()
                if value.get("role") != "user" or not text.startswith(("# AGENTS.md", "<environment_context>", "<INSTRUCTIONS>")):
                    add(value["role"], text, phase=value.get("phase") if isinstance(value.get("phase"), str) else "")
                    if pictures: attach_images(result, "user", pictures, add)
        elif kind == "agent_message":
            # Inter-agent message (sub-Agent → parent). Only the visible header/payload is shown;
            # encrypted content stays hidden.
            text = text_content(value.get("content", [])); header, _, payload = text.partition("Payload:")
            fields = dict(line.split(": ", 1) for line in header.splitlines() if ": " in line)
            sender = str(value.get("author") or fields.get("Sender") or "子 Agent")
            add("agent", payload.strip() or "（内容只对 Agent 可见）", sender, "",
                fields.get("Message Type", "").strip().lower())
        elif kind in ("function_call", "custom_tool_call"):
            args = value.get("arguments", value.get("input", ""))
            if not isinstance(args, str): args = json.dumps(args, ensure_ascii=False, indent=2)
            try:
                parsed = json.loads(args)
                args = parsed.get("cmd", parsed.get("command")) or json.dumps(parsed, ensure_ascii=False, indent=2)
            except (ValueError, AttributeError): pass
            add("tool", args, value.get("name", "工具调用"), value.get("call_id", ""))
        elif kind in ("function_call_output", "custom_tool_call_output"):
            output = value.get("output", "")
            output = readable_output(output)
            add("result", output, "执行结果", value.get("call_id", ""))
    else:
        if row.get("type") == "system" and row.get("subtype") == "local_command" and not row.get("isMeta"):
            # Newer Claude Code logs slash commands and their printed result as system rows.
            text = slash_record_text(row.get("content"))
            if text: add("user", text)
            return result
        if row.get("type") not in ("user", "assistant") or row.get("isMeta"): return []
        value = row.get("message", {}); content = value.get("content", "")
        if isinstance(content, str):
            command = slash_record_text(content)
            if command: add("user", command)
            elif not content.startswith(("<local-command", "<command-name", "<command-message", "<system-reminder")): add(row["type"], content)
        elif isinstance(content, list):
            pictures = [i for i, b in enumerate(content) if embedded_image(b)]
            for block in content:
                if not isinstance(block, dict): continue
                if block.get("type") == "text": add(row["type"], block.get("text", ""))
                elif block.get("type") == "tool_use":
                    args = block.get("input", {}); text = args.get("command") if isinstance(args, dict) else None
                    add("tool", text or json.dumps(args, ensure_ascii=False, indent=2), block.get("name", "工具调用"), block.get("id", ""))
                elif block.get("type") == "tool_result":
                    add("result", text_content(block.get("content", "")), "执行失败" if block.get("is_error") else "执行结果", block.get("tool_use_id", ""))
                elif block.get("type") == "image" and not embedded_image(block): add(row["type"], "[图片附件 · 请在电脑查看]")
            if pictures: attach_images(result, row["type"], pictures, add)
    return result


def attach_images(result, kind, blocks, add):
    """Embedded pictures ride on the row's text message (or an empty one); the phone loads them lazily."""
    images = [{"block": i} for i in blocks[:8]]
    owner = next((x for x in reversed(result) if x["kind"] == kind), None)
    if owner is None:
        add(kind, " ")
        owner = result[-1]; owner["text"] = ""
    owner["images"] = images


def history_page(request, catalog):
    entry = next((x for x in catalog if x["id"] == request.get("record_id")), None)
    if not entry: raise BridgeError("历史记录已不存在，请刷新列表")
    size = entry["_path"].stat().st_size; cursor = request.get("before", size)
    if not isinstance(cursor, int) or isinstance(cursor, bool) or not 0 <= cursor <= size:
        raise BridgeError("Invalid history cursor")
    messages, partial, before = [], False, cursor
    scanned = 0
    # Skip sparse/internal tails automatically, while bounding total I/O. A page
    # cursor stays at a complete line boundary so normal cross-window rows survive.
    with entry["_path"].open("rb") as stream:
        while before > 0 and len(messages) < 35 and scanned < 16_000_000:
            end = before; window_start = max(0, end - 2_000_000)
            stream.seek(window_start)
            if window_start:
                stream.seek(window_start - 1)
                if stream.read(1) != b"\n": stream.readline(end - window_start)
            start = min(stream.tell(), end)
            data = stream.read(end - start)
            scanned += end - window_start
            lines, pos = [], start
            for line in data.splitlines(keepends=True):
                if line.endswith(b"\n"): lines.append((pos, line))
                else: partial = True
                pos += len(line)
            # If one record exceeds the whole window, advance across that record.
            before = start if start < end else window_start
            for offset, line in reversed(lines):
                try:
                    row = json.loads(line)
                    copied = entry.get("start") and isinstance(row.get("ordinal"), int) and row["ordinal"] < entry["start"]
                    values = [] if copied else normalize_record(row, entry["provider"], offset)
                except (ValueError, TypeError, AttributeError): values = []
                messages[0:0] = values; before = offset
                if len(messages) >= 35: break
    return {"record": public_record(entry), "messages": messages, "before": before,
            "has_more": before > 0, "partial": partial, "bounded": before > 0 and len(messages)<35,
            "children": [public_record(x) for x in catalog if x["parent"] == entry["thread"] and x["provider"] == entry["provider"]]}


# ─── Glance: one-line previews for the session list ─────────────────────────
# The list shows what each agent is doing without opening it. The phone already
# knows each local agent's record (id + native thread); this reads only the tail
# of that transcript, never the whole file, and skips files that did not change.
GLANCE_ITEMS = 40
GLANCE_WINDOWS = (262_144, 1_048_576)  # bytes from the end; the larger one only when the tail had no reply
GLANCE_TEXT = 160
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch", "edit_file", "write_file"}


def glance_line(text, limit=GLANCE_TEXT):
    """First readable line of a message, without Markdown punctuation."""
    fence = False
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if line.startswith("```"):
            fence = not fence; continue
        if fence or not line or re.fullmatch(r"[-*_=|:\s]{3,}", line): continue
        line = re.sub(r"^(#{1,6}\s+|>\s*|[-*+]\s+(\[[ xX]\]\s+)?|\d{1,3}[.)]\s+)", "", line)
        line = re.sub(r"\*\*|__|`|~~", "", line)
        line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
        line = re.sub(r"\s+", " ", line).strip()
        if line: return line[:limit]
    return ""


PATCH_FILE_RE = re.compile(r"\*\*\* (?:Update|Add|Delete) File: ([^\n\\\"]+)")
CODE_TOOL_RE = re.compile(r"tools\.(\w{1,60})\(")


def code_tool(text):
    """Newer Codex runs tools from a small script (`exec`): find the first tools.<name>({…}) call."""
    found = CODE_TOOL_RE.search(str(text))
    if not found: return None, {}
    name, raw = found.group(1), str(text)[found.end():found.end() + 8000]
    args = {}
    command = re.search(r"^\s*\{\s*\"?(?:cmd|command)\"?\s*:\s*(\"(?:[^\"\\]|\\.)*\")", raw)
    if command:
        try: args["cmd"] = json.loads(command.group(1))
        except ValueError: pass
    for field in ("query", "message", "path", "file_path", "question"):
        value = re.search(r"^\s*[\[{][^}]{0,400}?\b" + field + r"\"?\s*:\s*(\"(?:[^\"\\]|\\.)*\")", raw)
        if value:
            try: args[field] = json.loads(value.group(1))
            except ValueError: pass
    return name, args


def glance_tool(title, text):
    """A tool call as {verb, text}: what it does and its target, short."""
    name = str(title or "")
    if name == "exec":
        inner, inner_args = code_tool(text)
        if inner == "apply_patch": return {"verb": "edit", "text": ", ".join(Path(f.strip()).name for f in PATCH_FILE_RE.findall(str(text))[:3])}
        if inner: return glance_tool(inner, json.dumps(inner_args, ensure_ascii=False))
        return {"verb": "run", "text": ""}
    args = None
    if isinstance(text, str) and text.lstrip().startswith("{"):
        try: args = json.loads(text)
        except ValueError: args = None
    if not isinstance(args, dict): args = {}
    def base(value): return Path(str(value)).name if value else ""
    if name in ("Bash", "exec_command", "shell", "local_shell", "container.exec", "shell_command", "BashOutput", "run_command"):
        command = args.get("command") or args.get("cmd") or args.get("CommandLine") or text
        if isinstance(command, list): command = " ".join(str(x) for x in command)
        return {"verb": "run", "text": glance_line(command, 120)}
    if name == "apply_patch":
        return {"verb": "edit", "text": ", ".join(base(f.strip()) for f in PATCH_FILE_RE.findall(str(text))[:3])}
    if name in EDIT_TOOLS: return {"verb": "edit", "text": base(args.get("file_path") or args.get("notebook_path") or args.get("Path"))}
    if name in ("Read", "NotebookRead", "read_file"): return {"verb": "read", "text": base(args.get("file_path") or args.get("Path"))}
    if name in ("Grep", "Glob", "LS"): return {"verb": "search", "text": glance_line(args.get("pattern") or args.get("path") or "", 80)}
    if name in ("WebFetch", "WebSearch", "web_search", "search_web"): return {"verb": "web", "text": glance_line(args.get("query") or args.get("url") or "", 80)}
    if name in ("Task", "Agent", "spawn_agent", "spawn_agents", "invoke_subagent", "define_subagent", "manage_subagents", "run_workflow", "swarm"):
        return {"verb": "agent", "text": glance_line(args.get("description") or args.get("Role") or args.get("prompt") or args.get("Prompt") or args.get("message") or "", 80)}
    if name in ("TodoWrite", "update_plan"): return {"verb": "plan", "text": ""}
    if name in ("sleep", "wait", "TaskOutput", "write_stdin", "manage_task", "schedule"): return {"verb": "wait", "text": glance_line(args.get("Action") or args.get("Prompt") or "", 80)}
    if name in ("send_message", "followup_task"): return {"verb": "agent", "text": glance_line(args.get("message") or args.get("Message") or "", 80)}
    if name in ("AskUserQuestion", "request_user_input", "request_user_input_async", "ask_question"):
        questions = args.get("questions") if isinstance(args.get("questions"), list) else []
        first = questions[0] if questions and isinstance(questions[0], dict) else {}
        return {"verb": "ask", "text": glance_line(first.get("question") or first.get("title") or first.get("header") or args.get("question") or "", 140)}
    return {"verb": "tool", "text": glance_line(name, 60)}


def glance_edits(item, files):
    if item["title"] in ("apply_patch", "exec"):
        files.update(f.strip() for f in PATCH_FILE_RE.findall(item["text"])); return
    if item["title"] not in EDIT_TOOLS: return
    try: args = json.loads(item["text"])
    except ValueError: return
    if isinstance(args, dict) and (args.get("file_path") or args.get("notebook_path") or args.get("Path")):
        files.add(str(args.get("file_path") or args.get("notebook_path") or args.get("Path")))


def glance_tail(path, provider, window, modes=None):
    """Normalized messages from the last `window` bytes, complete lines only. With `modes`, the
    newest mode settings the transcript recorded in that window are collected into it."""
    size = path.stat().st_size
    with path.open("rb") as stream:
        start = max(0, size - window)
        stream.seek(start)
        if start: stream.readline()
        data = stream.read(window)
    items = []
    for line in data.splitlines():
        try:
            row = json.loads(line)
            if isinstance(row, dict):
                items.extend(normalize_record(row, provider, 0))
                if modes is not None: transcript_modes(row, provider, modes)
        except (ValueError, TypeError, AttributeError): continue
    return items, start == 0


def glance_summary(items):
    """What the newest turn looks like: the task, the reply, current activity, pending tool."""
    turn = len(items)
    for i in range(len(items) - 1, -1, -1):
        if items[i]["kind"] == "user" and (items[i]["text"].strip() or items[i].get("images")):
            turn = i; break
    result = {}
    if turn < len(items):
        # Slash commands are logged as <command-name>/x</command-name>…; keep just the words.
        task = re.sub(r"<[^>]{1,40}>", " ", items[turn]["text"]) if items[turn]["text"].startswith("<") else items[turn]["text"]
        result["task"] = {"text": glance_line(task, 120) or ("[图片]" if items[turn].get("images") else ""), "at": items[turn].get("timestamp") or ""}
    after = items[turn + 1:] if turn < len(items) else items
    reply = None
    for x in reversed(items):
        if x["kind"] == "assistant" and x.get("phase") != "commentary" and glance_line(x["text"]):
            reply = x; break
    if reply: result["reply"] = {"text": glance_line(reply["text"]), "at": reply.get("timestamp") or "",
                                 "current": any(x is reply for x in after)}
    answered = {x["call_id"] for x in after if x["kind"] == "result" and x.get("call_id")}
    activity, files, tools, failed, ask = None, set(), 0, 0, None
    for x in after:
        if x["kind"] == "tool":
            tools += 1; glance_edits(x, files)
            # Codex's async question ends the turn and waits for a reply as the next user message:
            # one still after the newest user message is unanswered.
            if x["title"] == "request_user_input_async":
                try: count = len(json.loads(x["text"]).get("questions") or [])
                except (ValueError, TypeError, AttributeError): count = 0
                ask = {"text": glance_tool(x["title"], x["text"])["text"], "count": count, "call_id": x.get("call_id") or "", "at": x.get("timestamp") or ""}
            activity = dict(glance_tool(x["title"], x["text"]), kind="tool", at=x.get("timestamp") or "",
                            open=bool(x.get("call_id")) and x["call_id"] not in answered)
        elif x["kind"] == "result" and x.get("title") == "执行失败": failed += 1
        elif x["kind"] == "assistant" and glance_line(x["text"]):
            activity = {"kind": "note", "text": glance_line(x["text"]), "at": x.get("timestamp") or "", "open": False}
        elif x["kind"] == "agent" and glance_line(x["text"]):
            activity = {"kind": "agent", "text": glance_line(x["text"]), "title": glance_line(x["title"], 40), "at": x.get("timestamp") or "", "open": False}
    if activity: result["activity"] = activity
    if ask: result["ask"] = ask
    result["turn"] = {"tools": tools, "files": len(files), "failed": failed}
    stamps = [x.get("timestamp") for x in items if x.get("timestamp")]
    if stamps: result["at"] = stamps[-1]
    return result


def glance_path(item):
    """The transcript an item names: under the provider root, matching both record id and thread."""
    provider, thread, record_id = item.get("provider"), item.get("thread"), item.get("record_id")
    if provider not in TRANSCRIPT_PROVIDERS or not isinstance(thread, str) or not re.fullmatch(UUID_RE, thread):
        return None
    if not isinstance(record_id, str) or not re.fullmatch(r"[0-9a-f]{64}", record_id): return None
    root = provider_root(provider)
    if not root: return None
    if provider == "claude":
        cwd = item.get("cwd") if isinstance(item.get("cwd"), str) else ""
        paths = ([claude_project_dir(root, cwd) / (thread + ".jsonl")] if cwd else []) + list(root.glob("*/" + thread + ".jsonl"))
    elif provider == "agy":
        paths = [root / thread / ".system_generated/logs/transcript.jsonl"]
    else:
        paths = list(root.glob("*/*/*/rollout-*" + thread + ".jsonl"))
    for path in paths:
        try:
            if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root): continue
            key = hashlib.sha256((provider + ":" + str(path.relative_to(root))).encode()).hexdigest()
            if key == record_id: return path
        except (OSError, ValueError): continue
    return None


def ask_state(path, item, stamp=None):
    """Whether a Codex async question still waits (glance "ask"), for the background watcher and
    ch panes: {"ask_stamp"} plus "ask" when one waits, or "ask_same" when the transcript did not
    change since the caller's "ask_stamp" (a stat, nothing read). Claude never asks this way."""
    if stamp is None:
        stat = path.stat(); stamp = "%d:%d" % (stat.st_mtime_ns, stat.st_size)
    if item.get("ask_stamp") == stamp: return {"ask_same": True, "ask_stamp": stamp}
    out = {"ask_stamp": stamp}
    if item.get("provider") != "codex": return out
    # The question is the newest turn's: the newest window holds it (or no user message at all).
    messages, _ = glance_tail(path, "codex", GLANCE_WINDOWS[0])
    ask = glance_summary(messages).get("ask")
    if ask: out["ask"] = ask
    return out


def glance(request):
    items = request.get("items")
    if not isinstance(items, list) or len(items) > GLANCE_ITEMS: raise BridgeError("Invalid glance items")
    out, far = {}, []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("key"), str) or len(item["key"]) > 200: continue
        key = item["key"]
        # A ch pane's transcript is on the other computer: only its sub-agents (and, asked for,
        # a waiting Codex question) are read there.
        if isinstance(item.get("remote"), dict):
            if item.get("kids") or item.get("ask") or item.get("bg"): far.append(item)
            continue
        try:
            path = glance_path(item)
            if not path: out[key] = {"missing": True}; continue
            stat = path.stat(); stamp = "%d:%d" % (stat.st_mtime_ns, stat.st_size)
            # The background watcher asks about sub-agents only ("preview": false), and with "ask"
            # whether a Codex async question waits.
            if item.get("preview") is False:
                out[key] = {"kids_only": True}
                if item.get("ask"): out[key].update(ask_state(path, item, stamp))
            elif item.get("stamp") == stamp: out[key] = {"same": True, "stamp": stamp}
            else:
                for window in GLANCE_WINDOWS:
                    modes = {}
                    messages, whole = glance_tail(path, item["provider"], window, modes)
                    summary = glance_summary(messages)
                    if summary.get("reply") or whole: break
                if item["provider"] == "codex":
                    goal = codex_goal(item["thread"])
                    if goal: modes["goal"] = goal
                if modes: summary["modes"] = dict(modes, source="transcript")
                summary.update(stamp=stamp, modified=stat.st_mtime)
                out[key] = summary
            # Sub-agents change without the parent transcript changing, so they come every time.
            if item.get("kids"): out[key]["kids"] = kids_report(path, item["provider"], item["thread"])
            if item.get("bg"): out[key]["bg"] = bg_for_item(item, path)
        except OSError:
            out[key] = {"missing": True}
    try:
        if far: out.update({k: dict(v, kids_only=True) for k, v in remote_kids(far).items()})
    finally: kids_save()
    return {"previews": out}


# ─── Sub-agents ("kids"): who is still running under a parent ───────────────
# Herdr reports the parent pane only: a Claude that launched background agents, or a Codex
# waiting on spawned ones, reads "idle"/"done" while its sub-agents still work. This answers,
# read-only and from files alone, which sub-agents a transcript has and which still run.
#   Claude: an Agent/Task tool_use opens a sub-agent; a plain tool_result closes it, an
#     "Async agent launched" result keeps it open until a <task-notification> naming its
#     task-id / tool-use-id arrives (queued or delivered). SendMessage to its id reopens it.
#     Each sub-agent writes <session>/subagents/agent-<id>.jsonl (+ .meta.json with toolUseId).
#   Codex: spawn_agent / followup_task open a task name; an agent_message from that task with
#     "Message Type: FINAL_ANSWER" closes it. Each sub-agent is a forked rollout whose
#     session_meta names the parent thread; task_started / task_complete mark its turns.
# The child's own tail decides first (finished turn = not running); a child written in the last
# KIDS_ACTIVE seconds runs; otherwise the parent's open/closed record decides, bounded in time so
# a crashed run never shows as running forever. Parents are scanned incrementally (byte offset
# kept in a small state file), children by stat + a short tail, so a poll costs milliseconds.
KIDS_ACTIVE = 90
KIDS_QUIET = 1800          # child stopped mid-turn and the parent said nothing: believe it this long
KIDS_OPEN = 6 * 3600       # parent still waits for it (e.g. a long command in the child)
KIDS_STARTING = 600        # launched, no transcript yet
KIDS_LIST = 12
KIDS_LIVE = 4              # running sub-agents whose own tail is read for what they are doing
KIDS_TAIL = 65_536
KIDS_SCAN = 32_000_000     # parent bytes read per call; a longer backlog continues next call
KIDS_EVENTS = 400
KIDS_PARENTS = 64
KIDS_HEADS = 4000
KIDS_DAYS = 10
# Cheap byte filters: only lines that can matter are JSON-parsed (Claude writes compact JSON).
CLAUDE_KID_MARKS = re.compile(rb'"name":\s*"(?:Agent|Task|SendMessage)"|<task-notification>')
CODEX_KID_MARKS = re.compile(rb"spawn_agent|followup_task|FINAL_ANSWER")
CLAUDE_TURN_MARK = re.compile(rb'"type":\s*"(?:user|assistant)"')
NOTE_RE = re.compile(r"<task-notification>\s*<task-id>([\w.-]{1,80})</task-id>\s*(?:<tool-use-id>([\w.-]{1,120})</tool-use-id>)?")
TOOL_RESULT_ID_RE = re.compile(rb'"tool_use_id":\s*"([\w.-]{1,120})"')
CODE_SPAWN_RE = re.compile(r"tools\.(spawn_agent|followup_task)\(\s*\{[^}]{0,600}?\b(?:task_name|target)\"?\s*:\s*\"([^\"]{1,200})\"")
_kids_state = None


def kids_state_path():
    return Path.home() / ".local/state/herdr-pocket/kids-v1.json"


def kids_state():
    global _kids_state
    if _kids_state is None:
        try: value = json.loads(kids_state_path().read_text())
        except (OSError, ValueError): value = None
        if not isinstance(value, dict): value = {}
        for part in ("parents", "heads", "meta", "bg"):
            if not isinstance(value.get(part), dict): value[part] = {}
        _kids_state = dict(value, dirty=False)
    return _kids_state


def kids_save():
    state = _kids_state
    if not state or not state.get("dirty"): return
    parents = state["parents"]
    for part in (parents, state["bg"]):
        for key in sorted(part, key=lambda k: part[k].get("used", 0))[:max(0, len(part) - KIDS_PARENTS)]: del part[key]
    for part, limit in (("heads", KIDS_HEADS), ("meta", 600)):
        extra = len(state[part]) - limit
        for key in list(state[part])[:max(0, extra)]: del state[part][key]
    path = kids_state_path()
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp = path.with_name("." + os.urandom(6).hex() + ".part")
        with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
            json.dump({k: state[k] for k in ("parents", "heads", "meta", "bg")}, out)
        os.replace(temp, path)
        state["dirty"] = False
    except OSError:
        try: temp.unlink()
        except (OSError, UnboundLocalError): pass


def iso_epoch(value):
    if not isinstance(value, str) or not value: return 0.0
    try:
        from datetime import datetime
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError: return 0.0


def kid_event(events, key, state, at, **extra):
    old = events.pop(key, None) or {}
    events[key] = dict(old, s=state, at=at, **{k: v for k, v in extra.items() if v})
    if len(events) > KIDS_EVENTS:
        for k in [k for k in events if events[k]["s"] == "closed"][:len(events) - KIDS_EVENTS] or list(events)[:len(events) - KIDS_EVENTS]:
            del events[k]


def claude_kid_row(row, events):
    at = iso_epoch(row.get("timestamp"))
    kind = row.get("type")
    note = None
    if kind == "queue-operation" and row.get("operation") == "enqueue": note = row.get("content")
    elif kind == "attachment" and isinstance(row.get("attachment"), dict) and row["attachment"].get("type") == "queued_command": note = row["attachment"].get("prompt")
    elif kind == "user":
        content = (row.get("message") or {}).get("content")
        if isinstance(content, str) and content.lstrip().startswith("<task-notification>"): note = content
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict): continue
                if block.get("type") == "text" and str(block.get("text", "")).lstrip().startswith("<task-notification>"): note = block["text"]
                if block.get("type") != "tool_result" or block.get("tool_use_id") not in events: continue
                use = block["tool_use_id"]
                if events[use].get("kind") == "message": continue
                meta = row.get("toolUseResult") if isinstance(row.get("toolUseResult"), dict) else {}
                text = text_content(block.get("content", "")) if not isinstance(block.get("content"), str) else block["content"]
                launched = meta.get("isAsync") is True or meta.get("status") == "async_launched" or text.startswith("Async agent launched")
                agent = meta.get("agentId") or (re.search(r"agentId: ([\w-]{1,80})", text) or [None, None])[1]
                if launched and not block.get("is_error"): kid_event(events, use, "open", events[use]["at"], agent=agent)
                else: kid_event(events, use, "closed", at, agent=agent)
    elif kind == "assistant":
        content = (row.get("message") or {}).get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict) or block.get("type") != "tool_use": continue
            args = block.get("input") if isinstance(block.get("input"), dict) else {}
            if block.get("name") in ("Agent", "Task") and block.get("id"):
                kid_event(events, block["id"], "open", at, d=str(args.get("description") or "")[:100], role=str(args.get("subagent_type") or "")[:60])
            elif block.get("name") == "SendMessage" and isinstance(args.get("to"), str):
                for key, value in events.items():
                    if value.get("agent") == args["to"]:
                        kid_event(events, key, "open", at); break
    if isinstance(note, str):
        found = NOTE_RE.search(note)
        if found:
            task, use = found.group(1), found.group(2)
            key = use if use in events else next((k for k, v in events.items() if v.get("agent") == task), None)
            if key: kid_event(events, key, "closed", at)


def codex_kid_row(row, events):
    if row.get("type") != "response_item": return
    value = row.get("payload") or {}
    at = iso_epoch(row.get("timestamp"))
    kind = value.get("type")
    if kind in ("function_call", "custom_tool_call"):
        name, raw = value.get("name"), value.get("arguments", value.get("input", ""))
        calls = []
        if name in ("spawn_agent", "followup_task"):
            try: args = json.loads(raw) if isinstance(raw, str) else raw
            except ValueError: args = {}
            if isinstance(args, dict): calls.append(args.get("task_name") or args.get("target"))
        elif isinstance(raw, str):
            calls.extend(m.group(2) for m in CODE_SPAWN_RE.finditer(raw))
        for task in calls:
            if isinstance(task, str) and task.strip("/"): kid_event(events, task.rstrip("/").rsplit("/", 1)[-1], "open", at)
    elif kind == "agent_message":
        author = str(value.get("author") or "").rstrip("/").rsplit("/", 1)[-1]
        if author in events and "Message Type: FINAL_ANSWER" in text_content(value.get("content", [])):
            kid_event(events, author, "closed", at)


def kid_parent_events(path, provider):
    """Open/closed sub-agent records from the parent transcript, read incrementally."""
    if provider not in ("claude", "codex"): return {}
    state = kids_state(); info = path.stat()
    key = hashlib.sha256((provider + ":" + str(path)).encode()).hexdigest()[:32]
    entry = state["parents"].get(key)
    if not isinstance(entry, dict) or entry.get("ino") != info.st_ino or entry.get("off", 0) > info.st_size or not isinstance(entry.get("ev"), dict):
        entry = {"ino": info.st_ino, "off": 0, "ev": {}}
    entry["used"] = time.time()
    state["parents"][key] = entry; state["dirty"] = True
    if entry["off"] >= info.st_size: return entry["ev"]
    marks, handle_row = (CLAUDE_KID_MARKS, claude_kid_row) if provider == "claude" else (CODEX_KID_MARKS, codex_kid_row)
    events = entry["ev"]
    with path.open("rb") as stream:
        stream.seek(entry["off"])
        data = stream.read(min(KIDS_SCAN, info.st_size - entry["off"]))
    end = data.rfind(b"\n") + 1
    for line in data[:end].split(b"\n"):
        if not line: continue
        wanted = bool(marks.search(line))
        if not wanted and provider == "claude" and events and b'"tool_use_id"' in line:
            wanted = any(m.decode() in events for m in TOOL_RESULT_ID_RE.findall(line))
        if not wanted: continue
        try: row = json.loads(line)
        except (ValueError, UnicodeError): continue
        if isinstance(row, dict):
            try: handle_row(row, events)
            except (AttributeError, TypeError): continue
    entry["off"] += end
    return events


def claude_kid_tail(path):
    """"done" when the child's last turn ended, "busy" mid-turn, "" when unreadable."""
    size = path.stat().st_size
    with path.open("rb") as stream:
        stream.seek(max(0, size - KIDS_TAIL)); data = stream.read(KIDS_TAIL)
    for line in reversed(data.split(b"\n")):
        if not CLAUDE_TURN_MARK.search(line): continue
        try: row = json.loads(line)
        except (ValueError, UnicodeError): continue
        if not isinstance(row, dict) or row.get("type") not in ("user", "assistant") or row.get("isMeta"): continue
        if row["type"] == "user": return "busy"
        message = row.get("message") or {}
        content = message.get("content") if isinstance(message.get("content"), list) else []
        if any(isinstance(b, dict) and b.get("type") == "tool_use" for b in content): return "busy"
        return "done" if message.get("stop_reason") in ("end_turn", "stop_sequence", "max_tokens", "refusal") else "busy"
    return ""


def codex_kid_tail(path):
    size = path.stat().st_size
    with path.open("rb") as stream:
        stream.seek(max(0, size - KIDS_TAIL * 4)); data = stream.read(KIDS_TAIL * 4)
    for line in reversed(data.split(b"\n")):
        if b"task_started" not in line and b"task_complete" not in line and b"turn_aborted" not in line: continue
        try: row = json.loads(line)
        except (ValueError, UnicodeError): continue
        kind = (row.get("payload") or {}).get("type") if isinstance(row, dict) and row.get("type") == "event_msg" else None
        if kind == "task_started": return "busy"
        if kind in ("task_complete", "turn_aborted"): return "done"
    return ""


def kid_running(age, mtime, tail, parent):
    if tail == "done": return False
    if parent and parent.get("s") == "closed" and parent.get("at", 0) >= mtime - 5: return False
    if age < KIDS_ACTIVE: return True
    opened = bool(parent and parent.get("s") == "open")
    if tail == "busy": return age < (KIDS_OPEN if opened else KIDS_QUIET)
    return opened and age < KIDS_OPEN


def claude_waiting_on_kid(path):
    """True while Claude Code itself is blocked on a sub-agent: its newest own row is an Agent /
    Task tool_use and the result has not been written yet. Herdr keeps calling the pane "working"
    during a foreground sub-agent. A background launch writes its tool_result ("Async agent
    launched") at once and the parent's later rows follow, so the newest row is then something
    else. Queue / input-only rows are skipped: them arriving does not mean the parent resumed."""
    try:
        size = Path(path).stat().st_size
        with open(path, "rb") as stream:
            stream.seek(max(0, size - KIDS_TAIL)); data = stream.read(KIDS_TAIL)
    except OSError:
        return False
    for line in reversed(data.split(b"\n")):
        if not line: continue
        try: row = json.loads(line)
        except (ValueError, UnicodeError): continue
        if not isinstance(row, dict) or row.get("isSidechain"): continue
        kind = row.get("type")
        if kind not in ("user", "assistant"): continue
        content = (row.get("message") or {}).get("content")
        blocks = content if isinstance(content, list) else []
        if kind == "assistant":
            uses = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_use"]
            return bool(uses) and any(b.get("name") in ("Agent", "Task") for b in uses)
        # A user row (a tool result, a task notification or a new message) means the parent is not
        # sitting inside the Agent call any more.
        return False
    return False


def claude_agent_transcript(agent):
    """The live Claude transcript for this pane, from Herdr's own session id (read-only), or None."""
    value = (agent.get("agent_session") or {}).get("value")
    if not isinstance(value, str) or not re.fullmatch(UUID_RE, value): return None
    root = provider_root("claude")
    if not root: return None
    cwd = agent.get("foreground_cwd") or agent.get("cwd") or ""
    if cwd:
        path = claude_project_dir(root, cwd) / (value + ".jsonl")
        if path.is_file() and not path.is_symlink(): return path
    try: found = [p for p in root.glob("*/" + value + ".jsonl") if p.is_file() and not p.is_symlink()]
    except OSError: return None
    return found[0] if len(found) == 1 else None


def kid_meta(provider, root, path, info):
    """Catalog metadata for a child, cached once its title is final (titles do not change)."""
    state = kids_state(); rel = str(path.relative_to(root))
    saved = state["meta"].get(rel)
    if isinstance(saved, dict) and saved.get("ino") == info.st_ino and isinstance(saved.get("m"), dict): meta = saved["m"]
    else:
        meta = record_meta(path, provider)
        if not meta: return None
        if meta["title"] not in (meta.get("role"), "") and not meta["title"].startswith("对话 · "):
            state["meta"][rel] = {"ino": info.st_ino, "m": meta}; state["dirty"] = True
    key = hashlib.sha256((provider + ":" + rel).encode()).hexdigest()
    return dict(meta, id=key, modified=info.st_mtime, size=info.st_size)


def claude_kid_link(child):
    """The parent's tool_use id for a Claude sub-agent, from its .meta.json."""
    side = child.with_name(child.stem + ".meta.json")
    try:
        if not side.is_symlink() and side.stat().st_size <= 65536:
            return str(json.loads(side.read_text()).get("toolUseId") or "")
    except (OSError, ValueError, AttributeError): pass
    return ""


def claude_kid_files(path):
    folder = path.parent / path.stem / "subagents"
    try: names = list(folder.glob("agent-*.jsonl"))
    except OSError: return []
    return [(child, claude_kid_link(child), child.stem.removeprefix("agent-")) for child in names if not child.is_symlink()]


def agy_kid_tail(path):
    """'done' when an Antigravity sub-agent's newest step finished its reply, 'busy' mid-turn, '' else."""
    size = path.stat().st_size
    with path.open("rb") as stream:
        stream.seek(max(0, size - KIDS_TAIL)); data = stream.read(KIDS_TAIL)
    for line in reversed(data.split(b"\n")):
        if not line: continue
        try: row = json.loads(line)
        except (ValueError, UnicodeError): continue
        if not isinstance(row, dict): continue
        kind = row.get("type")
        if kind not in ("USER_INPUT", "PLANNER_RESPONSE", "GENERIC"): continue
        if row.get("status") == "RUNNING": return "busy"
        if kind == "USER_INPUT": return "busy"
        if kind == "PLANNER_RESPONSE":
            if row.get("tool_calls"): return "busy"
            return "done" if row.get("status") == "DONE" else "busy"
        return "busy"
    return ""


def agy_kid_files(thread, root, summaries=None):
    info = summaries if summaries is not None else agy_summaries(root)
    out = []
    for cid, meta in info.items():
        if meta.get("parent") != thread: continue
        child = root / cid / ".system_generated/logs/transcript.jsonl"
        if child.is_file() and not child.is_symlink():
            out.append((child, "", cid))
    return out


def kid_self(entry, now=None):
    """Whether a sub-agent record itself still runs: its own tail, then its parent's record."""
    path, provider = entry["_path"], entry["provider"]
    info = path.stat(); now = now or time.time()
    if provider == "agy":
        tail = agy_kid_tail(path)
        root = provider_root("agy")
        status = (agy_summaries(root).get(entry.get("thread") or "") or {}).get("status") if root else ""
        if status == "CASCADE_RUN_STATUS_IDLE" and tail != "busy": return {"running": False}
        if status == "CASCADE_RUN_STATUS_RUNNING" and now - info.st_mtime < KIDS_QUIET: return {"running": True}
        return {"running": kid_running(now - info.st_mtime, info.st_mtime, tail, None)}
    tail = claude_kid_tail(path) if provider == "claude" else codex_kid_tail(path)
    parent = None
    try:
        if provider == "claude" and path.parent.name == "subagents":
            home = path.parent.parent
            source = home.parent / (home.name + ".jsonl")
            if source.is_file() and not source.is_symlink():
                events = kid_parent_events(source, provider); link = claude_kid_link(path); agent = path.stem.removeprefix("agent-")
                parent = events.get(link) or next((v for v in events.values() if v.get("agent") == agent), None)
        elif provider == "codex" and re.fullmatch(UUID_RE, str(entry.get("parent") or "")):
            root = provider_root(provider)
            found = [p for p in root.glob("*/*/*/rollout-*" + entry["parent"] + ".jsonl") if not p.is_symlink()] if root else []
            if found: parent = kid_parent_events(found[0], provider).get(entry.get("role") or "")
    except OSError: parent = None
    return {"running": kid_running(now - info.st_mtime, info.st_mtime, tail, parent)}


def codex_kid_files(path, thread, root):
    """Rollouts forked from this thread: same day or later folders, newer file names only."""
    state = kids_state(); out = []
    try:
        day = path.parent; start = time.mktime(time.strptime("/".join(day.parts[-3:]), "%Y/%m/%d"))
    except (ValueError, OverflowError): return out
    for n in range(KIDS_DAYS):
        folder = root / time.strftime("%Y/%m/%d", time.localtime(start + n * 86400 + 3600))
        if not folder.is_dir():
            if start + n * 86400 > time.time(): break
            continue
        for child in folder.glob("rollout-*.jsonl"):
            if child == path or (folder == day and child.name < path.name) or child.is_symlink(): continue
            rel = str(child.relative_to(root)); parent = state["heads"].get(rel)
            if parent is None:
                parent = ""
                try:
                    with child.open("rb") as stream: head = json.loads(stream.readline(2_000_001))
                    value = head.get("payload", {}) if head.get("type") == "session_meta" else {}
                    source = value.get("source") if isinstance(value.get("source"), dict) else {}
                    sub = source.get("subagent") if isinstance(source.get("subagent"), dict) else {}
                    spawn = sub.get("thread_spawn") if isinstance(sub.get("thread_spawn"), dict) else {}
                    if sub.get("other") not in ("guardian", "review"):
                        parent = str(value.get("parent_thread_id") or spawn.get("parent_thread_id") or "")
                except (OSError, ValueError, AttributeError): continue
                state["heads"][rel] = parent; state["dirty"] = True
            if parent == thread: out.append((child, "", ""))
    return out


def kids_report(path, provider, thread, now=None):
    """{total, running, items[≤KIDS_LIST]: record + running/state}. Running first, then newest."""
    root = provider_root(provider)
    # A ch transfer copy keeps its sub-agents beside it, outside the provider root.
    transfers = ch_transfers_root() if provider == "claude" and path else None
    if transfers and Path(path).is_relative_to(transfers): root = transfers
    if not root or not path: return {"total": 0, "running": 0, "items": []}
    now = now or time.time()
    summaries = agy_summaries(root) if provider == "agy" else None
    events = kid_parent_events(path, provider)
    files = claude_kid_files(path) if provider == "claude" else agy_kid_files(thread, root, summaries) if provider == "agy" else codex_kid_files(path, thread, root)
    rows, seen = [], set()
    for child, link, agent in files:
        try:
            info = child.stat()
            parent = events.get(link) or next((v for v in events.values() if agent and v.get("agent") == agent), None)
            tail = claude_kid_tail(child) if provider == "claude" else agy_kid_tail(child) if provider == "agy" else codex_kid_tail(child)
        except OSError: continue
        if provider == "codex":
            meta = kid_meta(provider, root, child, info)
            if not meta: continue
            parent = events.get(meta.get("role") or "")
            if parent: seen.add(meta["role"])
        elif provider == "agy":
            meta = safe_entry(provider, root, child, summaries=summaries)
            if not meta: continue
            status = (summaries.get(agent) or {}).get("status", "")
            running = False if (status == "CASCADE_RUN_STATUS_IDLE" and tail != "busy") else True if (status == "CASCADE_RUN_STATUS_RUNNING" and now - info.st_mtime < KIDS_QUIET) else kid_running(now - info.st_mtime, info.st_mtime, tail, None)
            rows.append({"running": running, "at": info.st_mtime, "path": child, "info": info, "meta": meta})
            continue
        else:
            meta = None
            if link: seen.add(link)
            if parent and parent.get("agent"): seen.add(parent["agent"])
        running = kid_running(now - info.st_mtime, info.st_mtime, tail, parent)
        rows.append({"running": running, "at": info.st_mtime, "path": child, "info": info, "meta": meta})
    starting = [dict(provider=provider, thread="", parent=thread, id="", cwd="", title=v.get("d") or "子 Agent", role=v.get("role") or "",
                     modified=v["at"], running=True, state="starting")
                for k, v in events.items() if v.get("s") == "open" and k not in seen and v.get("agent") not in seen and now - v.get("at", 0) < KIDS_STARTING]
    rows.sort(key=lambda r: (not r["running"], -r["at"]))
    items, live = list(starting), 0
    for row in rows[:max(0, KIDS_LIST - len(items))]:
        meta = row["meta"] or kid_meta(provider, root, row["path"], row["info"])
        if not meta: continue
        item = dict(public_record(meta), running=row["running"], state="running" if row["running"] else "done")
        # What the newest running ones are doing right now (their own tail; a few ms each).
        if row["running"] and live < KIDS_LIVE:
            live += 1
            try: item.update(kid_activity(row["path"], provider))
            except (OSError, ValueError): pass
        items.append(item)
    running = sum(1 for r in rows if r["running"]) + len(starting)
    # Same stamp = same answer: which sub-agents exist, which run, how the newest ones look.
    stamp = hashlib.sha256(json.dumps([path.stat().st_size, [(r["path"].name, r["running"]) for r in rows], [x.get("title") for x in items]],
                                      ensure_ascii=False).encode()).hexdigest()[:20]
    waiting = provider == "claude" and running > 0 and claude_waiting_on_kid(path)
    return {"total": len(rows) + len(starting), "running": running, "items": items, "stamp": stamp, "waiting": waiting}


def kid_activity(path, provider):
    """A running sub-agent's current step from its own tail (≤ KIDS_TAIL bytes, read-only): the glance
    activity (tool call with its verb, or the note it just wrote), when its current task started, and
    how many of this task's commands ran / failed."""
    messages, _ = glance_tail(path, provider, KIDS_TAIL)
    summary = glance_summary(messages)
    out = {}
    if summary.get("activity"): out["activity"] = summary["activity"]
    if (summary.get("task") or {}).get("at"): out["started"] = summary["task"]["at"]
    turn = summary.get("turn") or {}
    if turn.get("tools"): out["tools"] = turn["tools"]
    if turn.get("failed"): out["failed"] = turn["failed"]
    return out


def kids_for_item(item, path=None):
    """Glance / remote entry: the report for one record named by provider, thread and record id."""
    path = path or glance_path(item)
    if not path: return None
    report = kids_report(path, item["provider"], item["thread"])
    if item.get("kids_stamp") == report["stamp"] and not report["running"]: return {"same": True}
    return report


def attach_kids(result, catalog, request):
    """History pages also carry the record's sub-agents, so an open chat stays current."""
    if "before" in request: return result
    entry = next((x for x in catalog if x["id"] == request.get("record_id")), None)
    if not entry: return result
    try:
        result["kids"] = kids_report(entry["_path"], entry["provider"], entry["thread"])
        if entry.get("parent"): result["kid"] = kid_self(entry)
        result["bg"] = bg_report(entry["_path"], entry["provider"], entry["thread"])
    except OSError: pass
    finally: kids_save()
    return result


def remote_kids(items):
    """ch panes: one read per remote account (all its panes together), accounts in parallel,
    through the same verified remote helper as history."""
    out, groups, routes, memo = {}, {}, {}, {}
    for item in items:
        context = item["remote"]; key = item["key"]
        try:
            ckey = json.dumps(context, sort_keys=True)
            if ckey not in routes: routes[ckey] = route_for_context(context, memo)
            route = routes[ckey]
        except (BridgeError, KeyError, TypeError) as exc:
            out[key] = {"kids_error": str(exc)[:200]}; continue
        prefix = "remote:" + route["key"] + ":"; record = item.get("record_id")
        if not isinstance(record, str) or not record.startswith(prefix) or not re.fullmatch(r"[a-f0-9]{64}", record[len(prefix):]):
            out[key] = {"kids_error": "Invalid remote history record"}; continue
        group = groups.setdefault(json.dumps(route["ssh"]), {"route": route, "items": [], "places": {}})
        group["items"].append({"key": key, "provider": item.get("provider"), "thread": item.get("thread"), "record_id": record[len(prefix):],
                               "kids_stamp": item.get("kids_stamp"), "kids": bool(item.get("kids")), "ask": bool(item.get("ask")),
                               "ask_stamp": item.get("ask_stamp"), "bg": bool(item.get("bg")), "bg_stamp": item.get("bg_stamp")})
        group["places"][key] = (route, context)
    def run(group):
        try: return remote_read(group["route"], {"op": "kids", "items": group["items"]}, 12).get("kids", {})
        except BridgeError as exc: return exc
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=max(1, min(8, len(groups)))) as pool:
        answers = list(pool.map(run, groups.values()))
    for group, data in zip(groups.values(), answers):
        for x in group["items"]:
            if isinstance(data, BridgeError): out[x["key"]] = {"kids_error": str(data)[:200]}; continue
            report = data.get(x["key"]) if isinstance(data, dict) else None
            if not isinstance(report, dict): out[x["key"]] = {"kids_error": "远端没有返回子 Agent"}; continue
            route, context = group["places"][x["key"]]
            check = report.pop("ask_check", None); bg = report.pop("bg_check", None)
            if isinstance(report.get("items"), list):
                report["items"] = [wrap_remote_record(r, route, context) if r.get("id") else r for r in report["items"] if isinstance(r, dict)]
            entry = {"kids": report} if x["kids"] else {}
            if isinstance(bg, dict): entry["bg"] = bg
            if isinstance(check, dict):
                entry.update({k: check[k] for k in ("ask", "ask_stamp", "ask_same") if k in check})
            out[x["key"]] = entry
    return out


def remote_kids_main(items):
    """Runs on the other computer."""
    out = {}
    for item in items[:GLANCE_ITEMS] if isinstance(items, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("key"), str): continue
        try:
            path = glance_path(item)
            if not path: out[item["key"]] = {"missing": True}; continue
            report = kids_for_item(item, path) if item.get("kids", True) else {}
            if item.get("ask"): report["ask_check"] = ask_state(path, item)
            if item.get("bg"): report["bg_check"] = bg_for_item(item, path)
            out[item["key"]] = report
        except OSError: out[item["key"]] = {"missing": True}
    kids_save()
    return {"kids": out}


# ─── Background work ("bg"): shells, monitors and terminals an agent left running ──────
# Like sub-agents, background work runs after the agent's turn ends: Herdr reads "idle"/"done"
# while a build or a watch loop still runs. This answers, read-only and from the agent's own
# transcript, which background tasks a conversation started and which still run.
#   Claude Code: a Bash tool_use (run_in_background, or moved to the background after its timeout
#     or by the person) gets a result with toolUseResult.backgroundTaskId and the text "Output is
#     being written to: <tmp>/claude-<uid>/<project>/<session>/tasks/<id>.output". A Monitor
#     tool_use gets toolUseResult {taskId, timeoutMs, persistent}. <task-notification> rows close
#     them: <status>completed|failed|stopped|killed</status>, "exit code N" in the summary,
#     <output-file>; a Monitor's events arrive as notifications with an <event> and no status
#     ("[Monitor expired …]" ends it); after a restart one "__orphan_summary__" notification
#     lists every task id that did not finish. Stopping one from Claude's UI leaves no marker, so
#     an open shell or monitor whose output file no process holds any more (/proc fds) has ended.
#   Codex: an exec_command whose process outlives its yield answers with a session id
#     ("session_id":N in code mode, "Process running with session ID N" otherwise): a background
#     terminal. The CommandExecution item_completed with process_id N (exit_code, status) ends it.
#     Codex writes no output file; the newest output it saw is in the rollout.
# Parents are scanned incrementally with byte filters (state kept beside the sub-agent state),
# so a poll costs a stat and the new bytes. Counts only; nothing is ever sent to a task.
BG_LIST = 20
BG_TASKS = 80              # remembered per conversation (oldest finished ones go first)
BG_PEND = 40               # Bash/Monitor calls waiting for their result
BG_OPEN = 12 * 3600        # an open task with no end record counts as running at most this long
BG_CODEX_OPEN = 6 * 3600
BG_GRACE = 15              # just launched: its output file may not be held yet
BG_EVENTS = 1500           # a monitor's newest event text kept in the state
BG_OUTPUT = 65_536         # bgOutput: the tail of an output file
BG_LINE = 8_000_000        # bgOutput (Codex): the rollout line holding the output
CLAUDE_BG_MARKS = re.compile(rb'"name":\s*"(?:Bash|Monitor)"|"backgroundTaskId"|Monitor started|<task-notification>')
CODEX_BG_MARKS = re.compile(rb'exec_command|session_id|Process running with session ID|"CommandExecution"')
BG_PATH_RE = re.compile(r"Output is being written to: (/[^\s]{1,600}?\.output)")
BG_EXIT_RE = re.compile(r"exit code (-?\d{1,4})")
BG_SESSION_RE = re.compile(r'"session_id"\s*:\s*(\d{1,10})|Process running with session ID (\d{1,10})')
BG_CMD_RE = re.compile(r'exec_command\(\s*\{\s*"?cmd"?\s*:\s*"((?:[^"\\]|\\.){0,4000})"')
BG_TAG_RE = {k: re.compile(r"<%s>(.*?)</%s>" % (k, k), re.S) for k in ("status", "summary", "output-file", "event")}
BG_ID_RE = re.compile(r"<task-id>([\w.:-]{1,80})</task-id>")
BG_TASK_ID = re.compile(r"[\w.-]{1,80}")
BG_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def bg_label(text, limit=160):
    """One short line for a command or description."""
    text = ANSI_RE.sub("", str(text or "")).strip()
    line = next((x.strip() for x in text.split("\n") if x.strip()), "")
    line = BG_CTRL_RE.sub("", line)
    return line[:limit - 1] + "…" if len(line) > limit else line


def bg_clean(text):
    """Output for the phone: colours and cursor moves dropped, carriage-return redraws collapsed
    to their final state, control characters removed. Plain text only."""
    text = ANSI_RE.sub("", text.replace("\r\n", "\n"))
    text = "\n".join(x.rsplit("\r", 1)[-1] for x in text.split("\n"))
    return BG_CTRL_RE.sub("", text.replace("\t", "    "))


def bg_unescape(text):
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').replace("&#39;", "'").replace("&amp;", "&")


def bg_task(tasks, key, **fields):
    """Create or update one task, newest last; bounded, finished ones dropped first."""
    old = tasks.pop(key, None) or {}
    tasks[key] = dict(old, **{k: v for k, v in fields.items() if v is not None})
    if len(tasks) > BG_TASKS:
        done = [k for k, v in tasks.items() if v.get("s") != "open"]
        for k in (done or list(tasks))[:len(tasks) - BG_TASKS]: del tasks[k]
    return tasks[key]


def bg_pend(pend, key, value):
    pend.pop(key, None); pend[key] = value
    for k in list(pend)[:max(0, len(pend) - BG_PEND)]: del pend[k]


def claude_bg_note(note, tasks, at):
    """A <task-notification>: an end record, a monitor event or the after-restart orphan list."""
    ids = BG_ID_RE.findall(note)
    tag = {k: (r.search(note) or [None, None])[1] for k, r in BG_TAG_RE.items()}
    status = (tag["status"] or "").strip()
    summary = bg_unescape(tag["summary"] or "")
    if ids and ids[-1].startswith("__orphan_summary__"):
        listed = set(re.findall(r"[\w.-]{1,80}", summary.split("Task ids:", 1)[1])) if "Task ids:" in summary else set(ids)
        for key in ids[:-1] + sorted(listed):
            if key in tasks and tasks[key].get("s") == "open": bg_task(tasks, key, s="killed", end=at)
        return
    key = ids[0] if ids else None
    if key not in tasks: return
    task = tasks[key]
    out = (tag["output-file"] or "").strip()
    if out and len(out) <= 600 and not task.get("out"): task["out"] = bg_unescape(out)
    event = tag["event"]
    if event is not None and not status:
        text = bg_unescape(event).strip()
        mark = hashlib.sha256(text.encode()).hexdigest()[:10]
        seen = task.get("eh") or []
        if mark not in seen:
            task["eh"] = (seen + [mark])[-12:]
            task["ev"] = (str(task.get("ev") or "") + "\n" + text).strip()[-BG_EVENTS:]
            task["n"] = int(task.get("n") or 0) + 1
        task["last"] = at
        if "Monitor expired" in text or "Monitor timed out" in text: bg_task(tasks, key, s="completed", end=at)
        return
    if status in ("completed", "failed", "stopped", "killed"):
        code = BG_EXIT_RE.search(summary)
        state = "killed" if status in ("stopped", "killed") else status
        if code and state == "completed" and int(code.group(1)) != 0: state = "failed"
        bg_task(tasks, key, s=state, end=at, x=int(code.group(1)) if code else None)


def claude_bg_row(row, entry):
    tasks, pend = entry["t"], entry["p"]
    at = iso_epoch(row.get("timestamp"))
    kind = row.get("type")
    notes = []
    if kind == "queue-operation" and row.get("operation") == "enqueue": notes.append(row.get("content"))
    elif kind == "attachment" and isinstance(row.get("attachment"), dict) and row["attachment"].get("type") == "queued_command": notes.append(row["attachment"].get("prompt"))
    elif kind == "assistant":
        content = (row.get("message") or {}).get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict) or block.get("type") != "tool_use" or block.get("name") not in ("Bash", "Monitor") or not block.get("id"): continue
            args = block.get("input") if isinstance(block.get("input"), dict) else {}
            bg_pend(pend, str(block["id"])[:120], {"k": "shell" if block["name"] == "Bash" else "monitor", "at": at,
                                                   "d": bg_label(args.get("description")), "c": bg_label(args.get("command"), 300)})
    elif kind == "user":
        content = (row.get("message") or {}).get("content")
        if isinstance(content, str): notes.append(content)
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict): continue
            if block.get("type") == "text": notes.append(block.get("text"))
            if block.get("type") != "tool_result" or block.get("tool_use_id") not in pend: continue
            use = pend.pop(block["tool_use_id"])
            meta = row.get("toolUseResult") if isinstance(row.get("toolUseResult"), dict) else {}
            text = block["content"] if isinstance(block.get("content"), str) else text_content(block.get("content", ""))
            key = meta.get("backgroundTaskId") if use["k"] == "shell" else meta.get("taskId")
            if not isinstance(key, str) or not BG_TASK_ID.fullmatch(key) or block.get("is_error"): continue
            path = BG_PATH_RE.search(text)
            bg_task(tasks, key, k=use["k"], at=at or use["at"], d=use["d"], c=use["c"], s="open", u=str(block["tool_use_id"])[:120],
                    out=path.group(1) if path else None, to=int(meta["timeoutMs"]) // 1000 if isinstance(meta.get("timeoutMs"), int) else None,
                    p=True if meta.get("persistent") is True else None, auto=True if meta.get("timedOutAfterMs") else None)
    for note in notes:
        if isinstance(note, str) and note.lstrip().startswith("<task-notification>"):
            for part in note.split("<task-notification>")[1:]: claude_bg_note(part, tasks, at)


def codex_bg_text(value):
    """The text of a tool output (plain string or code mode's list of text items)."""
    if isinstance(value, str): return value
    if isinstance(value, list): return "\n".join(str(x.get("text", "")) for x in value if isinstance(x, dict))
    return ""


def codex_bg_cmds(raw):
    """Commands an exec call started, in order (code mode: JS calling tools.exec_command)."""
    out = []
    for m in BG_CMD_RE.finditer(raw or ""):
        try: out.append(json.loads('"' + m.group(1) + '"'))
        except ValueError: out.append(m.group(1))
    return out


def codex_bg_row(row, entry, offset):
    tasks, pend = entry["t"], entry["p"]
    at = iso_epoch(row.get("timestamp"))
    value = row.get("payload") or {}
    kind = value.get("type")
    if row.get("type") == "response_item" and kind in ("custom_tool_call", "function_call"):
        name, raw = value.get("name"), value.get("arguments", value.get("input", ""))
        cmds = []
        if name == "exec_command":
            try: args = json.loads(raw) if isinstance(raw, str) else raw
            except ValueError: args = {}
            if isinstance(args, dict) and isinstance(args.get("cmd"), (str, list)):
                cmds.append(" ".join(args["cmd"]) if isinstance(args["cmd"], list) else args["cmd"])
        elif isinstance(raw, str) and "exec_command" in raw: cmds = codex_bg_cmds(raw)
        if value.get("call_id"): bg_pend(pend, str(value["call_id"])[:120], {"c": [bg_label(c, 300) for c in cmds[:8]], "at": at})
    elif row.get("type") == "response_item" and kind in ("custom_tool_call_output", "function_call_output"):
        text = codex_bg_text(value.get("output"))
        found = []
        for m in BG_SESSION_RE.finditer(text):
            key = m.group(1) or m.group(2)
            if key not in found: found.append(key)
        if not found: return
        call = pend.get(value.get("call_id")) or {}
        cmds = call.get("c") or []
        fresh = [k for k in found if not (k in tasks and tasks[k].get("s") == "open")]
        for key in found:
            if key in fresh:
                # Several commands in one call: their order is the order of their outputs.
                i = fresh.index(key)
                cmd = cmds[i] if len(cmds) == len(fresh) else cmds[0] if len(cmds) == 1 and len(fresh) == 1 else ""
                bg_task(tasks, key, k="terminal", at=at, d="", c=cmd, s="open", x=None, ln=offset, lo=0, end=0)
            else: tasks[key]["ln"] = offset
            # The newest line where this terminal printed something (an empty poll keeps the old one).
            if re.search(r'"session_id"\s*:\s*' + key + r'\b[^{}]*"output"\s*:\s*"[^"]|session ID ' + key + r'\b[\s\S]*Output:\s*\S', text): tasks[key]["lo"] = offset
    elif row.get("type") == "event_msg" and kind == "item_completed":
        item = value.get("item") if isinstance(value.get("item"), dict) else {}
        key = str(item.get("process_id") or "")
        if item.get("type") != "CommandExecution" or key not in tasks or tasks[key].get("s") != "open": return
        code = item.get("exit_code") if isinstance(item.get("exit_code"), int) else None
        command = item.get("command")
        task = bg_task(tasks, key, s="failed" if item.get("status") == "failed" or (code or 0) != 0 else "completed", x=code, end=at, ln=offset,
                       lo=offset if str(item.get("aggregated_output") or "").strip() else None)
        if not task.get("c") and isinstance(command, list) and command: task["c"] = bg_label(command[-1], 300)


def bg_events(path, provider):
    """{"t": tasks, "p": pending calls} for a transcript, read incrementally like the sub-agents."""
    state = kids_state(); info = path.stat()
    key = hashlib.sha256((provider + ":" + str(path)).encode()).hexdigest()[:32]
    entry = state["bg"].get(key)
    if not isinstance(entry, dict) or entry.get("ino") != info.st_ino or entry.get("off", 0) > info.st_size \
            or not isinstance(entry.get("t"), dict) or not isinstance(entry.get("p"), dict):
        entry = {"ino": info.st_ino, "off": 0, "t": {}, "p": {}}
    entry["used"] = time.time()
    state["bg"][key] = entry; state["dirty"] = True
    if entry["off"] >= info.st_size: return entry
    marks = CLAUDE_BG_MARKS if provider == "claude" else CODEX_BG_MARKS
    with path.open("rb") as stream:
        stream.seek(entry["off"])
        data = stream.read(min(KIDS_SCAN, info.st_size - entry["off"]))
    end = data.rfind(b"\n") + 1
    at = 0
    for line in data[:end].split(b"\n"):
        offset = entry["off"] + at; at += len(line) + 1
        if not line or not marks.search(line): continue
        try: row = json.loads(line)
        except (ValueError, UnicodeError): continue
        if not isinstance(row, dict): continue
        try:
            if provider == "claude": claude_bg_row(row, entry)
            else: codex_bg_row(row, entry, offset)
        except (AttributeError, TypeError, ValueError): continue
    entry["off"] += end
    return entry


def bg_held():
    """Paths of files our own processes hold open (Linux /proc), or None when that is unknowable."""
    if not os.path.isdir("/proc/self/fd"): return None
    uid, out = os.getuid(), set()
    try: pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError: return None
    for pid in pids:
        try:
            if os.stat("/proc/" + pid).st_uid != uid: continue
            fds = os.listdir("/proc/%s/fd" % pid)
        except OSError: continue
        for fd in fds:
            try: target = os.readlink("/proc/%s/fd/%s" % (pid, fd))
            except OSError: continue
            if target.endswith(".output"): out.add(target)
    return out


def bg_output_path(task, key, thread):
    """The task's recorded output file when it is exactly <tmp>/claude-<our uid>/<project>/<this
    session>/tasks/<this id>.output, the claude-<uid> folder is ours and nothing at or below it is
    a symlink (the system's own /tmp may be one, e.g. macOS /private/tmp); else None. Returned
    resolved, so it compares with what /proc says a process holds."""
    raw = task.get("out")
    if not isinstance(raw, str) or not raw.startswith("/") or len(raw) > 600 or "\x00" in raw: return None
    path = Path(raw)
    if path.name != key + ".output" or path.parent.name != "tasks" or path.parent.parent.name != thread: return None
    if len(path.parents) < 5 or path.parents[3].name != "claude-%d" % os.getuid() or ".." in path.parts: return None
    base = path.parents[3]
    try:
        info = os.lstat(base)
        if not stat_module.S_ISDIR(info.st_mode) or info.st_uid != os.getuid(): return None
        real = os.path.realpath(raw)
        if real != os.path.join(os.path.realpath(base), str(path.relative_to(base))): return None
    except (OSError, ValueError): return None
    return Path(real)


def bg_state(task, key, provider, thread, now, held):
    """running | completed | failed | killed | ended | unknown for one task."""
    s = task.get("s")
    if s != "open": return s if s in ("completed", "failed", "killed") else "unknown"
    age = now - (task.get("at") or 0)
    if provider == "codex": return "running" if age < BG_CODEX_OPEN else "unknown"
    if task.get("k") == "monitor" and not task.get("p") and task.get("to") and age > task["to"] + 120: return "unknown"
    if age >= BG_OPEN: return "unknown"
    if held is not None and age > BG_GRACE:
        # Claude's UI can stop a task without writing anything: then no process holds its file.
        path = bg_output_path(task, key, thread)
        if path is not None:
            if str(path) not in held: return "ended"
        elif not any(x.endswith("/" + thread + "/tasks/" + key + ".output") for x in held): return "ended"
    return "running"


def bg_report(path, provider, thread, now=None):
    """{total, running, hold, items[≤BG_LIST], stamp}. Running first, then newest. `hold`: running
    tasks that will wake the agent again (Claude's shells and its monitors with a timeout)."""
    if provider not in ("claude", "codex") or not path: return {"total": 0, "running": 0, "hold": 0, "items": [], "stamp": ""}
    now = now or time.time()
    tasks = bg_events(path, provider)["t"]
    held = bg_held() if provider == "claude" and any(v.get("s") == "open" for v in tasks.values()) else None
    rows = []
    for key, task in tasks.items():
        state = bg_state(task, key, provider, thread, now, held)
        item = {"id": key, "kind": task.get("k") or "shell", "title": task.get("d") or task.get("c") or (("终端 #" + key) if provider == "codex" else key),
                "command": task.get("c") or "", "started": task.get("at") or 0, "state": state, "running": state == "running"}
        if task.get("x") is not None: item["exit"] = task["x"]
        if task.get("end"): item["ended"] = task["end"]
        if task.get("p"): item["persistent"] = True
        if task.get("to"): item["timeout"] = task["to"]
        if task.get("n"): item["events"] = task["n"]
        if task.get("auto"): item["auto"] = True
        item["output"] = bool(bg_output_path(task, key, thread) or task.get("ev") or task.get("ln"))
        rows.append(item)
    rows.sort(key=lambda r: (not r["running"], -(r["started"] or 0)))
    running = [r for r in rows if r["running"]]
    hold = sum(1 for r in running if provider == "claude" and (r["kind"] == "shell" or not r.get("persistent")))
    items = rows[:BG_LIST]
    stamp = hashlib.sha256(json.dumps([[r["id"], r["state"], r.get("exit"), r.get("events")] for r in items], ensure_ascii=False).encode()).hexdigest()[:20]
    return {"total": len(rows), "running": len(running), "hold": hold, "items": items, "stamp": stamp}


def bg_for_item(item, path):
    report = bg_report(path, item["provider"], item["thread"])
    if item.get("bg_stamp") and item["bg_stamp"] == report["stamp"]: return {"same": True, "running": report["running"], "hold": report["hold"]}
    return report


def bg_tail_file(path):
    """The last BG_OUTPUT bytes of a regular file we own, opened without following symlinks."""
    try: fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError as exc: raise BridgeError("输出文件已经不在了") from exc
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat_module.S_ISREG(info.st_mode) or info.st_uid != os.getuid(): raise BridgeError("不是这个任务的输出文件")
        start = max(0, info.st_size - BG_OUTPUT)
        stream.seek(start); data = stream.read(BG_OUTPUT)
    if start and b"\n" in data[:4096]: data = data[data.index(b"\n") + 1:]
    return data.decode("utf-8", "replace"), info.st_size, start > 0, info.st_mtime


def codex_bg_line_output(path, offset, key):
    """The output a Codex rollout line shows for one terminal (newest chunk or the final output)."""
    with path.open("rb") as stream:
        stream.seek(offset); line = stream.readline(BG_LINE)
    try: row = json.loads(line)
    except (ValueError, UnicodeError): return ""
    value = row.get("payload") or {} if isinstance(row, dict) else {}
    item = value.get("item") if isinstance(value.get("item"), dict) else None
    if item and str(item.get("process_id")) == key: return str(item.get("aggregated_output") or "")
    text, parts = codex_bg_text(value.get("output")), []
    for piece in (text.split("\n") if text.lstrip().startswith("{") else [text]):
        try: chunk = json.loads(piece)
        except ValueError: chunk = None
        if isinstance(chunk, dict):
            if str(chunk.get("session_id")) == key and isinstance(chunk.get("output"), str): parts.append(chunk["output"])
        elif "session ID " + key in piece: parts.append(piece.split("Output:", 1)[-1])
    if not parts and isinstance(value.get("output"), list):
        for x in value["output"]:
            try: chunk = json.loads(x.get("text", "")) if isinstance(x, dict) else None
            except ValueError: chunk = None
            if isinstance(chunk, dict) and str(chunk.get("session_id")) == key and isinstance(chunk.get("output"), str): parts.append(chunk["output"])
    return "\n".join(parts)


def bg_output(item, path):
    """bgOutput: the output of one background task this transcript started, read-only."""
    key = item.get("task")
    if not isinstance(key, str) or not BG_TASK_ID.fullmatch(key): raise BridgeError("Invalid background task")
    provider, thread = item["provider"], item["thread"]
    task = bg_events(path, provider)["t"].get(key)
    if not task: raise BridgeError("这段对话里没有这个后台任务")
    out = {"task": key, "kind": task.get("k") or "shell", "state": bg_state(task, key, provider, thread, time.time(), None if provider == "codex" else bg_held())}
    file = bg_output_path(task, key, thread) if provider == "claude" else None
    if file is not None and (task.get("k") != "monitor" or os.path.exists(file)):
        text, size, cut, mtime = bg_tail_file(str(file))
        return dict(out, source="file", text=bg_clean(text), size=size, truncated=cut, mtime=mtime, path=str(file))
    if provider == "claude" and task.get("ev"):
        return dict(out, source="events", text=bg_clean(task["ev"]), truncated=int(task.get("n") or 0) > 1 and len(task["ev"]) >= BG_EVENTS - 200)
    if provider == "codex" and isinstance(task.get("ln"), int):
        text = codex_bg_line_output(path, task.get("lo") or task["ln"], key)
        cut = len(text.encode()) > BG_OUTPUT
        if cut: text = text.encode()[-BG_OUTPUT:].decode("utf-8", "replace")
        return dict(out, source="transcript", text=bg_clean(text), truncated=cut)
    if provider == "claude" and task.get("out"): raise BridgeError("输出文件不在这个任务自己的目录里，不读取")
    return dict(out, source="none", text="")


def bg_output_request(request):
    """bgOutput: this computer, or the other computer of a ch route (same rules there)."""
    item = {k: request.get(k) for k in ("provider", "thread", "record_id", "cwd", "task")}
    if request.get("remote") is not None:
        context = request["remote"]; route = route_for_context(context); prefix = "remote:" + route["key"] + ":"
        record = item.get("record_id")
        if not isinstance(record, str) or not record.startswith(prefix) or not re.fullmatch(r"[a-f0-9]{64}", record[len(prefix):]):
            raise BridgeError("Invalid remote history record")
        data = dict(item, op="bgOutput", record_id=record[len(prefix):])
        return remote_read(route, data, 20)
    return bg_output_main(item)


def bg_output_main(item):
    """Runs where the transcript is."""
    try:
        path = glance_path(item)
        if not path: raise BridgeError("历史记录已不存在，请刷新列表")
        return bg_output(item, path)
    finally: kids_save()


# The agent's own footer counts its background work (when it shows them): Claude "· 3 shells",
# Codex "2 background terminals running"; other agents when their footer uses the same words.
SCREEN_BG_RE = re.compile(r"(\d{1,3})\s+(?:active\s+)?(shells?|monitors?|background\s+(?:terminals?|tasks?|shells?|jobs?|processes))\b", re.I)


def screen_bg(text):
    """{"count", "words"} from the bottom lines of a screen, or None when they name no background work."""
    total, words = 0, []
    for line in screen_lines(text)[-6:]:
        for m in SCREEN_BG_RE.finditer(line):
            total += int(m.group(1)); words.append(m.group(0)[:40])
    return {"count": total, "words": words} if words else None


# ─── What the agent says it is doing ─────────────────────────────────────────────────────
# The agent's own live status line, read from the same screen read the chat already makes, so the
# phone can say "Ionizing… 42s ↓ 1.2k tokens" the way the agent does. Read-only; nothing here
# decides the state (Herdr / the screen rules above still do). Formats seen on screen:
#   Claude Code 2.x  "✽ Ionizing… (42s · ↓ 1.2k tokens · esc to interrupt)", "· Ionizing… (4s · ↓ 28 tokens)",
#                    "✢ Compacting conversation… (34s)", "✶ Ionizing… (esc to interrupt · ctrl+t to show todos)"
#   Codex 0.16x      "• Working (12s • esc to interrupt)", "◦ Exploring the code (1m 02s • esc to interrupt)"
# A finished line ("✻ Crunched for 7s", "• Ran npm test") has neither the ellipsis nor the interrupt
# hint and is not activity. Only the bottom of the screen counts, the newest match wins.
SCREEN_ACTIVITY_RE = re.compile(r"^\s*[·•◦✢✳✶✻✽*∗⏺\u2801-\u28ff]\s+(?P<verb>[^\s(…][^(…]{0,60}?)\s*(?P<dots>…|\.\.\.)?\s*(?:\((?P<inner>[^()]{0,160})\))?\s*$")
SCREEN_TIME_RE = re.compile(r"^(?:(\d{1,3})h\s*)?(?:(\d{1,4})m\s*)?(?:(\d{1,5})s)?$")
SCREEN_UNDER_RE = re.compile(r"^\s+(?:⎿|[◻◼☐☑☒✔✓□■]|Tip:|…)|^\s*└\s+|^\s{4,}\S")
SCREEN_TOKENS_RE = re.compile(r"([↑↓])\s*([\d.,]{1,9}\s?[kKmM]?)\s*tokens?\b")


def screen_activity(text):
    """{"verb", "seconds"?, "tokens"?, "dir"?, "thinking"?, "line"} from the agent's live status line at
    the bottom of a screen, or None when there is none (idle, a dialog, a finished line)."""
    lines = screen_lines(text)
    # Claude and Antigravity draw it just above their input box (a todo list or tip may sit between):
    # only those lines count, so a bullet in the conversation above never reads as activity.
    rules = [i for i, x in enumerate(lines) if RULE_RE.match(x)]
    box = next((rules[k - 1] for k in range(len(rules) - 1, 0, -1)
                if any(x.lstrip().startswith(("❯", ">")) for x in lines[rules[k - 1] + 1:rules[k]])), None)
    if box is not None:
        # Walking up from the box past its todo list / tip lines, the first other line must be it.
        above = [x for x in lines[max(0, box - 14):box] if x.strip()]
        while above and SCREEN_UNDER_RE.match(above[-1]): above.pop()
        lines = above[-1:]
    else: lines = [x for x in lines if x.strip()][-8:]
    for line in reversed(lines):
        m = SCREEN_ACTIVITY_RE.match(line)
        if not m: continue
        inner = m.group("inner") or ""
        if not m.group("dots") and "interrupt" not in inner.lower(): continue
        verb = m.group("verb").strip()
        if not re.match(r"[^\W\d_]", verb): continue
        out = {"verb": verb[:60]}
        for part in re.split(r"\s+[·•]\s+", inner):
            part = part.strip(); low = part.lower()
            t = SCREEN_TIME_RE.match(part) if part else None
            if t and any(t.groups()):
                h, mi, se = (int(x or 0) for x in t.groups()); out["seconds"] = h * 3600 + mi * 60 + se; continue
            k = SCREEN_TOKENS_RE.search(part)
            if k: out["dir"], out["tokens"] = k.group(1), k.group(2).replace(" ", ""); continue
            if low.startswith("thinking") or low.startswith("thought"): out["thinking"] = True
        out["line"] = line.strip()[:160]
        return out
    return None


# ─── Agent modes ────────────────────────────────────────────────────────────
# What the agent's own footer says about its mode, read from the same screen read the chat
# already makes. Only the footer under the input box counts (never conversation text), and a
# screen without that footer (a menu, a full-screen dialog) reports nothing rather than a guess.
#
# Claude Code (2.1.x) prints one permission mode under its input box and cycles it with
# Shift+Tab: manual → accept edits → plan → [bypass, when started with it] → [auto, when
# available] → manual. A /goal is separate: "◎ /goal active (3m)" sits next to the mode.
#   ⏸ manual mode on · ← for agents
#   ⏵⏵ accept edits on (shift+tab to cycle)
#   ⏸ plan mode on (shift+tab to cycle) · ◎ /goal active (3m)
#   ⏵⏵ bypass permissions on (shift+tab to cycle) · ← 1 agent
# Codex (0.16x) cycles only its collaboration mode with Shift+Tab (Default ↔ Plan); Default
# shows nothing, Plan shows "Plan mode (shift+tab to cycle)" at the right of the status line.
# Approval presets (/approvals) are not on screen and Shift+Tab does not change them; the
# transcript's turn_context records them (glance). A Codex goal is separate as well:
# "Pursuing goal (5m)", "Goal paused (/goal resume)", …
CLAUDE_MODES = {"manual mode": "default", "accept edits": "acceptEdits", "plan mode": "plan", "auto mode": "auto",
                "bypass permissions": "bypassPermissions", "don't ask": "dontAsk"}
AGY_MODES = {"default": "default", "accept-edits": "acceptEdits", "accept edits": "acceptEdits",
             "auto": "auto", "plan": "plan", "bypass": "bypassPermissions", "bypass permissions": "bypassPermissions"}
AGY_MODE_RE = re.compile(r"(?:^|\s)(default|accept[- ]edits|auto|plan|bypass(?: permissions)?)(?=\s*·|\s*$)", re.I)
AGY_FOOTER_RE = re.compile(r"(?i)\?\s*for shortcuts|esc to cancel|esc to interrupt|\b(?:default|accept[- ]edits|auto|plan|bypass)\s*·")
AGY_MENU_ROW = re.compile(r"^>[ \t]*\d{1,2}\.[ \t]")
CLAUDE_MODE_RE = re.compile(r"(?:⏵⏵|⏸)\s*(manual mode|accept edits|plan mode|auto mode|bypass permissions|don't ask)(?: on)?")
CLAUDE_GOAL_RE = re.compile(r"/goal active(?: \(([^)]{1,20})\))?")
CODEX_PLAN_RE = re.compile(r"\b(Plan|Pair Programming|Execute) mode\b(?: \(shift ?\+ ?tab to cycle\))?")
CODEX_GOALS = (("Pursuing goal", "active"), ("Goal paused", "paused"), ("Goal stalled", "blocked"),
               ("Goal hit usage limits", "usage_limited"), ("Goal unmet", "unmet"), ("Goal achieved", "complete"))
CODEX_GOAL_RE = re.compile(r"(Pursuing goal|Goal paused|Goal stalled|Goal hit usage limits|Goal unmet|Goal achieved)(?: \(([^)]{1,30})\))?")
CODEX_FOOTER_RE = re.compile(r"for shortcuts|esc to interrupt|Context \d+% used|% context left|to cycle\)|tab to queue")
CODEX_MENU_ROW = re.compile(r"^›[ \t]*\d{1,2}\.[ \t]")
# Codex's own queue above the composer (seen live, Codex 0.163): a question put aside ("Queued
# follow-up inputs" with "shift+← to answer") or messages waiting for the end of the turn. Typed
# text joins that list instead of the composer, which stays on screen with its placeholder.
CODEX_QUEUED_HEAD = re.compile(r"^\s*(?:•\s*)?(?:Queued follow-up inputs|Messages to be submitted at end of turn)\s*$")
CODEX_QUEUED_HINT = re.compile(r"^\s*shift\s*\+\s*(?:←|left)\s+to answer\s*$", re.I)
RULE_RE = re.compile(r"^\s*[─━]{8,}")


def screen_lines(text):
    lines = [x.rstrip() for x in str(text or "").split("\n")]
    while lines and not lines[-1].strip(): lines.pop()
    return lines[-60:]


def claude_footer(lines):
    """Lines under Claude's input box (two rules around a ❯ line), or None when no box is on screen."""
    rules = [i for i, x in enumerate(lines) if RULE_RE.match(x)]
    for j in reversed(rules):
        before = [i for i in rules if i < j]
        if before and any(x.lstrip().startswith("❯") for x in lines[before[-1] + 1:j]):
            return lines[j + 1:j + 7]
    return None


SGR_RUN = re.compile(r"\x1b\[([0-9;:]*)m|([^\x1b])")


def sgr_chars(colored):
    """[(char, dim, reverse, fg)] for each visible character of one coloured line. fg is None (default),
    (n,) for 30–37 / 90–97, (5, n) for 256 colours or (2, r, g, b)."""
    out, dim, rev, fg = [], False, False, None
    for m in SGR_RUN.finditer(colored):
        if m.group(2) is not None:
            out.append((m.group(2), dim, rev, fg)); continue
        params = [int(x) if x.isdigit() else 0 for x in re.split("[;:]", m.group(1) or "0")]
        i = 0
        while i < len(params):
            n = params[i]
            if n == 0: dim, rev, fg = False, False, None
            elif n == 2: dim = True
            elif n == 22: dim = False
            elif n == 7: rev = True
            elif n == 27: rev = False
            elif n == 39: fg = None
            elif 30 <= n <= 37 or 90 <= n <= 97: fg = (n,)
            elif n in (38, 48, 58):
                # Extended colours carry their own numbers (a 2 there is not "dim").
                size = 2 if i + 1 < len(params) and params[i + 1] == 5 else 4 if i + 1 < len(params) and params[i + 1] == 2 else 0
                if n == 38 and size: fg = tuple(params[i + 1:i + 1 + size])
                i += size
            i += 1
    return out


def sgr_grey(fg):
    if not fg: return False
    if fg in ((90,), (5, 8)): return True
    if fg[0] == 5 and len(fg) == 2: return 232 <= fg[1] <= 250
    if fg[0] == 2 and len(fg) == 4: return max(fg[1:]) <= 200 and max(fg[1:]) - min(fg[1:]) <= 24
    return False


def placeholder_only(colored):
    """Every visible character after the prompt sign is dim or grey (a reverse-video cursor and spaces
    aside): a placeholder or a suggestion the agent drew, not text someone typed."""
    chars = [c for c in sgr_chars(colored) if c[0].strip() and c[0] != "\u00a0" and not c[2]]
    return bool(chars) and all(c[1] or sgr_grey(c[3]) for c in chars)


def codex_composer(lines):
    """Index of Codex's composer line (the last › line, with its footer under it), or None.
    While a picker is up (approval, request_user_input question, model switch) the composer is
    hidden and the last › line is the picker's pointer row ("› 1. Red"): no composer then, even
    though the question's own hint line reads "esc to interrupt" (seen live, Codex 0.163)."""
    for i in range(len(lines) - 1, max(-1, len(lines) - 25), -1):
        line = lines[i].lstrip()
        if line.startswith("›"):
            if CODEX_MENU_ROW.match(line): return None
            return i if any(CODEX_FOOTER_RE.search(x) for x in lines[i + 1:i + 13]) else None
    return None


def codex_footer(lines):
    """Lines under Codex's composer (the last › line), when they look like its footer."""
    i = codex_composer(lines)
    return None if i is None else lines[i + 1:i + 13]


def codex_crop_sidebar(lines, i, colored=None):
    """Crop only the input snapshot, leaving the terminal shown on the phone intact.
    Codex draws a │ through the blank row below the composer when its right sidebar is open.
    Require that same column on the prompt, separator and footer. A │ in typed text is data.
    """
    stop = min(len(lines), i + 13)
    separator = next((j for j in range(stop - 1, i, -1) if re.match(r"^ +│", lines[j])), None)
    if separator is None: return
    column = lines[separator].index("│")

    def gutter(row):
        start = width = 0
        for match in re.finditer("│", row):
            width += screen_cells(row[start:match.start()])
            if width == column: return match.start()
            if width > column: break
            width += 1
            start = match.end()
        return None

    cuts = {}
    for j in range(i, stop):
        cut = gutter(lines[j])
        if cut is None: break
        cuts[j] = cut
    if not any(j > separator and CODEX_FOOTER_RE.search(lines[j][:cut]) for j, cut in cuts.items()):
        return
    # Include the queue hints just above the composer. Keep style codes for the dim hint.
    for j in range(i - 1, max(-1, i - 17), -1):
        cut = gutter(lines[j])
        if cut is None: break
        cuts[j] = cut
    for j, cut in cuts.items():
        if colored is not None:
            n = lines[j].count("│", 0, cut)
            colored[j] = "│".join(colored[j].split("│", n + 1)[:n + 1])
        lines[j] = lines[j][:cut].rstrip()


def codex_queued_inputs(lines):
    """True while Codex holds messages above its composer (a question put aside with "shift+← to
    answer", or "Messages to be submitted at end of turn"). Its composer stays on screen but typed
    text joins that list instead of the box: a prompt pasted there never lands (BoxNotSent "missing"),
    so such a screen is a dialog — the phone must wait and offer the key the screen names."""
    i = codex_composer(lines)
    if i is None: return False
    lines = list(lines)
    codex_crop_sidebar(lines, i)
    return any(CODEX_QUEUED_HEAD.match(x) or CODEX_QUEUED_HINT.match(x) for x in lines[max(0, i - 16):i])


def codex_draft(text, ansi):
    """Text already in Codex's composer ("" when empty), or None without the composer on screen.
    An empty composer shows a dim placeholder ("Ask Codex to do anything", other suggestions);
    typed text is not dim (without colours the two cannot be told apart: counted as a draft).
    A draft may span lines; a blank line separates it from the status line."""
    lines, colored = str(text or "").split("\n"), str(ansi or "").split("\n")
    if len(colored) != len(lines): colored = [""] * len(lines)
    while lines and not lines[-1].strip(): lines.pop(); colored.pop()
    i = codex_composer(lines)
    if i is None: return None
    codex_crop_sidebar(lines, i, colored)
    # Find the separator from the footer side. compose_prompt puts a blank line
    # between the caption and the attachment paths, and drafts may contain more.
    footer = next(j for j in range(len(lines) - 1, i, -1) if CODEX_FOOTER_RE.search(lines[j]))
    end = next((j for j in range(footer - 1, i, -1) if not lines[j].strip()), footer)
    body = [lines[i].lstrip()[1:], *lines[i + 1:end]]
    while len(body) > 1 and not body[-1].strip(): body.pop()
    draft = "\n".join(body).strip(" \u00a0\n\t")
    if not draft: return ""
    after = colored[i].split("›", 1)[1] if "›" in colored[i] else ""
    # A suggestion can wrap. Check the whole body so a normal continuation stays a draft.
    hint = "\n".join([after, *colored[i + 1:i + len(body)]])
    return "" if placeholder_only(hint) else draft


def agy_box_bounds(lines):
    """(top_rule, bottom_rule) of Antigravity CLI's input box (two rules around a '>' line at the
    bottom of the screen), or None when no input box is on screen."""
    rules = [i for i, x in enumerate(lines) if RULE_RE.match(x)]
    for j in reversed(rules):
        if len(lines) - 1 - j > 6: break
        before = [i for i in rules if i < j]
        if not before: break
        top = before[-1]
        if not 1 <= j - top - 1 <= 16: continue
        first = lines[top + 1].lstrip()
        if first.startswith(">") and not AGY_MENU_ROW.match(first):
            return top, j
    return None


def agy_footer(lines):
    """Lines under Antigravity CLI's input box, or None when no box is on screen."""
    bounds = agy_box_bounds(lines)
    if bounds is None: return None
    foot = lines[bounds[1] + 1:bounds[1] + 7]
    return foot if any(AGY_FOOTER_RE.search(x) for x in foot) or not any(x.strip() for x in foot) else None


def agy_draft(text, ansi):
    """Text already in Antigravity CLI's input box ("" when empty), or None without the box."""
    lines, colored = str(text or "").split("\n"), str(ansi or "").split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
        if len(colored) > len(lines): colored.pop()
    bounds = agy_box_bounds(lines)
    if bounds is None: return None
    body = list(range(bounds[0] + 1, bounds[1]))
    draft = "\n".join([lines[body[0]].lstrip()[1:]] + [lines[i] for i in body[1:]]).strip(" \u00a0\n\t")
    if not draft: return ""
    first = colored[body[0]] if len(colored) == len(lines) else ""
    after = first.split(">", 1)[1] if ">" in first else ""
    return "" if len(body) == 1 and placeholder_only(after) else draft


def shift_tab_offered(text):
    """An agent's footer (the bottom lines of its screen) names Shift+Tab as one of its keys."""
    return any(SHIFT_TAB_HINT.search(x) for x in screen_lines(text)[-8:])


def screen_modes(text, provider):
    """{agent, permission|collaboration, goal, cycle} from the footer, or None when it is not on screen.
    Other agents: {agent, generic, cycle} when their footer offers Shift+Tab, else None."""
    lines = screen_lines(text)
    if provider and provider not in ("claude", "codex", "agy"):
        return {"agent": provider, "generic": True, "cycle": True} if shift_tab_offered(text) else None
    if provider == "agy":
        foot = agy_footer(lines)
        if foot is None: return None
        joined = "\n".join(foot)
        found = AGY_MODE_RE.search(joined)
        permission = AGY_MODES.get(found.group(1).lower()) if found else ("default" if ("? for shortcuts" in joined or "esc to cancel" in joined) else None)
        return {"agent": "agy", "permission": permission, "goal": None, "cycle": True}
    if provider == "claude":
        foot = claude_footer(lines)
        if foot is None: return None
        joined = "\n".join(foot)
        found = CLAUDE_MODE_RE.search(joined)
        permission = CLAUDE_MODES[found.group(1)] if found else ("default" if "? for shortcuts" in joined else None)
        goal = CLAUDE_GOAL_RE.search(joined)
        return {"agent": "claude", "permission": permission,
                "goal": {"state": "active", "elapsed": goal.group(1) or ""} if goal else None,
                "cycle": "shift+tab to cycle" in joined or bool(found)}
    if provider == "codex":
        foot = codex_footer(lines)
        if foot is None: return None
        joined = "\n".join(foot)
        found = CODEX_PLAN_RE.search(joined)
        # A truncated status line ("…") may have pushed the right-aligned mode label out of view.
        collaboration = found.group(1).lower().replace(" ", "_") if found else (None if any(x.endswith("…") for x in foot) else "default")
        goal = CODEX_GOAL_RE.search(joined)
        return {"agent": "codex", "collaboration": collaboration,
                "goal": {"state": dict(CODEX_GOALS)[goal.group(1)], "elapsed": (goal.group(2) or "") if goal.group(1) in ("Pursuing goal", "Goal unmet", "Goal achieved") else ""} if goal else None,
                "cycle": True}
    return None


def transcript_modes(row, provider, modes):
    """Mode settings a transcript row records (the newest row wins): Claude writes permissionMode
    on user entries; Codex writes collaboration mode and approval settings in each turn_context."""
    if provider == "agy": return
    if provider == "claude":
        mode = row.get("permissionMode")
        if isinstance(mode, str) and mode in CLAUDE_MODES.values(): modes["permission"] = mode; modes["at"] = row.get("timestamp") or ""
        return
    if row.get("type") != "turn_context" or not isinstance(row.get("payload"), dict): return
    p = row["payload"]
    collab = p.get("collaboration_mode")
    if isinstance(collab, dict) and isinstance(collab.get("mode"), str) and re.fullmatch(r"[a-z_]{1,24}", collab["mode"]):
        modes["collaboration"] = collab["mode"]
    if isinstance(p.get("approval_policy"), str) and len(p["approval_policy"]) <= 24: modes["approval"] = p["approval_policy"]
    sandbox = p.get("sandbox_policy")
    if isinstance(sandbox, dict) and isinstance(sandbox.get("type"), str) and len(sandbox["type"]) <= 32: modes["sandbox"] = sandbox["type"]
    modes["at"] = row.get("timestamp") or ""


def codex_goal(thread):
    """A Codex thread's goal from its own goals database (read-only), or None."""
    files = sorted((Path.home() / ".codex").glob("goals_*.sqlite"))
    if not files or not isinstance(thread, str) or not re.fullmatch(UUID_RE, thread): return None
    try:
        with closing(sqlite3.connect("file:" + uri_quote(str(files[-1])) + "?mode=ro", uri=True, timeout=0.5)) as db:
            row = db.execute("SELECT status, objective, updated_at_ms FROM thread_goals WHERE thread_id=?", (thread,)).fetchone()
    except sqlite3.Error: return None
    if not row: return None
    return {"state": str(row[0])[:24], "objective": glance_line(str(row[1] or ""), 120), "updated": (row[2] or 0) / 1000}


# ─── Following one pane ─────────────────────────────────────────────────────
# The conversation inside a pane can change under an open chat: Claude /clear or
# /resume, Codex /new or /resume, or the agent exits and the pane is a shell again.
# `agents` with a `target` re-resolves just that pane with the same evidence order
# as the full list, without walking every other pane. Read-only.
PANE_FIELDS = ("pane_id", "terminal_id", "terminal_title", "terminal_title_stripped", "cwd", "foreground_cwd",
               "workspace_id", "tab_id")


def with_record(ref, catalog):
    """Attach the public record to a local match so the app can open it without a catalog round trip."""
    if ref.get("status") == "matched" and not ref.get("record"):
        entry = next((x for x in catalog if x["id"] == ref.get("record_id")), None)
        if entry: ref = dict(ref, record=public_record(entry))
    return ref


def resolve_one(agent, prefix, links=None):
    probe = probe_pane(agent, prefix, agent_provider(agent))
    session = ch_route_session(history_route(probe))
    if session: agent["ch_session"] = session
    catalog = []
    ref = resolve_probed(agent, prefix, probe, catalog)
    return settle_history(agent, prefix, ref, probe, links, catalog or None)


def resolve_probed(agent, prefix, probe, catalog_out):
    provider = agent_provider(agent)
    # Fast path: a local Claude keeps its runtime session dir open, and Antigravity keeps its
    # presence lock open, both reflecting /clear and /resume; locate just that file instead of scanning all.
    if provider in ("claude", "agy") and not history_route(probe) and len(probe["active"]) == 1:
        thread = next(iter(probe["active"]))
        entry = locate_thread(provider, thread, probe["cwd"] or agent.get("foreground_cwd") or agent.get("cwd") or "")
        if entry: return dict(matched(entry, "native-process"), record=public_record(entry))
        return {"status": "pending", "thread": thread, "source": "native-process", "reason": "会话刚开始，历史文件还没写出"}
    if history_route(probe):
        global _remote_deadline
        _remote_deadline = time.monotonic() + 15
        _remote_results.clear()
        try: return resolve_agent_history(agent, prefix, [], None, probe)
        finally: _remote_deadline = None
    catalog = transcript_catalog()
    catalog_out.extend(catalog)
    index = (codex_thread_names(), codex_loaded_threads()) if provider == "codex" else None
    return with_record(resolve_agent_history(agent, prefix, catalog, index, probe), catalog)


def link_history(request, prefix, links):
    """The person's own pick of the conversation a live agent shows (`link`), or `clear`. Only
    the bridge state file is written; the record must be a root conversation of the computer that
    holds this pane's history (re-listed here, never trusted from the phone)."""
    target = request.get("target")
    if not isinstance(target, str) or not re.fullmatch(r"w[A-Za-z0-9]+:p[A-Za-z0-9]+", target): raise BridgeError("Invalid pane target")
    agent = next((a for a in agents(prefix) if a.get("pane_id") == target), None)
    if not agent or request.get("identity") != agent["identity"]: raise BridgeError("Agent changed or disappeared; reload the agent list")
    if agent_provider(agent) not in TRANSCRIPT_PROVIDERS: raise BridgeError("这个 Agent 没有可关联的对话记录")
    probe = probe_pane(agent, prefix, agent_provider(agent))
    key = link_key(prefix, agent)
    entry = dict(links.get(key) or {})
    if probe.get("run") and entry.get("run") and entry["run"] != probe["run"]: entry = {}
    if request.get("clear") is True:
        entry.pop("manual", None)
        links.put(key, dict(entry, at=time.time()) if entry else None); links.save()
        return {"linked": None}
    record_id = request.get("record_id")
    if not isinstance(record_id, str) or not re.fullmatch(r"(?:remote:[a-f0-9]{24}:)?[a-f0-9]{64}", record_id): raise BridgeError("Invalid history record")
    route = history_route(probe)
    if record_id.startswith("remote:"):
        if not route or not record_id.startswith("remote:" + route["key"] + ":"): raise BridgeError("这条记录不在这个窗格连着的电脑上")
        if not probe["route"]: raise BridgeError("ch 正在重新连接远端电脑，连上后再关联")
        global _remote_deadline
        _remote_deadline = None
        records = remote_catalog(route, remote_context(agent, prefix))
    else:
        if route: raise BridgeError("这个窗格的历史在远端电脑上，不能关联本机记录")
        records = [public_record(x) for x in transcript_catalog() if not x.get("parent")]
    record = next((x for x in records if x["id"] == record_id and x.get("provider") == agent_provider(agent)), None)
    if not record: raise BridgeError("没找到这条历史记录，请刷新后再选")
    links.put(key, dict(entry, manual={"record": record, "at": time.time()}, run=probe.get("run") or entry.get("run"), pane=agent["pane_id"], at=time.time()))
    links.save()
    return {"linked": linked_ref(record, "manual")}


def follow_pane(request, prefix, links=None):
    target = request.get("target")
    if not isinstance(target, str) or not re.fullmatch(r"w[A-Za-z0-9]+:p[A-Za-z0-9]+", target):
        raise BridgeError("Invalid pane target")
    agent = next((a for a in agents(prefix) if a.get("pane_id") == target), None)
    if agent:
        if agent_provider(agent) in TRANSCRIPT_PROVIDERS: agent["history_ref"] = resolve_one(agent, prefix, links)
        state = "same" if agent["identity"] == request.get("identity") else "changed"
        return {"follow": True, "state": state, "agents": [agent], "pane": None}
    # No agent in the pane any more: tell "exited, the shell is still there" from "pane closed".
    try: live = call(prefix + ["pane", "get", target])
    except BridgeError as exc:
        if "not_found" in str(exc) or "not found" in str(exc): return {"follow": True, "state": "gone", "agents": [], "pane": None}
        raise
    pane = live.get("pane", live)
    if pane.get("pane_id") != target: return {"follow": True, "state": "gone", "agents": [], "pane": None}
    if pane.get("agent"):
        # Herdr's pane view caught an agent the list did not have yet; report it on the next poll.
        return {"follow": True, "state": "starting", "agents": [], "pane": None}
    public = {k: pane.get(k) for k in PANE_FIELDS}
    public["identity"] = identity(pane)
    return {"follow": True, "state": "exited", "agents": [], "pane": public}


# ─── Agent questions and approval menus ──────────────────────────────────────
# Claude's AskUserQuestion / permission dialogs and Codex's approval / question
# pickers are numbered TUI menus with a pointer on the focused row. The phone
# picks an option; the bridge walks the cursor there with ↑/↓, re-reads the
# screen to confirm the pointer really sits on that option, and only then
# presses Enter. Anything unexpected stops before Enter.
# Scrolling lists may put ↑/↓ in the pointer column of the first/last visible row.
MENU_ROW = re.compile(r"^(?:[↑↓][ \t]*)?(?P<ptr>[❯›>▶➤])?[ \t]*(?:[↑↓][ \t]*)?(?P<n>\d{1,2})\.[ \t]+(?P<rest>\S.*)$")
# Other agents also mark the focused row with a filled dot (Gemini CLI: "● 1. Allow once").
MENU_ROW_ANY = re.compile(r"^(?:[↑↓][ \t]*)?(?P<ptr>[❯›>▶➤●◉])?[ \t]*(?:[↑↓][ \t]*)?(?P<n>\d{1,2})\.[ \t]+(?P<rest>\S.*)$")
# Unnumbered pickers (other agents only): one pointer row among rows aligned with its text, and a
# key hint under them. The rows are numbered by position; answering re-checks every label.
ARROW_ROW = re.compile(r"^(?P<pad>[ \t]*)(?P<ptr>[❯›▶➤●◉→])[ \t]+(?P<rest>\S.{0,118})$")
ARROW_HINT = re.compile(r"(?i)↑\s*/?\s*↓|arrow keys|to navigate|navigate|to select|enter to (?:confirm|select|submit)|enter (?:confirm|select|submit)")
MENU_SUBMIT = re.compile(r"^(?P<ptr>[❯›>▶➤])?[ \t]*(?P<label>Submit answers|Submit|Next)[ \t]*$")
MENU_CHECK = re.compile(r"^(?:\[(?P<box>[ ✔✓×xX√])\]|(?P<sym>[☐☒◻◼]))[ \t]*")
# Codex's model-switch picker: "enter select · esc back".
MENU_FOOTER = re.compile(r"(?i)(enter to |esc to |to navigate|tab to |to cancel|ctrl\+\w to |press enter|↑/↓|←/→|\benter select\b|\besc back\b)")
MENU_MORE = re.compile(r"^[↑↓]\s*(\d+\s*more (above|below).*)?$")
MENU_INPUT = re.compile(r"(?i)^(type something|type your answer|other)\b")
BOX_EDGE = "│┃║"
BOX_INNER = "│┃║┌┐└┘├┤┬┴┼╭╮╰╯"
ANSWER_KEYS_LIMIT = 24
ANSWER_PAUSE, ANSWER_PATIENCE = 0.2, 4.0  # screen re-read interval / how long a TUI may take to redraw


def menu_rule(line):
    stripped = line.strip()
    return len(stripped) >= 8 and sum(c in "─━═╌┄-_" for c in stripped) >= len(stripped) * 0.8


def menu_clean(line):
    line = line.rstrip()
    # Only a dialog border at the left edge; a side panel (Claude's option preview) stays and is cut later.
    line = re.sub(r"^[ \t]{0,2}[" + BOX_EDGE + r"][ \t]?", "", line)
    return re.sub(r"[ \t]*[" + BOX_EDGE + r"]$", "", line)


def menu_norm(text):
    return re.sub(r"\s+", "", str(text or "")).lower()


def menu_loose_match(a, b):
    """Screen labels may be truncated or wrapped; compare a stable prefix."""
    a, b = menu_norm(a).rstrip("…."), menu_norm(b).rstrip("….")
    if not a or not b: return False
    size = min(len(a), len(b), 12)
    return a[:size] == b[:size]


# Codex pickers say "esc back" (no "to"): Esc closes the picker without choosing.
MENU_ESC = re.compile(r"(?i)\besc(?:ape)?\s+(?:to\s+)?(cancel|interrupt|exit|close|go back|back|dismiss)\b")
# The key hint under a dialog the agent draws instead of its input box: "enter select · esc back",
# "Press enter to confirm or esc to cancel", "Enter to select · ↑/↓ to navigate · Esc to cancel".
MENU_KEYS = re.compile(r"(?i)\benter\b\W{0,3}(?:to\s+)?(?:select|confirm|choose|submit|continue)\b|\besc(?:ape)?\b\W{0,3}(?:to\s+)?(?:back|go back|cancel|exit|close|dismiss)\b|↑\s*/?\s*↓|\bto navigate\b")
# A Codex request_user_input question (answered by the agent's own flow, not a plain picker).
MENU_NOT_PICKER = re.compile(r"(?i)submit answer|\bunanswered\b|add (?:details in )?notes")
MENU_ESC_ROW = re.compile(r"(?i)\((?:esc|escape)\)\s*$")


def menu_esc(lines, run, last_line):
    """What Esc does on this dialog, as its own hint line says: {"action": "cancel"|"interrupt"|…,
    "option": n of the row marked "(esc)" or None}. None when the screen does not say."""
    # The hint rows are read as one text: a narrow pane wraps "Esc to" / "cancel".
    found = MENU_ESC.search(" ".join(x.strip() for x in lines[last_line + 1:last_line + 14]))
    action = found.group(1).lower() if found else None
    option = next((r["n"] for r in run if MENU_ESC_ROW.search(r["label"] + " " + r["description"])), None)
    if not action and option is None: return None
    return {"action": action or "cancel", "option": option}


def arrow_run(lines):
    """The newest unnumbered picker at the bottom of the screen as menu rows, or None if unsure."""
    blank = lambda x: not x.strip()
    pointers = [i for i, x in enumerate(lines) if ARROW_ROW.match(x.rstrip()) and not menu_rule(x)]
    if not pointers: return None
    p = pointers[-1]
    found = ARROW_ROW.match(lines[p].rstrip())
    column = len(lines[p].rstrip()) - len(found["rest"])
    def row_at(i):
        line = lines[i].rstrip()
        if blank(line) or menu_rule(line) or i in pointers and i != p: return None
        if i == p: return found["rest"]
        pad = len(line) - len(line.lstrip())
        return line.strip() if pad == column and len(line.strip()) <= 118 and not ARROW_HINT.search(line) else None
    top = p
    while top > 0 and p - top < 11 and row_at(top - 1) is not None: top -= 1
    bottom = p
    while bottom + 1 < len(lines) and bottom - top < 11 and row_at(bottom + 1) is not None: bottom += 1
    if bottom == top: return None
    after = [x for x in lines[bottom + 1:] if x.strip()]
    if len(after) > 10 or not any(ARROW_HINT.search(x) for x in after[:6]): return None
    return [{"n": i - top + 1, "line": i, "ptr": i == p, "rest": row_at(i)} for i in range(top, bottom + 1)]


def screen_cells(text):
    """Terminal columns a line takes: East Asian wide/fullwidth characters take two."""
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in text)


def menu_unwrap(lines, start, end, question):
    """The whole question when the TUI wrapped it over several rows (a narrow pane): rows above
    it are joined while each one is so full that the next row's first word could not have fit.
    The pane width is taken from the widest row on screen (the dialog rules span it)."""
    if not question: return question
    index = next((i for i in range(end - 1, start - 1, -1) if lines[i].strip()[:300] == question), None)
    if index is None: return question
    width = max((screen_cells(x.rstrip()) for x in lines), default=0)
    wide = lambda c: screen_cells(c) == 2
    parts = [lines[index].strip()]
    for i in range(index - 1, max(start, index - 4) - 1, -1):
        above, below = lines[i].rstrip(), parts[0]
        if not above.strip() or menu_rule(above) or MENU_MORE.match(above.strip()) or ("←" in above and "→" in above): break
        joined = wide(above[-1]) and wide(below[0])
        first = below[0] if wide(below[0]) else below.split(" ")[0]
        if screen_cells(above) + (0 if joined else 1) + screen_cells(first) <= width: break
        parts[0] = above.strip() + ("" if joined else " ") + below
    return parts[0][:600]


def claude_trust_rows(run, lines):
    """Claude's folder-trust dialog has no numbers ("❯ No, exit" / "Yes, I trust this folder").
    Accepted only when it is exactly that: two rows, a "No…" and a "Yes…trust…", and the trust
    question above them. Returns the "No" row number (what Esc does there), else None."""
    if not run or len(run) != 2: return None
    labels = [str(r["rest"]).strip().lower() for r in run]
    no = next((r["n"] for r, x in zip(run, labels) if re.match(r"no\b", x)), None)
    if no is None or not any(re.match(r"yes\b", x) and "trust" in x for x in labels): return None
    above = " ".join(lines[max(0, run[0]["line"] - 16):run[0]["line"]]).lower()
    return no if "trust" in above and "?" in above else None


def parse_menu(text, provider=""):
    """Find the newest numbered menu at the bottom of an agent screen; None if unsure."""
    lines = [menu_clean(x) for x in str(text or "").split("\n")][-70:]
    generic = provider not in ("claude", "codex")
    row_re = MENU_ROW_ANY if generic else MENU_ROW
    runs = []
    for index, raw in enumerate(lines):
        match = row_re.match(raw.strip())
        if not match: continue
        n = int(match["n"])
        if not runs or n != runs[-1][-1]["n"] + 1: runs.append([])
        runs[-1].append({"n": n, "line": index, "ptr": bool(match["ptr"]), "rest": match["rest"]})
    # The live menu is the last run; earlier runs are numbered lists in the transcript.
    runs = [r for r in runs if len(r) >= 2]
    if not runs and generic: runs = [r for r in [arrow_run(lines)] if r]
    trust = None
    if not runs and provider == "claude":
        found = arrow_run(lines)
        trust = claude_trust_rows(found, lines)
        if trust: runs = [found]
    if not runs: return None
    run = runs[-1]
    last_line = run[-1]["line"]
    # A live menu sits at the bottom: only a submit row, hints and blank lines may follow.
    if sum(1 for x in lines[last_line + 1:] if x.strip()) > 14: return None
    submit, cursor = None, None
    # Claude's multi-select puts Submit under the last option but above the rule and the
    # trailing "Chat about this" row, so look right after the last real option.
    after = run[-1]["line"]
    if len(run) > 1 and re.match(r"(?i)chat about this", run[-1]["rest"].strip()): after = run[-2]["line"]
    for index in range(after + 1, min(len(lines), last_line + 12)):
        match = MENU_SUBMIT.match(lines[index].strip())
        if match:
            submit = {"label": match["label"], "line": index}
            if match["ptr"]: cursor = "submit"
            break
    for row in run:
        rest = row["rest"]
        cut = min([rest.find(c) for c in BOX_INNER if c in rest] or [len(rest)])
        rest = rest[:cut].rstrip()
        check = MENU_CHECK.match(rest)
        checked = None
        if check:
            checked = (check["box"] or "").strip() != "" if check["box"] is not None else check["sym"] in "☒◼"
            rest = rest[check.end():]
        chosen = bool(re.search(r"\s[✔✓]$", rest))
        rest = re.sub(r"\s[✔✓]$", "", rest).strip()
        # Codex prints the description on the same line after a wide gap.
        parts = re.split(r"\s{2,}", rest, maxsplit=1)
        row.update(label=parts[0].strip(), checked=checked, chosen=chosen, description=parts[1].strip() if len(parts) > 1 else "")
        if row["ptr"]:
            if cursor is not None: return None  # two pointers: not a menu we understand
            cursor = row["n"]
    # Description lines sit under each row until the next row or the footer.
    ends = [r["line"] for r in run[1:]] + [submit["line"] if submit else len(lines)]
    for row, end in zip(run, ends):
        extra = []
        for raw in lines[row["line"] + 1:end]:
            value = raw.strip()
            if not value: continue
            if menu_rule(raw) or MENU_FOOTER.search(value) or MENU_MORE.match(value) or MENU_SUBMIT.match(value): break
            value = value[:min([value.find(c) for c in BOX_INNER if c in value] or [len(value)])].strip()
            if value: extra.append(value)
        description = " ".join(([row["description"]] if row["description"] else []) + extra)
        row["description"] = description[:600]
    if cursor is None: return None
    # Context: the dialog text above the options (question, command to approve…).
    context, tabs = [], []
    for raw in reversed(lines[max(0, run[0]["line"] - 16):run[0]["line"]]):
        value = raw.strip()
        if menu_rule(raw) and context: break
        # Codex draws its pickers without a border; two blank rows part them from the conversation
        # above (approval, question and model-switch pickers, seen live in 0.163).
        if provider == "codex" and not value and len(context) >= 2 and not context[0] and any(context): break
        if menu_rule(raw) or MENU_MORE.match(value): continue
        if "←" in value and "→" in value and re.search(r"[☐☒✔√]", value):
            tabs = [{"label": m[2].strip(), "done": m[1] in "☒✔√"}
                    for m in re.finditer(r"([☐☒✔√])\s+([^☐☒✔√←→]+)", value)]
            break
        context.insert(0, value[:300])
    while context and not context[0]: context.pop(0)
    while context and not context[-1]: context.pop()
    context = context[-14:]
    source = next((x for x in reversed(context) if x.endswith(("?", "？"))), next((x for x in reversed(context) if x), ""))
    question = menu_unwrap(lines, max(0, run[0]["line"] - 16), run[0]["line"], source)
    if trust:
        asked = re.search(r"[^.:!?]*\btrust\?", " ".join(context))
        if asked: question = asked.group(0).strip()
    words = " ".join(context + [r["label"] for r in run]).lower()
    labels = [r["label"] for r in run]
    if trust: kind = "approval"
    elif "review your answers" in words or "submit answers" in [x.lower() for x in labels]: kind = "review"
    elif re.search(r"do you want to|would you like to|allow |approve|permission|proceed\?", words): kind = "approval"
    else: kind = "question"
    chat = next((r["n"] for r in run if r["label"].lower().startswith("chat about this")), None)
    multi = any(r["checked"] is not None for r in run)
    last_real = next((r for r in reversed(run) if r["n"] != chat), None)
    for row in run:
        row["chat"] = row["n"] == chat
        # Claude and Antigravity question dialogs have a text row ("Other" / "Type something");
        # elsewhere typed letters may be shortcuts (y/n/p).
        row["input"] = provider in ("claude", "agy") and kind == "question" and (
            bool(MENU_INPUT.match(row["label"])) or (provider == "claude" and (row["n"] == (chat or 0) - 1 or bool(multi and submit and row is last_real))))
    stable = [kind, multi, context, [(r["n"], r["label"]) for r in run if not r["input"]]]
    esc = menu_esc(lines, run, last_line)
    # A plain single-choice picker in place of the input box: Codex "Approaching rate limits / Switch
    # to … for lower credit usage?" (enter select · esc back), Codex / Claude / Antigravity /model,
    # Claude's rate-limit options. One choice, no text row, and the key hint says so. Its title line
    # goes in front of the question, so the card says what it is about.
    hint = " ".join(x.strip() for x in lines[last_line + 1:last_line + 14])
    picker = (provider in ("claude", "codex", "agy") and kind == "question" and not multi and not tabs and chat is None and not any(r["input"] for r in run)
              and bool(MENU_KEYS.search(hint)) and not MENU_NOT_PICKER.search(hint + " " + " ".join(context)))
    # The title: the first row of the paragraph the question is in (rows above a blank one, such as
    # the echoed "/model", belong to something else).
    at = max((i for i, x in enumerate(context) if x == source), default=-1)
    while at > 0 and context[at - 1]: at -= 1
    title = context[at] if at >= 0 else ""
    if picker and title and menu_norm(title) not in menu_norm(question): question = (title + " — " + question)[:600]
    # Esc on the trust dialog is its "No, exit" (Claude quits), not a refusal it waits after.
    if trust: esc = {"action": (esc or {}).get("action", "cancel"), "option": trust}
    return {"kind": kind, "multi": multi, "cursor": cursor, "question": question, "context": context, "esc": esc, "picker": picker,
            "tabs": [t for t in tabs if t["label"].lower() != "submit"],
            "options": [{k: r[k] for k in ("n", "label", "description", "checked", "chosen", "input", "chat")} for r in run],
            "submit": submit["label"] if submit else None,
            "fingerprint": hashlib.sha256(json.dumps(stable, ensure_ascii=False).encode()).hexdigest()[:20]}


def with_menu(screen, agent, always=False):
    """Attach the parsed menu to a read while the agent waits on one.

    The read also carries Herdr's state from the same request, so the phone sees
    "blocked" as soon as it reads the screen instead of waiting for a status poll."""
    screen["agent_status"] = agent.get("agent_status")
    if agent.get("picker"): screen["picker"] = True
    if always or agent.get("agent_status") == "blocked":
        # A ch pane shows the remote agent's own dialog: parse it as that agent (Claude's folder
        # trust is an approval whose Esc is "No, exit"), not as the ch transport.
        screen["menu"] = parse_menu(screen.get("text", ""), agent_provider(agent))
    return screen


def validate_answer(request):
    action = request.get("action")
    if action not in ("select", "multi", "text"): raise BridgeError("Unsupported answer action")
    if not isinstance(request.get("fingerprint"), str) or not re.fullmatch(r"[a-f0-9]{20}", request["fingerprint"]):
        raise BridgeError("Answer requires the menu fingerprint")
    def number(value):
        if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 20: raise BridgeError("Invalid option number")
        return value
    if action in ("select", "text"): number(request.get("option"))
    if action == "multi":
        options = request.get("options")
        if not isinstance(options, list) or len(options) > 20: raise BridgeError("Invalid option list")
        for value in options: number(value)
        if request.get("text") is not None: number(request.get("option"))
    labels = request.get("labels", {})
    if not isinstance(labels, dict) or len(labels) > 20 or any(
            not re.fullmatch(r"\d{1,2}", k) or not isinstance(v, str) or len(v) > 400 for k, v in labels.items()):
        raise BridgeError("Invalid option labels")
    label = request.get("label", "")
    if not isinstance(label, str) or len(label) > 400: raise BridgeError("Invalid option label")
    text = request.get("text")
    if action == "text" or text is not None:
        # Typed into the TUI byte for byte: a newline or control character would act as a key.
        if not isinstance(text, str) or not text.strip() or len(text) > 2000 or re.search(r"[\x00-\x1f\x7f]", text):
            raise BridgeError("回答文字要在一行内，最多 2000 字，不能含换行或控制字符")


def menu_consistent(base, current):
    """Same dialog: scrolling may hide/reveal rows, but no visible row may change meaning."""
    if (current["kind"], current["multi"], current["context"]) != (base["kind"], base["multi"], base["context"]): return False
    seen = {r["n"]: r for r in base["options"]}
    return all(r["input"] or r["n"] not in seen or seen[r["n"]]["input"] or r["label"] == seen[r["n"]]["label"]
               for r in current["options"])


class AnswerIO:
    """What answer_question needs from a pane: read its screen, press one key ("up", "down",
    "enter"), type one line of text. Herdr panes go through `herdr agent|pane …`, tmux panes
    through `tmux send-keys` (tmux_answer_io); the walking and checking logic is shared."""

    def __init__(self, provider, screen, key, text):
        self.provider, self.screen, self.key, self.text = provider, screen, key, text


def herdr_answer_io(prefix, agent):
    target = agent["pane_id"]
    return AnswerIO(agent_provider(agent),
                    lambda: read_screen(prefix, agent, 80).get("text", ""),
                    lambda name: call(prefix + (["pane", "send-keys", target, name] if agent.get("relay") else ["agent", "send-keys", target, name])),
                    lambda text: call(prefix + ["pane", "send-text", target, text]))


def answer_question(request, io):
    """Drive a blocked agent's menu to the chosen option(s); Enter only on a verified cursor.

    Every key is sent on its own and followed by a screen read: the cursor must move exactly
    one row in the expected direction inside the same dialog, otherwise we stop before Enter.
    """
    steps = []

    def screen():
        return parse_menu(io.screen(), io.provider)

    def press(name):
        if len(steps) >= ANSWER_KEYS_LIMIT * 2: raise BridgeError("按键太多，已停下")
        io.key(name)
        steps.append(name)

    base = screen()
    if not base: raise BridgeError("屏幕上没有找到可选择的菜单，用按键操作看看")
    if base["fingerprint"] != request["fingerprint"]: raise BridgeError("选项已经变了，刷新后再选")
    labels = {int(k): v for k, v in request.get("labels", {}).items()}
    if request.get("label") and request.get("option"): labels.setdefault(request["option"], request["label"])

    def wait(check, failure):
        deadline = time.monotonic() + ANSWER_PATIENCE
        while True:
            current = screen()
            if current and not menu_consistent(base, current):
                raise BridgeError("操作途中菜单变了，已停下，没有按确认")
            if current and check(current): return current
            if time.monotonic() > deadline: raise BridgeError(failure)
            time.sleep(ANSWER_PAUSE)

    def row(current, n):
        return next((r for r in current["options"] if r["n"] == n), None)

    def walk(current, goal):
        for _ in range(ANSWER_KEYS_LIMIT):
            cursor = current["cursor"]
            if cursor == goal: return current
            down = goal == "submit" or (cursor != "submit" and goal > cursor)
            press("down" if down else "up")
            ok = (lambda c: c == "submit" or c == cursor + 1) if down else (
                lambda c: isinstance(c, int) and (cursor == "submit" or c == cursor - 1))
            current = wait(lambda m: m["cursor"] != cursor, "光标没有移动，已停下，没有按确认")
            if not ok(current["cursor"]): raise BridgeError("光标移动和预期不一致，已停下，没有按确认")
        raise BridgeError("要移动的距离太远，已停下")

    def land(current, n, want_input=False):
        if row(current, n) and row(current, n)["chat"]: raise BridgeError("没有这个选项")
        current = walk(current, n)
        found = row(current, n)
        if not found or found["chat"]: raise BridgeError("没有这个选项")
        if want_input != found["input"]:
            raise BridgeError("这个选项不能填写文字" if want_input else "这是填写选项，请输入文字后再提交")
        if not want_input and labels.get(n) and not menu_loose_match(found["label"], labels[n]):
            raise BridgeError("光标所在选项和你选的不一致，已停下，没有按确认")
        return current

    def precheck(n, want_input=False):
        # Refuse obvious mismatches on visible rows before any key is sent.
        found = row(base, n)
        if found and (found["chat"] or found["input"] != want_input):
            raise BridgeError("没有这个选项" if found["chat"] else "这个选项不能填写文字" if want_input else "这是填写选项，请输入文字后再提交")

    action = request["action"]
    menu = base
    if action == "select":
        n = request["option"]
        precheck(n)
        menu = land(menu, n)
        press("enter")
        return {"answered": True, "option": n, "steps": steps}
    if action == "multi":
        if not base["multi"] or not base["submit"]: raise BridgeError("这不是多选菜单")
        for n in request["options"]: precheck(n)
    if action == "text" or request.get("text") is not None:
        n = request["option"]
        precheck(n, True)
        menu = land(menu, n, True)
        text = request["text"]
        io.text(text)
        steps.append("text")
        probe = menu_norm(text)[:8]
        menu = wait(lambda m: m["cursor"] == n and row(m, n) and probe in menu_norm(row(m, n)["label"] + row(m, n)["description"]),
                    "文字已经输进去了，但在屏幕上没核对到，已停下，没有按确认")
        if action == "text":
            press("enter")
            return {"answered": True, "option": n, "steps": steps}
    wanted = set(request["options"]) | ({request["option"]} if request.get("text") is not None else set())
    visible = {r["n"] for r in menu["options"] if not r["chat"]}
    for n in sorted(visible | wanted):
        current = row(menu, n)
        if current and current["checked"] is not None and bool(current["checked"]) == (n in wanted): continue
        if not current and n not in wanted: continue
        menu = land(menu, n, bool(current["input"]) if current else (n == request.get("option") and request.get("text") is not None))
        if bool(row(menu, n)["checked"]) != (n in wanted):
            press("enter")
            menu = wait(lambda m, n=n: row(m, n) and bool(row(m, n)["checked"]) == (n in wanted),
                        "勾选状态没有按预期变化，已停下，没有提交")
    menu = walk(menu, "submit")
    press("enter")
    return {"answered": True, "options": sorted(wanted), "steps": steps}


# ─── Claude's settings panel (/status, /usage) ──────────────────────────────
# Claude Code 2.1.268 draws /status, /usage, /config and /stats as one full-screen panel with tabs
# ("Settings  Status   Config   Usage   Stats"); each command opens it on its own tab and the rest of
# what it knows sits behind the other tabs. Seen live (100×40 and 90×20 panes, with and without
# NO_COLOR): ←/→/Tab switch tabs and wrap; on Status a short pane scrolls one row per ↓ / ↑ (an ↑ / ↓
# mark at the right edge, the "Esc to cancel" footer once at the end); a tab switch starts the next
# one at its top; Esc closes the panel and leaves nothing of it on screen. The tab in front is told
# apart only by colour (gone with NO_COLOR), so each tab is recognised by what it shows.
# Config holds settings: reached with → its focus stays on the tab row ("←/→/tab to switch · ↓ to
# return"), while ↓ there enters its search box and the list below takes Enter/Space as a change.
# /config itself opens with the search box focused (Esc only clears it). Stats takes ↓ into its own
# view. So only → walks the tabs, ↓ / ↑ scroll only Status / Usage, Esc closes, and every key waits for
# a screen that shows the panel with its focus on the tab row; anything else stops the walk.
PANEL_TAB_WORDS = ("Status", "Config", "Usage", "Stats")
PANEL_SEARCH = re.compile(r"(?i)type to filter|enter/space to change|space to (?:change|toggle)|/ to search|enter to (?:select|confirm|change|apply|save)")
PANEL_FOOTER = re.compile(r"(?i)\besc to (?:cancel|close|clear)\b|←/→/tab to switch|\bto switch\b|r to cycle dates|ctrl\+s to copy|↓ stats")
PANEL_EDGE = re.compile(r"\s{2,}[↑↓]\s*$")
PANEL_LOADING = re.compile(r"(?i)\bloading\b")
PANEL_SCROLL_LIMIT, PANEL_DEADLINE = 40, 22.0


def panel_tabs(line):
    """The tab labels of a settings-panel tab row ("Settings  Status   Config   Usage   Stats")."""
    words = [w for w in re.split(r"\s{2,}", line.strip()) if w]
    if len(words) < 3 or words[0] != "Settings" or "Status" not in words[1:] or any(len(w) > 24 for w in words): return None
    return words[1:]


def panel_view(text):
    """The panel on a screen: {tabs, tab, body, footer, safe}, or None when it is not up.
    `tab` is the one in front as its content shows it (None when unknown); `body` the rows between
    the tab row and the footer with the right-edge scroll marks taken off; `footer` the key hint
    when it is on screen (it is not while a long tab still has rows below)."""
    lines = [x.rstrip() for x in str(text or "").replace("\r", "").split("\n")]
    at = max((i for i, x in enumerate(lines) if panel_tabs(x)), default=-1)
    if at < 0: return None
    tabs = panel_tabs(lines[at])
    rest = lines[at + 1:]
    while rest and not rest[-1].strip(): rest.pop()
    footer = ""
    if rest and PANEL_FOOTER.search(rest[-1]) and not PANEL_EDGE.search(rest[-1]):
        footer = rest.pop().strip()
    # The top body row carries an ↑ at the right edge while the tab is scrolled down.
    top = next((x for x in rest if x.strip()), "")
    scrolled = bool(re.search(r"\s{2,}↑\s*$", top)) or top.strip() == "↑"
    body = [PANEL_EDGE.sub("", x).rstrip() if PANEL_EDGE.search(x) else x for x in rest]
    body = [x if x.strip() not in ("↑", "↓") else "" for x in body]
    while body and not body[0].strip(): body.pop(0)
    while body and not body[-1].strip(): body.pop()
    joined = "\n".join(body)
    if re.search(r"(?m)^\s*(?:Version|Session name|Session ID|Session kind|Peer address|cwd|Auth token|Model|Setting sources|Organization policy|MCP servers|Memory):\s", joined): tab = "Status"
    elif "Search settings" in joined: tab = "Config"
    elif re.search(r"(?m)^\s*(?:Total cost:|Current session\b|Current week\b)|\b\d{1,3}% used\b", joined): tab = "Usage"
    elif re.search(r"(?m)^\s*Overview\s{2,}Models\s*$", joined): tab = "Stats"
    else: tab = None
    if tab and tab not in tabs: tab = None
    return {"tabs": tabs, "tab": tab, "body": body, "footer": footer, "scrolled": scrolled,
            "safe": not PANEL_SEARCH.search(footer + "\n" + "\n".join(body[-3:])), "loading": bool(PANEL_LOADING.search(joined))}


def panel_merge(seen, rows):
    """Rows of a tab scrolled further: `rows` starts somewhere inside `seen`; add what is new."""
    for skip in range(len(seen) + 1):
        tail = seen[skip:]
        if rows[:len(tail)] == tail: return seen + rows[len(tail):]
    return seen + rows


class PanelIO:
    """What panel_tour needs: the visible screen as plain text, and one key press."""
    def __init__(self, screen, key):
        self.screen, self.key = screen, key


def herdr_panel_io(prefix, agent):
    target = agent["pane_id"]
    kind = "pane" if agent.get("relay") else "agent"
    return PanelIO(lambda: strip_sgr(call(prefix + [kind, "read", target, "--source", "visible"]).get("text", "")),
                   lambda name: call(prefix + [kind, "send-keys", target, name]))


def tmux_panel_io(pane):
    names = {"right": "Right", "down": "Down", "up": "Up", "esc": "Escape"}
    def screen():
        try: return strip_sgr(tmux_run(["capture-pane", "-p", "-t", pane["_tid"]], sock=pane["_sock"]))
        except TmuxFailed as exc: raise BridgeError("读不到这个 tmux 窗格：" + str(exc)) from exc
    return PanelIO(screen, lambda name: tmux_run(["send-keys", "-t", pane["_tid"], names[name]], sock=pane["_sock"]))


def panel_check(text, provider):
    """Before any key: the panel is up with its focus on the tab row, and no dialog is waiting."""
    if provider != "claude": raise BridgeError("没按键：只有 Claude 的 /status 面板要翻标签")
    view = panel_view(text)
    if not view: raise BridgeError("没按键：屏幕上没看到 Claude 的设置面板（Status / Config / Usage）")
    if parse_menu(text, provider): raise BridgeError("没按键：屏幕上有个选择框在等你，先处理它")
    if not view["safe"]: raise BridgeError("没按键：面板的焦点在搜索框或设置列表里，这时按键可能改到设置；在终端里看吧")
    if not view["tab"]: raise BridgeError("没按键：没认出面板现在是哪个标签")
    return view


def panel_tour(io, provider):
    """Collect every tab of Claude's settings panel, then close it.

    From the tab it opened on, → once per remaining tab; each press waits until the screen shows
    the next tab by its content (unknown content counts only when the tab row is still there and
    the body changed). Status / Usage rows below the screen come in with ↓, one row per press, until
    the footer shows (a tab found scrolled part-way, ↑ at its top row, first goes back up with ↑). Esc closes it at the end, or as soon as a step goes wrong while the panel is
    still on screen (Esc on this panel cancels, it never changes a setting); a screen that no longer
    shows the panel gets no key at all. Nothing else is ever pressed."""
    started = time.monotonic()
    steps, sections, stopped = [], {}, None

    def press(name):
        io.key(name); steps.append(name)

    def look(changed, patience=None):
        """The panel once it is settled (same body twice, not loading) and `changed` says yes."""
        deadline = time.monotonic() + (patience if patience is not None else ANSWER_PATIENCE)
        last = None
        while True:
            view = panel_view(io.screen())
            if view and changed(view):
                if last is not None and view["body"] == last["body"] and not view["loading"]: return view
                last = view
            else: last = None
            if time.monotonic() > deadline: return view if view and changed(view) else None
            time.sleep(ANSWER_PAUSE)

    first = panel_check(io.screen(), provider)
    view = look(lambda v: v["tab"] == first["tab"]) or first
    tabs, start = view["tabs"], view["tab"]
    order = [tabs[(tabs.index(start) + i) % len(tabs)] for i in range(len(tabs))]

    def collect(view):
        scrolled = 0
        # Opened part-way down (scrolled before): back to its top first, ↑ one row at a time.
        while view["tab"] in ("Status", "Usage") and view["scrolled"] and scrolled < PANEL_SCROLL_LIMIT:
            if not view["safe"] or time.monotonic() - started > PANEL_DEADLINE: break
            before = view["body"]
            press("up"); scrolled += 1
            nxt = look(lambda v, t=view["tab"], b=before: v["tabs"] == tabs and v["tab"] in (t, None) and v["body"] != b, patience=ANSWER_PATIENCE / 2)
            if not nxt: break
            view = dict(nxt, tab=view["tab"])
        rows, scrolled = view["body"], 0
        # Rows below the screen: only Status and Usage are plain text where ↓ scrolls.
        while view["tab"] in ("Status", "Usage") and not view["footer"] and scrolled < PANEL_SCROLL_LIMIT:
            if not view["safe"] or time.monotonic() - started > PANEL_DEADLINE: break
            before = view["body"]
            press("down"); scrolled += 1
            # The rows in view may not tell which tab they are: the tab row stays, and ↓ never switches.
            nxt = look(lambda v, t=view["tab"], b=before: v["tabs"] == tabs and v["tab"] in (t, None) and v["body"] != b, patience=ANSWER_PATIENCE / 2)
            if not nxt: break
            view = dict(nxt, tab=view["tab"])
            rows = panel_merge(rows, view["body"])
        # Still more than the screen shows: no footer yet, or a list saying "↓ 10 more below".
        more = not view["footer"] or bool(re.search(r"↓ \d+ more below", "\n".join(view["body"][-2:])))
        sections[view["tab"] or order[len(sections)]] = {"text": "\n".join(rows), "more": more}
        return view

    view = collect(view)
    for want in order[1:]:
        if time.monotonic() - started > PANEL_DEADLINE: stopped = "时间不够了，后面的标签没翻"; break
        if not view["safe"]: stopped = "面板的焦点不在标签上，已停下"; break
        before = view
        press("right")
        nxt = look(lambda v, w=want, b=before: v["tabs"] == tabs and (v["tab"] == w or (v["tab"] is None and v["body"] != b["body"])))
        if not nxt: stopped = "按 → 之后没认出 %s 标签，已停下" % want; break
        if nxt["tab"] is None: nxt = dict(nxt, tab=want)
        view = collect(nxt)
    # Close it: only while the screen still shows the panel.
    closed = False
    if panel_view(io.screen()):
        press("esc")
        deadline = time.monotonic() + ANSWER_PATIENCE
        while True:
            if not panel_view(io.screen()): closed = True; break
            if time.monotonic() > deadline: break
            time.sleep(ANSWER_PAUSE)
    else: closed = True
    out = [{"tab": t, "text": sections[t]["text"], "more": sections[t]["more"]} for t in tabs if t in sections]
    result = {"tabs": out, "order": tabs, "start": start, "closed": closed, "steps": steps}
    if stopped: result["stopped"] = stopped
    return result


PANEL_KEYS = {"v", "op", "session", "id", "target", "identity", "command"}


def panel_request_check(request):
    if set(request) - PANEL_KEYS: raise BridgeError("没按键：请求里有不认识的字段")
    req_id = request.get("id")
    if not isinstance(req_id, str) or not UUID_ID.fullmatch(req_id): raise BridgeError("Mutation requires a UUID request id")
    if request.get("command") not in ("status", "usage"): raise BridgeError("没按键：只有 /status 和 /usage 会翻面板")


def panel_run(request, state_dir, io, provider):
    """Receipt first (never replayed), then the walk; a failure after a key leaves it unknown."""
    digest = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
    panel_check(io.screen(), provider)
    db, previous = receipt_open(state_dir, request["id"], digest, "上次翻面板的结果未知：先看一眼终端，别直接重来")
    if previous is not None: return previous
    try:
        result = dict(panel_tour(io, provider), sent=True, receipt=request["id"])
        receipt_save(db, request["id"], result)
        return result
    finally:
        db.close()


def herdr_panel(request, prefix, agent, state_dir):
    panel_request_check(request)
    if agent.get("agent_status") not in ("idle", "done"):
        raise BridgeError("没按键：Agent 不是空闲状态（在干活或在等你确认），先不翻面板")
    io = herdr_panel_io(prefix, agent)
    try: io.screen()
    except HerdrRejected as exc:
        # A ch pane: Herdr's agent commands refuse it, the pane itself takes the same reads and keys.
        if exc.code != "agent_not_ready" or not relay_pane(agent, prefix): raise
        io = herdr_panel_io(prefix, dict(agent, relay=True))
    return panel_run(request, state_dir, io, agent.get("agent", ""))


# ─── Images ─────────────────────────────────────────────────────────────────
# The phone uploads re-encoded pictures over SFTP to ~/.herdr-pocket/uploads/<day>/<sha256>.<ext>
# (plus a small <sha256>.thumb.jpg). A prompt names them by that relative name only; the bridge
# checks the hash and puts the absolute path into the prompt. For a pane that is a ch-cli route to
# another computer the path would mean nothing there, so the file is handed to `ch share-image`
# (it only caches it locally and prints a ch-file:// address the remote agent can fetch).
# The phone only ever reads back files under those two folders, or pictures embedded in a transcript.
UPLOAD_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})/([a-f0-9]{64})\.(jpg|png)")
CH_ADDRESS = re.compile(r"ch-file://([a-f0-9]{64})\.(png|jpg|jpeg|gif|webp)")
IMAGE_TYPES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}
UPLOAD_LIMIT = 8_000_000
# Largest picture sent back in one response: base64 of it must stay under the app's 2 MB cap.
SERVE_LIMIT = 1_350_000
THUMB_EDGE = 800
UPLOAD_KEEP_DAYS = 14


def uploads_root():
    return Path.home() / ".herdr-pocket/uploads"


def owned_file(path, root, limit=None):
    """A regular file of this user directly inside an un-symlinked root; never follows links."""
    try:
        if root.is_symlink() or path.is_symlink() or path.parent.is_symlink(): return None
        if not path.resolve().is_relative_to(root.resolve()): return None
        info = path.lstat()
    except OSError: return None
    if not stat_module.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or (limit is not None and info.st_size > limit): return None
    return path


def upload_path(name):
    match = UPLOAD_NAME.fullmatch(name) if isinstance(name, str) else None
    if not match: raise BridgeError("Invalid image name")
    return owned_file(uploads_root() / name, uploads_root(), UPLOAD_LIMIT), match


def prompt_images(images, request, prefix, agent):
    # Pictures and files have no count limit; the 65536-byte request bounds the list.
    if not isinstance(images, list) or not images:
        raise BridgeError("没发出去：这条消息没有图片")
    try: prune_uploads()
    except OSError: pass
    files = []
    for item in images:
        if not isinstance(item, dict): raise BridgeError("Invalid image")
        path, match = upload_path(item.get("name"))
        if not path: raise BridgeError("没发出去：图片还没传到电脑上，删掉重新选一下")
        if item.get("sha256") != match.group(2) or hashlib.sha256(path.read_bytes()).hexdigest() != match.group(2):
            raise BridgeError("没发出去：电脑上的图片和手机上的不一致，删掉重新选一下")
        files.append((path, match.group(2)))
    probe = probe_pane(agent, prefix, agent_provider(agent) or "")
    if not probe["ok"]: raise BridgeError("没发出去：看不清这个窗格运行在哪台电脑上，刷新后再试")
    if probe["route"]:
        account = ch_pane_account(probe)
        if not account:
            raise BridgeError("没发出去：认不出这个 ch 会话属于哪个账户，图片会存到默认账户、远端会话取不到；刷新后再试")
        return [("remote", share_image(path, sha, account)) for path, sha in files]
    if probe["remote"] or request.get("remote"):
        raise BridgeError("没发出去：这个窗格连着别的电脑，又不是 ch 路由，图片传不过去")
    return [("local", str(path)) for path, _ in files]


def ch_pane_account(probe):
    """The ch account (host name) a routed pane's session runs on, for `ch --host <name>`.

    ch keeps attachments per account. A picture cached without `--host` lands in the default
    account's state, and the remote session's fetch bridge, bound to its own account, answers
    "attachment unavailable". ch's relay names the host in its resume command; a live SSH
    attach only carries the destination, which is matched against the targets `ch hosts` prints.
    None when neither identifies exactly one account."""
    resume = probe.get("ch_resume")
    if isinstance(resume, dict) and isinstance(resume.get("host"), str) and CH_HOST.fullmatch(resume["host"]):
        return resume["host"]
    route = probe.get("route") or probe.get("relay_route")
    ssh = route.get("ssh") if isinstance(route, dict) else None
    destination = ssh[-1] if isinstance(ssh, list) and ssh and isinstance(ssh[-1], str) else None
    if not destination: return None
    names = {row["name"] for row in ch_host_list() if row.get("target") == destination}
    return names.pop() if len(names) == 1 else None


def share_image(path, sha, host=None):
    binary = shutil.which("ch") or str(Path.home() / ".local/bin/ch")
    command = [binary] + (["--host", host] if host else []) + ["share-image", str(path)]
    env = {k: v for k, v in os.environ.items() if not k.startswith("HERDR_")}
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=20, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BridgeError("没发出去：图片没能交给 ch 共享（找不到 ch 或超时）") from exc
    address = result.stdout.strip()
    match = CH_ADDRESS.fullmatch(address)
    if result.returncode or not match or match.group(1) != sha:
        raise BridgeError("没发出去：图片没能交给 ch 共享（ch share-image 失败）")
    return address


# Said after each ch-file:// address, on the same line. Claude Code 2.1.268 checks every line of a
# paste (split at LF) that ends in a picture name (….png, .jpg, .jpeg, .gif, .webp) as a picture
# path; one that is no local file, as a ch-file:// address never is there, makes it read the
# clipboard first (`xclip … || wl-paste`: "Pasting…" on screen, Enter dropped meanwhile). A line
# that ends in anything else is taken in one go (checked live through Herdr and tmux). The phone
# hides the whole line in history (images.js IMG_LINE), with or without this note.
CH_IMAGE_NOTE = "（用 ch-local fetch 取回再看）"


def compose_prompt(text, refs):
    # One short line per picture after the person's words, so the agent knows to open it.
    lines = [{"local": "[图片] ", "remote": "[图片 · ch-local fetch] ", "file": "[文件] "}[kind] + ref
             + (" " + CH_IMAGE_NOTE if kind == "remote" else "") for kind, ref in refs]
    body = text.rstrip()
    return (body + "\n\n" if body.strip() else "") + "\n".join(lines)


def embedded_image(block):
    """A picture pasted into a transcript: Claude base64 source or Codex data URL."""
    if not isinstance(block, dict): return None
    if block.get("type") == "image":
        source = block.get("source")
        if isinstance(source, dict) and source.get("type") == "base64" and isinstance(source.get("data"), str):
            return source.get("media_type", ""), source["data"]
    if block.get("type") == "input_image":
        url = block.get("image_url")
        if isinstance(url, dict): url = url.get("url")
        if isinstance(url, str):
            match = re.match(r"data:(image/[a-z+.-]+);base64,", url[:80])
            if match: return match.group(1), url[match.end():]
    return None


def fit_image(data, mime, variant):
    """Return picture bytes the phone may receive; shrink with Pillow when it is installed."""
    small = variant == "thumb" and len(data) > 200_000
    if len(data) <= SERVE_LIMIT and not small: return data, mime
    try:
        from io import BytesIO
        from PIL import Image
        with Image.open(BytesIO(data)) as picture:
            picture.thumbnail((THUMB_EDGE, THUMB_EDGE) if variant == "thumb" else (1600, 1600))
            if picture.mode not in ("RGB", "L"): picture = picture.convert("RGB")
            out = BytesIO(); picture.save(out, "JPEG", quality=80)
        if out.tell() <= SERVE_LIMIT: return out.getvalue(), "image/jpeg"
    except Exception:
        if len(data) <= SERVE_LIMIT: return data, mime
    raise BridgeError("图片太大，手机上看不了，在电脑上打开吧")


def image_payload(data, mime, variant):
    if mime not in IMAGE_TYPES.values(): raise BridgeError("不支持的图片格式")
    data, mime = fit_image(data, mime, variant)
    import base64
    return {"mime": mime, "data": base64.b64encode(data).decode(), "bytes": len(data)}


def cached_picture(sha, ext, variant):
    """An uploaded picture (or its thumbnail), else a ch attachment cached on this computer."""
    root = uploads_root()
    try: days = sorted((d for d in root.iterdir() if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d.name)), reverse=True) if root.is_dir() else []
    except OSError: days = []
    for day in days:
        names = ([sha + ".thumb.jpg"] if variant == "thumb" else []) + [sha + ".jpg", sha + ".png"]
        for name in names:
            path = owned_file(day / name, root, UPLOAD_LIMIT)
            if path: return path, "image/jpeg" if name.endswith(".jpg") else "image/png"
    attachments = Path.home() / ".local/share/ch/attachments"
    path = owned_file(attachments / (sha + "." + ext), attachments, 40_000_000)
    if path: return path, IMAGE_TYPES[ext]
    return None, None


def transcript_image(entry, item, block, variant):
    if not isinstance(item, str) or not re.fullmatch(r"\d{1,15}:\d{1,4}", item) or not isinstance(block, int) or isinstance(block, bool):
        raise BridgeError("Invalid image reference")
    offset = int(item.split(":")[0])
    if offset >= entry["_path"].stat().st_size: raise BridgeError("Invalid image reference")
    with entry["_path"].open("rb") as stream:
        stream.seek(offset); line = stream.readline(40_000_001)
    try: row = json.loads(line)
    except ValueError as exc: raise BridgeError("这张图片在记录里已经找不到了") from exc
    if entry["provider"] == "agy":
        media = row.get("media")
        item_media = media[block] if isinstance(media, list) and 0 <= block < len(media) and isinstance(media[block], dict) else None
        uri = str((item_media or {}).get("uri") or "")
        if uri.startswith("file://"): uri = uri_unquote(uri[7:])
        agy_root = entry["_path"].parents[3] if len(entry["_path"].parents) >= 4 else Path.home() / ".gemini/antigravity-cli"
        path = owned_file(Path(uri), agy_root, 40_000_000) if uri.startswith("/") else None
        if not path: raise BridgeError("这张图片在记录里已经找不到了")
        mime = str(item_media.get("mime_type") or IMAGE_TYPES.get(path.suffix.lstrip(".").lower(), ""))
        return image_payload(path.read_bytes(), mime, variant)
    content = (row.get("payload", {}) if entry["provider"] == "codex" else row.get("message", {})).get("content")
    found = embedded_image(content[block]) if isinstance(content, list) and 0 <= block < len(content) else None
    if not found: raise BridgeError("这张图片在记录里已经找不到了")
    import base64, binascii
    try: data = base64.b64decode(found[1], validate=False)
    except (binascii.Error, ValueError) as exc: raise BridgeError("图片数据损坏") from exc
    return image_payload(data, found[0], variant)


def image_request(request):
    variant = request.get("variant", "thumb")
    if variant not in ("thumb", "full"): raise BridgeError("Invalid image variant")
    kind = request.get("kind")
    if kind == "upload":
        path, match = upload_path(request.get("name"))
        sha = match.group(2); ext = match.group(3)
    elif kind == "ch":
        match = CH_ADDRESS.fullmatch(request.get("address", "")) if isinstance(request.get("address"), str) else None
        if not match: raise BridgeError("Invalid image address")
        sha, ext = match.groups()
    elif kind == "transcript":
        if request.get("remote") is not None:
            route = route_for_context(request["remote"]); key = request.get("record_id", ""); prefix = "remote:" + route["key"] + ":"
            if not isinstance(key, str) or not key.startswith(prefix) or not re.fullmatch(r"[a-f0-9]{64}", key[len(prefix):]):
                raise BridgeError("Invalid remote history record")
            data = remote_read(route, {"op": "image", "record_id": key[len(prefix):], "provider": request["remote"].get("provider", "claude"),
                                       "item": request.get("item"), "block": request.get("block"), "variant": variant}, 25)
            if data.get("image_error") or not isinstance(data.get("data"), str): raise BridgeError(data.get("image_error") or "远端图片读取失败")
            return {k: data.get(k) for k in ("mime", "data", "bytes")}
        entry = next((x for x in transcript_catalog() if x["id"] == request.get("record_id")), None)
        if not entry: raise BridgeError("历史记录已不存在，请刷新列表")
        return transcript_image(entry, request.get("item"), request.get("block"), variant)
    else: raise BridgeError("Invalid image kind")
    path, mime = cached_picture(sha, ext, variant)
    if not path: raise BridgeError("这张图片在电脑上已经清理掉了")
    return image_payload(path.read_bytes(), mime, variant)


def remote_transcript_image(request):
    entry = next((x for x in catalog_for_history(request["record_id"], request.get("provider", "claude")) if x["id"] == request["record_id"]), None)
    if not entry: raise BridgeError("历史记录已不存在")
    return transcript_image(entry, request.get("item"), request.get("block"), request.get("variant", "thumb"))


def prune_uploads(now=None):
    """Opportunistic cleanup: day folders older than UPLOAD_KEEP_DAYS, only files the phone writes."""
    root = uploads_root()
    if root.is_symlink() or not root.is_dir(): return
    cutoff = time.strftime("%Y-%m-%d", time.gmtime((now or time.time()) - UPLOAD_KEEP_DAYS * 86400))
    for day in root.iterdir():
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day.name) or day.name >= cutoff or day.is_symlink() or not day.is_dir(): continue
        for item in day.iterdir():
            if re.fullmatch(r"[a-f0-9]{64}(\.thumb)?\.(jpg|png)(\.[\w-]+\.tmp)?|\.[a-f0-9]{32}\.part", item.name) and not item.is_symlink() and item.is_file():
                item.unlink()
            elif re.fullmatch(r"[a-f0-9]{16}", item.name) and not item.is_symlink() and item.is_dir():
                # A file's folder (see Files): everything in it was written by the phone or by stage_file.
                for doc in item.iterdir():
                    if not doc.is_symlink() and doc.is_file(): doc.unlink()
                try: item.rmdir()
                except OSError: pass
        try: day.rmdir()
        except OSError: pass


# ─── Files ──────────────────────────────────────────────────────────────────
# Any other file (PDF, logs, archives, code…) goes up over SFTP, streamed and hashed on the phone,
# to ~/.herdr-pocket/uploads/<day>/<first 16 hex of sha256>/<original name>, so the agent sees the
# real name. The phone sanitizes the name; the bridge checks it again (one path segment, no
# leading dot, no control/format characters, ≤ 180 bytes) and re-hashes the file before use.
# A local pane gets "[文件] <absolute path>". For a ch-cli route the file is copied to the other
# computer through the same SSH route remote history uses, into that user's same uploads folder
# (stage_file, run by the phone before the prompt), and the prompt names the remote path after a
# remote hash check. Nothing else on either computer is written.
FILE_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})/([a-f0-9]{16})/([^/]+)")
# No size or count limit. Above FILE_BIG a file gets care for the time it takes: its hash is kept beside it,
# and it is streamed to the other computer, unless already there.
FILE_BIG = 64 << 20
# The phone gives up on one bridge call after 35 s (longer for a file: fileWait in files.js, at the same rate).
REMOTE_FILE_TIMEOUT = 25
REMOTE_FILE_RATE = 256 * 1024  # bytes per second: the slowest link a copy is given time for
# Reads a length-prefixed program from stdin; the rest of stdin is the file's bytes.
REMOTE_FILE_COMMAND = "python3 -c 'import sys;b=sys.stdin.buffer;exec(b.read(int(b.readline())))'"
SAFE_SSH = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ControlMaster=no",
            "-o", "ControlPath=none", "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=8"]


def file_name_ok(name):
    import unicodedata
    if not isinstance(name, str) or not 1 <= len(name.encode("utf-8", "surrogatepass")) <= 180: return False
    if name != name.strip() or name.startswith(".") or "/" in name or "\\" in name: return False
    return not any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Co", "Zl", "Zp") for c in name)


def file_ref(name, sha=None):
    """Validated (match, sha) for '<day>/<prefix>/<name>'; the sha must carry the folder's prefix."""
    match = FILE_NAME.fullmatch(name) if isinstance(name, str) else None
    if not match or not file_name_ok(match.group(3)): raise BridgeError("Invalid file name")
    if sha is not None and (not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha) or not sha.startswith(match.group(2))):
        raise BridgeError("Invalid file hash")
    return match


def file_sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1 << 20): digest.update(chunk)
    return digest.hexdigest()


def file_hash_ok(path, sha):
    """Does the file hash to sha? A big file's answer is kept beside it (a dot name no upload can have) and
    reused while its size, mtime and inode stay the same: hashing at every step would outlast the phone's wait."""
    info = path.stat()
    if info.st_size <= FILE_BIG: return file_sha256(path) == sha
    note = path.with_name("." + path.name + ".ok")
    stamp = [sha, info.st_size, info.st_mtime_ns, info.st_ino]
    try:
        if json.loads(note.read_text()) == stamp: return True
    except (OSError, ValueError): pass
    if file_sha256(path) != sha: return False
    try:
        with os.fdopen(os.open(note, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600), "w") as out: json.dump(stamp, out)
    except OSError: pass
    return True


def uploaded_file(item):
    """The phone's upload named by {name, sha256}, re-hashed; refusals mean nothing was sent."""
    if not isinstance(item, dict): raise BridgeError("Invalid file")
    match = file_ref(item.get("name"), item.get("sha256"))
    label = match.group(3)[:60]
    path = owned_file(uploads_root() / match.group(0), uploads_root())
    if not path: raise BridgeError("没发出去：文件「" + label + "」还没传到电脑上，删掉重新选一下")
    if not file_hash_ok(path, item["sha256"]):
        raise BridgeError("没发出去：电脑上的「" + label + "」和手机上的不一致，删掉重新选一下")
    return path, match


def upload_folder(parts, make):
    """~/.herdr-pocket/uploads/<parts…>, each a real folder of this user (created 0700); never follows links."""
    path = Path.home()
    for part in (".herdr-pocket", "uploads", *parts):
        path = path / part
        try: info = path.lstat()
        except FileNotFoundError:
            if not make: return None
            try: path.mkdir(mode=0o700)
            except FileExistsError: pass
            info = path.lstat()
        if not stat_module.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise BridgeError("上传目录异常：" + part + " 不是普通文件夹")
    return path


def file_check(request):
    """After an upload: does the file hash right? A wrong copy is removed so the phone can upload again."""
    match = file_ref(request.get("name"), request.get("sha256"))
    path = owned_file(uploads_root() / match.group(0), uploads_root())
    if not path: return {"match": False, "missing": True}
    if file_hash_ok(path, request["sha256"]): return {"match": True, "size": path.stat().st_size}
    path.unlink()
    return {"match": False}


def file_info(request):
    """Size of each named upload on this computer, or that it is gone (cleaned up)."""
    names = request.get("names")
    if not isinstance(names, list) or len(names) > 60: raise BridgeError("Invalid file list")
    found = {}
    for name in names:
        try: match = file_ref(name)
        except BridgeError: continue
        path = owned_file(uploads_root() / match.group(0), uploads_root())
        found[name] = {"size": path.stat().st_size} if path else {"gone": True}
    return {"files": found}


# ─── Read-only file viewer ───────────────────────────────────────────────────
# Tapping 「查看文件内容」 on a path in a message reads that one text file, only then, never
# ahead of time. Only files inside the home folder or the conversation's project folder (after
# resolving symlinks), never key/credential/.env-style files, devices or pipes; at most
# VIEW_LIMIT bytes travel. A ch route reads on the other computer through the same stored,
# hash-checked adapter with the same rules there. See SECURITY.md.
VIEW_LIMIT = 512 * 1024
VIEW_SECRET_DIRS = {".ssh", ".gnupg", ".aws", ".password-store", ".kube", ".docker"}
VIEW_SECRET_PAIRS = ((".config", "gh"), (".local/share", "keyrings"))
VIEW_SECRET_NAME = re.compile(r"(?i)^(?:\.env.*|.*id_(?:rsa|dsa|ecdsa|ed25519).*|.*\.(?:pem|key|p12|pfx|jks|keystore|kdbx|ppk)"
                              r"|.*keystore.*|\.netrc|\.pgpass|\.git-credentials|\.npmrc|\.pypirc|\.?credentials(?:\..*)?)$")


def view_secret(path):
    """Key, credential and .env-style locations, anywhere in the path."""
    parts = Path(path).parts
    if any(p in VIEW_SECRET_DIRS for p in parts): return True
    text = "/" + "/".join(parts[1:] if parts and parts[0] == "/" else parts) + "/"
    if any("/" + a + "/" + b + "/" in text for a, b in VIEW_SECRET_PAIRS): return True
    name, parent = parts[-1] if parts else "", parts[-2] if len(parts) > 1 else ""
    # Provider sign-in and config files (config may carry API keys in env blocks).
    low = name.lower()
    if parent == ".codex" and low.startswith(("auth", "config")): return True
    if parent == ".claude" and (low.startswith(".credentials") or low.startswith("settings")): return True
    if parent == "antigravity-cli" and (low.startswith(("settings", "jetski_state", "oauth")) or low.endswith(".pbtxt")): return True
    if parent == ".gemini" and ("oauth" in low or "credentials" in low or "accounts" in low): return True
    if low == ".claude.json" or low.startswith(".claude.json."): return True
    return bool(VIEW_SECRET_NAME.match(name))


def view_inside(path, roots):
    return any(path == r or path.startswith(r.rstrip(os.sep) + os.sep) for r in roots)


def view_file(raw, base=None, extra_roots=()):
    """One text file under the home folder or the project folder, read-only, at most VIEW_LIMIT bytes."""
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 4096 or "\0" in raw: raise BridgeError("路径无效")
    home = os.path.realpath(str(Path.home()))
    roots = [home] + [os.path.realpath(r) for r in extra_roots if isinstance(r, str) and os.path.isabs(r)]
    roots = [r for r in dict.fromkeys(roots) if r != os.sep]
    if not roots: raise BridgeError("找不到可以查看的目录")
    path = raw.strip()
    if path.startswith("file://"): path = path[7:]
    if path == "~" or path.startswith("~/"): path = str(Path.home()) + path[1:]
    if not os.path.isabs(path):
        start = base if isinstance(base, str) and os.path.isabs(base) else str(Path.home())
        path = os.path.join(start, path)
    lexical = os.path.normpath(path)
    secret = "这是密钥、凭据或 .env 一类的敏感文件，不在手机上显示"
    if view_secret(lexical): raise BridgeError(secret)
    real = os.path.realpath(lexical)
    if not view_inside(real, roots):
        raise BridgeError("这个链接指向项目和主目录之外，不读取" if view_inside(lexical, roots) else "只能查看项目目录或主目录里的文件")
    if view_secret(real): raise BridgeError(secret)
    try: info = os.stat(real)
    except FileNotFoundError: raise BridgeError("文件不存在：" + os.path.basename(lexical)) from None
    except OSError as exc: raise BridgeError("读不到这个文件") from exc
    if stat_module.S_ISDIR(info.st_mode): raise BridgeError("这是文件夹，不是文件")
    if not stat_module.S_ISREG(info.st_mode): raise BridgeError("这不是普通文件（设备、管道或套接字），不读取")
    try: fd = os.open(real, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
    except PermissionError: raise BridgeError("没有权限读取这个文件") from None
    except OSError as exc: raise BridgeError("读不到这个文件") from exc
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat_module.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            raise BridgeError("文件刚刚变了，请重试")
        data = stream.read(VIEW_LIMIT)
    size, truncated = opened.st_size, opened.st_size > len(data)
    result = {"path": real, "name": os.path.basename(real), "size": size, "shown": len(data), "truncated": truncated, "mtime": opened.st_mtime}
    head = data[:8192]
    text = data.decode("utf-8", "replace")
    if truncated: text = text.rstrip("�")
    odd = sum(1 for c in text[:20000] if c == "�" or (ord(c) < 32 and c not in "\t\n\r\f\b\x1b"))
    if b"\0" in head or odd > max(8, len(text[:20000]) // 50):
        result.update(binary=True); return result
    result.update(binary=False, text=text)
    return result


def view_request(request):
    """fileView: this computer, or the other computer of a ch route (same rules there)."""
    path = request.get("path"); base = request.get("cwd")
    if base is not None and (not isinstance(base, str) or len(base) > 4096): raise BridgeError("Invalid cwd")
    provider = request.get("provider", "claude")
    if provider not in TRANSCRIPT_PROVIDERS: raise BridgeError("Invalid provider")
    record = request.get("record_id")
    if request.get("remote") is not None:
        context = request["remote"]; route = route_for_context(context); prefix = "remote:" + route["key"] + ":"
        data = {"op": "fileView", "path": path, "cwd": base, "workspace": route["workspace"], "provider": context.get("provider", provider)}
        if isinstance(record, str) and record.startswith(prefix) and re.fullmatch(r"[a-f0-9]{64}", record[len(prefix):]): data["record_id"] = record[len(prefix):]
        return remote_read(route, data, 20)
    return view_file(path, base, view_roots(record, provider))


def view_roots(record, provider, workspace=None):
    """The conversation's project folder (from its transcript), next to the home folder."""
    roots = [str(Path(workspace).expanduser())] if isinstance(workspace, str) else []
    if isinstance(record, str) and re.fullmatch(r"[a-f0-9]{64}", record):
        try: entry = next((x for x in catalog_for_history(record, provider) if x["id"] == record), None)
        except OSError: entry = None
        if entry and isinstance(entry.get("cwd"), str): roots.append(entry["cwd"])
    return roots


def pane_place(request, prefix, agent):
    """'local' or the ch route; refuses panes whose files would mean nothing to the agent."""
    probe = probe_pane(agent, prefix, agent_provider(agent) or "")
    if not probe["ok"]: raise BridgeError("没发出去：看不清这个窗格运行在哪台电脑上，刷新后再试")
    if probe["route"]: return probe["route"]
    if probe["remote"] or request.get("remote"):
        raise BridgeError("没发出去：这个窗格连着别的电脑，又不是 ch 路由，文件传不过去")
    return "local"


def stage_file(request, prefix, agent):
    """Before a prompt: make one uploaded file reachable for the pane's agent. Idempotent, no agent input."""
    path, match = uploaded_file(request)
    place = pane_place(request, prefix, agent)
    if place == "local": return {"remote": False, "path": str(path)}
    size = path.stat().st_size
    if size > FILE_BIG:
        there = remote_files(place, {"op": "has", "name": match.group(0), "sha256": request["sha256"]}, work=size).get("path")
        if there: return {"remote": True, "path": there}
    data = remote_files(place, {"op": "put", "name": match.group(0), "sha256": request["sha256"], "size": size}, path)
    return {"remote": True, "path": data["path"]}


def prompt_files(files, request, prefix, agent):
    if not isinstance(files, list) or not files:
        raise BridgeError("没发出去：这条消息没有文件")
    try: prune_uploads()
    except OSError: pass
    checked = [uploaded_file(item) for item in files]
    place = pane_place(request, prefix, agent)
    if place == "local": return [("file", str(path)) for path, _ in checked]
    data = remote_files(place, {"op": "check", "items": [{"name": m.group(0), "sha256": item["sha256"]} for (_, m), item in zip(checked, files)]})
    if not isinstance(data.get("paths"), list) or len(data["paths"]) != len(files):
        raise BridgeError("没发出去：文件还没传到远端电脑，再发一次试试")
    return [("file", p) for p in data["paths"]]


def remote_file_stream(command, head, path, timeout):
    """A big file goes through ssh as it is read: never whole in memory; a dead link ends it (ServerAlive)."""
    keepalive = ["-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]
    proc = subprocess.Popen([command[0], *keepalive, *command[1:]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    def feed():
        try:
            with path.open("rb") as source:
                proc.stdin.write(head)
                while chunk := source.read(1 << 20): proc.stdin.write(chunk)
            proc.stdin.close()
        except (OSError, ValueError): pass
    threading.Thread(target=feed, daemon=True).start()
    timer = threading.Timer(timeout, proc.kill); timer.start()
    try: out = proc.stdout.read(100_000); code = proc.wait()
    finally: timer.cancel()
    if code == -signal.SIGKILL: raise subprocess.TimeoutExpired(command, timeout)
    return subprocess.CompletedProcess(command, code, out, b"")


def remote_files(route, params, path=None, work=0):
    """Runs remote_files_main on the other computer over the ch route; the file's bytes follow on stdin.
    `work`: bytes the other computer may have to read for this call, on top of a file sent."""
    source = Path(__file__).read_text().rsplit('\nif __name__ == "__main__":', 1)[0]
    code = (source + "\nremote_files_main(" + repr(json.dumps(params)) + ")\n").encode()
    head = str(len(code)).encode() + b"\n" + code
    size = path.stat().st_size if path else 0
    timeout = REMOTE_FILE_TIMEOUT + (size + work) / REMOTE_FILE_RATE
    command = [*SAFE_SSH, *route_ssh_options(route), REMOTE_FILE_COMMAND]
    try:
        if size > FILE_BIG: result = remote_file_stream(command, head, path, timeout)
        else: result = subprocess.run(command, input=head + (path.read_bytes() if path else b""), capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc: raise BridgeError("没发出去：文件传到远端电脑超时，网络慢或文件太大") from exc
    except OSError as exc: raise BridgeError("没发出去：无法启动 SSH 连接远端电脑") from exc
    if result.returncode: raise BridgeError("没发出去：连不上远端电脑（SSH 认证、网络或 Python 不可用）")
    try: data = json.loads(result.stdout[:100_000])
    except ValueError as exc: raise BridgeError("没发出去：远端电脑返回格式异常") from exc
    if not isinstance(data, dict): raise BridgeError("没发出去：远端电脑返回格式异常")
    if data.get("missing"): raise BridgeError("没发出去：文件「" + str(data["missing"])[:60] + "」还没传到远端电脑，再发一次试试")
    if data.get("error"): raise BridgeError("没发出去：" + str(data["error"])[:200])
    return data


# Runs on the other computer (sent through stdin by remote_files): writes only inside that user's
# ~/.herdr-pocket/uploads/<day>/<prefix>/, never replaces a different file, never follows links.
def remote_files_main(raw):
    os.umask(0o077)
    try: result = remote_files_op(json.loads(raw), sys.stdin.buffer)
    except BridgeError as exc: result = {"error": str(exc)[:200]}
    except OSError as exc: result = {"error": "远端写入失败：" + str(exc.strerror or exc)[:80]}
    print(json.dumps(result, ensure_ascii=False), flush=True)


def remote_files_op(params, stream):
    try: prune_uploads()
    except OSError: pass
    if params.get("op") == "check":
        paths = []
        for item in params.get("items", []):
            match = file_ref(item.get("name"), item.get("sha256"))
            path = owned_file(uploads_root() / match.group(0), uploads_root()) if upload_folder(match.groups()[:2], False) else None
            if not path or not file_hash_ok(path, item["sha256"]): return {"missing": match.group(3)}
            paths.append(str(path))
        return {"paths": paths}
    if params.get("op") == "has":
        match = file_ref(params.get("name"), params.get("sha256"))
        path = owned_file(uploads_root() / match.group(0), uploads_root()) if upload_folder(match.groups()[:2], False) else None
        return {"path": str(path) if path and file_hash_ok(path, params["sha256"]) else None}
    if params.get("op") != "put": raise BridgeError("unknown file op")
    match = file_ref(params.get("name"), params.get("sha256")); size = params.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0: raise BridgeError("文件大小不对")
    folder = upload_folder(match.groups()[:2], True)
    target = folder / match.group(3)
    temp = folder.parent / ("." + os.urandom(16).hex() + ".part")
    digest, total = hashlib.sha256(), 0
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as out:
            while chunk := stream.read(1 << 16):
                total += len(chunk)
                if total > size: raise BridgeError("远端收到的文件比预期大")
                digest.update(chunk); out.write(chunk)
        if total != size or digest.hexdigest() != params["sha256"]: raise BridgeError("远端收到的文件不完整")
        try: os.link(temp, target)  # atomic and never replaces an existing name
        except FileExistsError: pass
        except OSError:
            if not os.path.lexists(target): os.rename(temp, target)
        same = owned_file(target, uploads_root())
        if not same or not file_hash_ok(same, params["sha256"]): raise BridgeError("远端已有同名的不同文件，没有覆盖")
    finally:
        try: temp.unlink()
        except FileNotFoundError: pass
    return {"path": str(target)}


# ─── New agent sessions ───────────────────────────────────────────────────────
# Starting an agent from the phone. The phone only picks a kind from a fixed list, a
# directory and where to open it; every command line is chosen here. Herdr creates the
# tab (or workspace) in that directory without stealing focus; `herdr agent start`
# launches the canonical codex/claude executable, and for ch the fixed text `ch new` is
# typed into the brand-new shell pane. Nothing the phone sends is ever run as a command.
CREATE_KINDS = ("codex", "claude", "agy", "ch")
# Other kinds `herdr agent start --kind` accepts (Herdr 0.8.2), offered only when their executable
# is on this computer. Herdr starts its canonical executable for the kind; "cursor" is left out
# because a `cursor` on PATH is usually the editor, not the agent.
CREATE_MORE = ("opencode", "gemini", "pi", "devin", "cline", "omp", "mastracode", "copilot", "kimi", "kiro",
               "droid", "amp", "grok", "hermes", "kilo", "qodercli", "qwen", "maki")
CREATE_KEYS = {"v", "op", "session", "id", "kind", "cwd", "workspace", "resume", "ch_host"}
CREATE_BUDGET = 26.0   # seconds for one create at most; the app waits 35 s for any request
# A create answers within a few seconds: the tab, then the start handed to Herdr. The phone shows
# 「正在启动」 and polls until the agent is there, instead of a spinner for the whole startup.
# Herdr 0.8 needs `agent start --timeout` above 3000 ms; on its timeout the agent keeps starting.
CREATE_START_WAIT_MS = 3100
CREATE_SHELL_WAIT = 8.0   # a fresh shell can take a few seconds (rc files) to reach its prompt
CREATE_CH_WAIT = 3.0      # ch new: look this long for Claude, then answer "starting"
CH_NEW = "ch new"      # ch-cli: new Claude for the shell's current directory (default account)
# Herdr refuses these before typing anything into the pane.
CREATE_PRE_START = {"agent_pane_unavailable", "agent_pane_busy", "agent_pane_not_found", "agent_name_taken", "invalid_agent",
                    "invalid_agent_name", "invalid_agent_argument", "invalid_agent_timeout", "pane_not_found"}
# A brand-new pane whose shell has not reached its prompt yet (Herdr 0.8.2 says agent_pane_busy,
# "not an available shell"; older builds agent_pane_unavailable). Nothing was typed: retry.
CREATE_SHELL_NOT_READY = ("agent_pane_unavailable", "agent_pane_busy")
# Folders SSH exec shells often miss on PATH (Homebrew, Linuxbrew, user installs).
SYSTEM_BIN_DIRS = ("/usr/local/bin", "/opt/homebrew/bin", "/home/linuxbrew/.linuxbrew/bin")


def find_executable(name):
    """Best-effort: SSH exec shells often miss user PATH entries such as ~/.local/bin or nvm."""
    found = shutil.which(name)
    if found: return found
    home = Path.home()
    folders = [home / ".local/bin", home / "bin", home / ".cargo/bin", home / ".npm-global/bin", home / ".bun/bin",
               home / ".volta/bin", home / ".deno/bin", home / ".linuxbrew/bin"] + [Path(x) for x in SYSTEM_BIN_DIRS]
    folders += sorted((home / ".nvm/versions/node").glob("*/bin"), reverse=True)
    for folder in folders:
        path = folder / name
        if path.is_file() and os.access(path, os.X_OK): return str(path)
    return None


def create_workspaces(prefix):
    """Workspaces with the directories their panes sit in (shell cwd, most used first)."""
    result = []
    for workspace in call(prefix + ["workspace", "list"]).get("workspaces", []):
        wid = workspace.get("workspace_id")
        if not isinstance(wid, str) or not re.fullmatch(r"w[A-Za-z0-9]+", wid): continue
        dirs = {}
        for pane in call(prefix + ["pane", "list", "--workspace", wid]).get("panes", []):
            cwd = pane.get("cwd")
            if not isinstance(cwd, str) or not cwd.startswith("/"): continue
            entry = dirs.setdefault(cwd, {"panes": 0, "agents": 0})
            entry["panes"] += 1
            if pane.get("agent"): entry["agents"] += 1
        ordered = sorted(dirs.items(), key=lambda x: (-x[1]["agents"], -x[1]["panes"]))
        result.append({"workspace_id": wid, "label": str(workspace.get("label") or ""), "focused": bool(workspace.get("focused")),
                       "dirs": [{"path": k, **v} for k, v in ordered]})
    return result


def suggestable_dir(path):
    """Directories worth offering: exist, not temp or hidden-tool folders."""
    try: p = Path(path)
    except TypeError: return False
    if not p.is_absolute(): return False
    home = Path.home()
    inside = p.is_relative_to(home)
    if any(part.startswith(".") for part in (p.relative_to(home).parts if inside else p.parts[1:])): return False
    if not inside and (p.parts[1:2] in (("tmp",), ("proc",), ("sys",), ("dev",)) or str(p).startswith("/var/tmp")): return False
    try: return p.is_dir()
    except OSError: return False


def history_dirs(limit=12):
    seen, found = set(), []
    for record in transcript_catalog():
        cwd = record.get("cwd")
        if not isinstance(cwd, str) or cwd in seen: continue
        seen.add(cwd)
        if suggestable_dir(cwd): found.append({"path": cwd, "modified": record.get("modified"), "provider": record.get("provider")})
        if len(found) >= limit: break
    return found


def create_info(prefix):
    workspaces = create_workspaces(prefix)
    dirs, seen = [], set()
    for workspace in workspaces:
        for d in workspace["dirs"]:
            # A pane is using it right now, so it is offered even outside $HOME (but must still exist).
            if os.path.realpath(d["path"]) in seen or not Path(d["path"]).is_dir(): continue
            seen.add(os.path.realpath(d["path"]))
            dirs.append({"path": d["path"], "source": "pane", "agents": d["agents"], "workspace_id": workspace["workspace_id"]})
    try: recent = history_dirs()
    except OSError: recent = []
    for d in recent:
        if os.path.realpath(d["path"]) in seen: continue
        seen.add(os.path.realpath(d["path"]))
        dirs.append({"path": d["path"], "source": "history", "modified": d["modified"]})
    kinds = [{"kind": k, "found": bool(find_executable(k))} for k in CREATE_KINDS]
    more = [{"kind": k, "found": True} for k in CREATE_MORE if find_executable(k)]
    return {"kinds": kinds, "more": more, "workspaces": workspaces, "dirs": dirs[:24], "home": str(Path.home()),
            "ch_hosts": ch_host_list()}


def create_dir(raw):
    """Any existing directory the SSH user can enter (the person picks it in the phone's directory
    tree or types it): under $HOME or anywhere else, hidden or not, named directly or through a
    symlink (~/work -> /mnt/E/work). The account can already `cd` there over SSH; the directory only
    becomes tmux's / Herdr's start directory, given as one argv item, never through a shell.
    `~`, `~/x` and a path relative to $HOME ("projects/app") mean under $HOME; `~user` and `..`
    are refused, and so is a path that does not exist, is not a directory or cannot be entered.
    Returns the real path (symlinks resolved), the directory that was checked."""
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 1024 or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise BridgeError("没创建：目录路径不对")
    text = raw.strip()
    home = Path.home()
    if text == "~" or text.startswith("~/"): text = str(home) + text[1:]
    elif text.startswith("~"): raise BridgeError("没创建：只能用自己的家目录（~ 或 ~/…）")
    path = Path(text)
    if not path.is_absolute(): path = home / path
    if ".." in path.parts: raise BridgeError("没创建：目录里不能有 ..")
    shown = raw.strip()[:200]
    try: resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        if path.is_symlink(): raise BridgeError("没创建：" + shown + " 是个链接，指向的地方不存在") from None
        raise BridgeError("没创建：目录 " + shown + " 不存在") from None
    if not resolved.is_dir(): raise BridgeError("没创建：" + shown + " 不是目录")
    if not os.access(resolved, os.X_OK): raise BridgeError("没创建：没权限进入 " + shown)
    return str(resolved)


# ─── Picking an old conversation up again (create / tmuxNew with `resume`) ──
# The phone names a conversation, never a command: {id} for Claude / Codex (the transcript's own
# session / thread id, which must be a root conversation in this user's transcript roots) or
# {id, host} for ch (a ch session uuid and a host that ch's own config lists). The command line is
# built here from those checked tokens only: Herdr's `agent start` gets the agent arguments as argv
# items after `--` (claude --resume <id> / codex resume <id>), and the ch / tmux text is fixed words
# plus the two checked tokens (no shell characters can get through the patterns).
RESUME_KINDS = ("claude", "codex", "agy", "ch")
RESUME_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
CH_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
CH_CONFIG_LIMIT = 262_144
CH_HOST_ROW = re.compile(r'(?m)^[ \t]*\[[ \t]*hosts\.(?:"([^"\n]{1,64})"|([A-Za-z0-9_-]{1,64}))[ \t]*\][ \t]*(?:#.*)?$')


def ch_hosts():
    """Host names ch knows (`[hosts.<name>]` tables of its config); None when it cannot be read.
    Only the table names are taken: targets, ports and key paths are not read out."""
    base = os.environ.get("XDG_CONFIG_HOME") or ""
    folder = Path(base) if base.startswith("/") else Path.home() / ".config"
    try:
        with (folder / "ch" / "config.toml").open("rb") as stream: text = stream.read(CH_CONFIG_LIMIT).decode("utf-8", "replace")
    except OSError: return None
    return {m.group(1) or m.group(2) for m in CH_HOST_ROW.finditer(text)}


def ch_host_list():
    """The hosts the 新建 sheet offers: [{name, target, default}]. `ch hosts` is read (it is the
    CLI's own list, including display targets and the default marker); when it cannot run, the
    config table names are used without targets. Names still come from the checked CH_HOST form."""
    rows = []
    binary = shutil.which("ch") or str(Path.home() / ".local/bin/ch")
    env = {k: v for k, v in os.environ.items() if not k.startswith("HERDR_")}
    try:
        result = subprocess.run([binary, "hosts"], capture_output=True, text=True, timeout=5, env=env)
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                name, _, rest = line.partition("\t")
                name = name.strip()
                if not CH_HOST.fullmatch(name): continue
                target = rest.strip()
                default = bool(re.search(r"\s*\(default\)\s*$", target))
                target = re.sub(r"\s*\(default\)\s*$", "", target)[:200]
                rows.append({"name": name, "target": target, "default": default})
    except (OSError, subprocess.TimeoutExpired):
        pass
    if not rows:
        rows = [{"name": name, "target": "", "default": False} for name in sorted(ch_hosts() or ())]
    return rows


def resume_spec(raw, kind):
    """The checked conversation to pick up and how: {kind, id, args} (agent arguments) or, for ch,
    {kind, id, host, command}. Raises 没继续：… for anything else."""
    if kind not in RESUME_KINDS: raise BridgeError("没继续：只有 Claude、Codex、Antigravity 和 ch 的对话能接着聊")
    if not isinstance(raw, dict) or not raw.get("id") or set(raw) - ({"id", "host"} if kind == "ch" else {"id"}):
        raise BridgeError("没继续：要继续哪段对话没说清楚")
    rid = raw["id"]
    if not isinstance(rid, str) or not RESUME_ID.fullmatch(rid): raise BridgeError("没继续：对话 ID 的格式不对")
    if kind != "ch":
        args = ["--resume", rid] if kind == "claude" else ["--conversation", rid] if kind == "agy" else ["resume", rid]
        return {"kind": kind, "id": rid, "args": args}
    host = raw.get("host")
    if not isinstance(host, str) or not CH_HOST.fullmatch(host): raise BridgeError("没继续：ch 主机名不对")
    hosts = ch_hosts()
    if hosts is None: raise BridgeError("没继续：读不到 ch 的主机配置（~/.config/ch/config.toml）")
    if host not in hosts: raise BridgeError("没继续：ch 里没有叫 " + host + " 的主机")
    return {"kind": kind, "id": rid, "host": host, "command": ["ch", "--host", host, "resume", rid]}


def resume_text(spec):
    """The line typed into a shell (ch in a Herdr pane, anything in tmux): fixed words + checked tokens."""
    words = spec.get("command") or [spec["kind"]] + spec["args"]
    return " ".join(shlex.quote(w) for w in words)


def resume_record(spec):
    """Claude / Codex: the transcript must be here, as a root conversation (a sub-agent cannot be resumed)."""
    if spec["kind"] == "ch": return None
    found = [x for x in transcript_catalog() if x.get("provider") == spec["kind"] and x.get("thread") == spec["id"]]
    root = next((x for x in found if not x.get("parent")), None)
    if root: return root
    if found: raise BridgeError("没继续：这是子 Agent 的记录，只能继续它的主对话")
    raise BridgeError("没继续：这台电脑上没找到这段对话的记录（可能已经删掉了）")


RESUME_SKIP_ARGS = {"app-server", "exec", "e", "mcp-server", "review", "login", "logout", "mcp", "debug", "sandbox"}
AGY_SKIP_ARGS = {"acp", "agent", "agents", "changelog", "help", "install", "mcp", "mic-serve", "models",
                 "plugin", "plugins", "remote-control", "update", "-p", "--print", "--prompt"}


def user_processes(limit=4000):
    """(pid, argv) of this user's processes: /proc/<pid>/cmdline only (no environment, no files)."""
    uid = os.getuid()
    try: entries = [e for e in os.scandir("/proc") if e.name.isdigit()]
    except OSError: return
    for entry in entries[:limit]:
        try:
            if entry.stat(follow_symlinks=False).st_uid != uid: continue
            with open(os.path.join(entry.path, "cmdline"), "rb") as stream:
                argv = [a for a in stream.read(65536).decode(errors="replace").split("\0") if a]
        except OSError: continue
        yield int(entry.name), argv


def resume_running(spec):
    """A process of this user that has this conversation open right now, else None: a Claude whose
    runtime task folder (FD link name, follows /clear and /resume) or, without one, whose argv
    (--resume / --session-id) names it; an Antigravity CLI whose presence lock or --conversation
    names it; a Codex TUI started with `resume <id>`; for ch an SSH attach to that ch session.
    The Codex app-server keeps rollouts open after the TUI quits, so it is skipped."""
    for pid, argv in user_processes():
        if spec["kind"] == "ch":
            route = ch_ssh_route(argv)
            if route and Path(route["workspace"]).name == spec["id"]: return pid
            continue
        if not is_agent_process(argv, spec["kind"]): continue
        if spec["kind"] == "codex" and RESUME_SKIP_ARGS & set(argv[1:3]): continue
        if spec["kind"] == "agy" and AGY_SKIP_ARGS & set(argv[1:4]): continue
        active = set()
        if spec["kind"] in ("claude", "agy"):
            snapshot = process_snapshot(pid)
            key = "active_threads" if spec["kind"] == "claude" else "agy_threads"
            active = set(snapshot.get(key, [])) if snapshot else set()
        if spec["id"] in (active or explicit_session_ids(argv, spec["kind"])): return pid
    return None


def active_agent_threads():
    """Conversation ids of this user's running Claude/Codex/Antigravity processes (read-only)."""
    threads = set()
    for pid, argv in user_processes():
        kind = next((k for k in TRANSCRIPT_PROVIDERS if is_agent_process(argv, k)), None)
        if not kind: continue
        snapshot = process_snapshot(pid)
        if not snapshot: continue
        threads.update(snapshot.get("agy_threads" if kind == "agy" else "active_threads", []))
        threads.update(explicit_session_ids(argv, kind))
        if kind == "codex":
            threads.update(p.stem for p in snapshot.get("paths", []) if p.suffix == ".jsonl")
    return threads


def native_sessions():
    """Plain Claude/Codex/Antigravity processes outside a Herdr pane, with the catalog record they
    are writing. No environment and no transcript content: argv, cwd, open FD links and catalog metadata only."""
    catalog = transcript_catalog()
    by_thread = {}
    for record in catalog:
        if record.get("parent"): continue
        by_thread.setdefault((record["provider"], record["thread"]), record)
    rows, seen = [], set()
    for pid, argv in user_processes():
        kind = next((k for k in TRANSCRIPT_PROVIDERS if is_agent_process(argv, k)), None)
        if not kind: continue
        snapshot = process_snapshot(pid)
        if not snapshot: continue
        ids = set(snapshot.get("agy_threads" if kind == "agy" else "active_threads", [])) | explicit_session_ids(argv, kind)
        if kind == "codex":
            ids |= {p.stem for p in snapshot.get("paths", []) if p.suffix == ".jsonl"}
        for thread in ids:
            key = (kind, thread)
            record = by_thread.get(key)
            if key in seen or record is None: continue
            seen.add(key)
            rows.append({"pid": pid, "provider": kind, "thread": thread,
                         "cwd": snapshot.get("cwd") or record.get("cwd", ""),
                         "record": public_record(record)})
    rows.sort(key=lambda x: x["record"].get("modified", 0), reverse=True)
    return {"sessions": rows}


def resume_checks(spec):
    """Read-only, before any receipt: the conversation is here and not open somewhere already."""
    record = resume_record(spec)
    if resume_running(spec):
        raise BridgeError("没继续：这段对话已经在运行了（在某个终端里开着）。打开那个就行，不用再开一个")
    return record


def auto_workspace(workspaces, cwd):
    """`workspace: "auto"`: the workspace whose panes sit in that directory (busiest), else a new one."""
    best, score = "new", 0
    for w in workspaces:
        for d in w["dirs"]:
            try: same = os.path.realpath(d["path"]) == cwd
            except (OSError, ValueError): same = False
            points = 100 + d["agents"] * 3 + d["panes"] if same else 0
            if points > score: best, score = w["workspace_id"], points
    return best


# ─── Directory tree for the 新建 sheets (read-only) ─────────────────────────
# dirList: the folders inside one directory (`path`) or a few (`paths`, the way down to a start
# directory), for the phone's directory picker. Folder names only: no files, no file contents,
# no sizes or times. Entries are classified without following symlinks (scandir's d_type, else
# lstat); a symlink is shown with its target as text and listed only when it leads to a folder
# (os.stat follows it). Each directory is read in a forked child with a deadline and its stdout/
# stderr on /dev/null, so a hung network mount (/mnt/...) answers "too slow" instead of hanging
# the bridge; what arrived before the deadline is still returned (`partial`).
DIRLIST_KEYS = {"v", "op", "path", "paths", "hidden", "query"}
DIRLIST_MAX = 500        # folders returned per directory (sorted; `truncated` when more)
DIRLIST_SCAN = 20000     # entries looked at per directory before giving up on the rest
DIRLIST_PATHS = 16       # directories per request
DIRLIST_TIMEOUT = 4.0    # seconds per directory
DIRLIST_BUDGET = 9.0     # seconds per request
DIRLIST_ERRORS = {"missing": "这个目录不存在", "notdir": "这不是目录", "denied": "没权限打开这个目录",
                  "timeout": "读这个目录超时了（可能是很慢或没挂上的网络盘）", "budget": "没来得及读，再点一下试试"}


def dir_path(raw):
    """An absolute path from the phone: `/…`, `~` or `~/…`. Only text work, no filesystem access
    (a hung mount must not hang this part): `.` and repeated slashes are dropped, `..` is refused."""
    if not isinstance(raw, str) or not raw or len(raw) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise BridgeError("目录路径不对")
    text = raw
    if text == "~" or text.startswith("~/"): text = str(Path.home()) + text[1:]
    elif text.startswith("~"): raise BridgeError("只能用自己的家目录（~ 或 ~/…）")
    if not text.startswith("/"): raise BridgeError("要用 / 或 ~ 开头的路径")
    parts = [p for p in text.split("/") if p not in ("", ".")]
    if ".." in parts: raise BridgeError("路径里不能有 ..")
    return "/" + "/".join(parts)


def dir_name_ok(name, limit=255):
    """A name the phone can show and send back as it is: valid UTF-8 (no surrogate-escaped bytes),
    no control, line-separator or bidi-control characters, at most `limit` bytes."""
    try: raw = name.encode("utf-8")
    except UnicodeEncodeError: return False
    if len(raw) > limit: return False
    return not any(ord(c) < 32 or 127 <= ord(c) < 160 or c in "  ‎‏‪‫‬‭‮⁦⁧⁨⁩" for c in name)


def dir_flags(full):
    """Access flags of one folder, only the ones that are false (keeps the answer small)."""
    e = {}
    if not os.access(full, os.X_OK): e["enter"] = False
    if not os.access(full, os.R_OK): e["list"] = False
    if not os.access(full, os.W_OK): e["write"] = False
    return e


def dir_scan(path, hidden, query, emit):
    """Runs in the child. Emits the directory's own flags, then folder entries in batches, then
    each symlink's verdict (stat follows it, which is where a dead mount hangs)."""
    st = os.stat(path)
    if not stat_module.S_ISDIR(st.st_mode): emit({"error": "notdir"}); return
    real = os.path.realpath(path)
    emit({"head": True, "real": real, "enter": os.access(path, os.X_OK), "list": os.access(path, os.R_OK),
          "write": os.access(path, os.W_OK)})
    batch, links, hidden_n, skipped, scanned, more = [], [], 0, 0, 0, False
    with os.scandir(path) as it:
        for entry in it:
            scanned += 1
            if scanned > DIRLIST_SCAN: more = True; break
            try:
                link = entry.is_symlink()
                folder = not link and entry.is_dir(follow_symlinks=False)
            except OSError: continue
            if not link and not folder: continue
            name = entry.name
            if not dir_name_ok(name): skipped += 1; continue
            if name.startswith(".") and not hidden: hidden_n += 1; continue
            if query and query not in name.casefold(): continue
            full = os.path.join(path, name)
            if link:
                try: target = os.readlink(full)
                except OSError: target = ""
                links.append([name, target if dir_name_ok(target, 1024) else ""])
                continue
            batch.append(dict({"name": name}, **dir_flags(full)))
            if len(batch) >= 200: emit({"dirs": batch}); batch = []
    emit({"dirs": batch, "scanned": scanned, "more": more, "hidden": hidden_n, "skipped": skipped, "links": links})
    for name, target in links:
        full = os.path.join(path, name)
        try: folder = stat_module.S_ISDIR(os.stat(full).st_mode)
        except OSError: folder = False
        entry = None
        if folder:
            entry = dict({"name": name, "link": target, "real": os.path.realpath(full)}, **dir_flags(full))
        emit({"resolved": name, "entry": entry})
    emit({"done": True})


def dir_child(path, hidden, query, timeout):
    """dir_scan in a forked child; its messages as they arrived and whether it finished in time."""
    import select
    import signal
    got = []
    if not hasattr(os, "fork"):
        dir_scan_safe(path, hidden, query, got.append)
        return got, True
    r, w = os.pipe()
    sys.stdout.flush(); sys.stderr.flush()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(r)
            null = os.open(os.devnull, os.O_RDWR)
            for fd in (0, 1, 2): os.dup2(null, fd)
            def emit(obj):
                data = (json.dumps(obj) + "\n").encode()
                while data: data = data[os.write(w, data):]
            dir_scan_safe(path, hidden, query, emit)
        except BaseException:
            pass
        finally:
            os._exit(0)
    os.close(w)
    deadline, buf, finished = time.monotonic() + timeout, b"", False
    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0: break
            ready, _, _ = select.select([r], [], [], left)
            if not ready: break
            chunk = os.read(r, 65536)
            if not chunk: finished = True; break
            buf += chunk
            *lines, buf = buf.split(b"\n")
            for line in lines:
                try: got.append(json.loads(line))
                except ValueError: pass
    finally:
        os.close(r)
        if not finished:
            # Stuck in the filesystem: kill it and do not wait (a process in uninterruptible I/O
            # cannot be reaped until the mount answers; the bridge answers now either way).
            try: os.kill(pid, signal.SIGKILL)
            except OSError: pass
        for _ in range(20 if finished else 5):
            try:
                if os.waitpid(pid, os.WNOHANG)[0]: break
            except ChildProcessError: break
            time.sleep(0.01)
    return got, finished and any(m.get("done") or m.get("error") for m in got)


def dir_scan_safe(path, hidden, query, emit):
    try: dir_scan(path, hidden, query, emit)
    except FileNotFoundError: emit({"error": "missing"})
    except NotADirectoryError: emit({"error": "notdir"})
    except PermissionError: emit({"error": "denied"})
    except OSError as exc: emit({"error": "os", "detail": (exc.strerror or type(exc).__name__)[:200]})


def dir_listing(path, hidden, query, timeout):
    home = str(Path.home())
    out = {"path": path, "home": home}
    if path != "/": out["parent"] = os.path.dirname(path)
    got, done = dir_child(path, hidden, query, timeout)
    head = next((m for m in got if m.get("head")), None)
    error = next((m for m in got if m.get("error")), None)
    if error or not head:
        code = error["error"] if error else "timeout"
        msg = DIRLIST_ERRORS.get(code) or "读不到这个目录（" + str(error.get("detail", ""))[:200] + "）"
        # A folder that can be entered but not listed is still a fine start directory.
        if head and code == "denied": out.update(enter=head["enter"], list=False, write=head["write"])
        return dict(out, error=msg, code=code, dirs=[])
    dirs, links, summary, resolved = [], [], {}, {}
    for m in got:
        dirs.extend(m.get("dirs") or [])
        if "links" in m: links, summary = m["links"], m
        if "resolved" in m: resolved[m["resolved"]] = m["entry"]
    for name, target in links:
        if name in resolved:
            if resolved[name]: dirs.append(resolved[name])
        else:
            # Its target did not answer in time: shown, marked, the person can still try to open it.
            dirs.append({"name": name, "link": target, "slow": True})
    dirs.sort(key=lambda d: (d["name"].casefold(), d["name"]))
    partial = not done
    if head["real"] != path: out["real"] = head["real"]
    out.update(enter=head["enter"], list=head["list"], write=head["write"], dirs=dirs[:DIRLIST_MAX], total=len(dirs),
               truncated=len(dirs) > DIRLIST_MAX or bool(summary.get("more")) or (partial and not summary),
               hidden=summary.get("hidden", 0), skipped=summary.get("skipped", 0), partial=partial)
    if partial: out["note"] = "这个目录读得很慢，只列出了一部分" if not summary else "有的链接指向的地方没响应"
    return out


def dir_list(request):
    """dirList {path | paths, hidden?, query?}: read-only, see the block comment above."""
    if set(request) - DIRLIST_KEYS: raise BridgeError("请求里有不认识的字段")
    hidden = request.get("hidden", False)
    if not isinstance(hidden, bool): raise BridgeError("hidden 要是 true / false")
    query = request.get("query", "")
    if not isinstance(query, str) or len(query) > 100 or any(ord(c) < 32 for c in query): raise BridgeError("筛选的字不对")
    query = query.strip().casefold()
    if "paths" in request:
        paths = request["paths"]
        if "path" in request or not isinstance(paths, list) or not 1 <= len(paths) <= DIRLIST_PATHS:
            raise BridgeError("目录列表不对（1 到 %d 个）" % DIRLIST_PATHS)
        lists, end = [], time.monotonic() + DIRLIST_BUDGET
        for raw in paths:
            try: path = dir_path(raw)
            except BridgeError as exc:
                lists.append({"path": raw if isinstance(raw, str) else "", "error": str(exc), "code": "bad", "dirs": []}); continue
            left = min(DIRLIST_TIMEOUT, end - time.monotonic())
            if left < 0.2:
                lists.append({"path": path, "error": DIRLIST_ERRORS["budget"], "code": "budget", "dirs": []}); continue
            lists.append(dir_listing(path, hidden, "", left))
        return {"lists": lists}
    return dir_listing(dir_path(request.get("path")), hidden, query, DIRLIST_TIMEOUT)


def receipt_open(state_dir, req_id, digest, unknown="上次新建的结果未知：先刷新列表看看，别直接重试"):
    """Same receipts as other mutations: written before anything happens, never executed twice."""
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(state_dir / "receipts.sqlite", timeout=5)
    db.execute("CREATE TABLE IF NOT EXISTS receipts (id TEXT PRIMARY KEY, digest TEXT, result TEXT)")
    db.execute("BEGIN IMMEDIATE")
    previous = db.execute("SELECT digest, result FROM receipts WHERE id=?", (req_id,)).fetchone()
    if previous:
        db.rollback(); db.close()
        if previous[0] != digest: raise BridgeError("Request id reused with different content")
        if previous[1] is None: raise BridgeError(unknown)
        return None, json.loads(previous[1])
    db.execute("INSERT INTO receipts VALUES (?, ?, NULL)", (req_id, digest))
    db.commit()
    return db, None


def receipt_peek(state_dir, req_id, digest):
    """The stored result of a request already handled, without claiming the id; None if new.
    An id whose outcome is unknown or that came with other content raises like receipt_open."""
    path = state_dir / "receipts.sqlite"
    if not path.exists(): return None
    with closing(sqlite3.connect(path, timeout=5)) as db:
        try: previous = db.execute("SELECT digest, result FROM receipts WHERE id=?", (req_id,)).fetchone()
        except sqlite3.Error: return None
    if not previous: return None
    if previous[0] != digest: raise BridgeError("Request id reused with different content")
    if previous[1] is None: raise BridgeError("上次的结果未知：先刷新列表看看，别直接重试")
    return json.loads(previous[1])


def receipt_save(db, req_id, result):
    db.execute("UPDATE receipts SET result=? WHERE id=?", (json.dumps(result), req_id))
    db.commit()


def pane_agent_state(pane, kind):
    """ready / blocked / starting from what Herdr sees in the pane now."""
    expected = "claude" if kind == "ch" else kind
    if pane.get("agent") != expected: return None
    status = pane.get("agent_status")
    return "ready" if status in ("idle", "done") else "blocked" if status == "blocked" else "starting"


def start_in_pane(prefix, pane_id, kind, name, deadline, args=()):
    """Hand the start to Herdr and wait only briefly (CREATE_START_WAIT_MS): a ready agent answers
    "ready" at once; a slower one is "starting" and keeps starting after Herdr's wait ends (checked
    with Herdr 0.8.2). The phone then polls. A shell that is not at its prompt yet is retried for
    up to CREATE_SHELL_WAIT seconds: Herdr refused before typing anything."""
    began, wait_ms = time.monotonic(), CREATE_START_WAIT_MS
    while True:
        if deadline - time.monotonic() < wait_ms / 1000 + 2: return {"state": "starting", "agent_name": name}
        try:
            call(prefix + ["agent", "start", name, "--kind", kind, "--pane", pane_id, "--timeout", str(wait_ms)]
                 + (["--", *args] if args else []), timeout=wait_ms / 1000 + 4)
            return {"state": "ready", "agent_name": name}
        except HerdrRejected as exc:
            if exc.code in CREATE_SHELL_NOT_READY and time.monotonic() - began < CREATE_SHELL_WAIT:
                time.sleep(0.4); continue
            # Another Herdr build with another minimum: nothing was typed, so one longer wait is safe.
            if exc.code == "invalid_agent_timeout" and wait_ms < 20000:
                wait_ms = 20000; continue
            if exc.code == "agent_not_ready": return {"state": "blocked", "agent_name": name}
            if "timeout" in exc.code: return {"state": "starting", "agent_name": name}
            detail = exc.detail[:300]
            if exc.code in CREATE_SHELL_NOT_READY: detail = "新终端过了 %d 秒还没到命令提示符，没输入启动命令" % CREATE_SHELL_WAIT
            return {"state": "failed", "code": exc.code, "detail": detail, "typed": exc.code not in CREATE_PRE_START}
        except BridgeError:
            return {"state": "starting", "agent_name": name}


def start_ch(prefix, pane_id, deadline, text=CH_NEW):
    """Type `ch new` (or the checked `ch --host H resume ID`) into the new shell and look for Claude
    for a moment (CREATE_CH_WAIT); ch then still has to log in to the other computer, so "starting"
    is the usual answer. The phone polls."""
    try:
        call(prefix + ["pane", "run", pane_id, text])
    except HerdrRejected as exc:
        return {"state": "failed", "code": exc.code, "detail": exc.detail[:300], "typed": exc.code not in CREATE_PRE_START}
    except BridgeError:
        return {"state": "starting"}
    seen, until = None, min(deadline - 1, time.monotonic() + CREATE_CH_WAIT)
    while time.monotonic() < until:
        time.sleep(0.5)
        try: pane = call(prefix + ["pane", "get", pane_id]).get("pane") or {}
        except BridgeError: continue
        seen = pane_agent_state(pane, "ch") or seen
        if seen in ("ready", "blocked"): break
    return {"state": seen or "starting", "detected": bool(seen)}


def refusal_as_resume(exc):
    """A resume refused before anything was made says 没继续 instead of 没创建 (same meaning)."""
    text = str(exc)
    return BridgeError("没继续：" + text[len("没创建："):]) if text.startswith("没创建：") else exc


def create_agent(request, prefix, state_dir):
    if request.get("resume") is None: return create_checked(request, prefix, state_dir)
    try: return create_checked(request, prefix, state_dir)
    except BridgeError as exc:
        changed = refusal_as_resume(exc)
        if changed is exc: raise
        raise changed from exc


def create_checked(request, prefix, state_dir):
    started_at = time.monotonic()
    deadline = started_at + CREATE_BUDGET
    extra = set(request) - CREATE_KEYS
    if extra: raise BridgeError("没创建：请求里有不认识的字段")
    req_id = request.get("id", "")
    if not isinstance(req_id, str) or not re.fullmatch(r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}", req_id):
        raise BridgeError("Mutation requires a UUID request id")
    kind = request.get("kind")
    if kind not in CREATE_KINDS + CREATE_MORE + ("shell",): raise BridgeError("没创建：不支持的 Agent 类型")
    place = request.get("workspace")
    if not isinstance(place, str) or not (place in ("new", "auto") or re.fullmatch(r"w[A-Za-z0-9]{1,16}", place)):
        raise BridgeError("没创建：位置不对")
    spec = resume_spec(request["resume"], kind) if request.get("resume") is not None else None
    # A new ch conversation may name one of ch's own hosts; a resumed one already has its host.
    ch_host = request.get("ch_host")
    if ch_host is not None:
        if kind != "ch": raise BridgeError("没创建：只有 ch 会话需要选择账号")
        if spec: raise BridgeError("没创建：继续已有对话时，账号由那段记录决定")
        if not isinstance(ch_host, str) or not CH_HOST.fullmatch(ch_host):
            raise BridgeError("没创建：ch 账号名不对")
        hosts = ch_hosts()
        if hosts is None: raise BridgeError("没创建：读不到 ch 的主机配置（~/.config/ch/config.toml）")
        if ch_host not in hosts: raise BridgeError("没创建：ch 里没有叫 " + ch_host + " 的主机")
    digest = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
    # A request already handled answers from its receipt, before any check against today's state
    # (a resumed conversation is running by now, which the checks below would refuse).
    done = receipt_peek(state_dir, req_id, digest)
    if done is not None: return done
    if kind != "shell" and not find_executable(kind):
        raise BridgeError("没创建：这台电脑上没找到 " + kind + " 命令" + ("（装好，或检查它在不在 PATH / ~/.local/bin 里）" if spec else ""))
    # Reads only so far: a failure here created nothing, and says so (not "outcome unknown").
    try:
        workspaces = create_workspaces(prefix)
        if place not in ("new", "auto") and not any(w["workspace_id"] == place for w in workspaces):
            raise BridgeError("没创建：那个工作区已经不在了，刷新一下")
        cwd = create_dir(request.get("cwd"))
        if spec: resume_checks(spec)
    except (BridgeError, OSError) as exc:
        if str(exc).startswith(("没创建", "没继续")):
            if spec and "不存在" in str(exc) and str(exc).startswith("没创建：目录"): raise BridgeError(str(exc) + "了（可能被删掉或改名了）") from exc
            raise
        raise BridgeError("没创建：读不到 Herdr 的工作区（" + str(exc)[:160] + "）") from exc
    asked = place
    if place == "auto": place = auto_workspace(workspaces, cwd)
    db, previous = receipt_open(state_dir, req_id, digest)
    if previous is not None: return previous
    try:
        args = (["workspace", "create"] if place == "new" else ["tab", "create", "--workspace", place]) + ["--cwd", cwd, "--no-focus"]
        try:
            made = call(prefix + args)
        except HerdrRejected as exc:
            receipt_save(db, req_id, {"created": False, "code": exc.code})
            raise BridgeError("没创建：Herdr 没接受（" + exc.code + "）") from exc
        except BridgeError as exc:
            raise BridgeError("新建结果未知：Herdr 没及时回应。先刷新列表看看，别直接重试") from exc
        root = made.get("root_pane") or {}
        pane_id = root.get("pane_id")
        if not isinstance(pane_id, str) or not re.fullmatch(r"w[A-Za-z0-9]+:p[A-Za-z0-9]+", pane_id):
            raise BridgeError("新建结果未知：Herdr 没返回新窗格。先刷新列表看看，别直接重试")
        result = {"created": True, "kind": kind, "cwd": cwd, "pane_id": pane_id,
                  "tab_id": (made.get("tab") or {}).get("tab_id") or root.get("tab_id"),
                  "workspace_id": (made.get("workspace") or {}).get("workspace_id") or root.get("workspace_id") or place,
                  "new_workspace": place == "new", "state": "ready" if kind == "shell" else "starting"}
        if asked == "auto": result["workspace_label"] = next((w["label"] for w in workspaces if w["workspace_id"] == place), "")
        if spec: result["resume"] = {"id": spec["id"], **({"host": spec["host"]} if spec.get("host") else {})}
        # Saved before starting: even if this process dies now, a retry reports the pane, not a new one.
        receipt_save(db, req_id, result)
        # A plain terminal (会话 「新建终端」): the tab's own shell is all there is to start. The new
        # pane goes back as the 会话 list shows it (with its identity), so the phone opens it at once.
        if kind == "shell":
            try:
                got = call(prefix + ["pane", "get", pane_id])
                pane = got.get("pane", got) if isinstance(got, dict) else {}
                if pane.get("pane_id") == pane_id and pane.get("terminal_id") and not pane.get("agent"):
                    label = next((w.get("label", "") for w in workspaces if w["workspace_id"] == result["workspace_id"]), "")
                    result["pane"] = dict(pane, identity=identity(pane), workspace_label=label)
            except BridgeError: pass
            receipt_save(db, req_id, result)
            return result
        name = "pocket-" + req_id[:8]
        if kind == "ch":
            text = resume_text(spec) if spec else (" ".join(shlex.quote(w) for w in ("ch", "--host", ch_host, "new")) if ch_host else CH_NEW)
            if ch_host and not spec: result["ch_host"] = ch_host
            outcome = start_ch(prefix, pane_id, deadline, text)
        else: outcome = start_in_pane(prefix, pane_id, kind, name, deadline, spec["args"] if spec else ())
        if outcome["state"] != "ready":
            # One last look: what is actually in the pane now.
            try:
                now = pane_agent_state(call(prefix + ["pane", "get", pane_id]).get("pane") or {}, kind)
                if now: outcome = dict(outcome, state=now, detected=True)
            except BridgeError: pass
        result.update(outcome)
        receipt_save(db, req_id, result)
        return result
    finally:
        db.close()


# ─── Slash commands ─────────────────────────────────────────────────────────
# The phone ships the built-in command lists; this adds what the user installed: Claude custom
# commands and skills (user + project, from the pane's working directory upwards) and Codex custom
# prompts. Names only — file contents are never read or returned.
COMMAND_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
COMMANDS_MAX = 200


def project_dirs(cwd):
    """The pane's directory and its parents, stopping above the home directory or after 8 levels."""
    try: path = Path(cwd).resolve() if isinstance(cwd, str) and cwd.startswith("/") else None
    except (OSError, RuntimeError): path = None
    if path is None: return []
    home, found = Path.home().resolve(), []
    while len(found) < 8:
        if path == home or path == path.parent: break
        found.append(path)
        path = path.parent
    return found


def command_files(folder, prefix=""):
    """`*.md` under a commands folder; one level of sub-folders becomes `dir:name`, like Claude."""
    names = []
    try: entries = sorted(folder.iterdir(), key=lambda p: p.name)
    except OSError: return names
    for entry in entries[:400]:
        try:
            if entry.is_file() and entry.suffix == ".md" and COMMAND_NAME.fullmatch(entry.stem):
                names.append(prefix + entry.stem)
            elif entry.is_dir() and not prefix and COMMAND_NAME.fullmatch(entry.name):
                names.extend(command_files(entry, entry.name + ":"))
        except OSError: continue
    return names


def skill_names(folder):
    names = []
    try: entries = sorted(folder.iterdir(), key=lambda p: p.name)
    except OSError: return names
    for entry in entries[:400]:
        try:
            if entry.is_dir() and COMMAND_NAME.fullmatch(entry.name) and (entry / "SKILL.md").is_file(): names.append(entry.name)
        except OSError: continue
    return names


def custom_commands(agent):
    provider = agent.get("agent")
    home, seen, found = Path.home(), set(), []
    def add(name, kind, scope):
        if name in seen or len(found) >= COMMANDS_MAX: return
        seen.add(name); found.append({"name": name, "kind": kind, "scope": scope})
    if provider == "claude":
        for directory in project_dirs(agent.get("foreground_cwd") or agent.get("cwd")):
            for name in command_files(directory / ".claude/commands"): add(name, "command", "project")
            for name in skill_names(directory / ".claude/skills"): add(name, "skill", "project")
        for name in command_files(home / ".claude/commands"): add(name, "command", "user")
        for name in skill_names(home / ".claude/skills"): add(name, "skill", "user")
    elif provider == "codex":
        codex_home = Path(os.environ.get("CODEX_HOME") or home / ".codex")
        for name in command_files(codex_home / "prompts", ""):
            if ":" not in name: add("prompts:" + name, "prompt", "user")
    elif provider == "agy":
        for directory in project_dirs(agent.get("foreground_cwd") or agent.get("cwd")):
            for sub in (".agents", ".agent"):
                for name in skill_names(directory / sub / "skills"): add(name, "skill", "project")
                for name in command_files(directory / sub / "workflows"): add(name, "command", "project")
        for folder in (home / ".gemini/config/skills", home / ".gemini/antigravity-cli/skills"):
            for name in skill_names(folder): add(name, "skill", "user")
    return {"provider": provider or "", "commands": found}


# ─── Closing sessions ─────────────────────────────────────────────────────────
# Ending an agent or closing its pane from the phone. Both end running processes, so the
# phone names the exact pane and the identity it showed the person; the bridge re-checks
# that against the live pane, writes a receipt before acting and never runs anything twice.
#  · exitAgent (in mutate): the agent quits its own way; the bridge picks the command
#    (Claude Code `/exit`, Codex `/quit`), only while the agent is idle. The pane stays a shell.
#  · closePane: `herdr pane close <pane>`, nothing else. The pane's processes end with it.
# For a ch-cli attach the pane only holds the SSH attach: closing it detaches and the remote
# tmux session keeps running (it can be resumed with `ch resume`); exiting the agent ends it.
# opencode: `/exit` (aliases /quit, /q) in its command list, checked in the opencode 1.2.20 binary.
# Kinds without a known command are not offered 结束 Agent, only closing the pane.
EXIT_COMMANDS = {"claude": "/exit", "codex": "/quit", "agy": "/exit", "opencode": "/exit"}
CLOSE_KEYS = {"v", "op", "session", "id", "target", "identity"}
PANE_ID = re.compile(r"w[A-Za-z0-9]+:p[A-Za-z0-9]+")
HIDDEN_ID = re.compile(r"[a-f0-9]{64}|remote:[a-f0-9]{24}:[a-f0-9]{64}")
HIDDEN_MAX = 2000


def close_target(request, prefix):
    """The live pane and its agent (or None), only if it is still what the phone showed."""
    target, expected = request.get("target"), request.get("identity")
    if not isinstance(target, str) or not PANE_ID.fullmatch(target):
        raise BridgeError("没关：窗格编号不对")
    if not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected):
        raise BridgeError("没关：缺少窗格身份")
    agent = next((a for a in agents(prefix) if a.get("pane_id") == target), None)
    try: live = call(prefix + ["pane", "get", target])
    except HerdrRejected as exc:
        if exc.code == "pane_not_found": raise BridgeError("没关：这个窗格已经不在了，刷新一下") from exc
        raise
    pane = live.get("pane", live)
    if pane.get("pane_id") != target: raise BridgeError("没关：这个窗格已经不在了，刷新一下")
    if agent:
        if agent["identity"] != expected: raise BridgeError("没关：这个窗格里的 Agent 变了，刷新列表再看")
    elif pane.get("agent") or not pane.get("terminal_id") or identity(pane) != expected:
        raise BridgeError("没关：这个窗格变了，刷新列表再看")
    return pane, agent


def close_info(request, prefix):
    """Read-only facts for the confirmation sheet: where the pane is and what closing it means."""
    pane, agent = close_target(request, prefix)
    wid, tid = pane.get("workspace_id"), pane.get("tab_id")
    workspace = next((w for w in call(prefix + ["workspace", "list"]).get("workspaces", []) if w.get("workspace_id") == wid), {})
    tab = next((t for t in call(prefix + ["tab", "list", "--workspace", wid]).get("tabs", []) if t.get("tab_id") == tid), {}) if wid else {}
    route = probe_pane(agent, prefix, agent["agent"])["route"] if agent else None
    provider = (agent or {}).get("agent")
    return {"pane_id": pane["pane_id"], "agent": provider, "agent_status": (agent or {}).get("agent_status"),
            "focused": bool(pane.get("focused")), "workspace_label": str(workspace.get("label") or ""),
            "tab_label": str(tab.get("label") or ""), "tab_panes": tab.get("pane_count"),
            "workspace_panes": workspace.get("pane_count"), "exit_command": EXIT_COMMANDS.get(provider),
            "ch": bool(route), "ch_session": Path(route["workspace"]).name if route else None}


def close_pane(request, prefix, state_dir):
    extra = set(request) - CLOSE_KEYS
    if extra: raise BridgeError("没关：请求里有不认识的字段")
    req_id = request.get("id", "")
    if not isinstance(req_id, str) or not re.fullmatch(r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}", req_id):
        raise BridgeError("Mutation requires a UUID request id")
    digest = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
    db, previous = receipt_open(state_dir, req_id, digest, "上次关闭的结果未知：先刷新列表看看，别直接重试")
    if previous is not None: return previous
    try:
        try:
            pane, agent = close_target(request, prefix)
        except BridgeError as exc:
            # Checked before anything was closed: record the refusal so this id can never act later.
            receipt_save(db, req_id, {"closed": False, "refused": str(exc)[:300]})
            raise
        target = pane["pane_id"]
        try:
            call(prefix + ["pane", "close", target])
        except HerdrRejected as exc:
            receipt_save(db, req_id, {"closed": False, "code": exc.code})
            if exc.code == "pane_not_found": raise BridgeError("没关：这个窗格已经不在了，刷新一下") from exc
            raise BridgeError("没关：Herdr 没接受（" + exc.code + "）") from exc
        except BridgeError as exc:
            raise BridgeError("关闭结果未知：Herdr 没及时回应。刷新列表看看，别直接重试") from exc
        result = {"closed": True, "pane_id": target, "agent": (agent or {}).get("agent"), "verified": False}
        receipt_save(db, req_id, result)
        try: call(prefix + ["pane", "get", target])
        except HerdrRejected as exc: result["verified"] = exc.code == "pane_not_found"
        except BridgeError: pass
        receipt_save(db, req_id, result)
        return result
    finally:
        db.close()


# ─── tmux (0.6): the SSH user's own tmux sessions ─────────────────────────────────────────────
# Every tmux server the SSH user runs is listed: the default one (no -L/-S; $TMUX is dropped so a
# bridge started inside tmux does not pick that server by accident; TMUX_TMPDIR is honored like
# tmux itself does) and the named ones (`tmux -L work`) whose sockets sit in the user's tmux socket
# directories ($TMUX_TMPDIR/tmux-UID, /tmp/tmux-UID, /private/tmp/tmux-UID on macOS,
# $XDG_RUNTIME_DIR/tmux-UID, /run/user/UID/tmux-UID). Only a directory owned by the user, not a
# symlink and not group/world-writable, is read; in it only real sockets owned by the user (never
# a symlink) are used, addressed as `-S <path>` (argv). A dead socket answers "no server" at once
# and is skipped; a hung server times out on its own (the servers are read in parallel).
# ch's native-route servers (/tmp/ch-native-UID-*/tmux.sock, status bar off, one Claude per
# `ch-<uuid>` session) are not in these directories: they are ch's plumbing behind the Herdr pane
# that attaches to them, not sessions the person opened, and are never read.
# Commands are argv lists, never shell strings. Only tmuxNew can start a server (the person asked
# for a new session; always the default one); every other command needs one already running.
#  · tmux: list panes (no server running → empty, not an error; `looked` says which directories
#    were read, `skipped` what was refused and why, `servers` each server's state). Panes running
#    the Herdr client are left out: those agents are already in the app. A pane whose process tree
#    holds exactly one Claude Code / Codex process is listed as that agent (`agent`), with its
#    state read from the screen; `resolve: true` also locates its transcript the way Herdr panes
#    are resolved (process FDs, native session dir, argv, title; never a guess).
#  · tmuxRead: one pane's screen plus recent scrollback, colors as SGR only (clean_ansi).
#  · tmuxSend: text, text + Enter, or one named key into one pane. Same rules as Herdr pane
#    input: a UUID receipt is committed before anything is written, a request is never run
#    twice, and a failure after the first write leaves the outcome unknown.
#  · tmuxInfo / tmuxNew: directories to offer, then `tmux new-session -d -s NAME -c DIR`.
#  · tmuxKill: close one pane or one whole session (never one holding the Herdr client).
#  · Agent ops (agents with a target, read, prompt, key, commands) aimed at a tmux pane id are
#    served here for a detected agent; prompts go in through tmuxSend's receipts.
# Panes are addressed by tmux's own id (%N; on a named server %N@<12 hex of the socket path's
# hash>, since every server counts from %0) plus an identity hash (server pid, pane id, pane pid,
# and the socket path for a named server), so a pane that was closed and whose id came back in a
# new server is never written to. Every read or write re-lists that one server first.
# An agent in a pane is addressed by a second identity that adds the agent process (pid, start
# time): when it exits or is replaced, input aimed at it is refused.
# tmux on another computer (behind a ch-cli route or not) is not listed: local only.
TMUX_PANE_ID = re.compile(r"%\d{1,9}(?:@[0-9a-f]{12})?")
TMUX_RAW_ID = re.compile(r"%\d{1,9}")
TMUX_SEP = "\x1f"
# Some tmux builds do not pass control characters through -F output: they print \x1f as the
# four characters "\037" (read back as is) or as "_" (utf8_sanitize). For the latter the list is
# read again with a printable separator; tmux_sep remembers which one this server needs.
TMUX_SEP_ESCAPED = "\\037"
TMUX_SEP_PRINTABLE = "\u00a0|hp|\u00a0"
TMUX_SEP_PLAIN = " |hp| "
TMUX_FIELDS = ("pid", "pane_id", "pane_pid", "session_name", "window_index", "window_name", "window_active",
               "pane_index", "pane_active", "session_attached", "pane_current_command", "pane_current_path",
               "pane_width", "pane_height", "pane_dead", "window_panes", "pane_title", "session_id")
TMUX_FORMAT = TMUX_SEP.join("#{%s}" % f for f in TMUX_FIELDS)
TMUX_MAX = 64
TMUX_SCROLL = 200
TMUX_TEXT = 16000
TMUX_SEND_KEYS = {"v", "op", "id", "target", "identity", "action", "text", "key"}

# ─── Terminal keys: the phone's key bar and direct keyboard (paneKey, tmuxSend key) ──────────
# One key name: optional modifiers in the order ctrl+, alt+, shift+, then a named key or one
# printable ASCII character ("ctrl+shift+left", "alt+x", "shift+tab", "f5", "|"). The phone
# (termkeys.js) uses the same table to grey out what cannot be sent; tests/fixtures/term_keys.json
# pins both. Bytes follow xterm: CSI 1;m X for modified cursor / F1–F4 keys, CSI n;m ~ for the
# tilde keys, CSI 27;m;k ~ (modifyOtherKeys) for modified Enter / Tab / Esc, Esc prefix for Alt,
# C0 codes for Ctrl. Seen live (Herdr 0.8.2, tmux 3.7c, `od -c` in the pane): Herdr's own key
# names give these bytes for the cursor, F, Enter, Tab, Esc, Backspace and Space keys and follow the
# pane's cursor-key mode (↑ is ESC O A after DECCKM), but it has no Home / End / PgUp / PgDn /
# Insert / Delete and sends plain Tab for ctrl+tab and "?" for ctrl+?; tmux names its keys (Up,
# S-Home, C-PPage, BTab…) but sends plain Enter for S-Enter / C-Enter and plain Tab for C-Tab,
# types an unknown key name as text, and takes an argument ending in ";" as a command separator.
# Where a name would be wrong the bytes go in as literal text instead; NUL (ctrl+space, ctrl+@)
# only ever as a key name (it cannot be an argument).
TERM_KEY_BASES = ("esc", "tab", "enter", "backspace", "space", "up", "down", "left", "right", "home", "end",
                  "insert", "delete", "pageup", "pagedown") + tuple("f%d" % i for i in range(12, 0, -1))
TERM_KEY = re.compile(r"(ctrl\+)?(alt\+)?(shift\+)?(%s|[!-~])" % "|".join(TERM_KEY_BASES))
TERM_CSI_LETTER = {"up": "A", "down": "B", "right": "C", "left": "D", "home": "H", "end": "F"}
TERM_SS3 = {"f1": "P", "f2": "Q", "f3": "R", "f4": "S"}
TERM_TILDE = {"insert": 2, "delete": 3, "pageup": 5, "pagedown": 6, "f5": 15, "f6": 17, "f7": 18, "f8": 19,
              "f9": 20, "f10": 21, "f11": 23, "f12": 24}
TERM_CTRL = {"@": "\x00", "[": "\x1b", "\\": "\x1c", "]": "\x1d", "^": "\x1e", "_": "\x1f", "/": "\x1f", "?": "\x7f"}
TERM_TMUX = {"up": "Up", "down": "Down", "left": "Left", "right": "Right", "home": "Home", "end": "End",
             "insert": "IC", "delete": "DC", "pageup": "PPage", "pagedown": "NPage", **{"f%d" % i: "F%d" % i for i in range(1, 13)}}
TERM_KEY_REFUSED = "没发出去：这个组合键在终端里没有对应的按键码"


def term_key(name):
    """(ctrl, alt, shift, base) of a key name, None when it is not one."""
    m = TERM_KEY.fullmatch(name) if isinstance(name, str) else None
    return (bool(m.group(1)), bool(m.group(2)), bool(m.group(3)), m.group(4)) if m else None


def term_key_bytes(name, app_cursor=False):
    """The bytes a key sends (xterm; app_cursor: DECCKM is on). None: no encoding exists."""
    parsed = term_key(name)
    if not parsed: return None
    ctrl, alt, shift, base = parsed
    m = 1 + shift + 2 * alt + 4 * ctrl
    if base in TERM_CSI_LETTER:
        x = TERM_CSI_LETTER[base]
        return ("\x1bO" if app_cursor else "\x1b[") + x if m == 1 else "\x1b[1;%d%s" % (m, x)
    if base in TERM_SS3: return "\x1bO" + TERM_SS3[base] if m == 1 else "\x1b[1;%d%s" % (m, TERM_SS3[base])
    if base in TERM_TILDE: return "\x1b[%d~" % TERM_TILDE[base] if m == 1 else "\x1b[%d;%d~" % (TERM_TILDE[base], m)
    if base in ("enter", "tab", "esc"):
        plain, code = {"enter": ("\r", 13), "tab": ("\t", 9), "esc": ("\x1b", 27)}[base]
        if m == 1: return plain
        if m == 3: return "\x1b" + plain
        if base == "tab" and m == 2: return "\x1b[Z"
        return "\x1b[27;%d;%d~" % (m, code)
    esc = "\x1b" if alt else ""
    if base == "backspace": return esc + ("\x08" if ctrl else "\x7f")
    if base == "space": return esc + ("\x00" if ctrl else " ")
    c = base.upper() if shift and base.isalpha() else base
    if ctrl:
        if c.isalpha(): c = chr(ord(c.upper()) - 64)
        elif c in TERM_CTRL: c = TERM_CTRL[c]
        else: return None
    return esc + c


def herdr_key_args(name):
    """`pane send-keys` / `pane send-text` arguments (after the pane id) for one key, None if none."""
    data = term_key_bytes(name)
    if data is None: return None
    ctrl, alt, shift, base = term_key(name)
    # Herdr's names, which follow the pane's cursor-key mode. Not where Herdr differs from xterm: it has
    # no ctrl+tab (plain Tab), drops the modifiers of ctrl+alt+shift+backspace and sends modified F3 as
    # CSI 13;m ~ (seen live); those go in as bytes.
    if base in ("up", "down", "left", "right") or base[:1] == "f" and base[1:].isdigit() and not (base == "f3" and (ctrl or alt or shift)) \
            or base in ("enter", "esc", "space") or base == "backspace" and not (ctrl and alt and shift) \
            or base == "tab" and not (ctrl and not shift):
        return ["send-keys", name]
    if data in ("\x00", "\x1b\x00"): return ["send-keys", ("ctrl+alt+" if alt else "ctrl+") + "space"]
    return ["send-text", data]


def tmux_literal(text):
    # tmux reads an argument that ends in ";" as the end of a command: escape that last ";".
    return text[:-1] + "\\;" if text.endswith(";") else text


def tmux_key_args(name):
    """`send-keys -t <pane>` arguments for one key, None if none."""
    data = term_key_bytes(name)
    if data is None: return None
    ctrl, alt, shift, base = term_key(name)
    mods = ("C-" if ctrl else "") + ("M-" if alt else "")
    if base in TERM_TMUX: return [mods + ("S-" if shift else "") + TERM_TMUX[base]]
    plain = {"enter": "Enter", "esc": "Escape", "space": "Space"}
    if base in plain and not shift and not ctrl: return [mods + plain[base]]
    if base == "space" and ctrl: return [mods + "Space"]
    if base == "tab" and not ctrl: return [("M-" if alt else "") + ("BTab" if shift else "Tab")] if not (alt and shift) else ["-l", "--", data]
    if base == "backspace": return [mods + ("h" if ctrl else "BSpace")] if ctrl or alt else ["BSpace"]
    if len(base) == 1 and base.isalpha() and (ctrl or alt): return [mods + (base.lower() if ctrl else base.upper() if shift else base)]
    if base in ("@", "[", "\\", "]", "^", "_", "/", "?") and ctrl and not alt: return ["C-" + base]
    if "\x00" in data: return None
    return ["-l", "--", tmux_literal(data)]
TMUX_SKIP = ("herdr",)
TMUX_NO_SERVER = re.compile(r"(?i)no server running|error connecting to|no such file or directory|server exited")
# Foreground commands that cannot be an agent: no process walk for these panes.
TMUX_SHELLS = {"bash", "zsh", "sh", "fish", "dash", "ksh", "tcsh", "csh", "login", "tmux", "less", "man", "top", "htop", "vim", "nvim", "vi", "nano", "emacs"}
TMUX_AGENTS = ("claude", "codex", "agy")
TMUX_AGENT_SCREENS = 24        # agent panes whose screen is read for their state, per list
# Working: Codex (and older Claude) print "esc to interrupt"; Claude Code 2.1.2xx shows only its
# spinner line, a glyph and a gerund with an ellipsis ("✽ Ionizing…", "· Ionizing… (4s · ↓ 28 tokens)").
# Its finished line has no ellipsis ("✻ Crunched for 7s · done 17:51").
TMUX_WORKING = re.compile(r"(?i)\besc to interrupt\b|^\s*[·✢✳✶✻✽*]\s+[A-Za-z][a-z'-]{2,30}…")
TMUX_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}")
TMUX_SESSION_ID = re.compile(r"\$\d{1,9}")
TMUX_NEW_KEYS = {"v", "op", "id", "name", "cwd", "resume"}
TMUX_KILL_KEYS = {"v", "op", "id", "target", "identity", "scope"}
UUID_ID = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}")


class TmuxFailed(BridgeError):
    pass


def tmux_binary():
    # Like the agents: SSH exec shells often miss Homebrew / Linuxbrew / ~/.local/bin on PATH.
    return find_executable("tmux")


def tmux_run(args, timeout=6, data=None, sock=None):
    """One tmux command as argv; `sock` names a server by its socket path (-S), None = the default."""
    binary = tmux_binary()
    if not binary: raise BridgeError("电脑上没找到 tmux")
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    try:
        result = subprocess.run([binary, "-u", *(["-S", sock] if sock else []), *args], capture_output=True,
                                timeout=timeout, env=env, input=data.encode() if data is not None else None)
    except subprocess.TimeoutExpired as exc:
        raise BridgeError("tmux 没有及时回应") from exc
    out = result.stdout.decode("utf-8", "replace")
    if result.returncode:
        raise TmuxFailed((result.stderr.decode("utf-8", "replace") or out or "tmux failed").strip()[:300])
    return out


def tmux_int(value):
    try: return int(value)
    except (TypeError, ValueError): return 0


def tmux_public(pane):
    return {k: v for k, v in pane.items() if not k.startswith("_")}


_tmux_sep = {}


def tmux_rows(args, fields, sock=None, timeout=6):
    """Run a tmux -F list with one field per name and split its lines into fields, coping with
    builds that escape the 0x1f separator (see TMUX_SEP_ESCAPED). Lines that do not split into
    exactly len(fields) parts are dropped. Each server remembers its own separator (servers of
    different tmux builds can run side by side)."""
    count = len(fields)
    cached = _tmux_sep.get(sock or "")
    order = [cached] if cached else []
    order += [x for x in (TMUX_SEP, TMUX_SEP_PRINTABLE, TMUX_SEP_PLAIN) if x != cached]
    for sep in order:
        out = tmux_run(args + ["-F", sep.join("#{%s}" % f for f in fields)], timeout=timeout, sock=sock)
        lines = [x for x in out.split("\n") if x.strip()]
        if not lines: return []
        for split in ((sep, TMUX_SEP_ESCAPED) if sep == TMUX_SEP else (sep,)):
            rows = [x.split(split) for x in lines if len(x.split(split)) == count]
            if rows:
                # Control characters came back as "_": the next list asks with a printable one
                # right away (the plain one for builds that also turn non-ASCII into "_").
                if sep != TMUX_SEP: _tmux_sep[sock or ""] = sep
                return rows
    return []


# ─── Which tmux servers ─────────────────────────────────────────────────────
TMUX_SOCKETS_MAX = 16          # named servers read per list
TMUX_NAMED_TIMEOUT = 3         # a named server that does not answer in time is reported, not waited for
TMUX_SOCKET_NAME = re.compile(r"[^\x00-\x1f\x7f/]{1,100}")


def tmux_socket_dirs():
    """The directories tmux keeps this user's sockets in, the default server's first (tmux uses
    $TMUX_TMPDIR when set, else /tmp). Paths only; tmux_servers checks them."""
    name = "tmux-%d" % os.getuid()
    base = os.environ.get("TMUX_TMPDIR") or ""
    out = [os.path.join(base, name)] if base.startswith("/") else []
    out.append("/tmp/" + name)
    if sys.platform == "darwin": out.append("/private/tmp/" + name)
    runtime = os.environ.get("XDG_RUNTIME_DIR") or ""
    if runtime.startswith("/"): out.append(os.path.join(runtime, name))
    out.append("/run/user/%d/%s" % (os.getuid(), name))
    seen, dirs = set(), []
    for d in out:
        d = os.path.normpath(d)
        if d not in seen: seen.add(d); dirs.append(d)
    return dirs


def tmux_server_key(path):
    return hashlib.sha256(("tmux-socket:" + path).encode()).hexdigest()[:12]


def tmux_servers():
    """(servers, looked, skipped). servers[0] is the default server ({sock: None}); the others are
    named servers found as sockets: {sock: path, key, name}. `looked` = the directories read,
    `skipped` = [{path, reason}] for what was refused (wrong owner, unsafe mode, a symlink).
    Nothing here talks to a server; lstat only, so no symlink is ever followed."""
    uid, dirs = os.getuid(), tmux_socket_dirs()
    servers = [{"sock": None, "key": "", "name": "default", "default": True}]
    looked, skipped, seen_dirs, seen_socks = [], [], set(), set()
    if dirs:
        # The default server's socket (no -S) must not come back as a named one.
        try:
            st = os.lstat(os.path.join(dirs[0], "default"))
            seen_socks.add((st.st_dev, st.st_ino))
        except OSError: pass
    for index, d in enumerate(dirs):
        try: st = os.lstat(d)
        except FileNotFoundError:
            if index == 0: looked.append(d)
            continue
        except OSError:
            skipped.append({"path": d, "reason": "读不了"}); continue
        if (st.st_dev, st.st_ino) in seen_dirs: continue
        seen_dirs.add((st.st_dev, st.st_ino)); looked.append(d)
        if stat_module.S_ISLNK(st.st_mode): skipped.append({"path": d, "reason": "是符号链接，没跟过去"}); continue
        if not stat_module.S_ISDIR(st.st_mode): skipped.append({"path": d, "reason": "不是目录"}); continue
        if st.st_uid != uid: skipped.append({"path": d, "reason": "不是这个用户的"}); continue
        if st.st_mode & 0o022: skipped.append({"path": d, "reason": "权限太宽，别人也能写"}); continue
        try: names = sorted(os.listdir(d))
        except OSError: skipped.append({"path": d, "reason": "读不了"}); continue
        for name in names:
            path = os.path.join(d, name)
            try: s = os.lstat(path)
            except OSError: continue
            if stat_module.S_ISLNK(s.st_mode): skipped.append({"path": path, "reason": "是符号链接，没跟过去"}); continue
            if not stat_module.S_ISSOCK(s.st_mode): continue
            if s.st_uid != uid: skipped.append({"path": path, "reason": "不是这个用户的"}); continue
            if not TMUX_SOCKET_NAME.fullmatch(name) or (s.st_dev, s.st_ino) in seen_socks: continue
            seen_socks.add((s.st_dev, s.st_ino))
            if len(servers) > TMUX_SOCKETS_MAX: skipped.append({"path": path, "reason": "tmux 服务器太多，没读"}); continue
            servers.append({"sock": path, "key": tmux_server_key(path), "name": name[:64], "default": False})
    return servers, looked, skipped[:8]


def tmux_server_panes(server, strict=False):
    """(rows, state, error) of one server: state "running", "none" (no server on that socket) or
    "error", reported. strict=True: a failing server raises instead (a read, write or create aimed
    at the default server stops there, as before)."""
    named = server["sock"] is not None
    try: rows = tmux_rows(["list-panes", "-a"], TMUX_FIELDS, server["sock"], timeout=TMUX_NAMED_TIMEOUT if named else 6)
    except TmuxFailed as exc:
        if TMUX_NO_SERVER.search(str(exc)): return [], "none", None
        if strict: raise
        return [], "error", str(exc)[:160]
    except BridgeError as exc:
        if strict: raise
        return [], "error", str(exc)[:160]
    return rows, "running", None


def tmux_panes(only=None, report=None):
    """Every live pane of the user's tmux servers (default first), in session / window / pane order.
    `only`: just the server with that key ("" = default; a failing default server then raises).
    `report` (a dict) gets looked / skipped / servers. Private keys (_pid, _sid, _title, _tid, _sock) stay in the bridge; tmux_public strips them."""
    if not tmux_binary(): return None
    servers, looked, skipped = tmux_servers()
    if only is not None: servers = [s for s in servers if s["key"] == only]
    results = {}
    named = [s for s in servers if s["sock"]]
    if named:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(8, len(named))) as pool:
            for server, value in zip(named, pool.map(tmux_server_panes, named)): results[server["key"]] = value
    # Listing every server: a failing default one is reported like a named one, so the others still show.
    if servers and servers[0]["default"]: results[""] = tmux_server_panes(servers[0], strict=only is not None)
    found, states = [], []
    for server in servers:
        rows, state, error = results[server["key"]]
        count = 0
        for parts in rows:
            (pid, tid, pane_pid, session, win, win_name, win_active, pane_index, pane_active,
             attached, command, path, width, height, dead, win_panes, title, session_id) = parts
            if not TMUX_RAW_ID.fullmatch(tid) or dead == "1" or command in TMUX_SKIP: continue
            if len(found) >= TMUX_MAX: break
            parts = ["tmux", pid, tid, pane_pid] + ([server["sock"]] if server["sock"] else [])
            ident = hashlib.sha256(json.dumps(parts).encode()).hexdigest()
            pane = {"pane_id": tid + ("@" + server["key"] if server["key"] else ""), "identity": ident, "session": session[:120],
                    "window_index": tmux_int(win), "window_name": win_name[:120], "pane_index": tmux_int(pane_index),
                    "window_panes": tmux_int(win_panes), "active": pane_active == "1" and win_active == "1",
                    "attached": tmux_int(attached) > 0, "command": command[:80], "cwd": path[:400],
                    "width": tmux_int(width), "height": tmux_int(height),
                    "_pid": tmux_int(pane_pid), "_sid": session_id if TMUX_SESSION_ID.fullmatch(session_id) else "",
                    "_title": title[:200], "_tid": tid, "_sock": server["sock"]}
            if server["sock"]: pane["server"] = server["name"]
            found.append(pane); count += 1
        entry = {"name": server["name"], "default": server["default"], "state": state, "panes": count}
        if error: entry["error"] = error
        states.append(entry)
    if report is not None: report.update(looked=looked, skipped=skipped, servers=states)
    return found


def tmux_key(target):
    """The server key a public pane id names ("" = the default server)."""
    return target.split("@", 1)[1] if "@" in target else ""


# ─── Agents inside tmux panes ───────────────────────────────────────────────
def tmux_agent_in(pane):
    """The one Claude Code / Codex process in a pane's process tree (argv, cwd and FD links only,
    like probe_pane). None for a shell, for nothing found, or for more than one agent."""
    if pane.get("command") in TMUX_SHELLS or pane.get("_pid", 0) <= 0: return None
    queue, seen, found = [pane["_pid"]], set(), []
    while queue and len(seen) < 64:
        pid = queue.pop(0)
        if pid in seen: continue
        seen.add(pid)
        snapshot = process_snapshot(pid)
        if not snapshot: continue
        kind = next((k for k in TMUX_AGENTS if is_agent_process(snapshot["argv"], k)), None)
        # A nested agent belongs to its parent, not to this pane.
        if kind: found.append({"kind": kind, "pid": pid, "snap": snapshot}); continue
        queue.extend(snapshot["children"])
    return found[0] if len(found) == 1 else None


def tmux_agent_identity(pane, found):
    return hashlib.sha256(json.dumps(["tmux-agent", pane["identity"], found["pid"], str(found["snap"].get("start"))]).encode()).hexdigest()


def tmux_screen_state(text, kind):
    """blocked (a menu waits, or Codex holds its own queued inputs), working (the footer offers to
    interrupt/cancel, or a spinner) or idle, from the screen."""
    if parse_menu(text, kind): return "blocked"
    if kind == "codex" and codex_queued_inputs(screen_lines(text)): return "blocked"
    if kind == "agy":
        lines = screen_lines(text)
        foot = agy_footer(lines)
        if foot and any("esc to cancel" in x.lower() or "esc to interrupt" in x.lower() for x in foot): return "working"
        if screen_activity(text): return "working"
        return "idle"
    tail = [x for x in str(text or "").split("\n") if x.strip()][-12:]
    return "working" if any(TMUX_WORKING.search(x) for x in tail) else "idle"


# Claude Code 2.1.2xx shows no spinner while it streams the text of its reply. What the screen does
# show: the prompt it is answering, echoed as "❯ <text>" above the input box, and once the turn is
# over an end line under the reply ("✻ Churned for 4s · done 17:54", "⎿  Interrupted · …").
CLAUDE_TURN_END = re.compile(r"^\s*(?:[·✢✳✶✻✽*]\s+[A-Za-z][a-z'-]+ for \d|⎿\s+Interrupted\b)")
CLAUDE_PROMPT_ECHO = re.compile(r"^❯ (?!\d{1,2}\.\s)\S")


def claude_turn_open(text):
    """True when the newest prompt echoed above Claude's input box has no end line after it (still
    answering), False when it ended or no prompt is on screen, None without Claude's input box."""
    lines = [x.rstrip() for x in str(text or "").split("\n")]
    rules = [i for i, x in enumerate(lines) if RULE_RE.match(x)]
    box = None
    for j in reversed(rules):
        before = [i for i in rules if i < j]
        if before and any(x.lstrip().startswith("❯") for x in lines[before[-1] + 1:j]): box = before[-1]; break
    if box is None: return None
    for line in reversed(lines[:box]):
        if CLAUDE_TURN_END.match(line): return False
        # Local commands (/model, /status…) and shell lines (!) never print an end line.
        if CLAUDE_PROMPT_ECHO.match(line): return not line[2:].lstrip().startswith(("/", "!"))
    return False


def claude_transcript_turn_done(found):
    """From Claude's own transcript: did its newest turn end (system/turn_duration, or an interrupt
    after the last prompt)? None when the transcript cannot be found. Reads the file's tail only."""
    snap, root = found["snap"], provider_root("claude")
    paths = []
    for thread in snap.get("active_threads", []):
        entry = locate_thread("claude", thread, snap.get("cwd", ""))
        if entry: paths.append(entry["_path"])
    if root: paths += [Path(x) for x in snap.get("paths", []) if str(x).endswith(".jsonl") and Path(x).is_relative_to(root)]
    for path in paths[:1]:
        try:
            with open(path, "rb") as stream:
                stream.seek(max(0, os.fstat(stream.fileno()).st_size - 262144))
                rows = stream.read().split(b"\n")
        except OSError: return None
        for raw in reversed(rows):
            try: row = json.loads(raw)
            except ValueError: continue
            if not isinstance(row, dict): continue
            if row.get("type") == "system" and row.get("subtype") == "turn_duration": return True
            # Meta rows (local command output, caveats) and sub-agent rows are not the person's prompt.
            if row.get("type") != "user" or row.get("isSidechain") or row.get("isMeta"): continue
            content = (row.get("message") or {}).get("content")
            if isinstance(content, list):
                if any(isinstance(x, dict) and x.get("type") == "tool_result" for x in content): return False
                content = " ".join(x.get("text", "") for x in content if isinstance(x, dict))
            if isinstance(content, str): return content.lstrip().startswith("[Request interrupted")
    return None


def claude_draft(text, ansi):
    """Text already in Claude's input box ("" when empty), or None without the box on screen.
    Esc early in a turn puts the interrupted prompt back there; anything typed now would join it.
    A suggestion shown in an empty box is drawn after the cursor (reverse video) in a dim colour."""
    lines, colored = str(text or "").split("\n"), str(ansi or "").split("\n")
    rules = [i for i, x in enumerate(lines) if RULE_RE.match(x)]
    for j in reversed(rules):
        before = [i for i in rules if i < j]
        if not before: break
        body = list(range(before[-1] + 1, j))
        if not body or not lines[body[0]].lstrip().startswith("❯"): continue
        draft = "\n".join([lines[body[0]].lstrip()[1:]] + [lines[i] for i in body[1:]]).strip(" \u00a0\n\t")
        if not draft: return ""
        first = colored[body[0]] if len(colored) == len(lines) else ""
        after = first.split("❯", 1)[1] if "❯" in first else ""
        return "" if len(body) == 1 and placeholder_only(after) else draft
    return None


def tmux_state(pane, found, text):
    """The agent's state from its screen; a Claude reply streaming without a spinner counts as working.
    When the screen alone cannot tell (an open prompt, no spinner) its transcript decides; without
    one it stays working, so nothing is typed into a turn that may still run."""
    state = tmux_screen_state(text, found["kind"])
    # Codex: idle only with its composer and footer on screen. Anything else (an overlay, a dialog
    # this bridge does not parse) could take typed letters as shortcuts (y/p approve a command).
    if state == "idle" and found["kind"] == "codex" and codex_composer(screen_lines(text)) is None: return "working"
    if state != "idle" or found["kind"] != "claude" or not claude_turn_open(text): return state
    try: done = claude_transcript_turn_done(found)
    except (OSError, ValueError): done = None
    return "idle" if done else "working"


def tmux_visible(pane):
    # Some scrollback: a long reply may have pushed its prompt above the visible rows.
    try: return tmux_run(["capture-pane", "-p", "-J", "-t", pane["_tid"], "-S", "-120"], sock=pane["_sock"])
    except BridgeError: return None


def tmux_probe(found):
    snap, kind = found["snap"], found["kind"]
    active = set(snap.get("active_threads", [])) if kind == "claude" else set(snap.get("agy_threads", [])) if kind == "agy" else set()
    return {"ids": explicit_session_ids(snap["argv"], kind), "paths": set(snap.get("paths", [])),
            "active": active,
            "route": None, "cwd": snap.get("cwd", ""), "remote": False, "ok": True, "native": True}


def tmux_agent_row(pane, found, status=None, history_ref=None, text=None):
    """The pane as the app's agent row (the same fields as a Herdr agent the list and chat use).
    `text`: the screen `status` came from; a blocked row says `picker` when that menu is one."""
    cwd = found["snap"].get("cwd") or pane["cwd"]
    # tmux's default pane title is the host name: only a title the agent set says anything.
    title = pane.get("_title", "")
    if title.split(".")[0] in (socket.gethostname(), socket.gethostname().split(".")[0]): title = ""
    row = {"pane_id": pane["pane_id"], "identity": tmux_agent_identity(pane, found), "agent": found["kind"],
           "agent_status": status, "terminal_id": "tmux:" + pane["identity"], "terminal_title": title,
           "cwd": pane["cwd"], "foreground_cwd": cwd, "tmux": True, "tmux_session": pane["session"]}
    if history_ref is not None: row["history_ref"] = history_ref
    if status == "blocked" and text is not None and (parse_menu(text, found["kind"]) or {}).get("picker"): row["picker"] = True
    return row


def tmux_history(pane, found, catalog_cache):
    """Same evidence as a Herdr pane (resolve_one); no ch route here (local agents only)."""
    kind, probe = found["kind"], tmux_probe(found)
    agent = {"agent": kind, "pane_id": pane["pane_id"], "terminal_title": pane.get("_title", ""),
             "cwd": pane["cwd"], "foreground_cwd": probe["cwd"] or pane["cwd"]}
    if kind in ("claude", "agy") and len(probe["active"]) == 1:
        thread = next(iter(probe["active"]))
        entry = locate_thread(kind, thread, agent["foreground_cwd"])
        if entry: return dict(matched(entry, "native-process"), record=public_record(entry))
        return {"status": "pending", "thread": thread, "source": "native-process", "reason": "会话刚开始，历史文件还没写出"}
    if "catalog" not in catalog_cache: catalog_cache["catalog"] = transcript_catalog()
    catalog = catalog_cache["catalog"]
    index = None
    if kind == "codex":
        if "codex" not in catalog_cache: catalog_cache["codex"] = (codex_thread_names(), codex_loaded_threads())
        index = catalog_cache["codex"]
    return with_record(resolve_agent_history(agent, [], catalog, index, probe), catalog)


def tmux_list(request):
    report = {}
    panes = tmux_panes(report=report)
    if panes is None: return {"available": False, "panes": []}
    resolve, cache, screens, out = request.get("resolve") is True, {}, 0, []
    for pane in panes:
        entry = tmux_public(pane)
        found = tmux_agent_in(pane)
        if found:
            status = text = None
            if screens < TMUX_AGENT_SCREENS:
                screens += 1
                text = tmux_visible(pane)
                if text is not None: status = tmux_state(pane, found, text)
            ref = None
            if resolve:
                try: ref = tmux_history(pane, found, cache)
                except (OSError, BridgeError) as exc: ref = {"status": "unavailable", "reason": str(exc)[:200]}
            entry["agent"] = tmux_agent_row(pane, found, status, ref, text)
        out.append(entry)
    # Where it looked, so an empty list can say so (and a refused directory or a silent server shows).
    return {"available": True, "panes": out, "looked": report.get("looked", []), "skipped": report.get("skipped", []),
            "servers": report.get("servers", [])}


def tmux_target(request, agent=False):
    """The pane the request names, re-checked against the live server; raises if it changed.
    agent=True: the identity must be the agent's, and that same agent process must still run there."""
    target = request.get("target")
    if not isinstance(target, str) or not TMUX_PANE_ID.fullmatch(target): raise BridgeError("Invalid tmux pane")
    if not isinstance(request.get("identity"), str): raise BridgeError("Invalid tmux pane")
    panes = tmux_panes(only=tmux_key(target))
    if panes is None: raise BridgeError("电脑上没找到 tmux")
    pane = next((p for p in panes if p["pane_id"] == target), None)
    if agent:
        found = tmux_agent_in(pane) if pane else None
        if not found or tmux_agent_identity(pane, found) != request["identity"]:
            raise BridgeError("Agent changed or disappeared; reload the agent list")
        return pane, found
    if not pane or pane["identity"] != request["identity"]:
        raise BridgeError("这个 tmux 窗格已经关了或换了，回到列表刷新一下")
    return pane


def tmux_capture(pane):
    try: raw = tmux_run(["capture-pane", "-p", "-e", "-J", "-t", pane["_tid"], "-S", str(-TMUX_SCROLL)], sock=pane["_sock"])
    except TmuxFailed as exc: raise BridgeError("读不到这个 tmux 窗格：" + str(exc)) from exc
    return screen_pair(raw)


def screen_pair(raw):
    """(plain text, SGR-only coloured screen) of a raw terminal screen, row for row."""
    screen = clean_ansi(raw)
    rows = screen.split("\n")
    while rows and not strip_sgr(rows[-1]).strip(): rows.pop()
    screen = "\n".join(rows)
    while len(screen) > ANSI_LIMIT and "\n" in screen: screen = screen.split("\n", 1)[1]
    return "\n".join(x.rstrip() for x in strip_sgr(screen).split("\n")), screen


def tmux_read(request):
    pane = tmux_target(request)
    text, screen = tmux_capture(pane)
    # `known`: a short hash of the screen the phone has; the same screen comes back as {same: true}.
    known = hashlib.sha256(screen.encode("utf-8", "replace")).hexdigest()[:16]
    if request.get("known") == known: return {"same": True, "known": known, "pane": tmux_public(pane)}
    return {"text": text, "ansi": screen, "known": known, "pane": tmux_public(pane)}


def tmux_send(request, state_dir):
    if set(request) - TMUX_SEND_KEYS: raise BridgeError("没发出去：请求里有不认识的字段")
    req_id = request.get("id")
    if not isinstance(req_id, str) or not UUID_ID.fullmatch(req_id):
        raise BridgeError("Mutation requires a UUID request id")
    action, text, key = request.get("action"), request.get("text"), request.get("key")
    if action == "key":
        if text is not None or not term_key(key): raise BridgeError("Unsupported key")
        if tmux_key_args(key) is None: raise BridgeError(TERM_KEY_REFUSED)
    elif action in ("run", "text"):
        if key is not None or not isinstance(text, str) or not text or len(text.encode()) > TMUX_TEXT or "\x00" in text:
            raise BridgeError("Terminal input must contain 1–16000 UTF-8 bytes without NUL")
    else:
        raise BridgeError("Unsupported tmux input")
    digest = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
    pane = tmux_target(request)
    db, previous = receipt_open(state_dir, req_id, digest, "上次的输入结果未知：先看一眼终端，别直接重发")
    if previous is not None: return previous
    target, sock = pane["_tid"], pane["_sock"]
    if action == "key": steps = [(["send-keys", "-t", target, *tmux_key_args(key)], None)]
    elif "\n" in text or "\r" in text:
        # Several lines: one paste (bracketed when the program asked for it), so a shell or an
        # editor gets the lines as typed text instead of running each one. -d drops the buffer.
        name = "herdr-pocket-" + req_id[:8]
        steps = [(["load-buffer", "-b", name, "-"], text.replace("\r\n", "\n")),
                 (["paste-buffer", "-p", "-d", "-b", name, "-t", target], None)]
    else: steps = [(["send-keys", "-t", target, "-l", "--", tmux_literal(text)], None)]
    if action == "run": steps.append((["send-keys", "-t", target, "Enter"], None))
    try:
        for index, (args, data) in enumerate(steps):
            # An agent's input box may take typed text (or a paste's end) and the Enter as one burst, and
            # then keeps the Enter as part of the text (seen with Claude Code 2.1.268): let it settle.
            if args[-1] == "Enter" and index: time.sleep(0.3)
            try: tmux_run(args, data=data, sock=sock)
            except TmuxFailed as exc:
                # tmux refused the first command before writing anything (pane gone): not sent.
                # A buffer load writes nothing to the pane either.
                if index == 0 or (index == 1 and args[0] == "paste-buffer"):
                    receipt_save(db, req_id, {"sent": False, "rejected": "tmux"})
                    if args[0] == "paste-buffer":
                        try: tmux_run(["delete-buffer", "-b", args[args.index("-b") + 1]], sock=sock)
                        except BridgeError: pass
                    raise BridgeError("没发出去：tmux 拒绝了（" + str(exc)[:120] + "）") from exc
                raise BridgeError("只发出去一部分，结果未知：先看一眼终端，别直接重发") from exc
    except BridgeError:
        db.close()
        raise
    # A lone Esc followed quickly by typed text reads as Alt+<letter> to the program (seen live: the
    # first letter of the next prompt vanished). Answer only once it stands on its own.
    if action == "key" and key == "esc": time.sleep(0.3)
    result = {"sent": True, "receipt": req_id}
    receipt_save(db, req_id, result)
    db.close()
    return result


# ─── New and closed tmux sessions ───────────────────────────────────────────
def tmux_info(request):
    """Directories to offer for a new session: where tmux panes are now, then recent history."""
    available = tmux_binary() is not None
    panes = (tmux_panes() or []) if available else []
    dirs, seen = [], set()
    for pane in panes:
        path = pane["cwd"]
        try: real = os.path.realpath(path)
        except (OSError, ValueError): continue
        if real in seen or not path.startswith("/") or not Path(path).is_dir(): continue
        seen.add(real); dirs.append({"path": path, "source": "tmux"})
    try: recent = history_dirs()
    except OSError: recent = []
    for d in recent:
        real = os.path.realpath(d["path"])
        if real in seen: continue
        seen.add(real); dirs.append({"path": d["path"], "source": "history", "modified": d["modified"]})
    # Session names a new one must not reuse: tmuxNew creates on the default server.
    sessions = sorted({p["session"] for p in panes if not p["_sock"]})
    return {"available": available, "home": str(Path.home()), "dirs": dirs[:16], "sessions": sessions[:TMUX_MAX]}


def tmux_new(request, state_dir):
    """tmux_new_session, with 没继续 instead of 没创建 when it picks an old conversation up."""
    if request.get("resume") is None: return tmux_new_session(request, state_dir)
    try: return tmux_new_session(request, state_dir)
    except BridgeError as exc:
        changed = refusal_as_resume(exc)
        if changed is exc: raise
        raise changed from exc


def tmux_resume_spec(raw):
    """tmuxNew `resume`: {kind, id[, host]}, checked like create's (resume_spec)."""
    if not isinstance(raw, dict) or set(raw) - {"kind", "id", "host"}: raise BridgeError("没继续：要继续哪段对话没说清楚")
    return resume_spec({k: v for k, v in raw.items() if k != "kind"}, raw.get("kind"))


def tmux_new_session(request, state_dir):
    """`tmux new-session -d [-s NAME] -c DIR`, detached (nothing on the computer's screen changes).
    Starts the user's default tmux server when none runs: that is what the person asked for.
    Always the default server (named servers are only listed and used). With `resume` the checked
    resume line (resume_text) is then typed into the new shell, once it runs (send-keys -l + Enter)."""
    if set(request) - TMUX_NEW_KEYS: raise BridgeError("没创建：请求里有不认识的字段")
    req_id = request.get("id")
    if not isinstance(req_id, str) or not UUID_ID.fullmatch(req_id): raise BridgeError("Mutation requires a UUID request id")
    name = request.get("name")
    if name is not None and (not isinstance(name, str) or not TMUX_NAME.fullmatch(name)):
        raise BridgeError("没创建：名字只能用英文字母、数字、- 和 _（最多 64 个）")
    spec = tmux_resume_spec(request["resume"]) if request.get("resume") is not None else None
    if not tmux_binary(): raise BridgeError("没创建：这台电脑上没找到 tmux")
    digest = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
    # A request already handled answers from its receipt before any check against today's state.
    done = receipt_peek(state_dir, req_id, digest)
    if done is not None: return done
    if spec and not find_executable(spec["kind"]):
        raise BridgeError("没创建：这台电脑上没找到 " + spec["kind"] + " 命令（装好，或检查它在不在 PATH / ~/.local/bin 里）")
    # Reads only so far: a failure (a tmux server of another version, a hung server) created nothing.
    try:
        panes = tmux_panes(only="") or []
        if name and any(p["session"] == name for p in panes): raise BridgeError("没创建：已经有叫 " + name + " 的 tmux 会话了")
        cwd = create_dir(request.get("cwd"))
        if spec: resume_checks(spec)
    except (BridgeError, OSError) as exc:
        if spec and str(exc).startswith("没创建：目录") and "不存在" in str(exc): raise BridgeError(str(exc) + "了（可能被删掉或改名了）") from exc
        if str(exc).startswith(("没创建", "没继续")): raise
        raise BridgeError("没创建：读不到 tmux（" + str(exc)[:160] + "）") from exc
    db, previous = receipt_open(state_dir, req_id, digest, "上次新建的结果未知：先刷新列表看看，别直接重试")
    if previous is not None: return previous
    try:
        args = ["new-session", "-d"] + (["-s", name] if name else []) + ["-c", cwd, "-P", "-F", "#{pane_id}" + TMUX_SEP + "#{session_name}"]
        try: out = tmux_run(args, timeout=10)
        except TmuxFailed as exc:
            receipt_save(db, req_id, {"created": False})
            if re.search(r"(?i)unknown option|usage:", str(exc)):
                raise BridgeError("没创建：这台电脑上的 tmux 太旧（要 1.9 或更新），升级一下再试") from exc
            raise BridgeError("没创建：tmux 没接受（" + str(exc)[:160] + "）") from exc
        except BridgeError as exc:
            raise BridgeError("新建结果未知：tmux 没及时回应。先刷新列表看看，别直接重试") from exc
        # "%7\x1fscratch"; some builds print the separator as "\037" or "_" (pane ids are digits).
        made = re.match(r"(%\d{1,9})(?:\x1f|\\037|_)(.*)", out.strip())
        pane_id, session = (made.group(1), made.group(2)[:120]) if made else ("", name or "")
        result = {"created": True, "session": session, "cwd": cwd, "pane": None}
        if spec: result.update(resume={"kind": spec["kind"], "id": spec["id"], **({"host": spec["host"]} if spec.get("host") else {})}, typed=False)
        receipt_save(db, req_id, result)
        try: pane = tmux_new_pane(pane_id, session, {p["pane_id"] for p in panes})
        except BridgeError: pane = None
        if pane: result.update(pane=tmux_public(pane), session=pane["session"])
        if spec:
            # Into the new session's own shell only (its pane id from -P, or the one new pane found).
            target = pane["pane_id"] if pane else pane_id
            if target and TMUX_RAW_ID.fullmatch(target):
                try:
                    tmux_run(["send-keys", "-t", target, "-l", "--", resume_text(spec)])
                    tmux_run(["send-keys", "-t", target, "Enter"])
                    result["typed"] = True
                except BridgeError as exc: result["detail"] = str(exc)[:200]
            else: result["detail"] = "没找到新会话的窗格，启动命令没输进去"
        receipt_save(db, req_id, result)
        return result
    finally:
        db.close()


def tmux_new_pane(pane_id, session, before):
    """The new session's pane, once its shell runs: for a moment after new-session the pane's
    foreground process is still tmux's own child (pane_current_command "tmux"), which the list
    would show as the command. Looks for at most about a second; never fails the create."""
    pane = None
    for attempt in range(6):
        panes = tmux_panes(only="") or []
        if pane_id: pane = next((p for p in panes if p["pane_id"] == pane_id), None)
        else:
            # The -P output was not readable: the one pane that was not there before, in that session.
            fresh = [p for p in panes if p["pane_id"] not in before and (not session or p["session"] == session)]
            pane = fresh[0] if len(fresh) == 1 else None
        if not pane or pane.get("command") != "tmux": return pane
        time.sleep(0.2)
    return pane


def tmux_kill(request, state_dir):
    """Close exactly one pane (kill-pane) or its whole session (kill-session by session id)."""
    if set(request) - TMUX_KILL_KEYS: raise BridgeError("没关：请求里有不认识的字段")
    req_id = request.get("id")
    if not isinstance(req_id, str) or not UUID_ID.fullmatch(req_id): raise BridgeError("Mutation requires a UUID request id")
    scope = request.get("scope")
    if scope not in ("pane", "session"): raise BridgeError("没关：不支持的关闭方式")
    digest = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
    done = receipt_peek(state_dir, req_id, digest)
    if done is not None: return done
    pane = tmux_target(request)
    if scope == "session":
        if not pane["_sid"]: raise BridgeError("没关：读不到这个会话的编号，刷新一下")
        try: commands = tmux_run(["list-panes", "-s", "-t", pane["_sid"], "-F", "#{pane_current_command}"], sock=pane["_sock"]).split("\n")
        except TmuxFailed as exc: raise BridgeError("没关：读不到这个会话（" + str(exc)[:120] + "）") from exc
        if any(c.strip() in TMUX_SKIP for c in commands): raise BridgeError("没关：这个会话里开着 Herdr，只能单独关窗格")
    db, previous = receipt_open(state_dir, req_id, digest, "上次关闭的结果未知：先刷新列表看看，别直接再点")
    if previous is not None: return previous
    try:
        args = ["kill-pane", "-t", pane["_tid"]] if scope == "pane" else ["kill-session", "-t", pane["_sid"]]
        try: tmux_run(args, sock=pane["_sock"])
        except TmuxFailed as exc:
            receipt_save(db, req_id, {"closed": False})
            raise BridgeError("没关：tmux 没接受（" + str(exc)[:160] + "）") from exc
        except BridgeError as exc:
            raise BridgeError("关闭结果未知：tmux 没及时回应。刷新看看，别直接再点") from exc
        result = {"closed": True, "scope": scope, "session": pane["session"]}
        receipt_save(db, req_id, result)
        return result
    finally:
        db.close()


# ─── Agent ops aimed at a tmux pane ─────────────────────────────────────────
# A Claude / Codex in a tmux pane gets the same ops as one in Herdr, with tmux underneath:
#  · read: the screen (state, modes, background work) plus the parsed menu while it waits on one.
#  · status (target): the cheap poll of one open chat; `status` with `tmux: true` and no target
#    lists every tmux agent next to Herdr's (the background watcher). Reads only.
#  · prompt: refused unless the screen says it is idle (same rule as Herdr: the phone queues
#    instead); text in its input box is replaced and the submit checked (box_send); pictures and
#    files name the phone's uploads by local path (the pane runs here), re-hashed first. One
#    receipt per request id (the one tmux_send would write).
#  · answer: answer_question with tmux keys (tmux_answer_io): every key is followed by a screen
#    read, Enter only on a verified cursor; its receipt is written before the first key.
#  · key: ↑ ↓ Enter Esc Ctrl+C and Shift+Tab (BTab, only while the agent's own input footer is on
#    screen and nothing waits: on a permission dialog Claude would take it as "don't ask again").
TMUX_AGENT_OPS = ("agents", "status", "read", "prompt", "key", "answer", "stageFile", "commands", "exitAgent", "panelTour")
TMUX_ANSWER_KEYS = {"up": "Up", "down": "Down", "enter": "Enter"}


TMUX_BOX_KEYS = {"ctrl+e": "C-e", "ctrl+u": "C-u", "ctrl+k": "C-k", "backspace": "BSpace"}


def tmux_box_io(pane, kind, req_id):
    """box_send's input for a tmux pane: visible rows with colours, keys, a paste (bracketed when the
    agent asked for it, which Claude and Codex do) and Enter."""
    target, sock = pane["_tid"], pane["_sock"]
    def paste(text):
        name = "herdr-pocket-" + req_id[:8]
        tmux_run(["load-buffer", "-b", name, "-"], data=text, sock=sock)
        try: tmux_run(["paste-buffer", "-p", "-d", "-b", name, "-t", target], sock=sock)
        except TmuxFailed:
            try: tmux_run(["delete-buffer", "-b", name], sock=sock)
            except BridgeError: pass
            raise
    return BoxIO(kind, lambda: tmux_run(["capture-pane", "-p", "-e", "-J", "-t", target], sock=sock),
                 lambda names: tmux_run(["send-keys", "-t", target, *[TMUX_BOX_KEYS[n] for n in names]], sock=sock),
                 paste, lambda: tmux_run(["send-keys", "-t", target, "Enter"], sock=sock))


def tmux_answer_io(pane, kind):
    target, sock = pane["_tid"], pane["_sock"]
    def key(name):
        if name not in TMUX_ANSWER_KEYS: raise BridgeError("Unsupported key")
        tmux_run(["send-keys", "-t", target, TMUX_ANSWER_KEYS[name]], sock=sock)
    # Literal text (-l): one line, already checked for control characters by validate_answer.
    return AnswerIO(kind, lambda: tmux_capture(pane)[0], key,
                    lambda text: tmux_run(["send-keys", "-t", target, "-l", "--", text], sock=sock))


def tmux_status_rows():
    """Every tmux agent as a status row (state from its screen; no transcript work)."""
    rows, screens = [], 0
    for pane in tmux_panes() or []:
        found = tmux_agent_in(pane)
        if not found: continue
        status = text = None
        if screens < TMUX_AGENT_SCREENS:
            screens += 1
            text = tmux_visible(pane)
            if text is not None: status = tmux_state(pane, found, text)
        rows.append(tmux_agent_row(pane, found, status, text=text))
    return rows


def tmux_one_status(request):
    target = request.get("target")
    pane = next((p for p in tmux_panes(only=tmux_key(target)) or [] if p["pane_id"] == target), None)
    found = tmux_agent_in(pane) if pane else None
    if not found: return {"tmux": True, "agents": []}
    text = tmux_visible(pane)
    return {"tmux": True, "agents": [tmux_agent_row(pane, found, tmux_state(pane, found, text) if text is not None else None, text=text)]}


def tmux_attachments(request):
    """[(kind, path)] for the prompt's pictures and files: the phone's uploads on this computer,
    re-hashed. Any refusal raises "没发出去…" before anything reaches the pane."""
    if request.get("remote"): raise BridgeError("没发出去：tmux 里的 Agent 在这台电脑上，不该走远端")
    refs = []
    images, files = request.get("images"), request.get("files")
    if images is not None:
        if not isinstance(images, list) or not images: raise BridgeError("没发出去：这条消息没有图片")
        try: prune_uploads()
        except OSError: pass
        for item in images:
            if not isinstance(item, dict): raise BridgeError("Invalid image")
            path, match = upload_path(item.get("name"))
            if not path: raise BridgeError("没发出去：图片还没传到电脑上，删掉重新选一下")
            if item.get("sha256") != match.group(2) or hashlib.sha256(path.read_bytes()).hexdigest() != match.group(2):
                raise BridgeError("没发出去：电脑上的图片和手机上的不一致，删掉重新选一下")
            refs.append(("local", str(path)))
    if files is not None:
        if not isinstance(files, list) or not files: raise BridgeError("没发出去：这条消息没有文件")
        refs += [("file", str(uploaded_file(item)[0])) for item in files]
    return refs


def tmux_answer(request, state_dir, pane, found):
    req_id = request.get("id")
    if not isinstance(req_id, str) or not UUID_ID.fullmatch(req_id): raise BridgeError("Mutation requires a UUID request id")
    validate_answer(request)
    if parse_menu(tmux_capture(pane)[0], found["kind"]) is None:
        raise BridgeError("Agent is not waiting on a menu; refresh and inspect it first")
    digest = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
    db, previous = receipt_open(state_dir, req_id, digest, "上次回答的结果未知：先看一眼终端，别直接重发")
    if previous is not None: return previous
    try:
        # From here on keys may reach the pane: a failure leaves the receipt "unknown" (never replayed).
        value = answer_question(request, tmux_answer_io(pane, found["kind"]))
        result = {"sent": True, "receipt": req_id, "result": value}
        receipt_save(db, req_id, result)
        return result
    finally:
        db.close()


def tmux_agent_request(request, state_dir):
    op = request.get("op")
    if op == "agents":
        # Following a chat: what runs in the pane now ("same", "changed", "exited", "gone").
        target = request.get("target")
        pane = next((p for p in tmux_panes(only=tmux_key(target)) or [] if p["pane_id"] == target), None)
        if not pane: return {"follow": True, "state": "gone", "agents": [], "pane": None}
        found = tmux_agent_in(pane)
        if not found: return {"follow": True, "state": "exited", "agents": [], "pane": dict(tmux_public(pane), tmux=True)}
        text = tmux_visible(pane)
        row = tmux_agent_row(pane, found, tmux_state(pane, found, text) if text is not None else None, tmux_history(pane, found, {}), text)
        row["tmux_pane"] = tmux_public(pane)
        return {"follow": True, "state": "same" if row["identity"] == request.get("identity") else "changed", "agents": [row], "pane": None}
    if op == "status": return tmux_one_status(request)
    if op == "exitAgent": raise BridgeError("没关：tmux 里的 Agent 用「关闭」关掉窗格")
    pane, found = tmux_target(request, agent=True)
    if op == "commands": return custom_commands(tmux_agent_row(pane, found))
    if op == "stageFile":
        # Before a prompt: the upload must be there and hash right. Local pane: nothing to copy.
        return {"remote": False, "path": str(uploaded_file(request)[0])}
    if op == "read":
        text, screen = tmux_capture(pane)
        state = tmux_state(pane, found, text)
        result = {"text": text, "agent_status": state, "modes": screen_modes(text, found["kind"]), "bg": screen_bg(text)}
        activity = screen_activity(text)
        if activity: result["activity"] = activity
        # `menu: true` (after a slash command) parses a picker even when the state is not blocked.
        if state == "blocked" or request.get("menu") is True:
            result["menu"] = parse_menu(text, found["kind"])
            if state == "blocked" and (result["menu"] or {}).get("picker"): result["picker"] = True
        if request.get("ansi") is True: result["ansi"] = screen
        return result
    if op == "answer": return tmux_answer(request, state_dir, pane, found)
    if op == "panelTour":
        panel_request_check(request)
        text = tmux_visible(pane)
        if text is None: raise BridgeError("读不到这个 tmux 窗格，没按键")
        if tmux_state(pane, found, text) == "working": raise BridgeError("没按键：Agent 不是空闲状态（在干活或在等你确认），先不翻面板")
        return panel_run(request, state_dir, tmux_panel_io(pane), found["kind"])
    base = {"v": 1, "op": "tmuxSend", "id": request.get("id"), "target": pane["pane_id"], "identity": pane["identity"]}
    if op == "key":
        key = request.get("key")
        if key not in AGENT_KEYS: raise BridgeError("Unsupported key")
        if key == "shift+tab":
            # Shift+Tab cycles the mode only while the agent's input footer is up; on a dialog it may approve.
            screen = tmux_visible(pane)
            if screen is None or tmux_screen_state(screen, found["kind"]) == "blocked":
                raise BridgeError("没发出去：Agent 正等你确认，这时按 Shift+Tab 可能直接批准；先处理完再切换")
            if screen_modes(screen, found["kind"]) is None:
                raise BridgeError("没发出去：屏幕上没看到它的输入框和模式栏，不确定 Shift+Tab 会做什么")
        return tmux_send(dict(base, action="key", key=key), state_dir)
    # prompt
    text = request.get("text")
    attached = request.get("images") is not None or request.get("files") is not None
    if not isinstance(text, str) or (not text.strip() and not attached) or "\x00" in text: raise BridgeError("Prompt must not be empty")
    if len(text.encode()) > 15000: raise BridgeError("没发出去：消息太长了，最多 15000 字节")
    screen = tmux_visible(pane)
    state = tmux_state(pane, found, screen) if screen is not None else None
    if state == "blocked": raise BridgeError(NOT_SENT["agent_blocked"])
    # Same rule as a Herdr agent: only an idle agent gets a prompt; the phone queues it meanwhile.
    if state != "idle": raise BridgeError("Agent is busy or waiting for confirmation; refresh and inspect it first")
    # Text already in the box is replaced, never joined (box_send): read with colours, visible rows.
    io = tmux_box_io(pane, found["kind"], request.get("id") or "")
    view = box_before(io.read, found["kind"])
    if view is None: raise BridgeError("读不到这个 tmux 窗格，先没发")
    if view["box"] is None:
        # Codex: idle only with its own composer on screen (letters may be shortcuts elsewhere).
        if found["kind"] == "codex": raise BridgeError("Agent is busy or waiting for confirmation; refresh and inspect it first")
        if view["menu"]: raise BridgeError(NOT_SENT["agent_blocked"])
    # Codex's composer is there but holds its own queue: a paste would join it, not land in the box.
    if view.get("queued"): raise BridgeError(QUEUED_ON_SCREEN)
    if view.get("blind"):
        # Without colours an empty box's placeholder looks like typed text: cannot be cleared verifiably.
        if view["box"]: raise BridgeError(BOX_NOT_SENT["unclear"])
    elif view["pasting"]: raise BridgeError(BOX_NOT_SENT["pasting"])
    if attached:
        # Checked before the receipt: a refusal here sent nothing.
        text = compose_prompt(text, tmux_attachments(request))
        if len(text.encode()) > TMUX_TEXT: raise BridgeError("没发出去：消息加上附件路径太长了")
    if view["box"] is None or view.get("blind"): result = tmux_send(dict(base, action="run", text=text), state_dir)
    else:
        req_id = request.get("id")
        if not isinstance(req_id, str) or not UUID_ID.fullmatch(req_id): raise BridgeError("Mutation requires a UUID request id")
        # The same receipt (id and digest) as tmux_send would write for this prompt.
        digest = hashlib.sha256(json.dumps(dict(base, action="run", text=text), sort_keys=True).encode()).hexdigest()
        db, previous = receipt_open(state_dir, req_id, digest, "上次的输入结果未知：先看一眼终端，别直接重发")
        if previous is not None: return previous
        try:
            value, refusal = box_attempt(io, text, view)
            if refusal:
                receipt_save(db, req_id, value)
                raise refusal
            result = dict({"sent": True, "receipt": req_id}, **value)
            receipt_save(db, req_id, result)
        finally: db.close()
    if attached and result.get("sent"): result = dict(result, text=text)
    return result


def tmux_request(request, state_dir):
    op = request.get("op")
    if op == "tmux": return tmux_list(request)
    if op == "tmuxRead": return tmux_read(request)
    if op == "tmuxInfo": return tmux_info(request)
    if op == "tmuxNew": return tmux_new(request, state_dir)
    if op == "tmuxKill": return tmux_kill(request, state_dir)
    return tmux_send(request, state_dir)


def hidden_path(state_dir):
    return state_dir / "hidden-records.json"


def hidden_records(request, state_dir):
    """History records the person removed from the app's list. Only IDs; transcripts are never touched."""
    path = hidden_path(state_dir)
    try:
        ids = json.loads(path.read_text()) if path.is_file() and not path.is_symlink() else []
        if not isinstance(ids, list): ids = []
    except (OSError, ValueError): ids = []
    ids = [x for x in ids if isinstance(x, str) and HIDDEN_ID.fullmatch(x)]
    add, remove = request.get("add", []), request.get("remove", [])
    if not add and not remove: return {"ids": ids}
    for value in (add, remove):
        if not isinstance(value, list) or len(value) > 200 or not all(isinstance(x, str) and HIDDEN_ID.fullmatch(x) for x in value):
            raise BridgeError("Invalid record ids")
    ids = [x for x in ids if x not in remove and x not in add] + [x for x in dict.fromkeys(add) if x not in remove]
    ids = ids[-HIDDEN_MAX:]
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = state_dir / ".hidden-records.tmp"
    temp.write_text(json.dumps(ids))
    os.chmod(temp, 0o600)
    os.replace(temp, path)
    return {"ids": ids}


def herdr_status(prefix, screens=False):
    """Cheap poll: Herdr state only, no process walk or history resolution (plus, with `screens`,
    a visible-screen look at idle/done Claude / Codex agents: mark_screen_menus)."""
    fields = ("pane_id", "agent", "display_agent", "agent_status", "agent_session", "terminal_id", "terminal_title",
              "terminal_title_stripped", "title", "cwd", "foreground_cwd", "workspace_id", "tab_id", "identity")
    extra = ("screen", "herdr_status", "picker")
    return [dict({k: a.get(k) for k in fields}, **{k: a[k] for k in extra if k in a}) for a in agents(prefix, screens=screens)]


# ─── Herdr server health, 「启动 Herdr」 and 「Herdr 守护」 ──────────────────────────
# The server of the default session can die under the person (the OOM killer, a crash). `herdrHealth`
# says precisely how it is and how the last run ended (Herdr's own log, plus the system journal for a
# memory kill), `herdrStart` starts it again on an explicit tap, and `guardPlan` / `guardSet` install
# or remove the opt-in guard. The guard is the script below: written to ~/.herdr-pocket/guard and run
# by a systemd user service (or, without systemd, by two crontab lines). The bridge loads the same
# code for its own checks and starts, so both decide and start the same way. Nothing here stops,
# restarts or signals a running Herdr, and nothing reads or writes its panes.
GUARD_SCRIPT = r'''#!/usr/bin/env python3
"""Herdr Pocket 「Herdr 守护」: keeps this user's Herdr server (the default session) running.

Installed only when the person turns on 「Herdr 守护」 in Herdr Pocket, and removed by 「关闭守护」.
Every 10 seconds it asks `herdr status server --json` whether the server answers. When the server is
gone it reads the end of Herdr's own log (herdr-server.log) to tell how it ended:
  · no clean shutdown logged (killed, crashed, out of memory)  -> start `herdr server` again;
  · a clean shutdown while this guard was watching (`herdr server stop`, a kill with SIGTERM)
    -> left alone, unless started with --always;
  · it ended before this guard started (the computer restarted, a new login) -> started with --boot.
Starts back off (10 s, 30 s, 1 min, 2 min, then every 5 min) while the server keeps dying.
It never stops, restarts or signals a running Herdr, never starts a second one (a server that still
holds its socket counts as running), and never reads or writes panes or agents.
Standard library only; state (no message content) in ~/.local/state/herdr-pocket/guard-v1.json.
"""
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

GUARD_VERSION = 1
UNIT = "herdr-pocket-guard.service"
SERVER_UNIT = "herdr-pocket-server"
CHECK_EVERY = 10
BACKOFF = (0, 10, 30, 60, 120, 300)
QUIET_AFTER = 600
STARTUP = re.compile(r'^(\S+)\s.*event="app\.startup".*?\bpid=(\d+)')
SHUTDOWN = re.compile(r'^(\S+)\s.*event="app\.shutdown".*?\bpid=(\d+)')
STAMP = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?")
DROP_ENV = ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "SSH_ORIGINAL_COMMAND", "INVOCATION_ID", "JOURNAL_STREAM",
            "NOTIFY_SOCKET", "LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES", "MANAGERPID", "SYSTEMD_EXEC_PID", "WATCHDOG_PID", "WATCHDOG_USEC")
_children = []
_verbose = False


def state_dir():
    return Path.home() / ".local/state/herdr-pocket"


def find_herdr(given=None):
    for path in (given, shutil.which("herdr"), str(Path.home() / ".local/bin/herdr")):
        if path and os.path.isfile(path) and os.access(path, os.X_OK): return os.path.abspath(path)
    return None


def clean_env(herdr=None):
    """The environment Herdr (and so its pane shells) gets: ours without Herdr's and SSH's own
    variables, with the folder of herdr and ~/.local/bin on PATH."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("HERDR_") and k not in DROP_ENV}
    parts = [p for p in (env.get("PATH") or "/usr/local/bin:/usr/bin:/bin").split(":") if p]
    for extra in reversed(([os.path.dirname(herdr)] if herdr else []) + [str(Path.home() / ".local/bin")]):
        if extra not in parts: parts.insert(0, extra)
    env["PATH"] = ":".join(parts)
    env.setdefault("HOME", str(Path.home()))
    runtime = "/run/user/%d" % os.getuid()
    if not env.get("XDG_RUNTIME_DIR") and os.path.isdir(runtime): env["XDG_RUNTIME_DIR"] = runtime
    return env


def run(args, timeout=10, env=None, stdin=None):
    """(returncode, stdout, stderr); returncode None when it could not run or timed out."""
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env or clean_env(),
                           input=stdin, stdin=None if stdin is not None else subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return None, "", str(exc)
    return r.returncode, r.stdout, r.stderr


def status(herdr, timeout=10):
    """`herdr status server --json` for the default session, or None when it cannot be read."""
    if not herdr: return None
    code, out, _ = run([herdr, "status", "server", "--json"], timeout, clean_env(herdr))
    if code != 0: return None
    try: data = json.loads(out)
    except ValueError: return None
    return data if isinstance(data, dict) and "running" in data else None


def config_dir():
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "herdr"


def log_path(st=None):
    """herdr-server.log sits next to the server socket (status reports the socket path)."""
    sock = (st or {}).get("socket")
    return (Path(sock).parent if isinstance(sock, str) and sock.startswith("/") else config_dir()) / "herdr-server.log"


def listening(path):
    """Some process still holds this unix socket open and listening (/proc/net/unix): a server that
    is starting or hung. None when that cannot be read (no /proc)."""
    try:
        with open("/proc/net/unix") as f: lines = f.read().splitlines()[1:]
    except OSError: return None
    for line in lines:
        parts = line.split(None, 7)
        if len(parts) == 8 and parts[7] == path:
            try:
                if int(parts[3], 16) & 0x10000: return True
            except ValueError: pass
    return False


def stamp(text):
    """Epoch seconds of a log line's leading RFC 3339 time, or None."""
    m = STAMP.match(text)
    if not m: return None
    zone = m.group(3) or "Z"
    zone = "+00:00" if zone == "Z" else zone if ":" in zone else zone[:3] + ":" + zone[3:]
    try: return datetime.datetime.fromisoformat(m.group(1) + "." + (m.group(2) or "0")[:6].ljust(6, "0") + zone).timestamp()
    except ValueError: return None


_log_cache = {}


def log_runs(path, want=1, limit=16 << 20, chunk=256 << 10):
    """The last `want` server runs in Herdr's log, oldest first: {pid, started, ended, clean, last}.
    `clean` is a logged shutdown of that pid; `last` is the time of the run's last log line (about
    when an unclean run died). Read backwards in chunks until enough startups are found."""
    try:
        info = os.stat(path)
        key = (str(path), want, info.st_size, info.st_mtime_ns)
        if key in _log_cache: return _log_cache[key]
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END); size = f.tell(); pos = size; data = b""
            while pos > 0 and size - pos < limit:
                step = min(chunk, pos); pos -= step; f.seek(pos); data = f.read(step) + data
                if data.count(b'event="app.startup"') >= want + (1 if pos else 0): break
    except OSError: return None
    lines = data.decode("utf-8", "replace").splitlines()
    if pos > 0 and lines: lines = lines[1:]
    found, current = [], None
    for line in lines:
        m = STARTUP.match(line)
        if m:
            current = {"pid": int(m.group(2)), "started": stamp(m.group(1)), "ended": None, "clean": False, "last": stamp(m.group(1))}
            found.append(current); continue
        if current is None: continue
        t = stamp(line)
        if t is not None and not current["clean"]: current["last"] = t
        m = SHUTDOWN.match(line)
        if m and int(m.group(2)) == current["pid"]: current["clean"], current["ended"] = True, stamp(m.group(1))
    _log_cache.clear(); _log_cache[key] = found[-want:]
    return found[-want:]


def boot_time():
    try:
        with open("/proc/stat") as f:
            for line in f:
                if line.startswith("btime "): return float(line.split()[1])
    except (OSError, ValueError): pass
    return None


_oom_cache = {}


def memory_kill(last, cgroup=None, timeout=8):
    """Evidence in the system journal that this run was killed for memory: the kernel OOM killer
    ("Killed process <pid> (herdr)"), earlyoom naming the pid, or systemd-oomd killing the cgroup
    the server was last seen in. {"source", "line"}; False when the journal was searched and holds
    none; None when it cannot be read (no journalctl, no permission)."""
    if not last or not last.get("pid") or not shutil.which("journalctl"): return None
    key = (last["pid"], last.get("started"), cgroup)
    if key in _oom_cache: return _oom_cache[key]
    found = _memory_kill(last, cgroup, timeout)
    if found is not None: _oom_cache[key] = found
    return found


def _memory_kill(last, cgroup, timeout):
    since = int((last.get("started") or time.time() - 86400) - 5)
    pid = last["pid"]
    code, out, err = run(["journalctl", "--no-pager", "-q", "-o", "short-iso", "--since", "@%d" % since,
                          "-g", r"Killed process %d \(herdr\)|earlyoom|systemd-oomd" % pid], timeout)
    if code not in (0, 1) or "insufficient permissions" in err or "not seeing messages from other users and the system" in err:
        return None
    for line in out.splitlines():
        if "Killed process %d (herdr)" % pid in line: return {"source": "kernel", "line": line[-300:]}
        if "earlyoom" in line and re.search(r"\b%d\b" % pid, line): return {"source": "earlyoom", "line": line[-300:]}
        if "systemd-oomd" in line and cgroup and cgroup in line: return {"source": "systemd-oomd", "line": line[-300:]}
    return False


def server_cgroup(pid):
    try:
        with open("/proc/%d/cgroup" % pid) as f: text = f.read()
    except (OSError, TypeError): return None
    for line in text.splitlines():
        if line.startswith("0::"): return line[3:].strip() or None
    return None


def systemd_user():
    """The user's systemd instance answers (`systemctl --user`)."""
    if sys.platform != "linux" or not shutil.which("systemctl"): return False
    code, out, _ = run(["systemctl", "--user", "is-system-running"], 5)
    return code is not None and out.strip() in ("running", "degraded", "starting", "initializing", "maintenance")


def linger():
    """loginctl Linger for this user: True / False / None (unknown)."""
    import pwd
    try: user = pwd.getpwuid(os.getuid()).pw_name
    except KeyError: return None
    if shutil.which("loginctl"):
        code, out, _ = run(["loginctl", "show-user", user, "--property=Linger", "--value"], 5)
        if code == 0 and out.strip() in ("yes", "no"): return out.strip() == "yes"
    path = Path("/var/lib/systemd/linger")
    return (path / user).exists() if path.is_dir() else None


def oom_adjust():
    """The lowest OOMScoreAdjust a user unit may ask for (the value the system gives the user's
    systemd instance; lowering further needs root) when that is below what user units get by
    default; else None (nothing to gain)."""
    code, out, _ = run(["systemctl", "show", "user@%d.service" % os.getuid(), "--property=OOMScoreAdjust", "--value"], 5)
    code2, out2, _ = run(["systemctl", "--user", "show", "--property=DefaultOOMScoreAdjust", "--value"], 5)
    try: floor, default = int(out.strip()), int(out2.strip())
    except ValueError: return None
    if code != 0 or code2 != 0: return None
    return floor if -1000 <= floor < default <= 1000 else None


def start_systemd(herdr, oom):
    """`herdr server` as its own transient user service: its own cgroup, OOMScoreAdjust when allowed."""
    env = clean_env(herdr)
    def args(name):
        a = ["systemd-run", "--user", "--unit=" + name, "--collect", "--quiet",
             "--description=Herdr server (started by Herdr Pocket)", "-p", "WorkingDirectory=" + str(Path.home())]
        if oom is not None: a += ["-p", "OOMScoreAdjust=%d" % oom]
        for k in ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "XDG_CONFIG_HOME", "SHELL"):
            if env.get(k): a.append("--setenv=%s=%s" % (k, env[k]))
        return a + ["--", herdr, "server"]
    code, out, err = run(args(SERVER_UNIT), 20, env)
    if code != 0 and re.search(r"(?i)already|exists|loaded", err):
        # A finished run that was not collected yet keeps the name: forget its failed state, or
        # use a fresh name. Never stop anything.
        run(["systemctl", "--user", "reset-failed", SERVER_UNIT + ".service"], 5, env)
        code, out, err = run(args(SERVER_UNIT), 20, env)
        if code != 0:
            name = "%s-%d" % (SERVER_UNIT, int(time.time()))
            code, out, err = run(args(name), 20, env)
            if code == 0: return {"unit": name + ".service"}
    if code != 0: return {"error": (err or out or "systemd-run failed").strip()[:300]}
    return {"unit": SERVER_UNIT + ".service"}


def start_detached(herdr):
    """`herdr server` in a new session with stdio on /dev/null, so it outlives this SSH request or
    cron job (as long as the system keeps a logged-out user's processes, KillUserProcesses=no)."""
    try:
        child = subprocess.Popen([herdr, "server"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, cwd=str(Path.home()), env=clean_env(herdr),
                                 start_new_session=True, close_fds=True)
    except OSError as exc:
        return {"error": str(exc)[:300]}
    _children.append(child)
    return {"pid": child.pid}


def reap():
    _children[:] = [c for c in _children if c.poll() is None]


def start(herdr, method, wait=8.0, oom=None):
    """Start the default session's Herdr server, detached. Never while one answers or still holds its
    socket, and one start at a time (a lock shared with Herdr Pocket's 「启动 Herdr」)."""
    folder = state_dir(); folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(folder / "herdr-start.lock", "a") as lock:
        deadline = time.monotonic() + 15
        while True:
            try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB); break
            except OSError:
                if time.monotonic() > deadline: return {"started": False, "busy": True}
                time.sleep(0.2)
        st = status(herdr)
        if st is None: return {"started": False, "error": "读不到 Herdr 的状态（herdr status 没回应）"}
        if st.get("running"): return {"started": False, "already": True, "status": st}
        sock = st.get("socket")
        if isinstance(sock, str) and listening(sock): return {"started": False, "busy": True}
        how = start_systemd(herdr, oom) if method == "systemd" else start_detached(herdr)
        if how.get("error"): return {"started": False, "method": method, "error": how["error"]}
        end, now = time.monotonic() + wait, None
        while time.monotonic() < end:
            time.sleep(0.3)
            now = status(herdr, 5)
            if now and now.get("running"): break
        return dict({"started": True, "method": method, "running": bool(now and now.get("running")), "status": now}, **how)


# ─── Watching ─────────────────────────────────────────────────────────────────

def load_state():
    try:
        data = json.loads((state_dir() / "guard-v1.json").read_text())
        if isinstance(data, dict) and data.get("v") == 1: return data
    except (OSError, ValueError): pass
    return {"v": 1, "events": []}


def save_state(st):
    folder = state_dir(); folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    st["events"] = st.get("events", [])[-30:]
    temp = folder / (".guard-v1.%d.tmp" % os.getpid())
    temp.write_text(json.dumps(st))
    os.chmod(temp, 0o600)
    os.replace(temp, folder / "guard-v1.json")


def note(st, what, reason, **extra):
    event = dict({"at": int(time.time()), "what": what, "reason": reason}, **extra)
    st.setdefault("events", []).append(event)
    if _verbose: print("herdr-guard: %s (%s)%s" % (what, reason, " " + extra["detail"] if extra.get("detail") else ""), flush=True)


def run_key(r):
    return "%d@%d" % (r["pid"], int(r.get("started") or 0)) if r else None


def judge(last, since, boot, cgroup):
    """Why the server is gone: oom / crash / unknown (start), stopped (a clean stop while this guard
    watched: leave it), before (ended before the guard was watching: start with --boot)."""
    if not last: return "unknown", None
    end = last["ended"] if last["clean"] else last["last"]
    if boot and end and end < boot: return "before", None
    if last["clean"]:
        oom = memory_kill(last, cgroup)
        if oom: return "oom", oom
        return ("stopped" if end and end >= since - 1 else "before"), None
    oom = memory_kill(last, cgroup)
    return ("oom" if oom else "crash"), oom or None


def tick(cfg, st, first=False):
    """One look. Returns what it did: running / starting / waiting / left / started / failed / error."""
    herdr = find_herdr(cfg["herdr"])
    reap()
    if not herdr:
        if not st.get("missing"): st["missing"] = True; note(st, "error", "missing", detail="herdr not found"); save_state(st)
        return "error"
    if st.pop("missing", None): save_state(st)
    now = time.time()
    s = status(herdr)
    if s is None: return "error"
    if s.get("running"):
        seen = st.get("seen") or {}
        if now - seen.get("at", 0) > 300:
            # Which run is up, and its cgroup (to recognise a systemd-oomd kill later).
            runs = log_runs(log_path(s))
            if runs: st["seen"] = {"key": run_key(runs[-1]), "pid": runs[-1]["pid"], "cgroup": server_cgroup(runs[-1]["pid"]), "at": int(now)}
            else: st["seen"] = dict(seen, at=int(now))
            save_state(st)
        if st.get("fails") and now - st.get("last_start", 0) > QUIET_AFTER:
            st["fails"] = 0; save_state(st)
        return "running"
    sock = s.get("socket")
    if isinstance(sock, str) and listening(sock): return "starting"
    if not first:
        # An update or a restart by hand hands over within seconds: look once more.
        time.sleep(3)
        again = status(herdr)
        if again is None or again.get("running"): return "running" if again else "error"
    runs = log_runs(log_path(s))
    last = runs[-1] if runs else None
    key = run_key(last)
    # Dealt with already (started again, or a clean stop left alone; --always overrides the latter).
    if key and key == st.get("handled") and not (cfg.get("always") and st.get("handled_reason") == "stopped"): return "left"
    seen = st.get("seen") or {}
    reason, oom = judge(last, cfg["since"], boot_time(), seen.get("cgroup") if seen.get("key") == key else None)
    want = reason in ("oom", "crash", "unknown") or (reason == "stopped" and cfg.get("always")) or (reason == "before" and cfg.get("boot"))
    if not want:
        # A clean stop this guard saw is someone's choice: remembered, so a later login or start of
        # the guard leaves it too. One that ended before the guard watched is just not started now.
        if reason == "stopped":
            st["handled"], st["handled_reason"] = key, reason; note(st, "left", reason); save_state(st)
        return "left"
    if now < st.get("next", 0): return "waiting"
    fails = st.get("fails", 0) + 1 if now - st.get("last_start", 0) < QUIET_AFTER else 1
    result = start(herdr, cfg["method"], oom=cfg.get("oom"))
    st["last_start"], st["fails"] = int(now), fails
    st["next"] = int(now + BACKOFF[min(fails, len(BACKOFF) - 1)])
    if result.get("started") or result.get("already"):
        st["handled"], st["handled_reason"] = key, reason
        extra = {"method": result.get("method"), "running": result.get("running")}
        if oom: extra["oom"] = oom.get("source")
        note(st, "started" if result.get("started") else "already", reason, **extra)
        save_state(st)
        return "started"
    note(st, "failed", reason, detail=str(result.get("error") or ("busy" if result.get("busy") else "?"))[:200])
    save_state(st)
    return "failed"


def parse_args(argv):
    cfg = {"herdr": None, "boot": False, "always": False, "mode": None}
    it = iter(argv)
    for a in it:
        if a in ("--watch", "--once"): cfg["mode"] = a[2:]
        elif a == "--boot": cfg["boot"] = True
        elif a == "--always": cfg["always"] = True
        elif a == "--herdr": cfg["herdr"] = next(it, None)
        else: raise SystemExit("herdr-guard: unknown argument " + a)
    if not cfg["mode"]: raise SystemExit("usage: herdr-guard.py --watch|--once [--boot] [--always] [--herdr PATH]")
    return cfg


def main(argv):
    global _verbose
    cfg = parse_args(argv)
    _verbose = True
    os.umask(0o077)
    state_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
    if cfg["mode"] == "watch":
        # Under systemd (--user): starts go to their own transient unit. "since" = this process.
        cfg["method"] = "systemd" if os.environ.get("INVOCATION_ID") and systemd_user() else "detached"
        cfg["since"] = time.time()
        cfg["oom"] = oom_adjust() if cfg["method"] == "systemd" else None
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        first = True
        while True:
            with open(state_dir() / "guard.lock", "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                tick(cfg, load_state(), first)
            first = False
            time.sleep(CHECK_EVERY)
    # --once (cron, every minute; --boot from @reboot): one look, a clean stop counts as watched
    # when it happened after the computer started.
    cfg["method"] = "detached"
    cfg["since"] = boot_time() or 0
    with open(state_dir() / "guard.lock", "a") as lock:
        try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError: return 0
        tick(cfg, load_state(), first=cfg["boot"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
'''
_guard_ns = None


def guard_module():
    global _guard_ns
    if _guard_ns is None:
        ns = {"__name__": "herdr_guard"}
        exec(compile(GUARD_SCRIPT, "herdr-guard.py", "exec"), ns)
        _guard_ns = ns
    return _guard_ns


GUARD_MARK = "# Installed by Herdr Pocket"
CRON_MARK = "# herdr-pocket-guard"


def guard_paths():
    home = Path.home()
    units = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "systemd/user"
    return {"script": home / ".herdr-pocket/guard/herdr-guard.py", "unit": units / guard_module()["UNIT"]}


def guard_kind():
    """("systemd" | "cron" | None, why not)."""
    if sys.platform == "darwin": return None, "macOS 上还不支持 Herdr 守护（它靠 systemd 或 cron）。Herdr 停了可以点「启动 Herdr」。"
    if not sys.platform.startswith("linux"): return None, "这台电脑的系统不支持 Herdr 守护。Herdr 停了可以点「启动 Herdr」。"
    if guard_module()["systemd_user"](): return "systemd", None
    if shutil.which("crontab"): return "cron", None
    return None, "这台电脑没有 systemd 用户服务，也没有 crontab，守护装不了。Herdr 停了可以点「启动 Herdr」。"


def guard_options(request):
    boot, always = request.get("boot", True), request.get("always", False)
    if not isinstance(boot, bool) or not isinstance(always, bool): raise BridgeError("Invalid guard options")
    return {"boot": boot, "always": always}


def guard_python():
    """This interpreter through a stable name (a versioned path can vanish on an upgrade)."""
    here = os.path.realpath(sys.executable or "")
    for candidate in (shutil.which("python3"), "/usr/bin/python3", "/usr/local/bin/python3"):
        if candidate and os.path.isabs(candidate) and os.path.realpath(candidate) == here: return candidate
    return sys.executable or "/usr/bin/python3"


def guard_command(herdr, mode, opts):
    return [guard_python(), "-I", str(guard_paths()["script"]), "--" + mode, "--herdr", herdr] + \
        (["--boot"] if opts["boot"] else []) + (["--always"] if opts["always"] else [])


def systemd_quote(arg):
    """One ExecStart word: % and $ doubled (specifiers, variables), quoted when not plain."""
    text = arg.replace("%", "%%").replace("$", "$$")
    if re.fullmatch(r"[A-Za-z0-9/._+:@=,-]+", text): return text
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def guard_unit_text(command):
    return "\n".join([
        GUARD_MARK + " (「Herdr 守护」). Turn it off in the app: 设备 → Herdr 守护 → 关闭守护.",
        "# It only watches the Herdr server and starts it again after it was killed or crashed;",
        "# it never stops, restarts or signals a running Herdr.",
        "[Unit]",
        "Description=Herdr Pocket guard: start the Herdr server again after it was killed",
        "",
        "[Service]",
        "Type=simple",
        "ExecStart=" + " ".join(systemd_quote(a) for a in command),
        "Restart=on-failure",
        "RestartSec=30",
        "# Stopping or removing the guard stops only this watcher, never a Herdr server.",
        "KillMode=process",
        "",
        "[Install]",
        "WantedBy=default.target",
        ""])


def guard_cron_lines(herdr, opts):
    """@reboot (with --boot) plus every minute; output dropped (the state file keeps what happened)."""
    once = guard_command(herdr, "once", dict(opts, boot=False))
    lines = ["* * * * * " + shlex.join(once) + " >/dev/null 2>&1 " + CRON_MARK]
    if opts["boot"]: lines.insert(0, "@reboot " + shlex.join(guard_command(herdr, "once", opts)) + " >/dev/null 2>&1 " + CRON_MARK)
    if any("%" in line or "\n" in line for line in lines): raise BridgeError("没开：路径里有 % 或换行，cron 没法用")
    return lines


def guard_digest(kind, files, cron):
    return hashlib.sha256(json.dumps({"kind": kind, "files": [[f["path"], f["content"]] for f in files], "cron": cron},
                                     sort_keys=True).encode()).hexdigest()


def oom_values():
    """(floor, default): the lowest oom_score_adj user units may ask for (what the system gave the
    user's systemd instance) and what they get by default; None when unknown."""
    g = guard_module()
    code, out, _ = g["run"](["systemctl", "show", "user@%d.service" % os.getuid(), "--property=OOMScoreAdjust", "--value"], 5)
    code2, out2, _ = g["run"](["systemctl", "--user", "show", "--property=DefaultOOMScoreAdjust", "--value"], 5)
    try: return (int(out.strip()) if code == 0 else None), (int(out2.strip()) if code2 == 0 else None)
    except ValueError: return None, None


def kill_user_processes():
    """logind KillUserProcesses: whether a logged-out user's processes are ended (None: unknown)."""
    if not shutil.which("busctl"): return None
    code, out, _ = guard_module()["run"](["busctl", "get-property", "org.freedesktop.login1", "/org/freedesktop/login1",
                                          "org.freedesktop.login1.Manager", "KillUserProcesses"], 5)
    return {"b true": True, "b false": False}.get(out.strip()) if code == 0 else None


def read_crontab():
    """The user's crontab lines ([] when there is none), or None when crontab cannot be read."""
    code, out, err = guard_module()["run"](["crontab", "-l"], 10)
    if code == 0: return out.splitlines()
    if code == 1 and "no crontab" in (err or "").lower(): return []
    return None


def guard_status():
    g = guard_module()
    kind, why = guard_kind()
    p = guard_paths()
    result = {"supported": bool(kind), "kind": kind, "reason": why, "installed": False}
    text = None
    try:
        if p["unit"].is_file() and not p["unit"].is_symlink(): text = p["unit"].read_text(errors="replace")[:20000]
    except OSError: text = None
    line = None
    if text is not None and GUARD_MARK in text:
        result.update(installed=True, kind="systemd", unit=str(p["unit"]))
        line = next((x for x in text.splitlines() if x.startswith("ExecStart=")), "")
        if kind == "systemd":
            env = g["clean_env"]()
            _, active, _ = g["run"](["systemctl", "--user", "is-active", g["UNIT"]], 5, env)
            _, enabled, _ = g["run"](["systemctl", "--user", "is-enabled", g["UNIT"]], 5, env)
            result.update(active=active.strip() == "active", state=active.strip()[:40], enabled=enabled.strip() == "enabled")
    elif text is not None:
        result["foreign"] = str(p["unit"])
    if not result["installed"] and shutil.which("crontab"):
        marked = [x for x in (read_crontab() or []) if x.rstrip().endswith(CRON_MARK)]
        if marked:
            result.update(installed=True, kind="cron", active=True, cron=marked)
            line = next((x for x in marked if not x.startswith("@reboot")), marked[0])
            result["boot"] = any(x.startswith("@reboot") for x in marked)
    if result["installed"]:
        words = line.split() if line else []
        result.setdefault("boot", "--boot" in words)
        result["always"] = "--always" in words
        try: current = p["script"].read_bytes() if not p["script"].is_symlink() else b""
        except OSError: current = b""
        result["outdated"] = hashlib.sha256(current).hexdigest() != hashlib.sha256(GUARD_SCRIPT.encode()).hexdigest()
        state = g["load_state"]()
        result["events"] = [e for e in state.get("events", []) if isinstance(e, dict)][-6:]
    return result


def guard_plan(request):
    """What 「开启守护」 would write and run, exactly; `digest` binds guardSet to it."""
    opts = guard_options(request)
    kind, why = guard_kind()
    herdr = herdr_binary()
    result = {"supported": bool(kind and herdr), "kind": kind, "reason": why if not kind else None if herdr else HERDR_MISSING, "options": opts}
    if not result["supported"]: return result
    herdr = os.path.abspath(herdr)
    p = guard_paths()
    files = [{"path": str(p["script"]), "content": GUARD_SCRIPT, "sha256": hashlib.sha256(GUARD_SCRIPT.encode()).hexdigest(), "what": "守护脚本"}]
    cron = None
    if kind == "systemd":
        files.append({"path": str(p["unit"]), "content": guard_unit_text(guard_command(herdr, "watch", opts)), "what": "systemd 用户服务"})
        commands = ["systemctl --user daemon-reload", "systemctl --user enable --now " + guard_module()["UNIT"]]
        floor, default = oom_values()
        result["oom"] = {"floor": floor, "default": default, "set": floor if floor is not None and default is not None and floor < default else None}
        result["linger"] = guard_module()["linger"]()
    else:
        cron = guard_cron_lines(herdr, opts)
        commands = ["crontab -l", "crontab -（原有的行不动，只在末尾加上这几行）"]
        result["cron"] = cron
    result.update(files=files, commands=commands, digest=guard_digest(kind, files, cron), herdr=herdr,
                  remove=(["systemctl --user disable --now " + guard_module()["UNIT"] + "（只停守护自己）", "删除 " + str(p["unit"]), "systemctl --user daemon-reload", "删除 " + str(p["script"])]
                          if kind == "systemd" else ["从 crontab 里删掉带 " + CRON_MARK + " 的行", "删除 " + str(p["script"])]))
    return result


def write_private(path, text, mode):
    """Atomic write of our own file; a symlink at the path or in its folder is refused."""
    folder = path.parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink() or path.is_symlink(): raise BridgeError("没开：" + str(path) + " 是个链接，没动它")
    temp = folder / (".%s.%d.tmp" % (path.name, os.getpid()))
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "w") as f: f.write(text); f.flush(); os.fsync(f.fileno())
        os.chmod(temp, mode)
        os.replace(temp, path)
    except BaseException:
        try: temp.unlink()
        except OSError: pass
        raise


def guard_install(plan):
    g = guard_module()
    p = guard_paths()
    env = g["clean_env"]()
    status = guard_status()
    if plan["kind"] == "systemd":
        if status.get("foreign"): raise BridgeError("没开：" + status["foreign"] + " 已经有了，不是 Herdr Pocket 写的，没动它")
        if status.get("installed") and status.get("kind") == "cron": guard_remove()
        write_private(p["script"], GUARD_SCRIPT, 0o600)
        write_private(p["unit"], plan["files"][1]["content"], 0o644)
        steps = [["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", g["UNIT"]],
                 ["systemctl", "--user", "restart", g["UNIT"]]]
        for step in steps:
            code, out, err = g["run"](step, 10, env)
            if code != 0:
                # Back to how it was: the watcher stops (only it: KillMode=process), files go.
                guard_remove()
                raise BridgeError("没开：%s 失败：%s" % (" ".join(step[1:]), (err or out or "没有输出").strip()[:300]))
        time.sleep(0.5)
        _, active, _ = g["run"](["systemctl", "--user", "is-active", g["UNIT"]], 5, env)
        return {"enabled": True, "kind": "systemd", "active": active.strip() == "active", "status": guard_status()}
    lines = read_crontab()
    if lines is None: raise BridgeError("没开：读不到 crontab（crontab -l 出错）")
    if status.get("installed") and status.get("kind") == "systemd": guard_remove()
    write_private(p["script"], GUARD_SCRIPT, 0o600)
    keep = [x for x in lines if not x.rstrip().endswith(CRON_MARK)]
    code, out, err = g["run"](["crontab", "-"], 10, env, "\n".join(keep + plan["cron"]) + "\n")
    after = read_crontab() or []
    if code != 0 or not all(x in after for x in plan["cron"]):
        raise BridgeError("没开：写 crontab 失败：" + (err or out or "读回来对不上").strip()[:300])
    return {"enabled": True, "kind": "cron", "active": True, "status": guard_status()}


def guard_remove():
    """Takes the guard away: the watcher (only it), its unit file or crontab lines, its script and
    state. A Herdr server it started keeps running."""
    g = guard_module()
    p = guard_paths()
    env = g["clean_env"]()
    removed = []
    try: text = p["unit"].read_text(errors="replace") if p["unit"].is_file() and not p["unit"].is_symlink() else None
    except OSError: text = None
    if text is not None and GUARD_MARK in text:
        if shutil.which("systemctl"): g["run"](["systemctl", "--user", "disable", "--now", g["UNIT"]], 10, env)
        try: p["unit"].unlink(); removed.append(str(p["unit"]))
        except OSError as exc: raise BridgeError("没关干净：删不掉 " + str(p["unit"]) + "：" + str(exc)) from exc
        if shutil.which("systemctl"): g["run"](["systemctl", "--user", "daemon-reload"], 10, env)
    if shutil.which("crontab"):
        lines = read_crontab()
        if lines and any(x.rstrip().endswith(CRON_MARK) for x in lines):
            keep = [x for x in lines if not x.rstrip().endswith(CRON_MARK)]
            code, out, err = g["run"](["crontab", "-"], 10, env, "\n".join(keep) + ("\n" if keep else ""))
            if code != 0: raise BridgeError("没关干净：改 crontab 失败：" + (err or out).strip()[:300])
            removed.append("crontab")
    for path in (p["script"], g["state_dir"]() / "guard-v1.json"):
        try:
            if path.is_file() or path.is_symlink(): path.unlink(); removed.append(str(path))
        except OSError: pass
    return {"enabled": False, "removed": removed}


def guard_set(request, state_dir):
    req_id = request.get("id")
    if not isinstance(req_id, str) or not UUID_ID.fullmatch(req_id): raise BridgeError("Mutation requires a UUID request id")
    enable = request.get("enable")
    if not isinstance(enable, bool): raise BridgeError("Invalid guard request")
    plan = None
    if enable:
        plan = guard_plan(request)
        if not plan["supported"]: raise BridgeError("没开：" + (plan.get("reason") or "这台电脑不支持"))
        if request.get("digest") != plan["digest"]:
            raise BridgeError("没开：要装的内容和你看到的不一样了（桥接程序或 Herdr 的位置变了），重新打开看一眼再开")
    digest = hashlib.sha256(json.dumps({"op": "guardSet", "enable": enable, "plan": plan and plan["digest"]}, sort_keys=True).encode()).hexdigest()
    db, previous = receipt_open(state_dir, req_id, digest, "上次开关守护的结果未知：先刷新看看，别直接再点")
    if previous is not None: return previous
    try:
        try: result = guard_install(plan) if enable else guard_remove()
        except BridgeError as exc:
            receipt_save(db, req_id, {"failed": str(exc)[:500]})
            raise
        receipt_save(db, req_id, result)
        return result
    finally: db.close()


def server_runs(status, want=2):
    g = guard_module()
    return g["log_runs"](g["log_path"](status), want=want) or []


def ended_info(run, boot):
    """How a server run ended: clean / crash / oom / boot (the computer restarted since)."""
    g = guard_module()
    end = run["ended"] if run["clean"] else run["last"]
    info = {"pid": run["pid"], "started": run["started"], "at": end, "how": "clean" if run["clean"] else "crash"}
    if boot and end and end < boot: info["boot"] = True
    # The journal is only asked about the last few days (a memory kill explains a recent restart).
    if not info.get("boot") and (run.get("started") or 0) > time.time() - 7 * 86400:
        oom = g["memory_kill"](run)
        if oom:
            info.update(how="oom", oom=oom["source"], line=oom["line"])
        elif oom is None and not run["clean"]: info["journal"] = False
    return info


def herdr_health():
    """Read-only: is the default session's server up, how did its last run end, and the guard."""
    herdr = herdr_binary()
    result = {"installed": bool(herdr), "platform": sys.platform}
    if not herdr: return result
    g = guard_module()
    try: data = call(["status", "--json"], timeout=10)
    except BridgeError as exc:
        data = None
        result["error"] = str(exc)[:300]
    server = (data or {}).get("server") if isinstance(data, dict) else None
    client = (data or {}).get("client") if isinstance(data, dict) else None
    if client: result["client"] = {k: client.get(k) for k in ("version", "protocol")}
    out = {"state": "error"}
    if isinstance(server, dict):
        out = {k: server.get(k) for k in ("version", "protocol", "compatible", "restart_needed")}
        if server.get("running"): out["state"] = "mismatch" if server.get("compatible") is False else "running"
        elif isinstance(server.get("socket"), str) and g["listening"](server["socket"]): out["state"] = "busy"
        else: out["state"] = "stopped"
    runs = server_runs(server, 2) if isinstance(server, dict) else []
    boot = g["boot_time"]()
    if out["state"] in ("running", "mismatch") and runs:
        out["pid"], out["started"] = runs[-1]["pid"], runs[-1]["started"]
        # The run before this one: why it restarted (a memory kill, a crash, a clean stop, a reboot).
        if len(runs) > 1: out["previous"] = ended_info(runs[-2], boot)
    elif out["state"] == "stopped":
        if runs: out["ended"] = ended_info(runs[-1], boot)
        systemd = sys.platform.startswith("linux") and g["systemd_user"]()
        lingering = g["linger"]() if systemd else None
        result["start"] = {"method": "systemd" if systemd and lingering else "detached", "linger": lingering,
                           "kill_user_processes": kill_user_processes() if not lingering else None}
    result["server"] = out
    result["guard"] = guard_status()
    return result


def herdr_start(request, state_dir):
    """「启动 Herdr」: start the default session's server in the background, only when it is not
    running. With systemd and lingering it is its own user service; otherwise a detached process."""
    req_id = request.get("id")
    if not isinstance(req_id, str) or not UUID_ID.fullmatch(req_id): raise BridgeError("Mutation requires a UUID request id")
    digest = hashlib.sha256(b'{"op": "herdrStart"}').hexdigest()
    # The same id again (a reply that got lost): what happened then, never a second start.
    previous = receipt_peek(state_dir, req_id, digest)
    if previous is not None: return previous
    herdr = herdr_binary()
    if not herdr: raise HerdrMissing(HERDR_MISSING)
    g = guard_module()
    herdr = os.path.abspath(herdr)
    st = g["status"](herdr)
    if st is None: raise BridgeError("没启动：读不到 Herdr 的状态（herdr status 没回应）")
    if st.get("running"): raise BridgeError("没启动：Herdr 已经在运行了，刷新一下就好")
    if isinstance(st.get("socket"), str) and g["listening"](st["socket"]):
        raise BridgeError("没启动：Herdr 还占着它的连接（可能正在启动，也可能卡住了），过一会儿刷新；一直这样就在电脑上看看")
    systemd = sys.platform.startswith("linux") and g["systemd_user"]()
    method = "systemd" if systemd and g["linger"]() is True else "detached"
    db, previous = receipt_open(state_dir, req_id, digest, "上次启动 Herdr 的结果未知：先刷新看看，别直接再点")
    if previous is not None: return previous
    try:
        r = g["start"](herdr, method, wait=8.0, oom=g["oom_adjust"]() if method == "systemd" else None)
        result = {"started": bool(r.get("started")), "already": bool(r.get("already")), "running": bool(r.get("running") or r.get("already")),
                  "method": method, "unit": r.get("unit")}
        if not r.get("started") and not r.get("already"):
            result["failed"] = str(r.get("error") or ("另一个启动正在进行" if r.get("busy") else "没有回应"))[:300]
        receipt_save(db, req_id, result)
    finally: db.close()
    if result.get("failed"): raise BridgeError("没启动：" + result["failed"])
    return result


def with_panes(result, request, prefix):
    """`agents` / `status` with `panes: true` (the 会话 list on screen): the ordinary panes too, in
    the same round trip (panes(details=True)). Read-only. A pane listing that fails leaves `panes`
    out, so the phone keeps the list it has; the agents answer stands either way."""
    if request.get("panes") is not True: return result
    try: result["panes"] = panes(prefix, details=True)
    except (BridgeError, OSError, ValueError, KeyError, TypeError): pass
    return result


def server_brief():
    """For `sessions`: which run of the default server is up (pid and start time from its log), so
    the phone can tell that Herdr restarted. Read-only, no subprocess."""
    try:
        g = guard_module()
        runs = g["log_runs"](g["config_dir"]() / "herdr-server.log", want=1)
    except Exception: return None
    if not runs: return None
    return {"pid": runs[-1]["pid"], "started": runs[-1]["started"], "clean": runs[-1]["clean"]}


# ─── CC Switch: read providers, switch the config for new sessions ──────────
# The desktop CC Switch 3.20.2 has no usable CLI while its GUI runs (`cc-switch --help`,
# `provider list` and `provider current` print nothing), so the bridge performs the same
# controlled edit itself: the provider ids come only from CC Switch's own SQLite DB, the target
# paths are fixed under $HOME, no shell is involved, and only whitelisted model fields are ever
# returned. API keys/tokens/base URLs/settings_config never leave this process.
CCSWITCH_APPS = ("claude", "codex")
CCSWITCH_OFFICIAL = {("claude", "claude-official"), ("codex", "codex-official"), ("codex", "default")}
CCSWITCH_PROVIDER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
CCSWITCH_CLAUDE_SLOTS = (
    ("ANTHROPIC_MODEL", "默认"),
    ("ANTHROPIC_DEFAULT_HAIKU_MODEL", "Haiku"),
    ("ANTHROPIC_DEFAULT_SONNET_MODEL", "Sonnet"),
    ("ANTHROPIC_DEFAULT_OPUS_MODEL", "Opus"),
    ("ANTHROPIC_DEFAULT_FABLE_MODEL", "Fable"),
    ("CLAUDE_CODE_SUBAGENT_MODEL", "子 Agent"),
)
# Provider-generated Codex keys: a new provider replaces these; user tables such as tui, plugins,
# mcp_servers, hooks and projects are kept.
CCSWITCH_CODEX_MANAGED = ("model", "model_provider", "model_reasoning_effort", "disable_response_storage", "model_providers")


class _TomlRaw(str):
    """A TOML date/time token kept verbatim instead of being turned into a quoted string."""


class _TomlError(ValueError):
    pass


class _TomlParser:
    """A small TOML reader for Codex config files (tables, dotted/quoted keys, arrays, inline
    tables, strings/numbers/bools/dates). Python 3.9/3.10 have no tomllib; this keeps Codex
    switching working there. It deliberately supports only the TOML these configs use."""
    def __init__(self, text):
        self.s, self.i, self.n = text, 0, len(text)

    def error(self, message):
        raise _TomlError(message)

    def peek(self):
        return self.s[self.i] if self.i < self.n else ""

    def skip(self, newlines=True):
        while self.i < self.n:
            c = self.s[self.i]
            if c in " \t\r": self.i += 1
            elif c == "\n" and newlines: self.i += 1
            elif c == "#":
                while self.i < self.n and self.s[self.i] not in "\r\n": self.i += 1
            else: return

    def parse(self):
        table = root = {}
        while True:
            self.skip()
            if self.i >= self.n: return root
            if self.peek() == "[":
                self.i += 1
                array = self.peek() == "["
                if array: self.i += 1
                path = self.parse_key_path()
                self.skip(False)
                if self.peek() != "]": self.error("table header")
                self.i += 1
                if array:
                    if self.peek() != "]": self.error("array table header")
                    self.i += 1
                table = self.make_table(root, path, array)
            else:
                path = self.parse_key_path()
                self.skip(False)
                if self.peek() != "=": self.error("expected =")
                self.i += 1
                self.assign(table, path, self.parse_value())
            self.skip(False)
            if self.peek() not in ("", "\r", "\n", "#"): self.error("trailing text")

    def parse_key_path(self):
        parts = []
        while True:
            self.skip(False)
            c = self.peek()
            if c == '"': parts.append(self.parse_string(multi=False))
            elif c == "'": parts.append(self.parse_literal(multi=False))
            else:
                start = self.i
                while self.i < self.n and self.s[self.i] not in " \t\r\n.=[]#,{}": self.i += 1
                key = self.s[start:self.i]
                if not key or not re.fullmatch(r"[A-Za-z0-9_-]+", key): self.error("key")
                parts.append(key)
            self.skip(False)
            if self.peek() != ".": return parts
            self.i += 1

    def table_at(self, node, path):
        for part in path:
            if isinstance(node, list):
                if not node: self.error("empty table")
                node = node[-1]
            if not isinstance(node, dict): self.error("not a table")
            if part not in node: node[part] = {}
            node = node[part]
        if not isinstance(node, dict): self.error("not a table")
        return node

    def make_table(self, root, path, array):
        parent = self.table_at(root, path[:-1])
        last = path[-1]
        if array:
            value = parent.setdefault(last, [])
            if not isinstance(value, list): self.error("not an array table")
            item = {}
            value.append(item)
            return item
        if last in parent:
            value = parent[last]
            if not isinstance(value, dict): self.error("not a table")
            return value
        parent[last] = {}
        return parent[last]

    def assign(self, table, path, value):
        table = self.table_at(table, path[:-1])
        if path[-1] in table: self.error("duplicate key")
        table[path[-1]] = value

    def parse_string(self, multi):
        if multi:
            if self.s[self.i:self.i + 3] != '"""': self.error("string")
            self.i += 3
            if self.peek() == "\n": self.i += 1
            out = []
            while self.i < self.n:
                if self.s[self.i:self.i + 3] == '"""':
                    self.i += 3
                    return "".join(out)
                out.append(self.parse_escape())
            self.error("unterminated string")
        self.i += 1
        out = []
        while self.i < self.n:
            c = self.s[self.i]
            if c == '"': self.i += 1; return "".join(out)
            if c == "\n": self.error("newline in string")
            out.append(self.parse_escape())
        self.error("unterminated string")

    def parse_literal(self, multi):
        quote = "'''" if multi else "'"
        if self.s[self.i:self.i + len(quote)] != quote: self.error("literal string")
        self.i += len(quote)
        if multi and self.peek() == "\n": self.i += 1
        end = self.s.find(quote, self.i)
        if end < 0: self.error("unterminated literal string")
        value = self.s[self.i:end]
        self.i = end + len(quote)
        return value

    def parse_escape(self):
        c = self.peek()
        if c != "\\":
            self.i += 1
            return c
        self.i += 1
        c = self.peek(); self.i += 1
        basic = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}
        if c in basic: return basic[c]
        if c in ("u", "U"):
            size = 4 if c == "u" else 8
            digits = self.s[self.i:self.i + size]
            if len(digits) != size or not re.fullmatch(r"[0-9A-Fa-f]+", digits): self.error("escape")
            self.i += size
            try: return chr(int(digits, 16))
            except ValueError: self.error("escape")
        self.error("escape")

    def parse_value(self):
        self.skip(False)
        c = self.peek()
        if c == '"':
            if self.s[self.i:self.i + 3] == '"""': return self.parse_string(True)
            return self.parse_string(False)
        if c == "'":
            if self.s[self.i:self.i + 3] == "'''": return self.parse_literal(True)
            return self.parse_literal(False)
        if c == "[": return self.parse_array()
        if c == "{": return self.parse_inline_table()
        start = self.i
        while self.i < self.n and self.s[self.i] not in " \t\r\n,]}#": self.i += 1
        token = self.s[start:self.i]
        if token == "true": return True
        if token == "false": return False
        if re.fullmatch(r"[+-]?(?:0|[1-9](?:_?[0-9])*)", token):
            try: return int(token.replace("_", ""))
            except ValueError: pass
        if re.fullmatch(r"[+-]?(?:0[box][0-9A-Fa-f_]+)", token):
            try: return int(token.replace("_", ""), 0)
            except ValueError: pass
        if re.fullmatch(r"[+-]?(?:[0-9](?:_?[0-9])*)(?:\.[0-9](?:_?[0-9])*)?(?:[eE][+-]?[0-9](?:_?[0-9])*)?", token):
            try: return float(token.replace("_", ""))
            except ValueError: pass
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[Tt ].*)?|[+-]?\d{2}:\d{2}:\d{2}(?:\.\d+)?", token):
            return _TomlRaw(token)
        self.error("value")

    def parse_array(self):
        self.i += 1
        out = []
        while True:
            self.skip()
            if self.i >= self.n: self.error("unterminated array")
            if self.peek() == "]": self.i += 1; return out
            out.append(self.parse_value())
            self.skip()
            if self.peek() == ",": self.i += 1; continue
            if self.peek() == "]": self.i += 1; return out
            self.error("array")

    def parse_inline_table(self):
        self.i += 1
        out = {}
        self.skip()
        if self.peek() == "}": self.i += 1; return out
        while True:
            path = self.parse_key_path()
            self.skip(False)
            if self.peek() != "=": self.error("inline table")
            self.i += 1
            self.assign(out, path, self.parse_value())
            self.skip()
            if self.peek() == ",": self.i += 1; continue
            if self.peek() == "}": self.i += 1; return out
            self.error("inline table")


def _toml_parse(text):
    """Parse a Codex config. Prefer the stdlib reader when the host Python has it."""
    try:
        import tomllib
        return tomllib.loads(text)
    except ImportError:
        return _TomlParser(text).parse()


def _toml_key(key):
    key = str(key)
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key, ensure_ascii=False)


def _toml_value(value):
    if isinstance(value, _TomlRaw): return str(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat().replace("+00:00", "Z")
    if isinstance(value, bool): return "true" if value else "false"
    if isinstance(value, int): return str(value)
    if isinstance(value, float):
        if value != value: return "nan"
        if value == float("inf"): return "inf"
        if value == float("-inf"): return "-inf"
        return repr(value)
    if isinstance(value, str): return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list): return "[" + ", ".join(_toml_value(x) for x in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(_toml_key(k) + " = " + _toml_value(v) for k, v in value.items()) + " }"
    raise _TomlError("unsupported value")


def _toml_dumps(data):
    lines = []

    def emit(table, path):
        scalars, children = [], []
        for key, value in table.items():
            if value is None: continue
            if isinstance(value, list) and value and all(isinstance(x, dict) for x in value):
                children.append((key, value, True))
            elif isinstance(value, dict):
                children.append((key, value, False))
            else:
                scalars.append((key, value))
        for key, value in scalars:
            lines.append("%s = %s" % (_toml_key(key), _toml_value(value)))
        for key, value, is_array in children:
            child_path = path + (key,)
            header = ".".join(_toml_key(x) for x in child_path)
            if is_array:
                for item in value:
                    lines.extend(["", "[[%s]]" % header])
                    emit(item, child_path)
            else:
                lines.extend(["", "[%s]" % header])
                emit(value, child_path)

    emit(data, ())
    return "\n".join(lines).strip() + "\n" if lines else ""


def _ccswitch_home(home=None):
    return Path(home if home is not None else Path.home())


def _ccswitch_db_path(home):
    return home / ".cc-switch" / "cc-switch.db"


def _ccswitch_settings_path(home):
    return home / ".cc-switch" / "settings.json"


def _ccswitch_read_settings(home, strict=False):
    path = _ccswitch_settings_path(home)
    if not path.is_file(): return {}
    try:
        raw = path.read_text(encoding="utf-8")
        if len(raw) > 1_000_000: raise ValueError("too large")
        data = json.loads(raw)
        if not isinstance(data, dict): raise ValueError("not an object")
        return data
    except (OSError, ValueError):
        if strict: raise BridgeError("CC Switch 的设置文件读不出来，没有切换")
        return {}


def _ccswitch_snapshot(home):
    """Providers and the two common-config rows, read-only (file:…?mode=ro). Raises a friendly
    BridgeError when CC Switch is missing or its DB cannot be read."""
    path = _ccswitch_db_path(home)
    if not path.is_file(): raise BridgeError("电脑上没有 CC Switch")
    try:
        conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2.5)
    except (sqlite3.Error, OSError, ValueError):
        raise BridgeError("CC Switch 的数据库读不出来（可能版本不兼容）")
    try:
        conn.execute("PRAGMA query_only=ON")
        rows = conn.execute(
            "SELECT id, app_type, name, is_current, category, settings_config FROM providers "
            "WHERE app_type IN ('claude','codex') ORDER BY app_type, COALESCE(sort_index, 1000000), name"
        ).fetchall()
        common = {}
        for key in ("common_config_claude", "common_config_codex"):
            try:
                found = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            except sqlite3.Error:
                found = None
            common[key] = found[0] if found else None
        return rows, common
    except sqlite3.Error:
        raise BridgeError("CC Switch 的数据库读不出来（可能版本不兼容）")
    finally:
        conn.close()


def _ccswitch_config(raw):
    """A provider's settings_config as a dict; invalid JSON/too large reads as {}."""
    if not isinstance(raw, str) or len(raw) > 1_000_000: return {}
    try: data = json.loads(raw)
    except (TypeError, ValueError): return {}
    return data if isinstance(data, dict) else {}


def _ccswitch_official(app, provider, category):
    return category == "official" or (app, provider) in CCSWITCH_OFFICIAL


def _ccswitch_claude_models(config):
    env = config.get("env")
    if not isinstance(env, dict): return []
    models = []
    for key, slot in CCSWITCH_CLAUDE_SLOTS:
        value = env.get(key)
        if not isinstance(value, str) or not value.strip(): continue
        item = {"slot": slot, "model": value.strip()[:160]}
        name = env.get(key + "_NAME")
        if isinstance(name, str) and name.strip(): item["name"] = name.strip()[:80]
        models.append(item)
    return models


def _ccswitch_codex_config(config):
    """The Codex `config` TOML as a dict; None when it is present but unreadable."""
    raw = config.get("config")
    if not isinstance(raw, str) or not raw.strip(): return {}
    try: data = _toml_parse(raw)
    except (ValueError, TypeError): return None
    return data if isinstance(data, dict) else None


def _ccswitch_codex_models(config):
    data = _ccswitch_codex_config(config)
    if not isinstance(data, dict): return [], {}
    model = data.get("model")
    models = [{"slot": "默认", "model": model.strip()[:160]}] if isinstance(model, str) and model.strip() else []
    provider = data.get("model_provider")
    return models, ({"model_provider": provider[:80]} if isinstance(provider, str) and provider.strip() else {})


def _ccswitch_has_config(app, config):
    if app == "claude":
        env = config.get("env")
        return isinstance(env, dict) and any(isinstance(v, str) and v.strip() for v in env.values())
    data = _ccswitch_codex_config(config)
    if not isinstance(data, dict): return False
    auth = config.get("auth")
    has_auth = isinstance(auth, dict) and bool(auth)
    return has_auth or any(k in data for k in ("model", "model_provider"))


def _ccswitch_off_reason(app, provider, official, switchable):
    if official: return "官方登录：请在电脑的 CC Switch 里切换或重新登录"
    if not switchable: return "没有可写入的配置：请先在电脑的 CC Switch 里配置"
    return None


def _ccswitch_currents(rows, settings):
    current = {}
    for app in CCSWITCH_APPS:
        ids = {row[0] for row in rows if row[1] == app}
        wanted = settings.get("currentProvider" + app.capitalize())
        if isinstance(wanted, str) and wanted in ids:
            current[app] = wanted
        else:
            chosen = next((row[0] for row in rows if row[1] == app and row[3]), None)
            current[app] = chosen
    return current


def ccswitch_providers(home=None):
    """Read-only: Claude/Codex providers with names, model slots and which one is current.
    Only whitelisted model fields are returned; settings_config, tokens, keys, base URLs and file
    paths never are. A missing/corrupt CC Switch answers {available: false, reason}."""
    home = _ccswitch_home(home)
    try: rows, _ = _ccswitch_snapshot(home)
    except BridgeError as exc:
        return {"available": False, "reason": str(exc), "apps": list(CCSWITCH_APPS),
                "current": {app: None for app in CCSWITCH_APPS}, "providers": []}
    settings = _ccswitch_read_settings(home)
    current = _ccswitch_currents(rows, settings)
    providers = []
    for provider, app, name, _db_current, category, raw in rows:
        if app not in CCSWITCH_APPS or not isinstance(provider, str): continue
        config = _ccswitch_config(raw)
        official = _ccswitch_official(app, provider, category)
        switchable = not official and _ccswitch_has_config(app, config)
        if app == "claude":
            models, extra = _ccswitch_claude_models(config), {}
        else:
            models, extra = _ccswitch_codex_models(config)
        item = {"id": provider[:128], "app_type": app,
                "name": (name if isinstance(name, str) else provider)[:80],
                "is_current": current.get(app) == provider,
                "official": official, "switchable": switchable, "models": models}
        item.update(extra)
        reason = _ccswitch_off_reason(app, provider, official, switchable)
        if reason: item["reason"] = reason
        providers.append(item)
    return {"available": True, "apps": list(CCSWITCH_APPS), "current": current,
            "providers": providers, "note": "密钥只留在电脑上。"}


def _ccswitch_deep_merge(base, incoming):
    out = copy.deepcopy(base) if isinstance(base, dict) else {}
    for key, value in incoming.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _ccswitch_deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _ccswitch_hooks_merge(base, incoming):
    """User hooks stay; CC Switch/common hooks are added once each."""
    out = copy.deepcopy(base) if isinstance(base, dict) else {}
    for event, items in incoming.items():
        if event not in out:
            out[event] = copy.deepcopy(items)
        elif isinstance(out[event], list) and isinstance(items, list):
            seen = {json.dumps(x, sort_keys=True, ensure_ascii=False) for x in out[event]}
            for item in items:
                marker = json.dumps(item, sort_keys=True, ensure_ascii=False)
                if marker not in seen:
                    out[event].append(copy.deepcopy(item)); seen.add(marker)
        elif isinstance(out[event], dict) and isinstance(items, dict):
            out[event] = _ccswitch_deep_merge(out[event], items)
        else:
            out[event] = copy.deepcopy(items)
    return out


def _ccswitch_claude_merge(current, common, provider):
    """common_config_claude then the provider's settings_config over the current file. The env is
    replaced (never keeps another provider's token); the current statusLine and user tables
    (modelSettings …) stay; hooks are unioned."""
    out = copy.deepcopy(current) if isinstance(current, dict) else {}
    env = {}
    for source in (common.get("env"), provider.get("env")):
        if not isinstance(source, dict): continue
        for key, value in source.items():
            if isinstance(key, str) and 0 < len(key) <= 200 and isinstance(value, str) and len(value) <= 32768:
                env[key] = value
    out["env"] = env
    for source in (common, provider):
        for key, value in source.items():
            if key == "env": continue
            if key == "hooks":
                out["hooks"] = _ccswitch_hooks_merge(out.get("hooks"), value)
            elif key == "statusLine":
                if not out.get("statusLine"): out["statusLine"] = copy.deepcopy(value)
            elif isinstance(value, dict) and isinstance(out.get(key), dict):
                out[key] = _ccswitch_deep_merge(out[key], value)
            else:
                out[key] = copy.deepcopy(value)
    return out


def _ccswitch_codex_projects(current, incoming):
    merged = copy.deepcopy(incoming) if isinstance(incoming, dict) else {}
    if isinstance(current, dict):
        for key, value in current.items(): merged[key] = copy.deepcopy(value)
    return merged


def _ccswitch_codex_merge(current, common, provider):
    """User config (projects/trust, tui, plugins, mcp_servers …) stays. Common projects are added;
    provider-managed top-level keys replace the previous provider's, so a stale model_provider
    can never point at the old endpoint."""
    out = copy.deepcopy(current) if isinstance(current, dict) else {}
    for source in (common, provider):
        for key, value in source.items():
            if key == "projects" and isinstance(value, dict):
                out["projects"] = _ccswitch_codex_projects(out.get("projects"), value)
            elif key not in CCSWITCH_CODEX_MANAGED and isinstance(value, dict) and isinstance(out.get(key), dict):
                out[key] = _ccswitch_deep_merge(out[key], value)
            elif key not in CCSWITCH_CODEX_MANAGED:
                out[key] = copy.deepcopy(value)
    for key in CCSWITCH_CODEX_MANAGED: out.pop(key, None)
    for key in CCSWITCH_CODEX_MANAGED:
        if key in provider: out[key] = copy.deepcopy(provider[key])
    return out


def _ccswitch_atomic_write(path, data, mode=0o600):
    """Temp file in the same folder, fsync, replace, chmod 0600: never a partial config."""
    path = Path(path)
    if isinstance(data, str): data = data.encode("utf-8")
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        raise BridgeError("写不进 %s（文件夹权限或磁盘问题）" % path.name) from exc
    fd = temp = None
    try:
        fd, temp = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as stream:
            fd = None
            stream.write(data); stream.flush(); os.fsync(stream.fileno())
        os.replace(temp, path); temp = None
        os.chmod(path, mode)
    except OSError as exc:
        raise BridgeError("写不进 %s（文件权限或磁盘问题）" % path.name) from exc
    finally:
        if fd is not None:
            try: os.close(fd)
            except OSError: pass
        if temp is not None:
            try: os.unlink(temp)
            except OSError: pass


def _ccswitch_backup(path):
    """Timestamped copy next to the file, 0600. Returns the backup path or None."""
    path = Path(path)
    if not path.is_file(): return None
    try:
        if path.stat().st_size > 8 * 1024 * 1024: raise BridgeError("备份不了 %s（文件太大）" % path.name)
        data = path.read_bytes()
    except OSError as exc:
        raise BridgeError("备份不了 %s（文件读不出来）" % path.name) from exc
    stamp = time.strftime("%Y%m%d_%H%M%S")
    target = path.with_name(path.name + ".ccswitch-backup-" + stamp)
    index = 1
    while target.exists():
        target = path.with_name(path.name + ".ccswitch-backup-" + stamp + "-" + str(index)); index += 1
    _ccswitch_atomic_write(target, data, 0o600)
    return target


def _ccswitch_read_json_config(path, label):
    path = Path(path)
    if not path.is_file(): return {}
    try:
        raw = path.read_text(encoding="utf-8")
        if len(raw) > 1_000_000: raise ValueError("too large")
        data = json.loads(raw)
        if not isinstance(data, dict): raise ValueError("not an object")
        return data
    except (OSError, ValueError):
        raise BridgeError("%s 读不出来，没有切换" % label)


def _ccswitch_read_toml_config(path, label):
    path = Path(path)
    if not path.is_file(): return {}
    try:
        raw = path.read_text(encoding="utf-8")
        if len(raw) > 1_000_000: raise ValueError("too large")
        data = _toml_parse(raw)
        if not isinstance(data, dict): raise ValueError("not a table")
        return data
    except (OSError, ValueError):
        raise BridgeError("%s 读不出来，没有切换" % label)


def _ccswitch_set_db_current(home, app, provider):
    """Transaction: exactly one is_current row for this app. Best effort after the config write;
    a locked GUI DB returns False and the caller reports a friendly warning."""
    try:
        conn = sqlite3.connect(str(_ccswitch_db_path(home)), timeout=5.0)
    except (sqlite3.Error, OSError):
        return False
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            "UPDATE providers SET is_current = CASE WHEN id = ? THEN 1 ELSE 0 END WHERE app_type = ?",
            (provider, app))
        if cursor.rowcount < 1: raise sqlite3.Error("provider row disappeared")
        conn.commit()
        return True
    except sqlite3.Error:
        try: conn.rollback()
        except sqlite3.Error: pass
        return False
    finally:
        conn.close()


def ccswitch_switch(request, home=None):
    """Switch Claude/Codex to a provider that exists in CC Switch's own DB. Only a known
    app/provider pair is accepted (never a path or a form), official/no-config providers are
    refused, the old files are backed up 0600, and the new ones are written atomically 0600.
    Running agents are never restarted: the next session reads the new config."""
    app = request.get("app")
    provider = request.get("provider")
    if app not in CCSWITCH_APPS: raise BridgeError("只支持 Claude 和 Codex")
    if not isinstance(provider, str) or not CCSWITCH_PROVIDER_ID.fullmatch(provider):
        raise BridgeError("供应商无效，刷新后再选")
    home = _ccswitch_home(home)
    rows, common_rows = _ccswitch_snapshot(home)
    row = next((item for item in rows if item[1] == app and item[0] == provider), None)
    if row is None: raise BridgeError("找不到这个供应商（可能已在电脑上删除），刷新一下")
    _provider, _app, name, _db_current, category, raw = row
    name = (name if isinstance(name, str) else provider)[:80]
    config = _ccswitch_config(raw)
    official = _ccswitch_official(app, provider, category)
    if official: raise BridgeError("「%s」是官方登录，不能从手机切换；请在电脑的 CC Switch 里切换或重新登录" % name)
    if not _ccswitch_has_config(app, config):
        raise BridgeError("「%s」没有可写入的配置；请先在电脑的 CC Switch 里配置它" % name)

    backups = []
    if app == "claude":
        common_raw = common_rows.get("common_config_claude")
        if common_raw is None:
            common = {}
        else:
            try:
                common = json.loads(common_raw)
                if not isinstance(common, dict): raise ValueError("not an object")
            except (TypeError, ValueError):
                raise BridgeError("CC Switch 的 Claude 公共配置读不出来，没有切换")
        current = _ccswitch_read_json_config(home / ".claude" / "settings.json", "Claude 的 settings.json")
        merged = _ccswitch_claude_merge(current, common, config)
        backups.append(_ccswitch_backup(home / ".claude" / "settings.json"))
        _ccswitch_atomic_write(home / ".claude" / "settings.json",
                               json.dumps(merged, ensure_ascii=False, indent=2) + "\n")
    else:
        common_raw = common_rows.get("common_config_codex")
        if common_raw is None:
            common = {}
        else:
            try:
                common = _toml_parse(common_raw)
                if not isinstance(common, dict): raise ValueError("not a table")
            except (TypeError, ValueError):
                raise BridgeError("CC Switch 的 Codex 公共配置读不出来，没有切换")
        provider_config = _ccswitch_codex_config(config)
        if not isinstance(provider_config, dict):
            raise BridgeError("「%s」的 Codex 配置读不出来；请先在电脑的 CC Switch 里检查它" % name)
        current = _ccswitch_read_toml_config(home / ".codex" / "config.toml", "Codex 的 config.toml")
        merged = _ccswitch_codex_merge(current, common, provider_config)
        auth = config.get("auth")
        auth = auth if isinstance(auth, dict) else {}
        backups.append(_ccswitch_backup(home / ".codex" / "config.toml"))
        backups.append(_ccswitch_backup(home / ".codex" / "auth.json"))
        _ccswitch_atomic_write(home / ".codex" / "config.toml", _toml_dumps(merged))
        # A provider without its own auth (an env_key endpoint) keeps the current auth file.
        if auth:
            _ccswitch_atomic_write(home / ".codex" / "auth.json",
                                   json.dumps(auth, ensure_ascii=False, indent=2) + "\n")

    settings = _ccswitch_read_settings(home, strict=True)
    settings["currentProvider" + app.capitalize()] = provider
    _ccswitch_atomic_write(_ccswitch_settings_path(home),
                           json.dumps(settings, ensure_ascii=False, indent=2) + "\n")
    db_updated = _ccswitch_set_db_current(home, app, provider)
    label = "Claude" if app == "claude" else "Codex"
    result = {"switched": True, "app": app, "provider": provider, "name": name,
              "new_sessions_only": True, "backup_count": len([x for x in backups if x]),
              "message": "已切换到「%s」。新打开的 %s 会话会用它；正在运行的 Agent 不受影响，密钥只留在电脑上。" % (name, label)}
    if not db_updated:
        result["warning"] = "配置文件已切换，但 CC Switch 的数据库正被占用；电脑上的 CC Switch 可能还显示旧供应商（刷新即可）"
    return result


def ssh_info():
    import getpass
    import socket
    return {"ssh_user": getpass.getuser(), "hostname": socket.gethostname()}



def handle(request, state_dir=None):
    if not isinstance(request, dict) or request.get("v") != 1:
        raise BridgeError("Expected protocol version 1")
    op = request.get("op")
    if op == "hello":
        return {"version": VERSION, "protocol": 1, "python": "%d.%d" % sys.version_info[:2]}
    if op == "doctor":
        return doctor()
    if op == "account":
        return ssh_info()
    if op == "image":
        try: prune_uploads()
        except OSError: pass
        return image_request(request)
    if op == "fileCheck": return file_check(request)
    if op == "glance": return glance(request)
    if op == "fileInfo": return file_info(request)
    if op == "fileView": return view_request(request)
    if op == "dirList": return dir_list(request)
    if op in ("tmux", "tmuxRead", "tmuxSend", "tmuxInfo", "tmuxNew", "tmuxKill"):
        return tmux_request(request, state_dir or Path.home() / ".local/state/herdr-pocket")
    if op in TMUX_AGENT_OPS and isinstance(request.get("target"), str) and TMUX_PANE_ID.fullmatch(request["target"]):
        return tmux_agent_request(request, state_dir or Path.home() / ".local/state/herdr-pocket")
    if op == "bgOutput": return bg_output_request(request)
    if op in ("catalog", "history"):
        if request.get("remote") is not None:
            answer = remote_history_request(request)
            return unless_known(answer, request) if op == "history" else answer
        catalog = transcript_catalog()
        if op == "history": return unless_known(attach_kids(history_page(request, catalog), catalog, request), request)
        offset = request.get("offset", 0)
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0: raise BridgeError("Invalid catalog offset")
        query = request.get("query", "")
        if not isinstance(query, str) or len(query) > 200: raise BridgeError("Invalid search")
        if query: catalog = [x for x in catalog if query.lower() in (x["title"] + " " + x["cwd"] + " " + str(x["thread"])).lower()]
        thread = request.get("thread")
        if thread: catalog = [x for x in catalog if x["thread"] == thread]
        running = active_agent_threads()
        page = [dict(x, running=x["thread"] in running) for x in catalog[offset:offset+100]]
        return {"records": [public_record(x) for x in page], "total": len(catalog), "next": offset+100 if len(catalog)>offset+100 else None}
    if op in ("ccswitch", "providers"):
        # Read-only: CC Switch's Claude/Codex providers and model slots (never tokens/keys).
        return ccswitch_providers()
    if op == "ccswitchSwitch":
        # Validated app/provider only; fixed ~/.claude and ~/.codex paths; no shell.
        return ccswitch_switch(request)
    if op == "native":
        return native_sessions()
    if op == "sessions":
        # No Herdr on this computer: an empty list and a flag, so the app shows tmux only.
        try: found = sessions()
        except HerdrMissing: return with_ch_summary({"sessions": [], "herdr": False, "tmux": tmux_binary() is not None})
        result = {"herdr": True, "sessions": [{k: s.get(k) for k in ("name", "running", "default")} for s in found]}
        brief = server_brief() if any(s.get("default") and s.get("running") for s in found) else None
        if brief: result["server"] = brief
        return with_ch_summary(result)
    if op == "herdrHealth": return herdr_health()
    if op == "herdrStart": return herdr_start(request, state_dir or Path.home() / ".local/state/herdr-pocket")
    if op == "guardPlan": return guard_plan(request)
    if op == "guardSet": return guard_set(request, state_dir or Path.home() / ".local/state/herdr-pocket")
    if op in ("panes", "paneRead", "paneRun", "paneText", "paneKey"):
        prefix = select_session(request)
        if op == "panes": return {"panes": panes(prefix)}
        target = request.get("target")
        if not isinstance(target, str) or not re.fullmatch(r"w[A-Za-z0-9]+:p[A-Za-z0-9]+", target):
            raise BridgeError("Invalid pane target")
        live = call(prefix + ["pane", "get", target])
        pane = live.get("pane", live)
        if pane.get("pane_id") != target or not pane.get("terminal_id") or pane.get("agent") or identity(pane) != request.get("identity"):
            raise BridgeError("Pane changed or now contains an Agent; reload terminals")
        if op == "paneRead":
            # `revision`: the pane's revision the phone last read. Herdr bumps it when the pane changes, so
            # an unchanged pane answers {same: true} without the read (and its 400 lines over the network).
            revision = pane.get("revision")
            known = request.get("revision")
            if isinstance(revision, int) and isinstance(known, int) and not isinstance(known, bool) and known == revision:
                return {"same": True, "revision": revision}
            # ANSI: the phone paints the same colours for a Herdr pane as for a tmux one (SGR only,
            # exactly like tmux_capture; cursor moves and every other escape are removed).
            raw = call(prefix + ["pane", "read", target, "--source", "recent-unwrapped", "--lines", "400", "--format", "ansi"])["text"]
            text, screen = screen_pair(clean_ansi(raw))
            result = {"text": text, "ansi": screen}
            if isinstance(revision, int): result["revision"] = revision
            return result
        return mutate(request, prefix, pane, state_dir or Path.home() / ".local/state/herdr-pocket")
    if op in ("createInfo", "create"):
        try: prefix = select_session(request)
        except BridgeError as exc:
            # Nothing was created: the phone shows this in the sheet and lets the person try again.
            if op == "create":
                refused = BridgeError("没创建：" + str(exc))
                raise (refusal_as_resume(refused) if request.get("resume") is not None else refused) from exc
            raise
        if op == "createInfo": return create_info(prefix)
        return create_agent(request, prefix, state_dir or Path.home() / ".local/state/herdr-pocket")
    if op == "hidden": return hidden_records(request, state_dir or Path.home() / ".local/state/herdr-pocket")
    if op in ("closeInfo", "closePane"):
        prefix = select_session(request)
        if op == "closeInfo": return close_info(request, prefix)
        return close_pane(request, prefix, state_dir or Path.home() / ".local/state/herdr-pocket")
    if op == "chSummary": return ch_summary()
    if op == "chApprovals": return ch_approvals()
    if op == "chConsole": return ch_console_request(request)
    if op not in ("agents", "status", "read", "prompt", "key", "answer", "stageFile", "commands", "exitAgent", "link", "panelTour"):
        raise BridgeError("Unknown operation")
    if op == "status" and request.get("tmux") is True:
        # The background watcher: Herdr's agents (when a session is named and Herdr is there) and
        # every agent in a tmux pane, in one read-only poll.
        found = []
        if request.get("session"):
            try: found = herdr_status(select_session(request), state_dir or True)
            except HerdrMissing: found = []
        return with_ch_summary({"agents": found + tmux_status_rows(), "tmux": True})
    prefix = select_session(request)
    # The screen notes live in the state folder the request runs with (main passes the real one).
    screens = state_dir or True
    if op == "status": return with_ch_summary(with_panes({"agents": herdr_status(prefix, screens)}, request, prefix))
    if op == "agents":
        links = links_for(state_dir)
        try:
            if request.get("target") is not None: return with_ch_summary(follow_pane(request, prefix, links))
            return with_ch_summary(with_panes({"agents": agents(prefix, include_history=True, screens=screens, links=links)}, request, prefix))
        finally: links.save()
    if op == "link": return link_history(request, prefix, links_for(state_dir))
    found = agents(prefix, screens=screens)
    target = request.get("target")
    agent = next((a for a in found if a.get("pane_id") == target), None)
    if not agent or request.get("identity") != agent["identity"]:
        raise BridgeError("Agent changed or disappeared; reload the agent list")
    if op == "stageFile":
        return stage_file(request, prefix, agent)
    if op == "commands":
        return custom_commands(agent)
    if op == "panelTour":
        return herdr_panel(request, prefix, agent, state_dir or Path.home() / ".local/state/herdr-pocket")
    if op == "read":
        # `menu: true` (after a slash command) parses a picker even when Herdr does not call it blocked.
        screen = with_menu(read_screen(prefix, agent, 160), agent, request.get("menu") is True)
        screen["modes"] = screen_modes(screen.get("text", ""), agent.get("agent"))
        screen["bg"] = screen_bg(screen.get("text", ""))
        activity = screen_activity(screen.get("text", ""))
        if activity: screen["activity"] = activity
        # `ansi: true` (the 终端 tab and the confirm screen are open): add the colored screen. Menus
        # and modes keep parsing the plain read above: Herdr's colored read is the visible rows only.
        if request.get("ansi") is True:
            colored = colored_screen(prefix, agent, screen.get("text", ""))
            if colored is not None: screen["ansi"] = colored
        return screen
    return mutate(request, prefix, agent, state_dir or Path.home() / ".local/state/herdr-pocket")


def tmux_attach_main(argv):
    """`python3 <bridge> --tmux-attach <pane id> <identity> [--read-only]` on a PTY of the app's own
    (native shellOpen with `attach`): the live 实时 view of a tmux pane. Re-checks the pane against its
    live server exactly like every tmux op (tmux_target), then replaces this process with a tmux client
    attached to that pane's session (-r: read-only, which also leaves the window size alone). Nothing is
    typed or changed; detaching (closing the channel) leaves the session running."""
    os.umask(0o077)
    def refuse(text):
        sys.stdout.write("\r\n没连上：" + text + "\r\n"); sys.stdout.flush(); sys.exit(2)
    read_only = argv[2:] == ["--read-only"]
    if len(argv) not in (2, 3) or len(argv) == 3 and not read_only: refuse("参数不对")
    try: pane = tmux_target({"target": argv[0], "identity": argv[1]})
    except BridgeError as exc: refuse(str(exc))
    binary = tmux_binary()
    if not binary or not pane.get("_sid"): refuse("找不到这个 tmux 会话")
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    env.setdefault("TERM", "xterm-256color")
    args = [binary, "-u", *(["-S", pane["_sock"]] if pane["_sock"] else []), "attach-session", *(["-r"] if read_only else []), "-t", pane["_sid"]]
    try: os.execve(binary, args, env)
    except OSError as exc: refuse(str(exc)[:200])


def unless_known(page, request):
    """The newest history page with a stamp of its content; only the stamp when the phone already has
    exactly that (`known`). An open chat asks every few seconds and mostly nothing has changed."""
    if "before" in request: return page
    stamp = hashlib.sha256(json.dumps(page, sort_keys=True).encode()).hexdigest()[:24]
    if request.get("known") == stamp: return {"unchanged": True, "stamp": stamp}
    return dict(page, stamp=stamp)


# ─── Resident worker: `python3 <bridge> --serve` ─────────────────────────────
# Starting Python and compiling this file costs far more than most requests (~140 ms against a few),
# and a new SSH channel per request adds round trips. The app keeps one worker per SSH session on one
# exec channel instead. Every request still runs in a process of its own: the worker, which is
# single-threaded and holds no request state, forks a child that calls handle() exactly like main()
# and ends. So requests run side by side, share nothing, and a crash or hang stays in its child.
#
# Lines are ASCII, bodies are raw bytes of the stated length:
#   app → worker   P <n>            are you there?          Q <n> <len>   + the request JSON
#   worker → app   H 1              ready (once, first)     A <n>         got P or Q number n
#                  D <n> <len> <z>  + the response JSON, zlib-compressed when z is 1
# A request is acknowledged as soon as it has arrived whole. The worker never repeats one, and never
# answers one it did not run. End of input stops it (children finish what they do, as before), and so
# does SERVE_IDLE seconds without input: a phone that vanished leaves nothing running here.
SERVE_IDLE = 900
SERVE_CHILDREN = 12
SERVE_PACK = 1200


def serve_child(raw, out, state_dir):
    """In the forked child: one request, one JSON line on `out`, no way back into the worker's loop."""
    code = 1
    try:
        null = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2): os.dup2(null, fd)
        try: response = {"ok": True, "data": handle(json.loads(raw), state_dir)}
        except BaseException as exc: response = {"ok": False, "error": str(exc)[:2000]}
        data = json.dumps(response, ensure_ascii=False).encode("utf-8", "surrogatepass") + b"\n"
        view = memoryview(data)
        while view: view = view[os.write(out, view):]
        code = 0
    except BaseException: pass
    finally: os._exit(code)


def serve_warm():
    """Load what requests import or compile on first use, so no child does it again."""
    import concurrent.futures.thread, fcntl, getpass, platform, zlib  # noqa: F401,E401
    for step in (guard_module, remote_program):
        try: step()
        except Exception: pass
    import gc
    gc.collect(); gc.freeze()   # keeps the shared pages shared after fork


def serve_main(source=0, sink=1, idle=SERVE_IDLE):
    import select
    import zlib
    os.umask(0o077)
    state_dir = Path.home() / ".local/state/herdr-pocket"
    serve_warm()
    def send(head, body=b""):
        view = memoryview(head.encode("ascii") + b"\n" + body)
        while view: view = view[os.write(sink, view):]
    def answer(number, body):
        packed = zlib.compress(body, 5) if len(body) > SERVE_PACK else body
        small = len(packed) < len(body)
        send("D %d %d %d" % (number, len(packed) if small else len(body), 1 if small else 0), packed if small else body)
    def refuse(number, text): answer(number, json.dumps({"ok": False, "error": text}, ensure_ascii=False).encode())
    buffered, body_of, waiting, running = bytearray(), None, [], {}   # running: pipe → [number, pid, bytes]
    def start(number, raw):
        inward, outward = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(inward)
            for fd in running: os.close(fd)
            serve_child(raw, outward, state_dir)
        os.close(outward)
        running[inward] = [number, pid, bytearray()]
    send("H 1")
    last = time.monotonic()
    while True:
        while waiting and len(running) < SERVE_CHILDREN:
            number, raw = waiting.pop(0)
            try: start(number, raw)
            except OSError as exc: refuse(number, "电脑开不了新进程：" + str(exc)[:200])
        left = idle - (time.monotonic() - last)
        if left <= 0 and not running: return
        ready, _, _ = select.select([source, *running], [], [], max(0.05, min(left, 30)) if not running else 30)
        for fd in ready:
            if fd == source: continue
            number, pid, collected = running[fd]
            chunk = os.read(fd, 1 << 18)
            collected += chunk
            # One line is the whole answer (JSON escapes line breaks); end of file without it is a crash.
            if chunk and not chunk.endswith(b"\n"): continue
            del running[fd]; os.close(fd)
            try: os.waitpid(pid, 0)
            except OSError: pass
            if chunk: answer(number, bytes(collected[:-1]))
            else: refuse(number, "这次请求在电脑上中途退出了，结果未知。先刷新看看，别直接重发。")
        if source not in ready: continue
        chunk = os.read(source, 1 << 16)
        if not chunk: return
        last = time.monotonic(); buffered += chunk
        while True:
            if body_of:
                number, size = body_of
                if len(buffered) < size: break
                raw = bytes(buffered[:size]); del buffered[:size]; body_of = None
                send("A %d" % number); waiting.append((number, raw))
                continue
            end = buffered.find(b"\n")
            if end < 0:
                if len(buffered) > 200: return   # not this protocol
                break
            words = bytes(buffered[:end]).split(); del buffered[:end + 1]
            try: kind, numbers = words[0], [int(w) for w in words[1:]]
            except (IndexError, ValueError): return
            if kind == b"P" and len(numbers) == 1: send("A %d" % numbers[0])
            elif kind == b"Q" and len(numbers) == 2 and 0 < numbers[1] <= LIMIT: body_of = numbers
            else: return


def main():
    if sys.argv[1:2] == ["--tmux-attach"]: return tmux_attach_main(sys.argv[2:])
    # The app maps this stderr line to "Python 太旧" (ConnectErrors.kt); keep the wording.
    if sys.version_info < (3, 9):
        sys.exit("Herdr Pocket needs Python 3.9 or newer; this is %d.%d" % sys.version_info[:2])
    if sys.argv[1:] == ["--serve"]:
        try: return serve_main()
        except (BrokenPipeError, ConnectionResetError, KeyboardInterrupt): os._exit(0)
    os.umask(0o077)
    try:
        raw = sys.stdin.buffer.readline(LIMIT + 1)
        if len(raw) > LIMIT:
            raise BridgeError("Request too large")
        response = {"ok": True, "data": handle(json.loads(raw), Path.home() / ".local/state/herdr-pocket")}
    except Exception as exc:
        response = {"ok": False, "error": str(exc)[:2000]}
    print(json.dumps(response, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
