"""What the sidebar does, apart from how it draws: shared by the GTK 4 sidebar (sidebar4.py) and
the GTK 3 one it falls back to (sidebar.py).

Nothing here imports GTK, so either toolkit can load it (a process can only hold one GTK).
`SidebarLogic` is mixed into both windows; it talks to the daemon, polls usage, releases and
other sources, and builds the menus as plain (label, action) lists that each toolkit turns into
its own kind of menu. The window supplies the drawing: `render()`, `_draw_sources()`,
`_render_usage(rows)`, `_offer_update(v)`, `_hide_update()`, `_error(msg)` and the dialogs.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from gi.repository import GLib

from sidelit import agents, config, gnome, launch, notes, sources, tray, version as local_version
from sidelit.procs import load_json, login_shell
from sidelit.tabstate import Attention, note

# The plans' usage limits, a file per agent that has them (agents.py: usage_file): Claude
# Code's as it measures them after each turn, written by Sidelit's plugin from inside it
# (plugin/hooks/usage.js); one the daemon asks the agent for (Codex's). The last ones seen are
# kept for after a login.
USAGE_FILE = config.RUNTIME_DIR / "usage.json"
USAGE_CACHE = config.CONFIG_DIR / "usage-cache.json"
USAGE_EVERY_S = 15
USAGE_NAMES = {"five_hour": "Session", "seven_day": "Week", "spend_limit": "Spend limit"}
USAGE_OLD_S = 900  # a limit read longer ago than this (a model's, from Claude Code's /usage) says when
# Where releases are published (GitHub releases, see .github/workflows/ci.yml). The version file says what the latest
# one is, so an update is only ever offered when there is one.
RELEASES_URL = "https://github.com/kulaxa/sidelit/releases/latest/download"
LATEST_VERSION_URL = RELEASES_URL + "/sidelit_latest_version.txt"
LATEST_DEB = "sidelit_latest_all.deb"
LATEST_ARCH = "sidelit-latest-any.pkg.tar.zst"
UPDATE_ACTION = "Check for updates"  # the settings' button for it, which says how the check went
UPDATE_SAID_S = 8                    # for this long

# Claude's state -> tab style class (the note on the model line: tabstate.py)
# "checking": the turn is over and a model is deciding whether Claude needs you; "external": it
# does not, Claude only waits on something (CI, a deploy) and the tab says what (turncheck.py)
STATE_CLASS = {"busy": "working", "checking": "working", "shell": "shell", "external": "shell",
               "waiting": "waiting", "done": "idle"}
# an other-source item's state (sources.py) -> the same stripe colours as a session tab
SOURCE_STATE_CLASS = {"working": "working", "waiting": "waiting", "idle": "idle", "done": "idle", "failed": "failed"}
SOURCE_STATE_NOTE = {"working": "working", "waiting": "waiting for you", "done": "done", "failed": "failed"}
STATE_CLASSES = sorted(set(STATE_CLASS.values()) | set(SOURCE_STATE_CLASS.values()))
# a subagent's block takes its model family's colour (class cw-m-<family>); another model, or one
# not known yet, keeps the plain block. Opus is the orange of a session at work.
MODEL_COLORS = {"opus": (255, 159, 10), "sonnet": (100, 210, 255), "haiku": (48, 209, 88), "fable": (191, 90, 242)}
GROUP_BLOCKS = 4  # past this many subagents on one model, their group is one block and the number
UNKNOWN_MODEL = "Model not known yet"

# Sidelit's mark, at the top of the sidebar: a panel lit from its side (in the orange of a
# session at work), its light falling on the list beside it
LOGO_SVG = b"""<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 48 48">
 <defs>
  <linearGradient id="lit" x1="0" y1="0" x2="0" y2="1">
   <stop offset="0" stop-color="#ffd60a"/>
   <stop offset="1" stop-color="#ff9f0a"/>
  </linearGradient>
  <linearGradient id="spill" x1="0" y1="0" x2="1" y2="0">
   <stop offset="0" stop-color="#ffb340" stop-opacity="0.45"/>
   <stop offset="1" stop-color="#ffb340" stop-opacity="0"/>
  </linearGradient>
 </defs>
 <rect x="2" y="2" width="44" height="44" rx="11" fill="#2c2c30" stroke="#ffffff" stroke-opacity="0.18" stroke-width="1.5"/>
 <rect x="15" y="9" width="24" height="30" rx="4" fill="url(#spill)"/>
 <rect x="9" y="9" width="6" height="30" rx="3" fill="url(#lit)"/>
 <rect x="20" y="14" width="16" height="4" rx="2" fill="#ffffff" fill-opacity="0.85"/>
 <rect x="20" y="22" width="12" height="4" rx="2" fill="#ffffff" fill-opacity="0.5"/>
 <rect x="20" y="30" width="14" height="4" rx="2" fill="#ffffff" fill-opacity="0.3"/>
</svg>"""

def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


# ---- usage limits (what Claude Code measured, through Sidelit's plugin) ------------------------
def usage_rows(data, now: datetime | None = None) -> list[tuple[str, float, str | None, str | None]]:
    """(label, percent used, when it resets) for each window in what the plugin wrote: the
    session's five hours, the week, a gateway's spend limit. A window whose reset has passed is
    left out (Claude Code drops it too); nothing known, no rows."""
    now = now or datetime.now(timezone.utc)
    rows = []
    limits = data.get("limits") if isinstance(data, dict) else None
    for limit in limits if isinstance(limits, list) else []:
        if not isinstance(limit, dict) or not isinstance(limit.get("percentUsed"), (int, float)):
            continue
        kind, resets = str(limit.get("kind") or ""), limit.get("resetsAt")
        moment = _parse_stamp(resets)
        if moment is not None and moment <= now:
            continue
        caption = limit.get("label") or USAGE_NAMES.get(kind) or kind.replace("_", " ").capitalize() or "Limit"
        at, read = limit.get("at"), None
        if isinstance(at, (int, float)) and now.timestamp() - at / 1000 > USAGE_OLD_S:
            read = f"{datetime.fromtimestamp(at / 1000):%H:%M}"
        rows.append((caption, float(limit["percentUsed"]), resets if moment is not None else None, read))
    order = list(USAGE_NAMES.values())
    return sorted(rows, key=lambda r: order.index(r[0]) if r[0] in order else len(order))


def reset_line(resets: str | None, read: str | None) -> str:
    """The line under a limit's bar: when it was read, if long ago, and when it resets."""
    left = countdown(resets)
    return " · ".join(filter(None, (f"as of {read}" if read else "", f"resets in {left}" if left else "")))


def usage_sources() -> list[tuple[str, Path, Path]]:
    """(agent's name to show, the file its limits are in, the copy kept of the last ones) for
    every agent that has usage limits."""
    out = []
    for agent in agents.every():
        if agent.usage_file is None:
            continue
        if agent.name == "claude":
            out.append((agent.label, USAGE_FILE, USAGE_CACHE))
        else:
            out.append((agent.label, agent.usage_file, config.CONFIG_DIR / f"usage-cache-{agent.name}.json"))
    return out


def usage_level(percent: float) -> str | None:
    """A limit running out: its bar and number turn orange at 70%, red at 90%."""
    return "high" if percent >= 90 else "warn" if percent >= 70 else None


def _parse_stamp(stamp):
    if not stamp or not isinstance(stamp, str):
        return None
    try:  # (a "Z" for UTC is new to Python 3.11)
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return None


