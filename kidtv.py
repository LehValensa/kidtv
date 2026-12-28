#!/usr/bin/env python3
"""kidtv - limit Chrome video playback for one Linux user (MPRIS / playerctl).
Release: 2026.12.28.2

Runs as a systemd USER service of the kid's own account (no root, no sudo),
from the folder it is installed in. It talks to that account's session D-Bus.
Settings and counters are kept in the "data" folder next to this file.
It pauses Chrome whenever playback is not allowed:
  - inside the quiet windows (sleep / nap), or
  - after the daily allowance has been used up, or
  - during a rest break (eye rest): after each watching slice (default 20 min)
    playback is paused for a rest time (default 15 min).
Only seconds of *actual playback* are counted. Rest time does not use up the
allowance.

A small web page (default port 8731) lets a parent see the status, add time,
lift quiet times, end a break early and change all settings from a phone.

Usage:
  kidtv run                 daemon + web page (used by the systemd unit)
  kidtv status              used / left today and whether playback is allowed now
  kidtv version             print the release id
  kidtv extend [MIN]        add MIN minutes to today's allowance (default 60;
                            negative removes time)
  kidtv unlock [MIN]        ignore quiet windows for MIN minutes (default 60)
  kidtv lock                cancel unlock
  kidtv reset               set today's used time back to 0
  kidtv skip-break          end the running rest break now (starts a fresh slice)
  kidtv extend-slice [MIN]  make the current watching slice MIN minutes longer
                            (default 5; not during a break)

Environment (set in the systemd unit):
  KIDTV_PORT   web port           (default 8731)
  KIDTV_BIND   web bind address   (default 0.0.0.0)
  KIDTV_USER   kid's account, only the first-run default (default: the account
               that runs the service); later set on the web page
  KIDTV_STATE / KIDTV_CONFIG   file locations (default <this folder>/data/...)
"""
import contextlib
import copy
import fcntl
import json
import os
import pwd
import re
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import date, datetime
from datetime import time as dtime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# Release id: YYYY.MM.DD.N = release date + number of the release on that date.
# Keep it identical in kidtv.py (here and in the docstring), kidtv.service and README.md.
RELEASE = "2026.12.28.2"

# ----------------------------------------------------------------- settings
BASE_DIR = Path(__file__).resolve().parent          # the project folder, e.g. /home/sofy/kidtv
STATE_FILE = Path(os.environ.get("KIDTV_STATE", str(BASE_DIR / "data" / "state.json")))
CONFIG_FILE = Path(os.environ.get("KIDTV_CONFIG", str(STATE_FILE.with_name("config.json"))))
WEB_BIND = os.environ.get("KIDTV_BIND", "0.0.0.0")
WEB_PORT = int(os.environ.get("KIDTV_PORT", "8731"))

PLAYER_PREFIXES = ("chrome", "chromium")       # MPRIS names to control
POLL_SECONDS = 2
ESCALATE_WINDOW_SEC = 60                       # "N pauses within this many seconds"


def _default_kid_user():
    """The account that runs the service (it can only control its own session)."""
    try:
        name = pwd.getpwuid(os.geteuid()).pw_name
    except KeyError:
        return "sofy"
    return name if os.geteuid() != 0 else "sofy"


# Defaults for everything that can be changed on the web page.
DEFAULTS = {
    "kid_user": os.environ.get("KIDTV_USER") or _default_kid_user(),
    "daily_allowance_min": 120,                # per day, resets at midnight
    "blocked_windows": ["21:00-07:00",         # sleep
                        "13:00-15:00"],        # nap
    "warn_at_min": [10, 2],                    # popup when this many minutes left
    "breaks_enabled": True,                    # eye-rest breaks between watching slices
    "watch_slice_min": 20,                     # watch this long, then rest...
    "rest_min": 15,                            # ...for this long
    "break_warn_min": 2,                       # popup this many minutes before a break (0 = none)
    "escalate": False,                      # close Chrome if kid keeps pressing play
    "escalate_after_pauses": 5,
    "chrome_process": "chrome",                # `pkill -x` name (Chromium: "chromium")
}
# --------------------------------------------------------------------------

# Values only the daemon knows; shown on the web page.
LIVE = {"pending": 0.0, "playing": False, "players": 0,
        "last_play": 0.0}            # epoch time of the last counted second of playback


def log(msg):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def _atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


# ------------------------------------------------------------------- state
def _fresh(day):
    return {"date": day, "used": 0.0, "bonus_min": 0, "unlock_until": 0.0,
            "slice_used": 0.0,       # seconds played in the current watching slice
            "slice_bonus_min": 0,    # parent's "+5 min" on the current slice
            "break_until": 0.0,      # epoch time when the running break ends
            "last_play": 0.0}        # epoch time of the last counted second of playback


def load():
    """Today's state; a new day starts from scratch."""
    today = date.today().isoformat()
    try:
        data = json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict) or data.get("date") != today:
        data = {}
    st = _fresh(today)
    st.update(data)
    return st