def countdown(stamp) -> str | None:
    moment = _parse_stamp(stamp)
    if not moment:
        return None
    seconds = int((moment - datetime.now(timezone.utc)).total_seconds())
    if seconds <= 0:
        return "any moment"
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    if days:
        return "%dd %dh" % (days, hours)
    if hours:
        return "%dh %dm" % (hours, minutes)
    if minutes:
        return "%dm %ds" % (minutes, seconds)
    return "%ds" % seconds


def version_tuple(text: str | None):
    """'0.2.0' -> (0, 2, 0), or None for anything that is not a version."""
    if not text or not re.fullmatch(r"\d+(\.\d+)*", text.strip()):
        return None
    return tuple(int(part) for part in text.strip().split("."))


# Where the sidebar goes, picked in the settings: (config key, what its card says, [(value, what
# its segment says)]). The screens are offered only where there is more than one.
PLACE_ROWS = [("side", "Side", [("left", "Left"), ("right", "Right")]),
              ("monitor", "Screen", [("leftmost", "Leftmost"), ("rightmost", "Rightmost")])]
MOVING = "Moving the sidebar…"  # (the footer, from a pick until the sidebar is there)


def dock_side(cfg: dict) -> str:
    """The screen edge the sidebar docks at: the left one unless config.json says right."""
    return "right" if cfg.get("side") == "right" else "left"


def place_choices(cfg: dict, screens: int) -> list:
    """The settings' rows for where the sidebar goes: (key, title, now, [(value, label)]). `now`
    is what config.json says; a monitor it names otherwise ("largest", a model) matches no
    segment, and the row says it."""
    now = {"side": dock_side(cfg), "monitor": str(cfg.get("monitor", "leftmost"))}
    return [(key, title, now[key], options) for key, title, options in PLACE_ROWS[:2 if screens > 1 else 1]]


# The full layout and the compact one do not leave exactly the same room (the usage card's
# padding differs, and a theme's bars may): going back to full wants this much to spare, or at
# the edge each layout finds the other fits and the sidebar swings many times a second.
FIT_SPARE_PX = 32


def compact_wanted(need: int, room: int, compact: bool) -> bool:
    """Compact when the cards and the usage, drawn in full, `need` more than the `room` they
    share; back to full only when they fit with FIT_SPARE_PX to spare."""
    return need > room - (FIT_SPARE_PX if compact else 0)


def update_line(state: str, ours: str = "", latest: str = "") -> tuple[str, str]:
    """What 'Check for updates' says, and its icon ("": a spinner), as it asks and when it knows:
    idle | checking | latest | newer (it updates to `latest`) | failed."""
    return {"checking": ("Checking for updates…", ""),
            "latest": (f"Up to date · {ours}", "object-select-symbolic"),
            "newer": (f"Updating to {latest}…", "software-update-available-symbolic"),
            "failed": ("Could not check · try again", "dialog-warning-symbolic"),
            }.get(state, (UPDATE_ACTION, "software-update-available-symbolic"))


def checkout_root() -> str | None:
    """The git checkout this package runs from, if it is one (install.sh symlinks a clone)."""
    root = Path(__file__).resolve().parent.parent
    return str(root) if (root / ".git").exists() and (root / "bin" / "sidelit").exists() else None


def package_tool() -> str:
    """How this machine installs a package: "pacman" on Arch, else "apt"."""
    return "pacman" if shutil.which("pacman") and not shutil.which("apt") else "apt"


def update_command() -> str:
    """Command that updates this install, in a terminal of its own so git, apt or pacman can talk
    to you (they ask for the sudo password there). A checkout is pulled, by the one-line install's
    own way (get.sh, which also follows a repository that began its history anew), a package
    install gets the latest .deb (or Arch package); both restart the services afterwards."""
    shell = login_shell()
    root = checkout_root()
    if root:
        inner = (f'bash {shlex.quote(root + "/get.sh")} pull {shlex.quote(root)}'
                 f' && {shlex.quote(root + "/bin/sidelit")} restart'
                 f' && echo && echo "Updated to $(cat {shlex.quote(root + "/VERSION")}); restarted."')
    else:
        pkg, install = ((LATEST_ARCH, "sudo pacman -U") if package_tool() == "pacman"
                        else (LATEST_DEB, "sudo apt install"))
        inner = (f'cd "$(mktemp -d)" && curl -fLO {RELEASES_URL}/{pkg} && {install} ./{pkg}'
                 f' && sidelit restart && echo && echo "Updated; restarted."')
    return f"{shell} -i -c '{inner}; exec {shell} -i'"