@contextlib.contextmanager
def _locked(path):
    """Exclusive lock on the directory of `path`, so the daemon, web page and CLI never
    write at the same time. (The directory is locked, not a separate lock file, so no
    stray file can end up owned by the wrong user.)"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path.parent), os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def update(fn):
    """Locked read-modify-write, so the daemon, web page and CLI don't clash."""
    with _locked(STATE_FILE):
        st = load()
        fn(st)
        _atomic_write(STATE_FILE, json.dumps(st))


# ------------------------------------------------------------------ config
WINDOW_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")
PROCESS_RE = re.compile(r"^[A-Za-z0-9._+-]{1,15}$")


def parse_window(text):
    m = WINDOW_RE.match(str(text))
    if not m:
        raise ValueError(f"Bad time window '{text}' - use HH:MM-HH:MM")
    h1, m1, h2, m2 = (int(x) for x in m.groups())
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59:
        raise ValueError(f"Invalid time in '{text}'")
    s, e = dtime(h1, m1), dtime(h2, m2)
    if s == e:
        raise ValueError(f"Start and end are the same in '{text}'")
    return s, e


def fmt_window(s, e):
    return f"{s:%H:%M}-{e:%H:%M}"


def _as_list(value):
    if isinstance(value, str):
        return [p.strip() for p in re.split(r"[\n,;]+", value) if p.strip()]
    if isinstance(value, list):
        return [str(p).strip() for p in value if str(p).strip()]
    raise ValueError("Expected a list")


def validate_config(data, check_user=True):
    """Return a clean config dict, or raise ValueError with a readable message."""
    if not isinstance(data, dict):
        raise ValueError("Config must be an object")
    cfg = copy.deepcopy(DEFAULTS)
    for key in DEFAULTS:
        if key in data:
            cfg[key] = data[key]

    user = str(cfg["kid_user"]).strip()
    if check_user:
        try:
            pw = pwd.getpwnam(user)
        except KeyError:
            raise ValueError(f"No such Linux user: '{user}'")
        if pw.pw_uid == 0:
            raise ValueError("The kid's account cannot be root")
        problem = control_problem(pw.pw_uid)
        if problem:
            raise ValueError(problem)
    cfg["kid_user"] = user

    try:
        allowance = int(cfg["daily_allowance_min"])
    except (TypeError, ValueError):
        raise ValueError("Daily allowance must be a whole number of minutes")
    if not 0 <= allowance <= 1440:
        raise ValueError("Daily allowance must be between 0 and 1440 minutes")
    cfg["daily_allowance_min"] = allowance

    cfg["blocked_windows"] = [fmt_window(*parse_window(w))
                              for w in _as_list(cfg["blocked_windows"])]

    try:
        warns = {int(x) for x in _as_list(cfg["warn_at_min"])}
    except (TypeError, ValueError):
        raise ValueError("Warning times must be whole numbers of minutes")
    cfg["warn_at_min"] = sorted((w for w in warns if w > 0), reverse=True)

    cfg["breaks_enabled"] = bool(cfg["breaks_enabled"])
    for key, label, lo, hi in (("watch_slice_min", "Watch slice", 1, 480),
                               ("rest_min", "Rest time", 1, 480),
                               ("break_warn_min", "Break warning", 0, 60)):
        try:
            val = int(cfg[key])
        except (TypeError, ValueError):
            raise ValueError(f"{label} must be a whole number of minutes")
        if not lo <= val <= hi:
            raise ValueError(f"{label} must be between {lo} and {hi} minutes")
        cfg[key] = val
    if cfg["break_warn_min"] >= cfg["watch_slice_min"]:
        raise ValueError("Break warning must be shorter than the watch slice")

    cfg["escalate"] = bool(cfg["escalate"])
    try:
        pauses = int(cfg["escalate_after_pauses"])
    except (TypeError, ValueError):
        raise ValueError("'Close Chrome after' must be a whole number")
    if not 2 <= pauses <= 50:
        raise ValueError("'Close Chrome after' must be between 2 and 50 pauses")
    cfg["escalate_after_pauses"] = pauses

    proc = str(cfg["chrome_process"]).strip()
    if not PROCESS_RE.match(proc):
        raise ValueError("Chrome process name: up to 15 letters/digits/._+-")
    cfg["chrome_process"] = proc
    return cfg


_last_cfg_error = [None]


def load_config():
    """Current config. A broken file falls back to defaults instead of crashing."""
    try:
        data = json.loads(CONFIG_FILE.read_text())
    except (OSError, ValueError):
        data = {}
    try:
        cfg, err = validate_config(data, check_user=False), None
    except ValueError as exc:
        cfg, err = copy.deepcopy(DEFAULTS), str(exc)
    if err != _last_cfg_error[0]:
        _last_cfg_error[0] = err
        if err:
            log(f"config file problem, using defaults: {err}")
    return cfg


def save_config(changes):
    merged = load_config()
    merged.update({k: v for k, v in changes.items() if k in DEFAULTS})
    cfg = validate_config(merged, check_user=True)
    with _locked(CONFIG_FILE):
        _atomic_write(CONFIG_FILE, json.dumps(cfg, indent=2))
    log(f"settings saved: {cfg}")
    return cfg