def ago(t: float | None) -> str:
    if not t:
        return ""
    s = max(0, datetime.now().timestamp() - float(t))
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{int(s // 60)} min ago"
    if s < 86400:
        return f"{int(s // 3600)} h ago"
    days = int(s // 86400)
    return "yesterday" if days == 1 else f"{days} days ago"


def home_path(path: str | None) -> str:
    home = str(Path.home())
    return ("~" + path[len(home):] if path and path.startswith(home) else path) or ""


def template_summary(tpl: dict) -> str:
    """What a template opens, in a line: "Claude Code · terminal · chrome, 3 tabs"."""
    parts = []
    names = {a.name for a in agents.every()}
    for step in tpl.get("steps") or []:
        kind = step.get("type", "app")
        if kind in names:
            parts.append(agents.get(kind).label)
        elif kind == "terminal":
            parts.append("terminal")
        elif kind == "browser":
            n = len(step.get("urls") or [])
            parts.append(f"browser, {n} tab{'s' if n != 1 else ''}" if n else "browser")
        elif kind == "webapp" and step.get("url"):
            parts.append(str(step["url"]).split("//", 1)[-1].split("/", 1)[0])
        elif step.get("exec"):
            parts.append(Path(str(step["exec"]).split()[0].strip("{}")).name)
        elif step.get("app"):
            parts.append(app_name(step["app"]))
    return " · ".join(parts) or "nothing"


def day_label(t: float, today=None) -> str:
    """'Today', 'Yesterday', the weekday within a week, else 'Mon 22 Sep'."""
    day = datetime.fromtimestamp(float(t)).date()
    days = ((today or datetime.now().date()) - day).days
    if days <= 0:
        return "Today"
    if days == 1:
        return "Yesterday"
    return day.strftime("%A") if days < 7 else day.strftime("%a %-d %b")


def history_lines(h: dict) -> tuple[str, str, str, str]:
    """A closed workspace in the history list: (title, the line under it, the search text, the
    tooltip). Under the title: when, which folder, and what else was open ("Claude 'title'"
    only says the title again)."""
    title = h.get("title") or "Workspace"
    what = ", ".join(h.get("what") or [])
    sessions = tuple(f"{a.short} " for a in agents.every())  # ("Claude 'Fix tests'": the title again)
    others = [w for w in h.get("what") or [] if w != title and not (w.startswith(sessions) and title in w)]
    folder = os.path.basename((h.get("cwd") or "").rstrip("/")) if h.get("cwd") != str(Path.home()) else "~"
    closed = h.get("closed") or 0
    sub = " · ".join(filter(None, (datetime.fromtimestamp(closed).strftime("%H:%M") if closed else "",
                                   folder, ", ".join(others))))
    needle = " ".join([title, what, h.get("cwd") or ""]).lower()
    tooltip = "\n".join([home_path(h.get("cwd")), ago(closed)] + (h.get("what") or [])).strip()
    return title, sub, needle, tooltip


def matches(needle: str, query: str) -> bool:
    """Every word of the search is somewhere in the entry."""
    return all(w in needle for w in query.lower().split())


def item_sub(item: dict) -> str:
    """The line under an other source's item: its state and what it says."""
    return " · ".join(filter(None, (SOURCE_STATE_NOTE.get(item["state"]), item.get("detail")))) or " "


def bound_items(tabs: list[dict]) -> set[tuple]:
    """(source key, item id) of every item that has a workspace of its own."""
    return {(t["item"]["source"], t["item"]["id"]) for t in tabs if t.get("item")}


def group_items(src: dict, bound: set) -> list[dict]:
    """What a source's group lists: its items, but not those on a workspace of their own (their
    tab shows them)."""
    return [it for it in src["items"] if (src["key"], it["id"]) not in bound]


def box_info(c: dict) -> dict:
    """What a session's box shows: its agent's mark (for Claude Code the glyph it puts in its
    terminal's title, working or not: agents.py), its title ("New session" until the session has
    a name), the model and a note, its subagents at work by model (subagent_groups), and whether
    it calls you (the daemon decides: tabstate.Attention)."""
    state = c.get("state") or "done"
    cls = STATE_CLASS.get(state, "idle")
    agent = agents.get(c.get("agent"))
    n = int(c.get("agents") or 0)
    return {"key": c.get("key") or c.get("session") or "", "session_id": c.get("session"), "agent": agent.name,
            "title": c.get("title") or "New session", "glyph": agent.mark(cls == "working"),
            "sub": " · ".join(filter(None, (c.get("model"), note(c)))) or " ", "state": state, "cls": cls,
            "agents": n, "subagents": subagent_groups(c.get("models") or [], n),
            "calls": bool(c.get("calls")), "cwd": c.get("cwd") or "", "window": c.get("window")}


def subagent_groups(models: list, n: int) -> tuple:
    """The subagents at work by model, most first: ((model, family, how many), ...). Those whose
    model is not known (yet) come last; family is "other" for a model without a colour of its own."""
    models = (list(models) + [None] * n)[:n]
    counts: dict = {}
    for m in models:
        counts[m or None] = counts.get(m or None, 0) + 1
    order = sorted(counts, key=lambda m: (m is None, -counts[m], m or ""))
    return tuple((m or UNKNOWN_MODEL, model_family(m), counts[m]) for m in order)


def model_family(model: str | None) -> str:
    """'Haiku 5.5' -> 'haiku': the family a model's block is coloured by ("other": none)."""
    family = (model or "").split(" ")[0].lower()
    return family if family in MODEL_COLORS else "other"


def model_css() -> str:
    """The colour of each family's blocks, in a box and in its tooltip; "other" stays grey even in
    a box at work, where a plain block is orange. The sidebars load it over the theme's CSS, whose
    `.cw-box.working .cw-dot` would paint them all one colour."""
    sel = ".cw-box .cw-dots .cw-dot.cw-m-{0}, .cw-tip .cw-tip-row.cw-dot.cw-m-{0}"
    rules = [sel.format(family) + f" {{ background-color: rgb({r},{g},{b}); box-shadow: 0 0 4px rgba({r},{g},{b},0.5); }}"
             for family, (r, g, b) in MODEL_COLORS.items()]
    rules.append(sel.format("other") + " { background-color: rgba(235,235,245,0.55); box-shadow: none; }")
    return "\n".join(rules) + "\n"


def group_blocks(count: int) -> tuple[int, str]:
    """How a group of `count` subagents on one model is drawn: (blocks, the number after them)."""
    return (count, "") if count <= GROUP_BLOCKS else (1, str(count))


def folder_name(path: str | None) -> str:
    """A directory by its last part, ~ for home."""
    if not path:
        return ""
    return "~" if path.rstrip("/") == str(Path.home()) else os.path.basename(path.rstrip("/")) or path


def app_name(app: str | None) -> str:
    """An app id as a short name: "google-chrome" -> "chrome", "org.gnome.Nautilus" -> "nautilus"."""
    return (app or "?").rsplit(".", 1)[-1].replace("google-", "").lower()


def window_label(title: str | None, app: str | None) -> str:
    """A window's title without the app's name it ends with ("CI - Google Chrome" -> "CI")."""
    title = (title or "").strip()
    short = re.sub(r"[^a-z0-9]", "", app_name(app))
    for sep in (" - ", " — ", " – "):
        head, found, tail = title.rpartition(sep)
        if found and head and short and short in re.sub(r"[^a-z0-9]", "", tail.lower()):
            return head.strip()
    return title


UNREAD = re.compile(r"^\((\d+)\)\s*")  # "(264) Discord | #general": what an app's title says is unread


_APPS: dict[str, tuple] = {}  # app id -> (its icon, its name), from its desktop entry


def app_entry(app: str) -> tuple:
    """An app's icon (a Gio.Icon) and name from its desktop entry, found the way a restore
    finds it (launch.desktop_app); (None, "") for an app with none, or without GIO."""
    if app not in _APPS:
        try:
            info = launch.desktop_app(app)
        except ImportError:
            info = None
        _APPS[app] = (info.get_icon(), info.get_display_name() or "") if info is not None else (None, "")
    return _APPS[app]


# ---- a template's steps, as the editor shows them -------------------------------------------
# A step is what config.DEFAULT_TEMPLATES says; the editor sees it as a kind and one setting:
# an agent's session (nothing to set), a terminal (a command, or none), a browser window (its
# addresses), a web app (its address), an app by its desktop entry (picked from installed_apps),
# a command line.
def step_kinds() -> list[tuple[str, str]]:
    """What the editor's "Add" offers, (kind, label); an installed app is picked by name."""
    return [(a.name, a.label) for a in agents.every()] + [
        ("terminal", "Terminal"), ("browser", "Browser window"), ("webapp", "Web app"), ("exec", "Command")]


def step_kind(step: dict) -> str:
    """A step's kind: its type, an app step "app" (by desktop entry) or "exec" (a command line)."""
    kind = str(step.get("type") or "app")
    if kind == "app":
        return "exec" if step.get("exec") and not step.get("app") else "app"
    return kind


def step_title(step: dict) -> str:
    """What heads a step's card: the kind's label, an app's name."""
    kind = step_kind(step)
    if kind == "app":
        return app_entry(str(step.get("app") or ""))[1] or str(step.get("app") or "app")
    return dict(step_kinds()).get(kind, kind)


SETTING_HINTS = {"command": "command to run (none: a shell)", "urls": "one address a line (none: an empty window)",
                 "url": "https://…", "exec": "command line; {cwd} is the folder"}


def step_setting(step: dict) -> tuple[str, str]:
    """(what, value) for a step's one setting, `what` a key of SETTING_HINTS: a terminal's
    command, a browser's addresses one a line, a web app's address, a command line; ("", "")
    for a step with none (an agent's session, an app)."""
    kind = step_kind(step)
    if kind == "terminal":
        return "command", str(step.get("command") or "")
    if kind == "browser":
        return "urls", "\n".join(str(u) for u in step.get("urls") or [])
    if kind == "webapp":
        return "url", str(step.get("url") or "")
    if kind == "exec":
        return "exec", str(step.get("exec") or "")
    return "", ""


def make_step(kind: str, value: str = "", app: str = "") -> dict:
    """A step of that kind with its setting as typed (the daemon tidies and checks it,
    config.clean_template); `app` is the desktop entry's id for an "app" step."""
    value = value.strip()
    if kind == "terminal":
        return {"type": "terminal", **({"command": value} if value else {})}
    if kind == "browser":
        return {"type": "browser", "urls": [u.strip() for u in value.splitlines() if u.strip()]}
    if kind == "webapp":
        return {"type": "webapp", "url": value}
    if kind == "exec":
        return {"type": "app", "exec": value}
    if kind == "app":
        return {"type": "app", "app": app}
    return {"type": kind}


def installed_apps() -> list[tuple[str, str, object]]:
    """The apps a template can open, (desktop entry id, name, icon): the installed ones that
    show in menus, by name. [] without GIO."""
    try:
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio
    except (ImportError, ValueError):
        return []
    found = []
    for info in Gio.AppInfo.get_all():
        try:
            app = str(info.get_id() or "")
            if not info.should_show() or not app.endswith(".desktop"):
                continue
            found.append((app[:-len(".desktop")], info.get_display_name() or app, info.get_icon()))
        except Exception:  # (a broken desktop entry)
            continue
    return sorted(found, key=lambda a: a[1].lower())


def app_info(w: dict, missing: bool = False) -> dict:
    """What an app's icon shows: its window's tabs (a browser's, as its extension reports them),
    what its title says is unread ("(3) …", as Discord, Slack and many web apps put it), the
    title on hover, and whether it is only missing (a closed workspace's, or one that crashed:
    it comes back)."""
    name = app_name(w.get("app"))
    title = "" if missing else w.get("title") or ""
    unread = UNREAD.match(title)
    title = w.get("what") if missing else window_label(title[unread.end():] if unread else title, w.get("app"))
    tabs = int(w.get("tabs") or 0)
    return {"key": w.get("id") or w.get("slot") or name, "window": None if missing else w.get("id"),
            "app": w.get("app") or "", "name": name, "title": title or name, "missing": missing,
            "tabs": tabs, "unread": int(unread.group(1)) if unread else 0}


def tab_info(tab: dict, item: dict | None = None) -> dict:
    """Everything a tab shows, from what the daemon sent for it; a workspace opened for an other
    source's item is drawn from that `item` while its source still lists it. Every other
    workspace is a card: a box per Claude (`boxes`), then an icon per other window (`apps`). An
    open workspace is headed (`head`) by its name, else "Workspace N"; a closed one only when it
    has no Claude, else its first Claude's title says what it was about (`title` either way). A
    line under the header only when there is nothing else to say (`sub`: empty, closed); an open
    one with no Claude has its icons there instead (`apps_below`), so it is as tall as an empty
    one. Its folder (`path`) heads its menu; a closed one says on hover how to reopen it (`tip`).
    With notes, its foot shows their title and what is next in them (`notes_title`, `notes`,
    notes.summary)."""
    claudes = tab.get("claudes") or []
    c = claudes[0] if claudes else None
    closed = tab.get("space") is None
    boxes, apps, tip = [], [], ""
    if item:
        title, state, sub, cwd = item["title"], item["state"], item_sub(item), None
        cls = SOURCE_STATE_CLASS.get(state, "idle")
    else:
        boxes = [box_info(b) for b in claudes]
        hosts = {b.get("window") for b in claudes}  # (a Claude's terminal is its box)
        apps = [app_info(w) for w in tab.get("windows") or [] if not (w.get("id") and w["id"] in hosts)]
        apps += [app_info(m, missing=True) for m in tab.get("missing") or []]
        named = next((b["title"] for b in boxes if b["title"] != "New session"), "") or tab.get("last_title")
        title = tab.get("name") or (f"Workspace {tab['space']}" if not closed else named or "Workspace")
        state, cls = "other", None
        sub = "" if boxes or apps else "empty"
        cwd = tab.get("cwd") or (c or {}).get("cwd")
        tip = "Closed: click to reopen it" if closed else ""
    notes_title, notes_line, notes_tip = notes.summary(tab.get("notes") or "") if not item else ("", "", "")
    if closed:  # the title stays the title; the line under it says so
        n = len(tab.get("missing") or [])
        sub = " · ".join(filter(None, ("closed", f"{n} window{'s' if n != 1 else ''} to reopen" if n else None)))
    return {"title": title, "sub": sub, "state": state, "cls": cls, "has_claude": bool(c or item),
            "item": bool(item), "session_id": (c or {}).get("session") if len(claudes) == 1 else None,
            "path": home_path(cwd), "closed": closed, "boxes": boxes, "apps": apps, "tip": tip,
            "head": not item and (not closed or bool(tab.get("name")) or not boxes),
            "notes": notes_line, "notes_title": notes_title, "notes_tip": notes_tip,
            "notes_mark": notes_mark(tab.get("notes") or ""),
            "apps_below": not item and not closed and not boxes}


def notes_mark(text: str) -> str:
    """The mark before a card's notes line: to-dos open, all done, or notes without to-dos."""
    left, done = notes.todos(text)
    return "☐" if left else "☑" if done else "✎"


def tab_classes(tab: dict, info: dict, attention: bool) -> list[tuple[str, bool]]:
    """Every style class a tab can carry, and whether it carries it now. A workspace's card is
    "card": each box in it carries its own state; an item's tab is "claude", striped by the
    item's state."""
    return [("active", bool(tab.get("active"))), ("attention", attention),
            ("claude", info["item"]), ("card", not info["item"]),
            ("missing", info["closed"]), *((c, c == info["cls"]) for c in STATE_CLASSES)]


def box_classes(box: dict) -> list[tuple[str, bool]]:
    """Every style class a Claude's box can carry, and whether it carries it now."""
    return [("attention", box["calls"]), *((c, c == box["cls"]) for c in STATE_CLASSES)]


def box_room() -> tuple[str, str]:
    """The text a Claude's box always has room for, whatever its own is: two title lines, each
    with every agent's mark (the tallest glyphs a title starts with), and the model line. So
    every box is as tall as the next, and so is every card with one Claude, a short title or not."""
    marks = "".join(dict.fromkeys(m for a in agents.every() for m in a.marks if m))
    line = f"{marks} x".strip()
    return f"{line}\n{line}", "x"


def tab_snapshot(rows) -> list[tuple]:
    """What a redraw depends on: an unchanged snapshot needs none."""
    return [(t["key"], t.get("space"), t.get("active"), i["title"], i["sub"], i["session_id"], att,
             i["has_claude"], i["path"], i["state"], i["cls"], t.get("shortcut"), i["tip"], i["head"], i["apps_below"],
             t.get("notes") or "",  # (the card's line, and what its notes window opens with)
             tuple((b["key"], b["title"], b["sub"], b["cls"], b["calls"], b["subagents"]) for b in i["boxes"]),
             tuple((a["key"], a["title"], a["missing"], a["tabs"], a["unread"]) for a in i["apps"]))
            for t, i, att in rows]


def short(text: str, n: int) -> str:
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def move_label(tab: dict) -> str:
    """A workspace in a "Move to" list: its number, then what tells it apart: its name, else
    its first Claude's title, else the apps on it ("4  Pricing", "2  Merge request 2687",
    "6  Chrome, Slack", "8  Empty")."""
    info = tab_info(tab)
    titles = [b["title"] for b in info["boxes"] if b["title"] != "New session"]
    apps = list(dict.fromkeys(a["name"][:1].upper() + a["name"][1:] for a in info["apps"] if not a["missing"]))
    what = tab.get("name") or (titles[0] if titles else "") or ", ".join(apps[:3]) \
        or ("New session" if info["boxes"] else "Empty")
    return f"{tab['space']}   {short(what, 40)}"


def close_question(tab: dict) -> str | None:
    """Closing a workspace with windows asks first; None closes straight away. The question
    hangs off the card, whose icons already say what closes, so it says no more."""
    return "Close workspace?" if tab.get("windows") else None


# A menu, for either toolkit: entries are (label, callback), (label, None) for a line that only
# informs, SEPARATOR, heading(label) to start a group under a small title, or (label, [entries])
# for a submenu.
SEPARATOR = ("", None, "separator")


def heading(text: str) -> tuple:
    return (text, None, "heading")


def is_heading(entry) -> bool:
    return len(entry) == 3 and entry[2] == "heading"


def quit_sidelit():
    """sidelit stop: the daemon and the sidebar (in a session of its own, as the sidebar goes)."""
    root = checkout_root()
    exe = (root + "/bin/sidelit") if root else (shutil.which("sidelit") or str(Path.home() / ".local/bin/sidelit"))
    subprocess.Popen([exe, "stop"], start_new_session=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class SidebarLogic:
    """The sidebar's behaviour, shared by both toolkits (see the module docstring)."""

    DRAG_THRESHOLD = 8

    def _init_logic(self):
        self.cfg = config.load()
        self.state: dict = {}
        self._snapshot = None
        self._attention = Attention()
        self._countdowns: list = []  # (label, reset stamp, when it was read)
        self._usage_at: dict = {}    # agent -> when the figures its bars show were measured
        self._usage_rows = None
        self._footer_until = 0.0
        self._restart_pending = False
        self._restore_hide_at = 0.0
        self._sources = sources.Poller()
        self._sources_shown = None
        self._sources_busy = False
        self._items: dict[tuple, dict] = {}  # (source key, item id) -> the item, as last fetched
        self._bound: set[tuple] = set()      # the items with a workspace of their own, as the group shows
        self._asked: set[tuple] = set()      # items whose workspace was asked for on their own
        self._hidden = config.HIDDEN_MARKER.exists()  # (hidden before this process: a restart)
        self._notes_open: list[dict] = []    # the notes windows open: {"ws", "space", "window"}
        self._notes_written: dict[str, str] = {}  # "ws id" or "s:<space>" -> what we last sent it
        self.tray = None

    def _start_timers(self):
        GLib.timeout_add_seconds(10, self._tick_countdowns)
        GLib.timeout_add_seconds(3, self._refresh_usage_once)
        GLib.timeout_add_seconds(USAGE_EVERY_S, self._refresh_usage)
        GLib.timeout_add_seconds(15, lambda: (self._check_update(), False)[1])
        GLib.timeout_add_seconds(3600, lambda: (self._check_update(), True)[1])
        GLib.timeout_add(1000, self._tick_footer)
        GLib.timeout_add_seconds(3, self._refresh_sources)
        self.tray = tray.Tray(LOGO_SVG, self.tray_menu, self.toggle_hidden, self.show_sidebar, self.hide_sidebar)
        self.tray.hidden = self._hidden
        self.tray.on_registered = lambda _on: self.hide_btn.set_tooltip_text(self.hide_tooltip())
        self.hide_btn.set_tooltip_text(self.hide_tooltip())

    # ---- daemon ------------------------------------------------------------------------
    def _on_connection(self, up: bool):
        if up:
            self._footer("", 0)
        else:
            self._footer("the daemon is not running — reconnecting… (sidelit status)", 3600)

    def _on_state(self, state: dict):
        self.state = state
        self.render()

    def send(self, method: str, _tries: int = 16, _then=None, _answer=None, **params):
        """A command to the daemon; errors come back as a dialog, `_then()` follows one that
        went through (`_answer(result)` with what it answered). While the daemon is being
        restarted (systemd brings it back within seconds) the command waits for it."""
        def done(result, error):
            if error == "the daemon is not running" and _tries > 1:
                GLib.timeout_add(500, lambda: self.send(method, _tries=_tries - 1, _then=_then, _answer=_answer,
                                                        **params) and False)
            elif error:
                self._error(f"{method}: {error}")
            else:
                if _then is not None:
                    _then()
                if _answer is not None:
                    _answer(result)
        self.daemon.request(method, done, **params)

    # ---- screens --------------------------------------------------------------------------
    def _screens_changed(self, reason: str, delay_s: float = 3):
        """Start over on the screen the config picks. Re-mapping a live layer surface onto a
        changing output hung GTK inside a compositor round-trip; a fresh process maps its
        sidebar through the ordinary startup path. Nothing is lost: the daemon has it all.

        On GNOME the extension places the window: it is only told the screen again, unless you
        asked for a restart (Restart sidebar, in the menu or the settings)."""
        if gnome.hosted() and reason not in ("menu", "settings"):
            if not self._restart_pending:
                self._restart_pending = True
                GLib.timeout_add_seconds(1, self._replace_on_gnome)
            return
        if self._restart_pending:
            return
        self._restart_pending = True
        print(f"sidebar: screens changed ({reason}); restarting in {delay_s:g} s", file=sys.stderr, flush=True)
        GLib.timeout_add(int(delay_s * 1000), self._restart_self)

    def _replace_on_gnome(self):
        self._restart_pending = False
        self._place_on_gnome()
        if self.footer.get_text() == MOVING:  # (it is there already: no restart takes the footer away)
            self._footer("", 0)
        return False

    def _tell_gnome(self, output: str):
        """Tell GNOME's extension the sidebar's screen (`output`, see gnome.place_sidebar) and
        side. An extension GNOME Shell loaded before the side could be picked docks it on the
        left: the footer says why, and what puts it right."""
        side = dock_side(self.cfg)
        if gnome.place_sidebar(output, side) == "left" and side == "right":
            self._footer("The sidebar moves to the right once you log out and back in: GNOME still runs "
                         "Sidelit's extension from before the update.", 60)

    def _restart_self(self):
        sys.stderr.flush()
        if gnome.hosted():  # GNOME Shell started this process and starts the next one
            os.kill(os.getpid(), signal.SIGTERM)
            return False
        os.execv(sys.executable, [sys.executable, "-m", "sidelit", "sidebar"])

    # ---- hidden ---------------------------------------------------------------------------
    @property
    def hidden(self) -> bool:
        return self._hidden

    def hide_sidebar(self):
        """Out of the way, its strip given back to the windows: the tray icon, or Sidelit in the
        app menu (sidelit start), brings it back. A restart keeps it hidden (HIDDEN_MARKER)."""
        if self._hidden:
            return
        self._hidden = True
        try:
            config.HIDDEN_MARKER.parent.mkdir(parents=True, exist_ok=True)
            config.HIDDEN_MARKER.touch()
        except OSError as exc:
            print(f"sidebar: hidden, but a restart will show it: {exc}", file=sys.stderr, flush=True)
        self._set_shown(False)
        self.tray.set_hidden(True)

    def show_sidebar(self, view: str | None = None):
        if view:
            self._show_view(view)
        if not self._hidden:
            return
        self._hidden = False
        config.HIDDEN_MARKER.unlink(missing_ok=True)
        self._set_shown(True)
        self.tray.set_hidden(False)

    def toggle_hidden(self):
        if self._hidden:
            self.show_sidebar()
        else:
            self.hide_sidebar()

    def hide_tooltip(self) -> str:
        where = "its icon in the panel" if self.tray is not None and self.tray.registered else "Sidelit in the app menu"
        return f"Hide the sidebar ({where} brings it back)"

    def tray_menu(self) -> list:
        """The tray icon's right-click menu: (label, action), None a line."""
        return [
            ("Show sidebar" if self._hidden else "Hide sidebar", self.toggle_hidden),
            ("Settings", lambda: self.show_sidebar("settings")),
            ("Put everything back", self.put_back),
            None,
            ("Restart sidebar", lambda: self._screens_changed("menu")),
            ("Quit Sidelit", quit_sidelit),
        ]

    # ---- footer -------------------------------------------------------------------------
    def _footer(self, text: str, seconds: float):
        self.footer.set_text(text)
        self.footer.set_visible(bool(text))
        self._footer_until = datetime.now().timestamp() + seconds if text else 0.0

    def _tick_footer(self):
        now = datetime.now().timestamp()
        if self.footer.get_visible() and now > self._footer_until:
            self.footer.set_visible(False)
        if self.restore_box.get_visible() and now > self._restore_hide_at:
            self.restore_box.set_visible(False)
        return True

    def _restore_texts(self, restore: dict) -> dict | None:
        """The restore banner: up from the moment a restore starts until it is done, then the
        result for a while. None: no banner."""
        total, back = restore.get("total") or 0, restore.get("back") or 0
        what = "Reopening windows that closed unexpectedly" if restore.get("reason") == "relaunch" \
            else "Restoring windows"
        if restore.get("running"):
            return {"running": True, "hide_at": float("inf"),
                    "title": f"{what} — {back} of {total} back" if restore.get("planned") else f"{what}…",
                    "sub": (restore.get("log") or ["getting ready"])[-1]}
        finished = restore.get("finished") or 0
        if finished and datetime.now().timestamp() - finished < 20:
            return {"running": False, "hide_at": finished + 20,
                    "title": f"{'Reopened' if restore.get('reason') == 'relaunch' else 'Restore finished'}"
                             f" — {back} of {total} windows back",
                    "sub": f"{total - back} could not be reopened (shown as missing on their tabs)"
                           if total > back else "everything is back"}
        return None

    # ---- updates ----------------------------------------------------------
    def _check_update(self, update: bool = False):
        """Is a newer release out? Offered under the usage bars if so; `update` (you asked):
        updated at once, and how the check went said (update_said)."""
        def say(state, latest=""):
            GLib.idle_add(lambda: (self.update_said(state, latest), False)[1])

        def worker():
            try:
                with urllib.request.urlopen(LATEST_VERSION_URL, timeout=15) as response:
                    latest = response.read(64).decode("utf-8", "replace").strip()
            except Exception as e:
                # (404: no release published where it can be fetched, as while the repository
                # is private: nothing to offer, and nothing worth saying every hour)
                if getattr(e, "code", None) != 404:
                    print("update check failed:", e, file=sys.stderr)
                if update:
                    say("failed")
                return
            ours, theirs = version_tuple(local_version()), version_tuple(latest)
            if ours and theirs and theirs > ours:
                GLib.idle_add(self._offer_update, latest)
                if update:
                    say("newer", latest)
                    GLib.idle_add(lambda: (self.on_update_clicked(), False)[1])
            else:  # up to date (again): drop an offer made earlier
                GLib.idle_add(lambda: (self._hide_update(), False)[1])
                if update:
                    say("latest")
        threading.Thread(target=worker, daemon=True).start()

    def update_now(self):
        """'Check for updates': asked now, and updated if there is one."""
        self.update_said("checking")
        self._check_update(update=True)

    def update_said(self, state: str, latest: str = ""):
        """How the check you asked for goes (update_line): on its button while the settings show,
        else in the footer. The answer stays UPDATE_SAID_S, then the button is itself again."""
        text, icon = update_line(state, local_version(), latest)
        self._update_said_n = getattr(self, "_update_said_n", 0) + 1
        self.settings.set_action(UPDATE_ACTION, text, icon)
        if self.views.get_visible_child_name() != "settings":
            self._footer(text, 15 if state == "checking" else UPDATE_SAID_S)
        if state != "checking":
            n = self._update_said_n
            GLib.timeout_add_seconds(UPDATE_SAID_S, lambda: (
                n == self._update_said_n and self.settings.set_action(UPDATE_ACTION, *update_line("idle")), False)[1])

    @staticmethod
    def update_tooltip() -> str:
        how = "pulls the checkout and restarts" if checkout_root() else \
            (f"downloads the package and runs sudo {package_tool()} (the password prompt happens there), "
             f"then restarts")
        return f"A newer Sidelit is out. Opens a terminal that {how}."

    def on_update_clicked(self, *_):
        active = next((t for t in self.state.get("tabs") or [] if t.get("active")), None)
        if active is not None:
            self.send("terminal", space=active["space"], cwd=str(Path.home()), command=update_command())

    # ---- usage ------------------------------------------------------------
    def _refresh_usage_once(self):
        self._refresh_usage()
        return False

    def _refresh_usage(self):
        """The bars, under each agent's name: from the figures last written for it (after the
        last turn of any of its sessions); until some are since a login, the last ones seen (its
        cache). Bars only for what is known."""
        groups = []
        for name, live, cache in usage_sources():
            data = load_json(live, None)  # (None too while it is half way through being written)
            if isinstance(data, dict) and data.get("limits"):
                if data.get("at") != self._usage_at.get(name):
                    self._usage_at[name] = data.get("at")
                    try:
                        save_json(cache, data)
                    except OSError:
                        pass
            else:
                data = load_json(cache, None)
            if live == USAGE_FILE and isinstance(data, dict):  # (Claude Code's: its models' weeks too)
                from sidelit import claude
                data = {**data, "limits": list(data.get("limits") or []) + claude.scoped_limits()}
            rows = usage_rows(data)
            if rows:
                groups.append((name, rows))
        if groups != self._usage_rows:
            self._usage_rows = groups
            self._render_usage(groups)
        return True

    def _tick_countdowns(self):
        for label, stamp, read in self._countdowns:
            text = reset_line(stamp, read)
            if text:
                label.set_text(text)
        return True

    # ---- other sources (sources.py) ----------------------------------------------------
    def _refresh_sources(self):
        """Every 3 s: fetch whatever source is due, off the main loop."""
        if self._sources_busy:
            return True
        self._sources_busy = True

        def worker():
            try:
                results = self._sources.poll()
            except Exception as e:  # noqa: BLE001 (a broken source must never take the sidebar down)
                print("sources failed:", e, file=sys.stderr)
                results = None
            GLib.idle_add(self._render_sources, results)
        threading.Thread(target=worker, daemon=True).start()
        return True

    def _render_sources(self, results):
        self._sources_busy = False
        if results is None or results == self._sources_shown:
            return False
        self._sources_shown = results
        self._items = {(src["key"], it["id"]): it for src in results for it in src["items"]}
        self.render()  # a tab opened for an item is drawn from it
        self._draw_sources()
        return False

    def _source_groups(self) -> list[tuple[dict, list[dict]]]:
        """The groups under the tabs: (source, the items it lists). A source whose items are tabs
        of their own lists nothing, and shows no group unless it has an error to say."""
        self._bound = bound_items(self.state.get("tabs") or [])
        groups = []
        for src in self._sources_shown or []:
            if src.get("workspaces") and not src["error"]:
                continue
            groups.append((src, [] if src.get("workspaces") else group_items(src, self._bound)))
        return groups

    def _open_wanted(self):
        """A "workspaces" source's items that are working or waiting get their workspace: made
        without showing it, so nothing takes your screen; its page opens when you go there."""
        if not self.state or not self.daemon.connected:
            return
        for source, item in sources.wanting_workspaces(self._sources_shown or [],
                                                       bound_items(self.state.get("tabs") or []), self._asked):
            key = (source, item["id"])
            self._asked.add(key)

            def done(result, error, key=key):
                if error:  # tried again with the next state
                    print(f"sources: no workspace for {key[0]} item {key[1]}: {error}", file=sys.stderr)
                    self._asked.discard(key)
            self.daemon.request("item_workspace", done, source=source, item=item["id"], title=item["title"],
                                url=item["url"], folder=item.get("folder"), auto=True)

    def _item_tab(self, source: str, item_id: str) -> dict | None:
        """The tab of the workspace opened for this item, if it has one."""
        return next((t for t in self.state.get("tabs") or []
                     if t.get("item") == {"source": source, "id": item_id}), None)

    def source_item_clicked(self, source: str, item: dict):
        """An item with a workspace of its own goes there (one just given it is still listed
        until the daemon says so); any other opens on this workspace."""
        tab = self._item_tab(source, item["id"])
        if tab is not None:
            self.on_tab_clicked(tab)
        elif item["url"]:
            self._open_url(item["url"])

    def source_item_menu(self, source: str, item: dict) -> list:
        return [("Open on its own workspace", lambda: self.send(
            "item_workspace", source=source, item=item["id"], title=item["title"], url=item["url"],
            folder=item.get("folder")))]

    @staticmethod
    def _open_url(url: str):
        """Open on the current workspace, the way `sidelit open` does."""
        if not url.startswith(("http://", "https://")):
            return
        pkg_parent = str(Path(__file__).resolve().parent.parent)
        env = {**os.environ, "PYTHONPATH": pkg_parent + os.pathsep + os.environ.get("PYTHONPATH", "")}
        env.pop("LD_PRELOAD", None)  # the GTK 4 sidebar's preload is its own business
        subprocess.Popen([sys.executable, "-m", "sidelit", "open", url], env=env,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)

    # ---- tabs ---------------------------------------------------------------
    def _tab_rows(self) -> list[tuple[dict, dict, bool]]:
        """(tab, what it shows, whether it wants you) for every tab the daemon sent, and the
        housekeeping a new state brings: source groups, wanted workspaces, the restore banner."""
        rows = []
        for tab in self.state.get("tabs") or []:
            bound = tab.get("item")
            info = tab_info(tab, self._items.get((bound["source"], bound["id"])) if bound else None)
            if info["item"]:  # an item starting to wait for you (tabstate.py)
                attention = self._attention.update(tab["key"], info["state"], bool(tab.get("active")), item=True)
            else:  # a Claude handing back to you: the daemon says which
                attention = any(b["calls"] for b in info["boxes"])
            rows.append((tab, info, attention))
        if self.tray is not None:  # (a hidden sidebar's icon says when sessions want you)
            self.tray.set_wanting(sum(1 for _tab, _info, attention in rows if attention))
        if bound_items(self.state.get("tabs") or []) != self._bound:
            self._draw_sources()  # an item got its own workspace, or lost it
        self._open_wanted()
        restore = self.state.get("restore") or {}
        self._show_restore(restore)
        if not restore.get("running") and self.state.get("disturbed"):
            self._footer(f"putting windows back ({self.state['disturbed']})…", 3)
        return rows

    @staticmethod
    def _where(tab: dict) -> dict:
        """How to name this tab's workspace to the daemon."""
        return {"ws": tab["ws"]} if tab.get("ws") else {"space": tab.get("space")}

    def finish_drag(self, tab: dict, target_tab: dict | None, before: bool):
        """A tab dropped before or after another: the daemon moves its workspace there."""
        if target_tab is None or target_tab is tab:
            return
        src, dst = tab.get("space"), target_tab.get("space")
        if src is None or dst is None or src == dst:
            return
        self.send("reorder", space=src, other=dst, before=before)

    def can_reorder(self) -> bool:
        return "move" in (self.state.get("caps") or [])  # a desktop that cannot reorder: no drop indicator

    def tab_menu(self, tab: dict, box: dict | None = None) -> list:
        """A card's menu, headed by its folder; on one of its Claudes' boxes, a new session
        starts in that Claude's folder, and its terminal can move to another workspace
        (move_menu). An app's icon has a menu of its own (app_menu)."""
        info = tab_info(tab)
        where = self._where(tab)
        cwd = (box or {}).get("cwd") or tab.get("cwd") or next(
            (c.get("cwd") for c in tab.get("claudes") or [] if c.get("cwd")), "") or str(Path.home())
        items = [(info["path"], None), SEPARATOR] if info["path"] else []
        if not info["closed"]:
            items.append(("Open terminal here", lambda: self.send("terminal", **where)))
        # a new session of each agent installed (Claude Code's with none: its terminal says so)
        found = agents.installed() or [agents.get(None)]
        for agent in found:
            items.append((f"New {agent.label} session in this directory" if len(found) > 1 else
                          "New session in this directory",
                          lambda a=agent: self.send("new", cwd=cwd, after=tab.get("ws"), agent=a.name)))
        if not info["closed"]:
            for app in self.cfg.get("web_apps") or []:
                if isinstance(app, dict) and app.get("url"):
                    items.append((f"Open {app.get('name') or app['url']} here",
                                  lambda u=app["url"]: self.send("webapp", url=u, **where)))
            items.append(("Open web app here…", lambda: self.web_app_dialog(tab)))
        moves = self.move_menu(tab, (box or {}).get("window"), cwd)
        if moves:
            items.append(("Move this terminal to", moves))
        items.append(("Notes…", lambda: self.open_notes(tab)))
        items.append(("Rename…", lambda: self.rename_dialog(tab)))
        if info["boxes"] or info["apps"]:
            items.append(("Save as template…", lambda: self.template_dialog(tab)))
        missing = tab.get("missing") or []
        windows = f"{len(missing)} missing window{'s' if len(missing) != 1 else ''}"
        if missing and tab.get("ws"):  # (this workspace's only, as "Put everything back" does for all)
            items.append((f"Restore {windows}", lambda: self.send("reopen", ws=tab["ws"])))
        if missing and not info["closed"]:
            items.append((f"Forget {windows}",
                          lambda: [self.send("forget_slot", slot=m["slot"]) for m in missing]))
        if tab.get("ws"):
            items.append(("Forget (stop keeping it, leave its windows)", lambda: self.send("forget", ws=tab["ws"])))
        items.append(("Close workspace (all windows)", lambda: self.close_tab(tab)))
        if missing:
            items.append(SEPARATOR)
            items.extend((f"missing: {m['what']}", None) for m in missing[:8])
        return items

    def app_menu(self, tab: dict, app: dict) -> list:
        """An app's icon: that app alone, headed by its name (and its window's title, where the
        card has more than one of it), then where it can go under "Move to". None where there is
        nothing to do with it (a missing one, a desktop that cannot move windows): the card's
        menu, then."""
        moves = self.move_menu(tab, app.get("window"), tab.get("cwd") or "")
        if not moves:
            return []
        name = app["name"][:1].upper() + app["name"][1:]
        if sum(a["app"] == app["app"] for a in tab_info(tab)["apps"]) > 1:
            name = f"{name} — {short(app['title'], 40)}"
        return [(name, None), heading("Move to")] + moves

    def move_menu(self, tab: dict, window: str | None, cwd: str) -> list:
        """Where a window of `tab` can go: every other open workspace (move_label), then a new
        one right after this. None for a window that is not open, or a desktop that does not
        let Sidelit move windows."""
        if not window or tab.get("space") is None or not self.state.get("move_windows"):
            return []
        items = []
        for t in self.state.get("tabs") or []:
            if t.get("space") is None or t.get("space") == tab.get("space"):
                continue
            where = {"ws": t["ws"]} if t.get("ws") else {"space": t["space"]}
            items.append((move_label(t), lambda w=where: self.send("move_window", window=window, **w)))
        if items:
            items.append(SEPARATOR)
        items.append(("New workspace", lambda: self.send("move_window", window=window, new=True,
                                                         after=tab.get("ws"), cwd=cwd)))
        return items

    def put_back(self):
        """Every window home, on its workspace and screen, and what went missing reopened."""
        self.send("reapply")
        self.send("restore")

    def header_menu(self) -> list:
        items = [("Put everything back", self.put_back), ("Check for updates", self.update_now)]
        recent = self.state.get("recent") or []
        if recent:
            sub = []
            for r in recent:
                name = (r.get("title") or r.get("session", "")[:8])[:48]
                if r.get("agent"):  # (another agent's than Claude Code: its mark says whose)
                    name = f"{agents.get(r['agent']).mark(False)} {name}"
                where = home_path(r.get("cwd"))
                sub.append((f"{name}  —  {where}" if where else name,
                            lambda s=r["session"]: self.send("resume", session=s)))
            items.append(("Recent sessions", sub))
        items.append(("Restart sidebar", lambda: self._screens_changed("menu")))
        return items

    def set_theme(self, name: str):
        """Saved in config.json, and worn at once."""
        self.cfg["theme"] = name
        if not config.put("theme", name):
            print(f"sidebar: theme {name}: config.json is not JSON, not saved", file=sys.stderr)
        self._apply_theme()

    def set_place(self, key: str, value: str):
        """A side or screen picked in the settings: saved in config.json, and the sidebar starts
        over there (a layer surface is placed when it maps: _screens_changed)."""
        if str(self.cfg.get(key)) == value:
            return
        if not config.put(key, value):
            self._error("config.json is not JSON (half edited?): the sidebar stays where it is")
            return
        self.cfg[key] = value
        self._footer(MOVING, 10)
        self._screens_changed(f"settings: {key} {value}", delay_s=0.5)

    def set_option(self, key: str, on: bool):
        """A switch in the settings: saved in config.json, and the daemon, which reads it, told."""
        self.cfg[key] = on
        if not config.put(key, on):
            print(f"sidebar: {key}: config.json is not JSON, not saved", file=sys.stderr)
        self.send("reload")

    # ---- '+' -------------------------------------------------------------------------------
    def new_choices(self) -> list[tuple]:
        """What '+' offers: every template by its name, (name, a click that opens it) each. What
        it opens and where are the settings' to show: the name is yours to say it."""
        return [(name, lambda n=name: self.send("new", template=n)) for name, _what, _where in self.template_rows()]

    def new_menu(self) -> list:
        """'+' as a plain menu (the GTK 3 sidebar): the templates, then making and managing them."""
        items = list(self.new_choices())
        items.append(SEPARATOR)
        items.append(("New template…", lambda: self.edit_template("new")))
        items.append(("Manage templates…", lambda: self._show_view("settings", "templates")))
        return items

    def templates(self) -> list[dict]:
        """config.json's templates as they are now: a card's "Save as template…" has the daemon
        write there."""
        self.cfg["templates"] = config.load().get("templates")
        return config.templates(self.cfg)

    def template_rows(self) -> list[tuple[str, str, str]]:
        """(name, what it opens, where) for each template, for the settings' cards."""
        return [(t.get("name") or "unnamed", template_summary(t),
                 home_path(os.path.expanduser(str(t["cwd"]))) if t.get("cwd") else "~")
                for t in self.templates()]

    def edit_template(self, how: str, name: str = ""):
        """The settings' template cards: "up", "remove", "edit" (the editor on that one), "new"
        (the editor on an empty one)."""
        if how == "new":
            self.template_editor({}, "")
        elif how == "edit":
            tpl = next((t for t in self.templates() if (t.get("name") or "unnamed") == name), None)
            if tpl is not None:
                self.template_editor(tpl, str(tpl.get("name") or ""))
        else:
            self.send(f"{how if how != 'up' else 'move'}_template", _then=self._templates_changed, name=name)

    def save_template_edit(self, old: str, tpl: dict, then):
        """The editor's Save: the daemon checks and writes it (put_template), `then()` once it
        did; an error comes back as a dialog, the editor stays."""
        self.send("put_template", old=old, template=tpl, _then=lambda: (then(), self._templates_changed()))

    def ask_template(self, tab: dict, then):
        """What `tab`'s workspace would save as a template (the daemon says: its folder, what is
        open there), named after the workspace, handed to `then(tpl)`."""
        def done(result, error):
            if error:
                self._error(f"save as template: {error}")
            else:
                then({"name": self.template_name(tab), **result})
        self.daemon.request("workspace_template", done, **self._where(tab))

    def template_dialog(self, tab: dict):
        """"Save as template…": the editor, filled with what the workspace has open."""
        self.ask_template(tab, lambda tpl: self.template_editor(tpl, ""))

    def _templates_changed(self):
        """The settings' template cards drawn again."""
        self.settings.set_templates(self.template_rows())

    def template_name(self, tab: dict) -> str:
        """What "Save as template…" suggests: the workspace's name, else its folder's."""
        return tab.get("name") or folder_name(tab.get("cwd") or next(
            (c.get("cwd") for c in tab.get("claudes") or [] if c.get("cwd")), "")) or ""

    EDITOR_HINT = ("'+' offers it: with a folder, as a place of its own; without one, it opens in the "
                   "project you click.")

    def open_notes(self, tab: dict):
        """A workspace's notes window (notes_ui.py), one per workspace: an open one comes to
        the front. What you type goes to the daemon after each pause; a workspace it did not
        keep yet is kept from the first note, and the window names it by its id from then."""
        for ed in self._notes_open:
            if (ed["ws"] and ed["ws"] == tab.get("ws")) or (not ed["ws"] and ed["space"] == tab.get("space")):
                ed["window"].present()
                return
        from sidelit.notes_ui import NotesWindow  # (with the GTK this sidebar loaded)
        ed = {"ws": tab.get("ws"), "space": tab.get("space")}

        def save(text: str):
            where = {"ws": ed["ws"]} if ed["ws"] else {"space": ed["space"]}
            self._notes_written[ed["ws"] or f"s:{ed['space']}"] = text

            def kept(ws):
                if ws and not ed["ws"]:
                    ed["ws"] = ws
                    self._notes_written[ws] = text
            self.send("notes", text=text, _answer=kept, **where)
        # (what we sent last, should the daemon's answer not be back yet: closed and opened again at once)
        text = self._notes_written.get(tab.get("ws") or f"s:{tab.get('space')}", tab.get("notes") or "")
        ed["window"] = NotesWindow(tab_info(tab)["title"], text, save, lambda: self._notes_open.remove(ed))
        self._notes_open.append(ed)
        ed["window"].present()

    def on_tab_clicked(self, tab: dict):
        self._attention.seen(tab["key"])
        bound = tab.get("item")
        item = self._items.get((bound["source"], bound["id"])) if bound else None
        if item is not None and not tab.get("windows") and not tab.get("missing"):
            # an item's workspace that opened by itself, empty so far: its page opens now
            self.send("item_workspace", source=bound["source"], item=bound["id"], title=item["title"],
                      url=item["url"], folder=item.get("folder"))
            return
        self.send("activate", **self._where(tab))

    def on_app_clicked(self, tab: dict, app: dict):
        """An app's pill: its window gets the keyboard; a missing one's reopens the workspace."""
        if tab.get("space") is None or not app.get("window"):
            self.on_tab_clicked(tab)
            return
        self.send("focus", window=app["window"])

    def on_box_clicked(self, tab: dict, box: dict):
        """A Claude's box: its terminal (and pane, where the terminal lets us) gets the keyboard."""
        if tab.get("space") is None:
            self.on_tab_clicked(tab)
            return
        self.send("focus", key=box["key"])