# ------------------------------------------------------------------- rules
def in_window(t, start, end):
    if start <= end:
        return start <= t < end
    return t >= start or t < end    # window crosses midnight


def allowance_sec(st, cfg):
    return max(0, cfg["daily_allowance_min"] + st["bonus_min"]) * 60


def block_reasons(st, pending, now, cfg):
    """Every reason why playback is blocked right now, as (kind, text) pairs, in
    priority order. kind is "quiet", "allowance" or "break"; they can all apply at once."""
    found = []
    if time.time() >= st["unlock_until"]:
        for w in cfg["blocked_windows"]:
            s, e = parse_window(w)
            if in_window(now.time(), s, e):
                found.append(("quiet", f"quiet time {fmt_window(s, e)}"))
                break
    if st["used"] + pending >= allowance_sec(st, cfg):
        found.append(("allowance", "daily allowance used up"))
    # Rest break. Parent's "extend" / "unlock" do not skip it; only skip-break does.
    if cfg["breaks_enabled"] and time.time() < st["break_until"]:
        found.append(("break", f"rest time until {datetime.fromtimestamp(st['break_until']):%H:%M}"))
    return found


def block_reason(st, pending, now, cfg):
    """None if playback is allowed right now, else the main (first) reason."""
    found = block_reasons(st, pending, now, cfg)
    return found[0][1] if found else None


def slice_sec(st, cfg):
    """Length of the current watching slice, including the parent's bonus."""
    return max(1, cfg["watch_slice_min"] + st["slice_bonus_min"]) * 60


def fmt(sec):
    sec = int(max(0, sec))
    return f"{sec // 3600}h{sec % 3600 // 60:02d}m"


def status_dict():
    cfg, st, now = load_config(), load(), datetime.now()
    used = st["used"] + LIVE["pending"]
    allowance = allowance_sec(st, cfg)
    reasons = block_reasons(st, LIVE["pending"], now, cfg)
    return {
        "time": now.strftime("%H:%M"),
        "used_sec": int(used),
        "allowance_sec": allowance,
        "left_sec": int(max(0, allowance - used)),
        "bonus_min": st["bonus_min"],
        "release": RELEASE,
        "unlock_left_sec": int(max(0, st["unlock_until"] - time.time())),
        "breaks_enabled": cfg["breaks_enabled"],
        "slice_used_sec": int(st["slice_used"] + LIVE["pending"]),
        "slice_len_sec": slice_sec(st, cfg),
        "break_left_sec": (int(max(0, st["break_until"] - time.time()))
                           if cfg["breaks_enabled"] else 0),
        "blocked": reasons[0][1] if reasons else None,
        "blocked_by": [kind for kind, _ in reasons],     # any of: quiet, allowance, break
        "reasons": [text for _, text in reasons],
        "playing": LIVE["playing"],
        "players": LIVE["players"],
    }


# ----------------------------------------------------------------- actions
def do_extend(minutes):
    update(lambda s: s.__setitem__("bonus_min", s["bonus_min"] + minutes))
    log(f"allowance changed by {minutes:+d} min")


def do_unlock(minutes):
    update(lambda s: s.__setitem__("unlock_until", time.time() + minutes * 60))
    log(f"quiet windows lifted for {minutes} min")


def do_lock():
    update(lambda s: s.__setitem__("unlock_until", 0.0))
    log("quiet windows active again")


def do_reset():
    update(lambda s: s.__setitem__("used", 0.0))
    LIVE["pending"] = 0.0
    log("used time reset to 0")


def do_skip_break():
    """End the running break now; the kid gets a fresh watching slice."""
    if time.time() >= load()["break_until"]:
        raise ValueError("No break is running")
    update(lambda s: s.update(break_until=0.0, slice_used=0.0, slice_bonus_min=0))
    log("rest break ended by parent")


def do_extend_slice(minutes):
    """Make the current watching slice longer (not possible during a break)."""
    if not load_config()["breaks_enabled"]:
        raise ValueError("Rest breaks are switched off")
    if time.time() < load()["break_until"]:
        raise ValueError("A break is running - use 'End break now' to start a new slice")
    update(lambda s: s.__setitem__("slice_bonus_min", s["slice_bonus_min"] + minutes))
    log(f"current slice made {minutes} min longer")


# ----------------------------------------------------------------- players
def control_problem(uid):
    """Why this process cannot control the session of the user with this uid (or None).
    A regular account can only control its own session; root can control any."""
    me = os.geteuid()
    if me == 0 or me == uid:
        return None
    try:
        who = pwd.getpwuid(me).pw_name
    except KeyError:
        who = str(me)
    return (f"The service runs as '{who}', so it can only control that account's session. "
            f"To control another account, run the service as that account.")


def run_as_kid(user, args, timeout=5):
    """Run a command as the kid, with access to the kid's session D-Bus.
    Normal setup: the service runs as the kid itself, so the command is started directly.
    Started as root, `runuser` switches to the kid."""
    try:
        uid = pwd.getpwnam(user).pw_uid
    except KeyError:
        return None
    if control_problem(uid):
        return None                  # reported at startup and when saving settings
    rt = f"/run/user/{uid}"
    if not os.path.exists(f"{rt}/bus"):
        return None                  # kid not logged in
    env = [f"XDG_RUNTIME_DIR={rt}", f"DBUS_SESSION_BUS_ADDRESS=unix:path={rt}/bus"]
    if os.geteuid() == uid:
        cmd = ["env", *env, *args]
    else:
        cmd = ["runuser", "-u", user, "--", "env", *env, *args]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return None


def chrome_players(user):
    r = run_as_kid(user, ["playerctl", "-l"])
    if not r or r.returncode != 0:
        return []
    names = (ln.strip() for ln in r.stdout.splitlines())
    return [n for n in names if n and n.lower().startswith(PLAYER_PREFIXES)]


def player_status(user, name):
    r = run_as_kid(user, ["playerctl", "-p", name, "status"])
    return r.stdout.strip() if r and r.returncode == 0 else ""


def pause(user, name):
    run_as_kid(user, ["playerctl", "-p", name, "pause"])


def notify(user, msg):
    # "normal" urgency on purpose: desktops (GNOME especially) keep "critical"
    # popups on screen until clicked. "transient" keeps them out of the history.
    run_as_kid(user, ["notify-send", "-u", "normal", "-t", "10000",
                      "-h", "int:transient:1", "-a", "Kid TV", "TV", msg])


# ------------------------------------------------------------------ daemon
class Watcher:
    """One polling step at a time (so the logic can be tested without sleeping)."""

    def __init__(self):
        self.last = time.monotonic()
        self.pauses = deque()
        self.warned = set()          # allowance warnings already shown
        self.slice_warned = False    # "rest time soon" already shown for this slice
        self.last_notice = 0.0

    def flush(self, cfg):
        """Write the not-yet-saved playing seconds to the state file."""
        p, LIVE["pending"] = LIVE["pending"], 0.0
        if p > 0:
            lp = LIVE["last_play"]

            def add(s):
                s["used"] += p
                s["last_play"] = max(s["last_play"], lp)
                if cfg["breaks_enabled"]:
                    s["slice_used"] += p
            update(add)

    def rested_on_his_own(self, st, cfg):
        """True if a started slice is still unfinished, but the kid has not played
        anything for a whole rest time (he paused it himself and went away).
        That counts as a rest: the next playback must start a fresh slice."""
        if st["slice_used"] <= 0 and LIVE["pending"] <= 0:
            return False                 # nothing watched yet in this slice (a parent's +5 stays)
        last = max(st["last_play"], LIVE["last_play"])
        return last > 0 and time.time() - last >= cfg["rest_min"] * 60

    def start_break(self, cfg):
        """The watching slice is over: save the time, start a fresh break."""
        p, LIVE["pending"] = LIVE["pending"], 0.0
        lp = LIVE["last_play"]
        until = time.time() + cfg["rest_min"] * 60

        def begin(s):
            s["used"] += p
            s["last_play"] = max(s["last_play"], lp)
            s["slice_used"] = 0.0
            s["slice_bonus_min"] = 0
            s["break_until"] = until
        update(begin)
        self.slice_warned = False
        log(f"rest break started for {cfg['rest_min']} min")

    def step(self, now_m, now=None):
        now = now or datetime.now()
        cfg = load_config()
        user = cfg["kid_user"]
        dt = min(now_m - self.last, 5.0)
        self.last = now_m
        st = load()
        if cfg["breaks_enabled"] and self.rested_on_his_own(st, cfg):
            self.flush(cfg)              # the played seconds stay in "used" ...
            update(lambda s: s.update(slice_used=0.0, slice_bonus_min=0))   # ... the slice starts over
            st = load()
            self.slice_warned = False
            log(f"no playback for {cfg['rest_min']} min - counted as rest, fresh watching slice")
        reason = block_reason(st, LIVE["pending"], now, cfg)
        players = chrome_players(user)
        playing = [p for p in players if player_status(user, p) == "Playing"]
        LIVE["players"] = len(players)
        LIVE["playing"] = bool(playing)

        if playing and not reason:
            LIVE["pending"] += dt
            LIVE["last_play"] = time.time()
            allow_left = allowance_sec(st, cfg) - st["used"] - LIVE["pending"]
            self.warned = {w for w in self.warned if allow_left <= w * 60}  # re-arm after extend
            for w in cfg["warn_at_min"]:
                if allow_left <= w * 60 and w not in self.warned:
                    self.warned.add(w)
                    notify(user, f"About {max(1, round(allow_left / 60))} min of TV left.")

            if cfg["breaks_enabled"]:
                slice_left = slice_sec(st, cfg) - st["slice_used"] - LIVE["pending"]
                warn = cfg["break_warn_min"] * 60
                if slice_left > warn:
                    self.slice_warned = False            # re-arm (new slice, or "+5 min")
                elif warn > 0 and not self.slice_warned and allow_left > slice_left > 0:
                    # (no warning if the allowance ends first: no break will follow)
                    self.slice_warned = True
                    notify(user, f"About {max(1, round(slice_left / 60))} min until rest time.")
                if slice_left <= 0 and allow_left > 0:
                    self.start_break(cfg)
                    reason = block_reason(load(), 0.0, now, cfg)   # now "rest time ..."

        if playing and reason:
            for p in playing:
                pause(user, p)
            log(f"paused {playing}: {reason}")
            self.pauses.append(now_m)
            while self.pauses and now_m - self.pauses[0] > ESCALATE_WINDOW_SEC:
                self.pauses.popleft()
            if now_m - self.last_notice > 30:
                if reason.startswith("rest time"):
                    notify(user, f"Rest time! TV is back at {reason.rsplit(' ', 1)[-1]}.")
                else:
                    notify(user, f"TV time is over ({reason}).")
                self.last_notice = now_m
            if cfg["escalate"] and len(self.pauses) >= cfg["escalate_after_pauses"]:
                log("kid keeps resuming playback - closing Chrome")
                subprocess.run(["pkill", "-u", user, "-x", cfg["chrome_process"]])
                self.pauses.clear()

        if LIVE["pending"] >= 10 or (LIVE["pending"] > 0 and not playing):
            self.flush(cfg)


def cmd_run():
    cfg = load_config()
    try:
        problem = control_problem(pwd.getpwnam(cfg["kid_user"]).pw_uid)
        if problem:
            log(f"WARNING: {problem} Fix the account on the web page or in the service file.")
    except KeyError:
        log(f"WARNING: user '{cfg['kid_user']}' does not exist - fix it on the web page")
    try:
        me = pwd.getpwuid(os.geteuid()).pw_name
    except KeyError:
        me = str(os.geteuid())
    breaks = (f"breaks {cfg['watch_slice_min']}/{cfg['rest_min']} min"
              if cfg["breaks_enabled"] else "breaks off")
    log(f"kidtv {RELEASE} started as user '{me}': kid's account '{cfg['kid_user']}', "
        f"{cfg['daily_allowance_min']} min/day, quiet {cfg['blocked_windows']}, {breaks}")
    start_web()

    watcher = Watcher()
    while True:
        time.sleep(POLL_SECONDS)
        try:
            watcher.step(time.monotonic())
        except Exception as exc:     # keep the daemon alive no matter what
            log(f"error: {exc!r}")


# --------------------------------------------------------------------- web
def _minutes(data, lo, hi):
    try:
        m = int(data.get("minutes"))
    except (TypeError, ValueError):
        raise ValueError("Minutes must be a whole number")
    if not lo <= m <= hi:
        raise ValueError(f"Minutes must be between {lo} and {hi}")
    return m


class Handler(BaseHTTPRequestHandler):
    server_version = "kidtv"

    def log_message(self, fmt_, *args):      # keep the journal quiet
        pass

    def _reply(self, code, payload, ctype="application/json; charset=utf-8"):
        body = payload.encode() if isinstance(payload, str) else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._reply(200, PAGE.replace("__RELEASE__", RELEASE), "text/html; charset=utf-8")
        elif path == "/api/status":
            self._reply(200, status_dict())
        elif path == "/api/config":
            self._reply(200, load_config())
        else:
            self._reply(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        try:
            if "application/json" not in self.headers.get("Content-Type", ""):
                raise ValueError("Content-Type must be application/json")
            length = int(self.headers.get("Content-Length") or 0)
            if length > 10_000:
                raise ValueError("Request too large")
            data = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object")
            if path == "/api/extend":
                do_extend(_minutes(data, -1440, 1440))
            elif path == "/api/unlock":
                do_unlock(_minutes(data, 1, 1440))
            elif path == "/api/lock":
                do_lock()
            elif path == "/api/reset":
                do_reset()
            elif path == "/api/skip-break":
                do_skip_break()
            elif path == "/api/extend-slice":
                do_extend_slice(_minutes(data, 1, 120))
            elif path == "/api/config":
                save_config(data)
            else:
                self._reply(404, {"error": "not found"})
                return
            self._reply(200, {"ok": True, "status": status_dict(), "config": load_config()})
        except ValueError as exc:
            self._reply(400, {"error": str(exc)})
        except Exception as exc:
            log(f"web error: {exc!r}")
            self._reply(500, {"error": "internal error"})


def start_web():
    try:
        srv = ThreadingHTTPServer((WEB_BIND, WEB_PORT), Handler)
    except OSError as exc:
        log(f"web interface NOT started on {WEB_BIND}:{WEB_PORT}: {exc}")
        return
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"web interface on http://{WEB_BIND}:{WEB_PORT}/")


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kid TV</title>
<style>
:root{--bg:#f4f5f7;--card:#fff;--fg:#1c1e21;--mut:#6b7280;--acc:#2563eb;--ok:#16a34a;--bad:#dc2626;--bd:#e5e7eb;--hl:#fff3b0;--hlbd:#e6b800}
@media(prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#1a1d24;--fg:#e8eaed;--mut:#9aa0a6;--acc:#60a5fa;--ok:#4ade80;--bad:#f87171;--bd:#2a2e37;--hl:#4a3d05;--hlbd:#d9a900}}
*{box-sizing:border-box}
body{margin:0 auto;max-width:520px;padding:12px;background:var(--bg);color:var(--fg);font:16px/1.4 system-ui,sans-serif}
h1{font-size:1.25rem;margin:8px 4px 12px}
h2{font-size:1rem;margin:0 0 10px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:14px;padding:14px;margin-bottom:12px}
.card.hl{background:var(--hl);border:2px solid var(--hlbd);padding:13px}
.card.hl h2::after{content:" · active now";font-weight:400;color:var(--mut)}
.card.hl button{border-color:var(--hlbd)}
.card.hl .mut{color:var(--fg)}
.big{font-size:2.6rem;font-weight:700;line-height:1.1}
.mut{color:var(--mut);font-size:.9rem}
.badge{display:inline-block;padding:4px 10px;border-radius:99px;font-size:.9rem;font-weight:600;margin-bottom:8px;border:1px solid currentColor}
.badge.ok{color:var(--ok)}.badge.bad{color:var(--bad)}
.bar{height:8px;background:var(--bd);border-radius:99px;margin:10px 0 8px;overflow:hidden}
.bar i{display:block;height:100%;width:0;background:var(--acc);transition:width .4s}
.row{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px}
.row:first-of-type{margin-top:0}
button,input,textarea{font:inherit;color:var(--fg)}
button{flex:1 1 28%;padding:12px 8px;border-radius:10px;border:1px solid var(--bd);background:var(--card);cursor:pointer}
button:active{opacity:.6}
button:disabled{opacity:.4;cursor:default}
button.p{background:var(--acc);border-color:var(--acc);color:#fff}
button.d{color:var(--bad)}
input[type=text],input[type=number],textarea{width:100%;padding:10px;border-radius:10px;border:1px solid var(--bd);background:var(--bg)}
input.n{flex:1 1 28%;width:auto}
label{display:block;margin:12px 0 4px;font-size:.9rem;font-weight:600}
label.c{display:flex;gap:8px;align-items:center;font-weight:400}
.hint{color:var(--mut);font-size:.8rem;margin-top:3px}
#toast{position:fixed;left:50%;bottom:20px;transform:translateX(-50%);background:var(--ok);color:#fff;padding:10px 18px;border-radius:99px;opacity:0;pointer-events:none;transition:opacity .25s;max-width:90%;text-align:center}
#toast.show{opacity:1}#toast.bad{background:var(--bad)}
</style></head><body>
<h1>📺 Kid TV</h1>

<div class="card">
  <div id="state" class="badge ok">…</div>
  <div class="big" id="left">–</div>
  <div class="mut">left today · used <span id="used">–</span> of <span id="allow">–</span></div>
  <div class="bar"><i id="barfill"></i></div>
  <div id="slice"></div>
  <div class="mut" id="extra"></div>
</div>

<div class="card" id="card-allowance">
  <h2>Add time today</h2>
  <div class="row">
    <button class="p" onclick="act('/api/extend',{minutes:15},'+15 min')">+15 min</button>
    <button class="p" onclick="act('/api/extend',{minutes:30},'+30 min')">+30 min</button>
    <button class="p" onclick="act('/api/extend',{minutes:60},'+60 min')">+60 min</button>
  </div>
  <div class="row">
    <input class="n" id="cm" type="number" inputmode="numeric" value="10" min="1" max="1440">
    <button onclick="custom(1)">Add</button>
    <button class="d" onclick="custom(-1)">Remove</button>
  </div>
</div>

<div class="card" id="card-break">
  <h2>Rest breaks</h2>
  <div class="mut">Eye rest between watching slices:</div>
  <div class="row">
    <button id="btnskip" onclick="act('/api/skip-break',{},'Break ended - new slice started')">End break now</button>
    <button id="btnplus" onclick="act('/api/extend-slice',{minutes:5},'Slice made 5 min longer')">+5 min watching</button>
  </div>
</div>

<div class="card" id="card-quiet">
  <h2>Sleep / nap times</h2>
  <div class="mut">Allow TV during the quiet windows for a while:</div>
  <div class="row">
    <button onclick="act('/api/unlock',{minutes:30},'Quiet times off for 30 min')">30 min</button>
    <button onclick="act('/api/unlock',{minutes:60},'Quiet times off for 60 min')">60 min</button>
    <button onclick="act('/api/unlock',{minutes:120},'Quiet times off for 2 h')">2 h</button>
  </div>
  <div class="row">
    <button onclick="act('/api/lock',{},'Quiet times are on again')">Quiet times on again</button>
    <button class="d" onclick="if(confirm('Reset used time to 0?'))act('/api/reset',{},'Used time reset')">Reset used time</button>
  </div>
</div>

<div class="card">
  <h2>Settings</h2>
  <form id="cfg">
    <label for="kid_user">Kid's Linux account</label>
    <input type="text" id="kid_user" name="kid_user" autocapitalize="none" autocomplete="off">

    <label for="daily_allowance_min">Daily allowance (minutes)</label>
    <input type="number" id="daily_allowance_min" name="daily_allowance_min" inputmode="numeric" min="0" max="1440">

    <label for="blocked_windows">Quiet windows (no TV)</label>
    <textarea id="blocked_windows" name="blocked_windows" rows="3"></textarea>
    <div class="hint">One per line as HH:MM-HH:MM. A window may cross midnight, e.g. 21:00-07:00.</div>

    <label for="warn_at_min">Warn when this many minutes are left</label>
    <input type="text" id="warn_at_min" name="warn_at_min" autocomplete="off">
    <div class="hint">Comma separated, e.g. 10, 2. Leave empty for no warnings.</div>

    <label class="c"><input type="checkbox" id="breaks_enabled" name="breaks_enabled"> Rest breaks (eye rest)</label>
    <label for="watch_slice_min">Watch slice (minutes)</label>
    <input type="number" id="watch_slice_min" name="watch_slice_min" inputmode="numeric" min="1" max="480">
    <label for="rest_min">Rest time after each slice (minutes)</label>
    <input type="number" id="rest_min" name="rest_min" inputmode="numeric" min="1" max="480">
    <label for="break_warn_min">Warn before a break (minutes)</label>
    <input type="number" id="break_warn_min" name="break_warn_min" inputmode="numeric" min="0" max="60">
    <div class="hint">0 = no warning. Must be shorter than the watch slice.</div>

    <label class="c"><input type="checkbox" id="escalate" name="escalate"> Close Chrome if the kid keeps pressing play</label>
    <label for="escalate_after_pauses">...after this many pauses within a minute</label>
    <input type="number" id="escalate_after_pauses" name="escalate_after_pauses" inputmode="numeric" min="2" max="50">

    <label for="chrome_process">Chrome process name</label>
    <input type="text" id="chrome_process" name="chrome_process" autocapitalize="none" autocomplete="off">
    <div class="hint">"chrome" for Google Chrome, "chromium" for Chromium.</div>

    <div class="row"><button class="p" type="submit">Save settings</button></div>
  </form>
</div>
<div class="mut" style="text-align:center;margin:4px 0 20px">kidtv release __RELEASE__</div>
<div id="toast"></div>

<script>
const $=s=>document.querySelector(s);
const fmt=s=>{s=Math.max(0,Math.round(s));return Math.floor(s/3600)+'h '+String(Math.floor(s%3600/60)).padStart(2,'0')+'m'};
const mmss=s=>{s=Math.max(0,Math.round(s));return Math.floor(s/60)+':'+String(s%60).padStart(2,'0')};
let tt;
function toast(msg,bad){const t=$('#toast');t.textContent=msg;t.className='show'+(bad?' bad':'');clearTimeout(tt);tt=setTimeout(()=>{t.className=''},2500)}
async function call(path,body){
  const opt=body===undefined?{cache:'no-store'}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)};
  const r=await fetch(path,opt);
  let j={};try{j=await r.json()}catch(e){}
  if(!r.ok)throw new Error(j.error||('HTTP '+r.status));
  return j;
}
function render(s){
  $('#left').textContent=fmt(s.left_sec);
  $('#used').textContent=fmt(s.used_sec);
  $('#allow').textContent=fmt(s.allowance_sec);
  $('#barfill').style.width=(s.allowance_sec?Math.min(100,100*s.used_sec/s.allowance_sec):100)+'%';
  const b=$('#state');
  const by=s.blocked_by||[];
  if(s.blocked){b.textContent='⛔ Blocked: '+(s.reasons&&s.reasons.length?s.reasons.join(' · '):s.blocked);b.className='badge bad'}
  else{b.textContent='✅ TV allowed';b.className='badge ok'}
  $('#card-allowance').classList.toggle('hl',by.includes('allowance'));
  $('#card-break').classList.toggle('hl',by.includes('break'));
  $('#card-quiet').classList.toggle('hl',by.includes('quiet'));
  const sl=$('#slice');
  if(!s.breaks_enabled)sl.textContent='';
  else if(s.break_left_sec>0)sl.textContent='😴 Rest break: '+mmss(s.break_left_sec)+' left';
  else sl.textContent='👀 Watching slice: '+mmss(s.slice_used_sec)+' of '+mmss(s.slice_len_sec);
  $('#btnskip').disabled=!(s.break_left_sec>0);
  $('#btnplus').disabled=!(s.breaks_enabled&&s.break_left_sec<=0);
  const x=[s.playing?'▶ playing now':'⏸ not playing','Chrome players: '+s.players];
  if(s.unlock_left_sec>0)x.push('quiet times off for '+fmt(s.unlock_left_sec));
  if(s.bonus_min)x.push('bonus today: '+(s.bonus_min>0?'+':'')+s.bonus_min+' min');
  $('#extra').textContent=x.join(' · ');
}
async function refresh(){
  try{render(await call('/api/status'))}
  catch(e){const b=$('#state');b.textContent='⚠ no connection';b.className='badge bad'}
}
function fillCfg(c){
  const f=$('#cfg');
  f.kid_user.value=c.kid_user;
  f.daily_allowance_min.value=c.daily_allowance_min;
  f.blocked_windows.value=c.blocked_windows.join('\n');
  f.warn_at_min.value=c.warn_at_min.join(', ');
  f.breaks_enabled.checked=c.breaks_enabled;
  f.watch_slice_min.value=c.watch_slice_min;
  f.rest_min.value=c.rest_min;
  f.break_warn_min.value=c.break_warn_min;
  f.escalate.checked=c.escalate;
  f.escalate_after_pauses.value=c.escalate_after_pauses;
  f.chrome_process.value=c.chrome_process;
}
async function act(path,body,msg){
  try{
    const j=await call(path,body||{});
    render(j.status);
    if(path==='/api/config')fillCfg(j.config);
    toast(msg||'Done');
  }catch(e){toast(e.message,true)}
}
function custom(sign){
  const m=parseInt($('#cm').value,10);
  if(!m||m<1){toast('Enter minutes',true);return}
  act('/api/extend',{minutes:sign*m},(sign>0?'Added ':'Removed ')+m+' min');
}
$('#cfg').addEventListener('submit',e=>{
  e.preventDefault();
  const f=e.target;
  act('/api/config',{
    kid_user:f.kid_user.value.trim(),
    daily_allowance_min:Number(f.daily_allowance_min.value),
    blocked_windows:f.blocked_windows.value,
    warn_at_min:f.warn_at_min.value,
    breaks_enabled:f.breaks_enabled.checked,
    watch_slice_min:Number(f.watch_slice_min.value),
    rest_min:Number(f.rest_min.value),
    break_warn_min:Number(f.break_warn_min.value),
    escalate:f.escalate.checked,
    escalate_after_pauses:Number(f.escalate_after_pauses.value),
    chrome_process:f.chrome_process.value.trim()
  },'Settings saved');
});
(async()=>{
  try{fillCfg(await call('/api/config'))}catch(e){toast(e.message,true)}
  refresh();setInterval(refresh,5000);
})();
</script></body></html>
"""


# --------------------------------------------------------------------- CLI
def cmd_status():
    s, cfg = status_dict(), load_config()
    print(f"Used today : {fmt(s['used_sec'])}")
    print(f"Allowance  : {fmt(s['allowance_sec'])} "
          f"({cfg['daily_allowance_min']} + {s['bonus_min']} bonus min)")
    print(f"Left       : {fmt(s['left_sec'])}")
    if not s["breaks_enabled"]:
        print("Rest breaks: off")
    elif s["break_left_sec"] > 0:
        print(f"Rest break : {s['break_left_sec'] // 60}:{s['break_left_sec'] % 60:02d} left")
    else:
        print(f"Slice      : {s['slice_used_sec'] // 60} of {s['slice_len_sec'] // 60} min "
              f"({cfg['rest_min']} min rest after it)")
    if s["unlock_left_sec"] > 0:
        print(f"Quiet windows lifted for another {fmt(s['unlock_left_sec'])}")
    print(f"Right now  : {'BLOCKED - ' + s['blocked'] if s['blocked'] else 'playback allowed'}")


def act_as_state_owner():
    """With `sudo kidtv ...`, switch to the owner of the state directory (the service
    user), so files written by the command keep the owner the service needs."""
    if os.geteuid() != 0:
        return
    try:
        owner = STATE_FILE.parent.stat()
    except OSError:
        return
    if owner.st_uid != 0:
        os.setgroups([])
        os.setgid(owner.st_gid)
        os.setuid(owner.st_uid)


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "status"
    if cmd in ("version", "--version", "-V"):
        print(f"kidtv {RELEASE}")
        return
    if cmd != "run":
        act_as_state_owner()
    default = {"extend": 60, "unlock": 60, "extend-slice": 5}.get(cmd)
    try:
        arg = int(argv[2]) if len(argv) > 2 else default
    except ValueError:
        sys.exit("Minutes must be a whole number.")
    try:
        if cmd == "run":
            cmd_run()
        elif cmd == "status":
            cmd_status()
        elif cmd == "extend":
            do_extend(arg)
            cmd_status()
        elif cmd == "unlock":
            do_unlock(arg)
        elif cmd == "lock":
            do_lock()
        elif cmd == "reset":
            do_reset()
        elif cmd == "skip-break":
            do_skip_break()
        elif cmd == "extend-slice":
            if not 1 <= arg <= 120:
                sys.exit("Minutes must be between 1 and 120.")
            do_extend_slice(arg)
        else:
            sys.exit(__doc__)
    except PermissionError:
        sys.exit(f"Permission denied in {STATE_FILE.parent} - run this command as the account that owns that folder.")
    except ValueError as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main(sys.argv)
