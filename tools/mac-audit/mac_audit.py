#!/usr/bin/env python3
"""
mac_audit.py: read-only storage and software audit for Damian's Mac.

WHAT IT DOES
  Inventories applications and their Library files, hidden folders, caches,
  development environments, local AI models, Homebrew packages, git
  repositories, launch agents/daemons, login items and resident processes.
  Classifies every item RETAIN / REMOVE / REVIEW with its size, dependencies,
  removal risk and recoverable space, and writes a consolidated removal plan
  sorted by recoverable storage.

WHAT IT NEVER DOES
  It deletes, moves, renames, uninstalls, unloads or disables nothing.
  Every external command goes through run(), which refuses anything that is
  not on a read-only allowlist. It never prints credential contents: secret
  stores are sized with du only; launchd plists are read for Label and
  program path only (EnvironmentVariables are never read out); the OpenClaw
  config is only searched for model names, and only yes/no is reported.
  The only thing it writes is its own report folder.

USAGE (Python 3.9+, standard library only)
  python3 mac_audit.py                    full audit (5-20 minutes)
  python3 mac_audit.py --out ~/Desktop/x  choose the report folder
  python3 mac_audit.py --quick            skip the whole-home large-file search
  python3 mac_audit.py --no-login-items   skip the System Events login-item query
  For complete numbers, first give Terminal Full Disk Access:
  System Settings > Privacy & Security > Full Disk Access.
"""
import argparse
import csv
import datetime as dt
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

NOW = time.time()
DAY = 86400.0
RETAIN, REMOVE, REVIEW = "RETAIN", "REMOVE", "REVIEW"
LOW, MED, HIGH = "Low", "Medium", "High"

# ---------------------------------------------------------------- settings
HOME = Path.home()
SYS = Path("/")
APP_DIRS = []
OPENCLAW_NODE = "v26.10.0"  # node that runs openclaw and the bridge (repo evidence)

PROTECTED_REL = [  # relative to HOME: production, agent comms, credentials, auth
    ".openclaw", ".agent-bus", ".ssh", ".gnupg", ".aws", ".config/gh", ".config/op",
    ".zoho", ".claude", ".claude.json", ".codex", ".local/bin", ".local/share/claude",
    ".netrc", ".npmrc", ".gitconfig", ".git-credentials", ".docker", ".kube",
    ".password-store", "Developer/local-credentials", "Developer/agent-bus-relay",
    "Developer/agent-bus-relay-chatgpt", "Developer/agent-bus-relay-cliq-dev",
    "Developer/omnichannel-voice-intake", "Downloads/whatsapp-dualhook-receiver",
    "Claude", "Movies", "Library/Keychains", "Library/CloudStorage",
    "Library/Logs/agent-bus-bridge.log", "Library/Application Support/Claude",
    ".nvm/versions/node/" + OPENCLAW_NODE,
]
PROTECTED_NAME_KEYS = ["openclaw", "agent-bus", "claude", "anthropic", "zoho", "workdrive",
                       "1password", "bitwarden", "truesync"]
PROTECTED_COMPONENTS = {"RAW", "video-production", "Keychains", "CloudStorage", ".ssh", ".gnupg"}
PROTECTED_LABEL_PREFIXES = ("com.damianknowles.", "ai.openclaw.", "com.anthropic.")
PROTECTED_FORMULAE = {"node", "python", "python3", "git", "gh", "jq", "openssl", "ca-certificates",
                      "sqlite", "ffmpeg", "curl", "readline", "xz", "zlib", "nvm", "pyenv"}

PROTECT_APP_KEYS = ["claude", "openclaw", "zoho", "workdrive", "cliq", "1password", "bitwarden",
                    "iterm", "ghostty", "warp", "codex"]
BUSINESS_APP_KEYS = ["visual studio code", "com.microsoft.vscode", "cursor", "chatgpt", "slack",
                     "zoom", "google chrome", "firefox", "microsoft word", "microsoft excel",
                     "microsoft powerpoint", "microsoft outlook", "microsoft teams", "notion",
                     "canva", "lucid", "postman", "docker", "github desktop", "final cut",
                     "davinci resolve", "premiere", "capcut", "descript", "obs", "screenflow",
                     "camtasia", "handbrake", "audacity", "whatsapp", "telegram", "tailscale",
                     "elevenlabs", "loom", "grammarly", "rectangle", "raycast", "alfred",
                     "compressor", "motion", "logic pro"]
REMOVE_APP_KEYS = ["steam", "epic games", "battle.net", "minecraft", "roblox", "league of legends",
                   "riot client", "ea app", "ubisoft", "gog galaxy", "candy crush", "netflix",
                   "spotify", "tiktok", "solitaire"]
APPLE_OPTIONAL = {"garageband", "imovie", "keynote", "pages", "numbers"}
VIDEO_APP_KEYS = ["final cut", "davinci", "premiere", "capcut", "descript", "obs", "screenflow",
                  "camtasia", "handbrake", "compressor", "motion", "imovie"]

# ---------------------------------------------------------------- state
ITEMS = []
BY_PATH = {}
GAPS = []
PROD_REFS = set()        # paths production launchd jobs execute (and their real paths)
OC_TEXT = ""             # openclaw.json text, used only for yes/no model-name lookups
_lock = threading.Lock()
_size_cache = {}
BREW = None
ENV = dict(os.environ, HOMEBREW_NO_AUTO_UPDATE="1", HOMEBREW_NO_ANALYTICS="1",
           HOMEBREW_NO_ENV_HINTS="1", LC_ALL="C")

LOGIN_ITEMS_CMD = ["osascript", "-e",
                   'tell application "System Events" to get the path of every login item']


# ---------------------------------------------------------------- read-only command guard
def allowed(cmd):
    exe = os.path.basename(cmd[0])
    a = cmd[1:]
    if exe in ("du", "df", "mdls", "sw_vers"):
        return True
    if exe == "find":
        bad = {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"}
        return not bad.intersection(a)
    if exe == "scutil":
        return a == ["--get", "ComputerName"]
    if exe == "diskutil":
        return a[:1] == ["info"]
    if exe == "tmutil":
        return a[:1] == ["listlocalsnapshots"]
    if exe == "launchctl":
        return a == ["list"]
    if exe == "ps":
        return a == ["-axo", "pid=,rss=,comm="]
    if exe == "brew":
        return a[:1] in (["--prefix"], ["--cache"], ["info"])
    if exe == "git":
        return (len(a) >= 3 and a[0] == "-C" and a[2] == "log") or \
               (len(a) >= 4 and a[0] == "--no-optional-locks" and a[1] == "-C" and a[3] == "status")
    if exe == "osascript":
        return cmd == LOGIN_ITEMS_CMD
    return False


def run(cmd, timeout=120):
    if not allowed(cmd):
        raise PermissionError("mac_audit refused a non-read-only command: " + " ".join(cmd))
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                           timeout=timeout, env=ENV, stdin=subprocess.DEVNULL)
        return p.stdout, p.stderr, p.returncode
    except FileNotFoundError:
        return None
    except subprocess.TimeoutExpired:
        gap(" ".join(cmd[:3]), "timed out after %ss" % timeout)
        return None


def gap(where, why):
    with _lock:
        GAPS.append((str(where), why))


# ---------------------------------------------------------------- helpers
def hb(n):
    if n is None:
        return "?"
    n = float(n)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return ("%.0f %s" if u in ("B", "KB") else "%.1f %s") % (n, u)
        n /= 1024


def home_rel(p):
    s = str(p)
    h = str(HOME)
    return "~" + s[len(h):] if s == h or s.startswith(h + "/") else s


def is_ancestor(a, b):
    a, b = str(a).rstrip("/"), str(b).rstrip("/")
    return b == a or b.startswith(a + "/")


def du(path):
    p = str(path)
    if p in _size_cache:
        return _size_cache[p]
    r = run(["du", "-skx", p], timeout=1200)
    size, partial = None, False
    if r is not None:
        out, err, rc = r
        m = re.match(r"\s*(\d+)", out)
        if m:
            size = int(m.group(1)) * 1024
        if "not permitted" in err or "Permission denied" in err:
            partial = True
    if size is None and os.path.lexists(p):
        partial = True
    _size_cache[p] = (size, partial)
    return size, partial


def presize(paths, workers=6):
    todo = [str(p) for p in paths if str(p) not in _size_cache]
    if todo:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            list(ex.map(du, todo))


def listdir(p):
    try:
        return sorted(Path(p).iterdir(), key=lambda x: x.name.lower())
    except (PermissionError, FileNotFoundError, NotADirectoryError, OSError) as e:
        if Path(p).exists():
            gap(home_rel(p), "unreadable: %s (grant Full Disk Access)" % e.__class__.__name__)
        return []


def mtime(p):
    try:
        return os.lstat(p).st_mtime
    except OSError:
        return None


def days_ago(ts):
    return None if ts is None else (NOW - ts) / DAY


def read_plist(p):
    try:
        with open(p, "rb") as f:
            return plistlib.load(f)
    except Exception:
        return None


def word_match(keys, *texts):
    for t in texts:
        t = (t or "").lower()
        for k in keys:
            if re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", t):
                return k
    return None


def rel_parts(p):
    # path components below the home or system root, so the account name never matches a key
    for root in (HOME, SYS):
        r = str(root).rstrip("/")
        if r and (p == r or p.startswith(r + "/")):
            return Path(p[len(r):].lstrip("/") or ".").parts
    return Path(p).parts


def protected_reason(path):
    p = str(path)
    for rel in PROTECTED_REL:
        pp = str(HOME / rel)
        if is_ancestor(pp, p):
            return "protected path " + home_rel(pp)
        if is_ancestor(p, pp) and p.rstrip("/") not in (str(HOME), "/"):
            return "contains protected path " + home_rel(pp)
    for comp in rel_parts(p):
        if comp in PROTECTED_COMPONENTS:
            return "protected folder '%s'" % comp
        low = comp.lower()
        for k in PROTECTED_NAME_KEYS:
            if k in low:
                return "protected name '%s'" % k
    for ref in PROD_REFS:
        if is_ancestor(p, ref):
            return "runs a production launchd job (%s)" % home_rel(ref)
    return None


def add(category, name, path, cls, risk, deps="", action="", notes="", size=None,
        partial=False, last_used=None, protect=True, extra=None):
    key = str(path) if path else category + ":" + name
    with _lock:
        if key in BY_PATH:
            return BY_PATH[key]
    if path and size is None:
        size, partial = du(path)
    reason = protected_reason(path) if (path and protect) else None
    if reason and cls != RETAIN:
        notes = (notes + "; " if notes else "") + "forced RETAIN: " + reason
        cls, risk = RETAIN, HIGH
    elif reason:
        notes = (notes + "; " if notes else "") + reason
        risk = HIGH
    it = dict(id="", category=category, name=name, path=str(path) if path else "",
              size=size or 0, partial=partial, cls=cls, risk=risk, deps=deps, action=action,
              notes=notes, protected=bool(reason), last_used=last_used, extra=extra or {})
    with _lock:
        BY_PATH[key] = it
        ITEMS.append(it)
    return it


# ---------------------------------------------------------------- 1. launchd jobs (first: they define production refs)
def plist_program(d):
    prog = d.get("Program")
    args = d.get("ProgramArguments") or []
    paths = []
    if prog:
        paths.append(prog)
    for a in args:
        if isinstance(a, str) and (a.startswith("/") or a.startswith("~")) and "=" not in a:
            paths.append(os.path.expanduser(a))
    return (prog or (args[0] if args else "")), paths


def scan_launchd_prepass():
    jobs = []
    for d, scope in [(HOME / "Library/LaunchAgents", "user agent"),
                     (SYS / "Library/LaunchAgents", "all-users agent"),
                     (SYS / "Library/LaunchDaemons", "system daemon")]:
        for f in listdir(d):
            if f.suffix != ".plist":
                continue
            data = read_plist(f)
            if not isinstance(data, dict):
                jobs.append(dict(file=f, scope=scope, label=f.stem, prog="", paths=[], data={}))
                continue
            prog, paths = plist_program(data)
            jobs.append(dict(file=f, scope=scope, label=data.get("Label", f.stem), prog=prog,
                             paths=paths, data=data))
    for j in jobs:
        prod = j["label"].startswith(PROTECTED_LABEL_PREFIXES) or any(
            protected_reason_static(p) for p in j["paths"])
        j["production"] = prod
        if prod:
            for p in j["paths"]:
                PROD_REFS.add(p)
                PROD_REFS.add(os.path.realpath(p))
    return jobs


def protected_reason_static(p):
    # protection test without the PROD_REFS clause (used while PROD_REFS is being built)
    for rel in PROTECTED_REL:
        if is_ancestor(str(HOME / rel), p):
            return True
    low = "/".join(rel_parts(p)).lower()
    return any(k in low for k in PROTECTED_NAME_KEYS)


# ---------------------------------------------------------------- 2. Homebrew
def find_brew():
    for c in [shutil.which("brew"), "/opt/homebrew/bin/brew", "/usr/local/bin/brew"]:
        if c and os.path.exists(c):
            return c
    return None


def scan_brew():
    global BREW
    BREW = find_brew()
    if not BREW:
        gap("Homebrew", "not installed or not found")
        return {}, {}
    r = run([BREW, "--prefix"])
    prefix = Path(r[0].strip()) if r and r[0].strip() else Path(os.path.dirname(os.path.dirname(BREW)))
    r = run([BREW, "info", "--json=v2", "--installed"], timeout=300)
    try:
        data = json.loads(r[0]) if r else {}
    except ValueError:
        data = {}
        gap("brew info --json=v2 --installed", "unparseable output")
    formulae = data.get("formulae", [])
    casks = data.get("casks", [])
    names = {f["name"] for f in formulae}
    rdeps = {n: set() for n in names}
    for f in formulae:
        inst = (f.get("installed") or [{}])[-1]
        deps = [d.get("full_name", d) if isinstance(d, dict) else d
                for d in inst.get("runtime_dependencies", [])] or f.get("dependencies", [])
        for d in deps:
            d = d.split("/")[-1]
            if d in rdeps:
                rdeps[d].add(f["name"])
    kegs = [prefix / "Cellar" / f["name"] for f in formulae]
    presize(kegs)
    for f in formulae:
        n = f["name"]
        inst = (f.get("installed") or [{}])[-1]
        keg = prefix / "Cellar" / n
        users = sorted(rdeps.get(n, ()))
        on_request = inst.get("installed_on_request", True)
        base = re.sub(r"@.*$", "", n)
        dep_txt = ("required by: " + ", ".join(users)) if users else "no installed formula depends on it"
        if base in PROTECTED_FORMULAE:
            cls, risk, note = RETAIN, HIGH, "core toolchain for the bridge, scripts or video work"
        elif users:
            cls, risk, note = RETAIN, MED, "dependency of other installed formulae"
        elif not on_request:
            cls, risk, note = REMOVE, LOW, "orphaned dependency (nothing uses it)"
        else:
            cls, risk, note = REVIEW, MED, "installed on request; confirm a workflow uses it"
        add("Homebrew formula", n, keg, cls, risk, deps=dep_txt,
            action="brew uninstall %s  (orphans: brew autoremove --dry-run first)" % n,
            notes=note + ("; version " + inst.get("version", "") if inst.get("version") else ""))
    cask_apps = {}
    for c in casks:
        tok = c.get("token")
        for art in c.get("artifacts", []):
            if isinstance(art, dict) and "app" in art:
                for a in art["app"]:
                    if isinstance(a, str):
                        cask_apps[a] = tok
    return cask_apps, {c.get("token"): c for c in casks}


# ---------------------------------------------------------------- 3. applications
LIB_SUBDIRS = ["Application Support", "Caches", "Containers", "Group Containers", "Preferences",
               "Logs", "Saved Application State", "HTTPStorages", "WebKit", "Application Scripts",
               "Cookies", "LaunchAgents"]


def build_lib_index():
    idx = []
    for sub in LIB_SUBDIRS:
        for e in listdir(HOME / "Library" / sub):
            idx.append((sub, e))
    for sub in ["Application Support", "Caches", "Preferences", "LaunchAgents", "LaunchDaemons",
                "PrivilegedHelperTools"]:
        for e in listdir(SYS / "Library" / sub):
            idx.append(("/Library/" + sub, e))
    return idx


def lib_match(entry, bundle, name):
    c = entry.name.lower()
    b = (bundle or "").lower()
    n = (name or "").lower()
    if b and len(b) > 6:
        if c in (b, b + ".plist", b + ".savedstate", b + ".binarycookies") or c.startswith(b + ".") \
                or c.endswith("." + b) or ("." + b + ".") in c:
            return True
    if n and len(n) >= 4 and c in (n, n + ".plist"):
        return True
    return False


def last_used(path):
    r = run(["mdls", "-raw", "-name", "kMDItemLastUsedDate", str(path)])
    if not r:
        return None
    s = r[0].strip().strip("\x00")
    if not s or s == "(null)":
        return None
    try:
        return dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S %z").timestamp()
    except ValueError:
        return None


def iter_apps():
    seen = set()
    for d in APP_DIRS:
        for e in listdir(d):
            cands = [e] if e.suffix == ".app" else (
                [x for x in listdir(e) if x.suffix == ".app"] if e.is_dir() and not e.is_symlink() else [])
            for a in cands:
                if str(a) not in seen:
                    seen.add(str(a))
                    yield a


def scan_apps(cask_apps, lib_idx, jobs):
    apps = list(iter_apps())
    presize(apps)
    claimed = set()
    for app in apps:
        info = read_plist(app / "Contents/Info.plist") or {}
        bundle = info.get("CFBundleIdentifier", "")
        version = info.get("CFBundleShortVersionString") or info.get("CFBundleVersion", "")
        name = app.stem
        lname = name.lower()
        lu = last_used(app)
        age = days_ago(lu)
        mas = (app / "Contents/_MASReceipt").exists()
        cask = cask_apps.get(app.name)
        apple = bundle.startswith("com.apple.")
        assoc = [e for sub, e in lib_idx if lib_match(e, bundle, name)]
        presize(assoc)
        assoc_size = sum((du(e)[0] or 0) for e in assoc)
        for e in assoc:
            claimed.add(str(e))
        agents = [j["label"] for j in jobs if any(is_ancestor(str(app), p) for p in j["paths"])
                  or (bundle and j["label"].lower().startswith(bundle.lower()))]
        deps = []
        if agents:
            deps.append("launchd: " + ", ".join(agents))
        if cask:
            deps.append("Homebrew cask " + cask)
        if mas:
            deps.append("App Store")
        if assoc:
            deps.append("%d Library item(s) %s" % (len(assoc), hb(assoc_size)))
        used = "never recorded" if lu is None else "%d days ago" % age
        # ---- classification
        is_video = word_match(VIDEO_APP_KEYS, lname)
        if word_match(PROTECT_APP_KEYS, lname, bundle):
            cls, risk, why = RETAIN, HIGH, "operations stack (agents, Zoho, credentials, terminal)"
        elif lname.startswith("install ") or "installer" in lname or "uninstall" in lname:
            cls, risk, why = REMOVE, LOW, "installer/uninstaller; re-downloadable"
        elif apple and lname in APPLE_OPTIONAL:
            if age is not None and age <= 90:
                cls, risk, why = REVIEW, LOW, "optional Apple app, used recently"
            else:
                cls, risk, why = REMOVE, LOW, "optional Apple app; free re-download from App Store"
        elif lname.startswith("xcode"):
            cls, risk, why = REVIEW, MED, ("full Xcode is only needed to build Apple-platform apps; "
                                           "git/python3 need only Command Line Tools")
        elif apple:
            cls, risk, why = RETAIN, MED, "Apple-supplied app"
        elif word_match(REMOVE_APP_KEYS, lname, bundle):
            cls, risk, why = REMOVE, LOW, "non-business (games/entertainment)"
        elif word_match(BUSINESS_APP_KEYS, lname, bundle):
            if age is not None and age <= 90:
                cls, risk, why = RETAIN, MED, "business tool in active use"
            else:
                cls, risk, why = REVIEW, MED, "business tool, not used in 90+ days"
            if is_video:
                cls, risk, why = (RETAIN if cls == RETAIN else REVIEW), MED, why + "; video production"
        elif age is not None and age > 180:
            cls, risk, why = REMOVE, MED, "not opened in %d days; no business role identified" % age
        elif age is None:
            cls, risk, why = REVIEW, MED, "launch history not recorded by Spotlight"
        else:
            cls, risk, why = REVIEW, MED, "used recently; business purpose unconfirmed"
        if cask:
            action = "brew uninstall --cask %s  (add --zap to also clear its Library files)" % cask
        elif mas:
            action = "Quit; Finder > Move to Trash (App Store, re-download free); then Library items listed"
        else:
            unin = [x for x in listdir(app.parent) if "uninstall" in x.name.lower()]
            action = ("Run vendor uninstaller %s; " % unin[0].name if unin else
                      "Quit; Finder > Move to Trash; ") + "then move its Library items to Trash"
        it = add("Application", name, app, cls, risk, deps="; ".join(deps), action=action,
                 notes="%s; v%s; last used %s; bundle %s" % (why, version, used, bundle or "?"),
                 last_used=lu)
        it["extra"] = dict(bundle=bundle, assoc=[str(e) for e in assoc], assoc_size=assoc_size,
                           app_size=it["size"])
        it["recover"] = it["size"] + assoc_size
    return claimed


# ---------------------------------------------------------------- 4. Library: caches and leftovers
def scan_library(claimed, app_items):
    # caches: each child of ~/Library/Caches
    caches = listdir(HOME / "Library/Caches")
    presize(caches)
    small = 0
    for c in caches:
        s, _ = du(c)
        if (s or 0) < 25 * 1024 ** 2:
            small += s or 0
            continue
        owner = next((a for a in app_items if str(c) in a["extra"].get("assoc", [])), None)
        cls, risk = REMOVE, LOW
        note = "regenerable cache"
        if owner and owner["cls"] == RETAIN:
            note += "; owner app %s is RETAIN: clear only with the app quit" % owner["name"]
        add("Cache", "Caches/" + c.name, c, cls, risk,
            deps=("app: " + owner["name"]) if owner else "",
            action="Quit owner app; move folder contents to Trash (rebuilds automatically)",
            notes=note)
    if small:
        add("Cache", "Caches: %s small folders (<25 MB each)" % "many", None, REVIEW, LOW,
            size=small, notes="not itemized", protect=False)
    # leftovers: big Application Support / Containers / Group Containers entries no installed app claims
    for sub in ["Application Support", "Containers", "Group Containers"]:
        ents = [e for e in listdir(HOME / "Library" / sub) if str(e) not in claimed
                and "com.apple" not in e.name.lower() and not e.name.lower().startswith("apple")]
        presize(ents)
        for e in ents:
            s, partial = du(e)
            if (s or 0) < 100 * 1024 ** 2:
                continue
            add("Library leftover", "%s/%s" % (sub, e.name), e, REVIEW, MED,
                action="If the owning app is gone: move to Trash",
                notes="no installed app matched this folder (possible leftover, or a helper/vendor folder)")
    for sub in ["Application Support"]:
        for e in listdir(SYS / "Library" / sub):
            if str(e) in claimed or e.name.lower().startswith(("apple", "com.apple")):
                continue
            s, _ = du(e)
            if (s or 0) < 200 * 1024 ** 2:
                continue
            add("Library leftover", "/Library/%s/%s" % (sub, e.name), e, REVIEW, MED,
                action="Needs admin: vendor uninstaller or Finder > Move to Trash",
                notes="system-wide vendor data (e.g. sound libraries, plug-ins)")
    # big known personal stores
    for rel, note in [("Library/Application Support/MobileSync/Backup", "iPhone/iPad local backups"),
                      ("Library/Mail", "Apple Mail store (Zoho Mail is the business mailbox)"),
                      ("Library/Messages", "iMessage history and attachments (personal)"),
                      ("Library/Developer/Xcode/DerivedData", "Xcode build cache"),
                      ("Library/Developer/Xcode/iOS DeviceSupport", "Xcode device symbols"),
                      ("Library/Developer/Xcode/Archives", "Xcode app archives"),
                      ("Library/Developer/CoreSimulator", "iOS simulators"),
                      ("Library/Containers/com.docker.docker", "Docker disk image")]:
        p = HOME / rel
        if not p.exists():
            continue
        if "DerivedData" in rel or "DeviceSupport" in rel:
            cls, risk, act = REMOVE, LOW, "Move contents to Trash (regenerates)"
        elif "CoreSimulator" in rel:
            cls, risk, act = REMOVE, LOW, "xcrun simctl delete unavailable; or remove with Xcode"
        else:
            cls, risk, act = REVIEW, MED, "Confirm a copy exists elsewhere, then archive/remove"
        add("Library data", home_rel(p), p, cls, risk, action=act, notes=note)


# ---------------------------------------------------------------- 5. development environments
def scan_dev(jobs):
    # nvm node versions
    vroot = HOME / ".nvm/versions/node"
    alias = ""
    try:
        alias = (HOME / ".nvm/alias/default").read_text().strip()
    except OSError:
        pass
    vers = listdir(vroot)
    presize(vers)
    for v in vers:
        mods = [m.name for m in listdir(v / "lib/node_modules") if m.name not in ("npm", "corepack")]
        scoped = []
        for m in mods:
            if m.startswith("@"):
                scoped += [m + "/" + x.name for x in listdir(v / "lib/node_modules" / m)]
        globals_ = [m for m in mods if not m.startswith("@")] + scoped
        is_default = alias and (v.name == alias or v.name.startswith("v" + alias.lstrip("v") + ".")
                                or v.name == "v" + alias.lstrip("v"))
        crit = [g for g in globals_ if any(k in g for k in ("openclaw", "claude", "anthropic"))]
        users = [j["label"] for j in jobs if any(is_ancestor(str(v), p) for p in j["paths"])]
        deps = "globals: " + (", ".join(globals_[:12]) or "none")
        if users:
            deps += "; launchd: " + ", ".join(users)
        if v.name == OPENCLAW_NODE or crit or users:
            cls, risk, why = RETAIN, HIGH, "runs OpenClaw/Claude/bridge"
        elif is_default:
            cls, risk, why = REVIEW, MED, "nvm default alias (%s) but no production use found" % alias
        else:
            cls, risk, why = REMOVE, MED, "unused Node version (reinstall: nvm install %s)" % v.name
        add("Dev env: Node (nvm)", "node " + v.name, v, cls, risk, deps=deps,
            action="nvm uninstall %s" % v.name, notes=why)
    if (HOME / ".nvm/.cache").exists():
        add("Cache", "~/.nvm/.cache", HOME / ".nvm/.cache", REMOVE, LOW,
            action="nvm cache clear", notes="downloaded Node tarballs")
    # python / ruby / rust / go / java / android / others
    simple = [
        (".pyenv/versions", "Dev env: Python (pyenv)", "pyenv uninstall {n}"),
        (".rbenv/versions", "Dev env: Ruby (rbenv)", "rbenv uninstall {n}"),
        (".rustup/toolchains", "Dev env: Rust", "rustup toolchain uninstall {n}"),
    ]
    for rel, cat, act in simple:
        for v in listdir(HOME / rel):
            users = [j["label"] for j in jobs if any(is_ancestor(str(v), p) for p in j["paths"])]
            add(cat, v.name, v, RETAIN if users else REVIEW, HIGH if users else MED,
                deps=("launchd: " + ", ".join(users)) if users else "",
                action=act.format(n=v.name), notes="confirm no script pins this version")
    for rel, name, cls, risk, act, note in [
        ("miniconda3", "Miniconda", REVIEW, MED, "Move folder to Trash; remove conda init from ~/.zshrc", "conda Python distribution"),
        ("anaconda3", "Anaconda", REVIEW, MED, "Move folder to Trash; remove conda init from ~/.zshrc", "conda Python distribution"),
        ("miniforge3", "Miniforge", REVIEW, MED, "Move folder to Trash; remove conda init from ~/.zshrc", "conda Python distribution"),
        ("opt/anaconda3", "Anaconda", REVIEW, MED, "Move folder to Trash", "conda Python distribution"),
        (".cargo/registry", "Cargo registry cache", REMOVE, LOW, "Move to Trash (re-downloads)", "Rust crate cache"),
        ("go/pkg/mod", "Go module cache", REMOVE, LOW, "go clean -modcache", "Go module cache"),
        (".gradle/caches", "Gradle cache", REMOVE, LOW, "Move to Trash", "Java build cache"),
        (".m2/repository", "Maven repository", REVIEW, LOW, "Move to Trash", "Java dependency cache"),
        (".npm/_cacache", "npm cache", REMOVE, LOW, "npm cache clean --force", "npm download cache"),
        (".pnpm-store", "pnpm store", REMOVE, LOW, "pnpm store prune", "pnpm package store"),
        ("Library/pnpm/store", "pnpm store", REMOVE, LOW, "pnpm store prune", "pnpm package store"),
        (".yarn/berry/cache", "Yarn cache", REMOVE, LOW, "yarn cache clean", "Yarn cache"),
        (".bun/install/cache", "Bun cache", REMOVE, LOW, "bun pm cache rm", "Bun cache"),
        ("Library/Android/sdk", "Android SDK", REVIEW, MED, "Remove via Android Studio SDK Manager", "Android development"),
        (".android/avd", "Android emulators", REVIEW, LOW, "Delete in Android Studio Device Manager", "emulator images"),
        ("flutter", "Flutter SDK", REVIEW, MED, "Move folder to Trash", "Flutter development"),
        ("development/flutter", "Flutter SDK", REVIEW, MED, "Move folder to Trash", "Flutter development"),
        (".deno", "Deno", REVIEW, LOW, "Move folder to Trash", "Deno runtime and cache"),
        (".vscode/extensions", "VS Code extensions", REVIEW, LOW, "Remove unused extensions in VS Code", "editor extensions"),
        (".cursor/extensions", "Cursor extensions", REVIEW, LOW, "Remove unused extensions in Cursor", "editor extensions"),
    ]:
        p = HOME / rel
        if p.exists():
            add("Dev env", name, p, cls, risk, action=act, notes=note)
    for v in listdir(SYS / "Library/Java/JavaVirtualMachines"):
        add("Dev env: Java", v.name, v, REVIEW, MED, action="sudo: move JDK bundle to Trash",
            notes="no Java use found in the operations stack")
    clt = SYS / "Library/Developer/CommandLineTools"
    if clt.exists():
        add("Dev env", "Xcode Command Line Tools", clt, RETAIN, HIGH,
            notes="provides git, python3, make used by the bridge and scripts", protect=False)
    if (SYS / "usr/local/go").exists():
        add("Dev env", "Go toolchain", SYS / "usr/local/go", REVIEW, MED, action="sudo: remove /usr/local/go")


# ---------------------------------------------------------------- 6. local AI models
def oc_ref(*names):
    t = OC_TEXT.lower()
    return any(n and n.lower() in t for n in names)


def scan_models():
    # Ollama: manifests list models; blobs hold the bytes (shared layers)
    mroot = HOME / ".ollama/models"
    if mroot.exists():
        total, _ = du(mroot)
        listed = 0
        man = mroot / "manifests"
        for reg in listdir(man):
            for ns in listdir(reg):
                for model in listdir(ns):
                    for tag in listdir(model):
                        d = read_json(tag)
                        size = sum(int(l.get("size", 0)) for l in (d.get("layers") or []))
                        nm = ("%s:%s" % (model.name, tag.name)) if ns.name == "library" else \
                             ("%s/%s:%s" % (ns.name, model.name, tag.name))
                        used = oc_ref(nm, model.name)
                        age = days_ago(mtime(tag))
                        if used:
                            cls, risk, why = RETAIN, HIGH, "named in OpenClaw config"
                        elif age is not None and age > 90:
                            cls, risk, why = REMOVE, LOW, "not referenced by OpenClaw; pulled %d days ago" % age
                        else:
                            cls, risk, why = REVIEW, LOW, "not referenced by OpenClaw; pulled recently"
                        add("Local AI model: Ollama", nm, None, cls, risk, size=size, protect=False,
                            deps="OpenClaw config mentions it: %s" % ("yes" if used else "no"),
                            action="ollama rm %s  (re-pull: ollama pull %s)" % (nm, nm),
                            notes=why + "; size from manifest (layers may be shared)")
                        listed += size
        add("Local AI model: Ollama", "Ollama model store (total on disk)", mroot, REVIEW, LOW,
            size=total, protect=False, notes="container for the models above; listed for totals only",
            extra=dict(container=True))
    # Hugging Face hub
    for hub in [HOME / ".cache/huggingface/hub", HOME / ".cache/huggingface"]:
        if not hub.exists():
            continue
        ents = [e for e in listdir(hub) if e.name.startswith("models--") or e.name.startswith("datasets--")]
        presize(ents)
        for e in ents:
            repo = e.name.split("--", 1)[1].replace("--", "/")
            used = oc_ref(repo)
            age = days_ago(mtime(e))
            cls = RETAIN if used else (REMOVE if (age or 0) > 90 else REVIEW)
            add("Local AI model: Hugging Face", repo, e, cls, HIGH if used else LOW,
                deps="OpenClaw config mentions it: %s" % ("yes" if used else "no"),
                action="huggingface-cli delete-cache (select it), or move folder to Trash",
                notes="re-downloads on next use")
        break
    # LM Studio and other model stores
    for root in [HOME / ".lmstudio/models", HOME / ".cache/lm-studio/models"]:
        for pub in listdir(root):
            for m in listdir(pub):
                used = oc_ref(m.name)
                add("Local AI model: LM Studio", "%s/%s" % (pub.name, m.name), m,
                    RETAIN if used else REVIEW, HIGH if used else LOW,
                    deps="OpenClaw config mentions it: %s" % ("yes" if used else "no"),
                    action="Delete in LM Studio > My Models", notes="re-downloadable")
    for rel, name in [(".cache/whisper", "Whisper models"), (".cache/torch", "PyTorch hub cache"),
                      (".diffusionbee", "DiffusionBee models"), ("Library/Application Support/nomic.ai", "GPT4All models"),
                      ("Library/Application Support/Jan", "Jan models"), ("jan", "Jan models"),
                      ("ComfyUI/models", "ComfyUI models"), (".cache/mlx", "MLX models"),
                      ("Library/Application Support/DiffusionBee", "DiffusionBee data"),
                      (".cache/lm-studio", "LM Studio cache")]:
        p = HOME / rel
        if p.exists():
            add("Local AI model", name, p, REVIEW, LOW, action="Delete in the owning app or move to Trash",
                notes="re-downloadable model weights")


def read_json(p):
    try:
        with open(p) as f:
            return json.load(f)
    except Exception:
        return {}


# ---------------------------------------------------------------- 7. repositories
def git_info(repo):
    r = run(["git", "-C", str(repo), "log", "-1", "--format=%ct"])
    last = int(r[0].strip()) if r and r[0].strip().isdigit() else None
    r = run(["git", "--no-optional-locks", "-C", str(repo), "status", "--porcelain"])
    dirty = len([l for l in r[0].splitlines() if l.strip()]) if r else None
    return last, dirty


def scan_repos(jobs):
    roots = [HOME / x for x in ("Developer", "Projects", "projects", "code", "src", "repos", "GitHub",
                                "Documents/GitHub", "Claude")]
    found = []
    for root in roots:
        for e in listdir(root):
            if not e.is_dir() or e.is_symlink():
                continue
            if (e / ".git").exists():
                found.append(e)
            elif root.name == "Developer" or root.name == "Claude":
                subs = [s for s in listdir(e) if s.is_dir() and (s / ".git").exists()]
                if subs:
                    found += subs
                elif e.name not in (".DS_Store",):
                    add("Developer folder", home_rel(e), e, REVIEW, MED,
                        notes="not a git repository; confirm contents")
    presize(found)
    for repo in found:
        last, dirty = git_info(repo)
        age = days_ago(last)
        users = [j["label"] for j in jobs if any(is_ancestor(str(repo), p) for p in j["paths"])]
        nm = [p for p in [repo / "node_modules"] + [x / "node_modules" for x in listdir(repo) if x.is_dir()]
              if p.is_dir()]
        if users or (age is not None and age <= 90) or dirty:
            cls, risk = RETAIN, HIGH
            why = "active: " + ", ".join(filter(None, [
                ("launchd " + ", ".join(users)) if users else "",
                ("last commit %d days ago" % age) if age is not None else "",
                ("%d uncommitted change(s)" % dirty) if dirty else ""]))
        else:
            cls, risk = REVIEW, MED
            why = "inactive: last commit %s, clean" % ("%d days ago" % age if age is not None else "unknown")
        it = add("Repository", home_rel(repo), repo, cls, risk,
                 deps=("launchd: " + ", ".join(users)) if users else "",
                 action="Confirm it is pushed (git log origin/HEAD..HEAD), then archive to WorkDrive/GitHub",
                 notes=why)
        if it["cls"] == RETAIN and cls != RETAIN:
            it["notes"] += " (a protected path)"
        for n in nm:
            a = add("Repository dependencies", home_rel(n), n,
                    REMOVE if it["cls"] != RETAIN else RETAIN, LOW if it["cls"] != RETAIN else MED,
                    deps="repo " + home_rel(repo), action="Move to Trash; restore with npm ci",
                    notes="node_modules of an %s repository" % ("inactive" if it["cls"] != RETAIN else "active"),
                    protect=it["cls"] != RETAIN)


# ---------------------------------------------------------------- 8. hidden folders and home data
HIDDEN_HANDLED = {".cache", ".nvm", ".pyenv", ".rbenv", ".rustup", ".cargo", ".npm", ".ollama",
                  ".lmstudio", ".gradle", ".local", ".config", ".Trash", ".m2", ".android", ".bun",
                  ".vscode", ".cursor", ".diffusionbee", ".pnpm-store", ".yarn", ".deno"}
HIDDEN_NOTES = {
    ".openclaw": "OpenClaw runtime, agents, credentials, state", ".agent-bus": "agent bus state and exec jobs",
    ".ssh": "SSH keys", ".aws": "AWS credentials", ".zoho": "Zoho tokens", ".claude": "Claude Code settings/sessions",
    ".codex": "Codex CLI", ".gnupg": "GPG keys", ".docker": "Docker CLI config (may hold registry creds)",
    ".zsh_sessions": "shell history sessions", ".vscode": "VS Code extensions",
}


def scan_hidden():
    for e in listdir(HOME):
        if not e.name.startswith(".") or e.name in (".DS_Store", ".CFUserTextEncoding", ".localized"):
            continue
        if e.name in HIDDEN_HANDLED:
            if e.name in (".cache", ".local", ".config", ".npm", ".gradle", ".cargo", ".android", ".yarn", ".bun"):
                kids = listdir(e)
                presize(kids)
                for k in kids:
                    if str(k) in BY_PATH or any(is_ancestor(str(k), p) for p in BY_PATH if p.startswith("/")):
                        continue
                    s, _ = du(k)
                    if (s or 0) < 10 * 1024 ** 2:
                        continue
                    cache_like = e.name in (".cache", ".npm", ".gradle", ".yarn", ".bun") or "cache" in k.name.lower()
                    add("Hidden folder", home_rel(k), k, REMOVE if cache_like else REVIEW, LOW if cache_like else MED,
                        action="Move to Trash" + (" (regenerable)" if cache_like else ""),
                        notes="cache" if cache_like else "tool data; confirm owner")
            elif e.name == ".Trash":
                add("Trash", "~/.Trash", e, REVIEW, MED, action="Empty Trash (permanent)",
                    notes="already-discarded files; emptying is irreversible", protect=False)
            continue
        if not e.is_dir():
            s = os.lstat(e).st_size
            if s < 50 * 1024 ** 2:
                continue
        note = HIDDEN_NOTES.get(e.name, "tool data; owner to confirm")
        add("Hidden folder", home_rel(e), e, REVIEW, MED, action="Move to Trash if its tool is removed",
            notes=note)


def scan_home_data():
    for name, cls, note in [("Desktop", RETAIN, "user files"), ("Documents", RETAIN, "user files"),
                            ("Downloads", REVIEW, "downloads; large entries itemized below"),
                            ("Movies", RETAIN, "video production media"), ("Music", REVIEW, "music library"),
                            ("Pictures", REVIEW, "Photos library and images"), ("Public", REVIEW, "shared drop box")]:
        p = HOME / name
        if p.exists():
            it = add("User data", "~/" + name, p, cls, MED, notes=note, protect=False,
                     action="" if cls == RETAIN else "Owner sorts; move unneeded files to Trash")
            it["extra"]["container"] = True
    dl = listdir(HOME / "Downloads")
    presize(dl)
    for e in dl:
        s, _ = du(e)
        if (s or 0) < 100 * 1024 ** 2:
            continue
        inst = e.suffix.lower() in (".dmg", ".pkg", ".iso", ".mpkg", ".xip")
        add("Download", home_rel(e), e, REMOVE if inst else REVIEW, LOW if inst else MED,
            action="Move to Trash", notes="installer image, re-downloadable" if inst else "downloaded file/folder")
    shared = SYS / "Users/Shared"
    if shared.exists():
        add("User data", "/Users/Shared", shared, REVIEW, MED, notes="shared folder (installers often leave data here)",
            action="Owner sorts; move unneeded files to Trash")


def scan_large_files():
    # CloudStorage (WorkDrive TrueSync, iCloud/File Provider) is pruned so online-only files are never touched
    r = run(["find", str(HOME), "-xdev", "(", "-path", str(HOME / "Library/CloudStorage"), "-prune", ")",
             "-o", "-type", "f", "-size", "+1G", "-print"], timeout=1800)
    if r is None:
        return []
    out = []
    for line in r[0].splitlines():
        try:
            out.append((line, os.lstat(line).st_size))
        except OSError:
            pass
    return sorted(out, key=lambda x: -x[1])


# ---------------------------------------------------------------- 9. background services
def launchctl_loaded():
    r = run(["launchctl", "list"])
    loaded = {}
    if r:
        for line in r[0].splitlines()[1:]:
            parts = line.split("\t") if "\t" in line else line.split()
            if len(parts) >= 3:
                loaded[parts[2]] = (parts[0], parts[1])
    return loaded


def scan_services(jobs, app_items):
    loaded = launchctl_loaded()
    rows = []
    for j in jobs:
        d = j["data"]
        prog = j["prog"]
        exists = bool(prog) and os.path.exists(os.path.expanduser(prog))
        owner = next((a for a in app_items if any(is_ancestor(a["path"], p) for p in j["paths"])
                      or (a["extra"].get("bundle") and j["label"].lower().startswith(a["extra"]["bundle"].lower()))), None)
        st = loaded.get(j["label"])
        state = ("running pid %s" % st[0]) if st and st[0] not in ("-", "") else ("loaded, last exit %s" % st[1] if st else
                                                                               ("not loaded" if j["scope"] != "system daemon" else "unknown (system domain)"))
        trig = ", ".join(k for k in ("RunAtLoad", "KeepAlive", "StartInterval", "StartCalendarInterval", "WatchPaths")
                         if d.get(k))
        if j["production"]:
            cls, risk, why = RETAIN, HIGH, "production job (agents/bridge/OpenClaw/dispatch)"
        elif prog and not exists:
            cls, risk, why = REMOVE, LOW, "orphaned: its program no longer exists"
        elif owner:
            cls, risk, why = owner["cls"], owner["risk"], "belongs to app %s (%s)" % (owner["name"], owner["cls"])
        elif j["label"].startswith("com.apple."):
            cls, risk, why = RETAIN, HIGH, "Apple"
        else:
            cls, risk, why = REVIEW, MED, "third-party background job"
        dom = "gui/$(id -u)" if j["scope"] == "user agent" else ("system" if j["scope"] == "system daemon" else "gui/$(id -u)")
        sudo = "" if j["scope"] == "user agent" else "sudo "
        action = "%slaunchctl bootout %s/%s; then move plist to an archive folder (not delete)" % (sudo, dom, j["label"])
        it = add("Background service", j["label"], j["file"], cls, risk,
                 deps="program: %s%s" % (home_rel(prog) or "?", "" if exists or not prog else " (MISSING)"),
                 action=action, notes="%s; %s; %s; triggers: %s" % (why, j["scope"], state, trig or "on demand"),
                 )
        it["size"] = 0
        rows.append(it)
    for d, scope in [(SYS / "Library/PrivilegedHelperTools", "privileged helper")]:
        for f in listdir(d):
            prod = protected_reason_static(str(f))
            add("Background service", f.name, f, RETAIN if prod else REVIEW, HIGH if prod else MED,
                action="Remove with its app's uninstaller", notes=scope + "; runs as root when its app calls it")
    return rows


def scan_login_items(app_items, enabled):
    if not enabled:
        gap("Login items", "skipped (--no-login-items)")
        return []
    r = run(LOGIN_ITEMS_CMD, timeout=60)
    if not r or r[2] != 0:
        gap("Login items", "System Events query failed or was denied: " + ((r[1].strip()[:120]) if r else "osascript missing"))
        return []
    out = []
    for p in [x.strip() for x in r[0].strip().split(", ") if x.strip()]:
        owner = next((a for a in app_items if is_ancestor(a["path"], p.rstrip("/"))), None)
        cls = owner["cls"] if owner else (RETAIN if protected_reason_static(p) else REVIEW)
        it = add("Login item", os.path.basename(p.rstrip("/")), None, cls, MED, size=0, protect=False,
                 deps=("app: " + owner["name"]) if owner else "",
                 action="System Settings > General > Login Items: remove from 'Open at Login'",
                 notes="opens at login: " + home_rel(p))
        out.append(it)
    gap("Background Task Management", "the full 'Allow in the Background' list needs admin (sfltool dumpbtm); "
        "check System Settings > General > Login Items & Extensions by eye")
    return out


def top_processes(n=30):
    r = run(["ps", "-axo", "pid=,rss=,comm="])
    rows = []
    if r:
        for line in r[0].splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) == 3 and parts[1].isdigit():
                rows.append((int(parts[1]) * 1024, parts[0], parts[2]))
    rows.sort(reverse=True)
    return rows[:n]


# ---------------------------------------------------------------- 10. disk overview
def disk_overview():
    info = {}
    r = run(["df", "-k", "/System/Volumes/Data" if Path("/System/Volumes/Data").exists() else "/"])
    if r:
        lines = r[0].splitlines()
        if len(lines) > 1:
            f = lines[1].split()
            info.update(total=int(f[1]) * 1024, used=int(f[2]) * 1024, free=int(f[3]) * 1024)
    r = run(["diskutil", "info", "/"])
    if r:
        for line in r[0].splitlines():
            for key in ("Container Total Space", "Container Free Space", "Volume Used Space", "Purgeable"):
                if line.strip().startswith(key):
                    info[key] = line.split(":", 1)[1].strip().split("(")[0].strip()
    r = run(["tmutil", "listlocalsnapshots", "/"])
    if r:
        info["local_snapshots"] = len([l for l in r[0].splitlines() if "com.apple" in l])
    r = run(["sw_vers"])
    if r:
        info["macos"] = " ".join(l.split(":", 1)[1].strip() for l in r[0].splitlines() if ":" in l)
    r = run(["scutil", "--get", "ComputerName"])
    if r:
        info["computer"] = r[0].strip()
    return info


# ---------------------------------------------------------------- report
def outermost(items):
    res = []
    for it in sorted(items, key=lambda x: len(x["path"]) if x["path"] else 10 ** 6):
        if it["path"] and any(o["path"] and is_ancestor(o["path"], it["path"]) for o in res):
            continue
        res.append(it)
    return res


def recover_bytes(it):
    return it.get("recover", it["size"]) or 0


def esc(s):
    return str(s).replace("|", "\\|").replace("\n", " ")


def write_report(out, disk, procs, large, home_total, lib_total):
    for it in ITEMS:
        it.setdefault("recover", it["size"])
        if it["extra"].get("container"):
            it["recover"] = 0
    real = [i for i in ITEMS if not i["extra"].get("container")]
    rem = sorted([i for i in real if i["cls"] == REMOVE], key=lambda x: -recover_bytes(x))
    rev = sorted([i for i in real if i["cls"] == REVIEW], key=lambda x: -x["size"])
    ret = sorted([i for i in real if i["cls"] == RETAIN], key=lambda x: -x["size"])
    containers = sorted([i for i in ITEMS if i["extra"].get("container")], key=lambda x: -x["size"])
    for n, i in enumerate(containers, 1):
        i["id"] = "M-%02d" % n
    for n, i in enumerate(rem, 1):
        i["id"] = "R-%02d" % n
    for n, i in enumerate(rev, 1):
        i["id"] = "V-%02d" % n
    for n, i in enumerate(ret, 1):
        i["id"] = "K-%02d" % n
    # recoverable: REMOVE items with no REMOVE ancestor (apps count app + Library items; paths dedupe)
    rem_top = outermost([i for i in rem if i["path"]]) + [i for i in rem if not i["path"]]
    seen_assoc = set()
    recoverable = 0
    for i in rem_top:
        b = i["size"]
        for a in i["extra"].get("assoc", []):
            if a not in seen_assoc and not any(x["path"] and is_ancestor(x["path"], a) for x in rem_top if x is not i):
                seen_assoc.add(a)
                b += _size_cache.get(a, (0, False))[0] or 0
        i["recover"] = b
        recoverable += b
    # Ollama manifest sizes can share layers: never claim more than the store holds on disk
    store = next((c for c in ITEMS if c["name"].startswith("Ollama model store")), None)
    oll = [i for i in rem_top if i["category"] == "Local AI model: Ollama"]
    if store and oll:
        excess = sum(i["recover"] for i in oll) - store["size"]
        if excess > 0:
            recoverable -= excess
    rev_top = outermost([i for i in rev if i["path"]]) + [i for i in rev if not i["path"]]
    review_pot = sum(i["size"] for i in rev_top) - sum(
        r["size"] for r in rem_top if r["path"] and any(v["path"] and is_ancestor(v["path"], r["path"]) for v in rev_top))
    rem = sorted(rem, key=lambda x: -recover_bytes(x))
    for n, i in enumerate(rem, 1):
        i["id"] = "R-%02d" % n
    partial = any(i["partial"] for i in ITEMS) or GAPS

    L = []
    w = L.append
    w("# Mac Storage and Software Audit (read-only)")
    w("")
    w("- Computer: %s; macOS %s" % (disk.get("computer", "?"), disk.get("macos", "?")))
    w("- Run: %s" % dt.datetime.now().strftime("%Y-%m-%d %H:%M %Z").strip())
    w("- Mode: READ-ONLY. Nothing was deleted, moved, uninstalled, unloaded or disabled. "
      "The only write is this report folder.")
    if partial:
        w("- Coverage: PARTIAL in places (see Gaps). Sizes marked `≥` are lower bounds. "
          "Give Terminal Full Disk Access and re-run for complete numbers.")
    w("")
    w("## 1. Summary")
    w("")
    w("| Measure | Value |")
    w("|---|---|")
    if disk.get("total"):
        w("| Data volume | %s used of %s; %s free |" % (hb(disk["used"]), hb(disk["total"]), hb(disk["free"])))
    for k in ("Container Free Space", "Purgeable"):
        if k in disk:
            w("| %s | %s |" % (k, disk[k]))
    if "local_snapshots" in disk:
        w("| Time Machine local snapshots | %d (macOS frees these automatically) |" % disk["local_snapshots"])
    w("| Home folder total | %s |" % hb(home_total))
    w("| ~/Library total | %s |" % hb(lib_total))
    w("| Items inventoried | %d (RETAIN %d, REMOVE %d, REVIEW %d) |" % (len(ITEMS), len(ret), len(rem), len(rev)))
    w("| **Recoverable now (REMOVE, de-duplicated)** | **%s** |" % hb(recoverable))
    w("| Further potential if REVIEW items are cleared | up to %s |" % hb(max(review_pot, 0)))
    w("")
    w("### Key insights")
    w("")
    for i in rem[:5]:
        w("- %s %s: %s recoverable (%s risk)." % (i["id"], esc(i["name"]), hb(recover_bytes(i)), i["risk"]))
    big_rev = rev[:3]
    for i in big_rev:
        w("- %s %s: %s waiting on a decision. %s" % (i["id"], esc(i["name"]), hb(i["size"]), esc(i["notes"].split(";")[0])))
    w("- Protected and untouched: %d items (OpenClaw, agent bus, credentials, active repositories, "
      "production launchd jobs, Zoho/WorkDrive, Claude, video production)." % len([i for i in ret if i["protected"]]))
    w("")
    w("## 2. Consolidated removal plan (REMOVE, sorted by recoverable storage)")
    w("")
    w("Nothing below has been done. Approve by ID (for example: \"approve R-01, R-03 to R-07\"). "
      "Method follows the repository rule \"archive instead of delete\": items go to the Trash "
      "(hold 7 days before emptying) and launchd plists go to an archive folder.")
    w("")
    w("| ID | Item | Category | Recoverable | Risk | Dependencies | Method (proposed, not run) | Why |")
    w("|---|---|---|---|---|---|---|---|")
    run_total = 0
    for i in rem:
        run_total += recover_bytes(i)
        w("| %s | %s | %s | %s%s | %s | %s | `%s` | %s |" % (
            i["id"], esc(i["name"]), esc(i["category"]), "≥" if i["partial"] else "", hb(recover_bytes(i)),
            i["risk"], esc(i["deps"] or "none found"), esc(i["action"]), esc(i["notes"])))
    w("")
    w("Cumulative total of the rows above may exceed the de-duplicated figure in the summary where items overlap.")
    w("")
    w("## 3. REVIEW queue (decision needed, sorted by size)")
    w("")
    w("| ID | Item | Category | Size | Risk | Dependencies | Question to resolve / proposed method |")
    w("|---|---|---|---|---|---|---|")
    for i in rev:
        w("| %s | %s | %s | %s%s | %s | %s | %s. Method: `%s` |" % (
            i["id"], esc(i["name"]), esc(i["category"]), "≥" if i["partial"] else "", hb(i["size"]), i["risk"],
            esc(i["deps"] or "none found"), esc(i["notes"]), esc(i["action"] or "n/a")))
    w("")
    w("## 4. RETAIN (protected and essential)")
    w("")
    w("| ID | Item | Category | Size | Why retained |")
    w("|---|---|---|---|---|")
    for i in ret:
        w("| %s | %s | %s | %s%s | %s |" % (i["id"], esc(i["name"]), esc(i["category"]),
                                          "≥" if i["partial"] else "", hb(i["size"]), esc(i["notes"])))
    w("")
    w("## 5. Storage map (folder totals, informational)")
    w("")
    w("These totals contain items listed above; they are not counted again.")
    w("")
    w("| ID | Folder | Size | Class | Note |")
    w("|---|---|---|---|---|")
    for i in containers:
        w("| %s | %s | %s%s | %s | %s |" % (i["id"], esc(i["name"]), "≥" if i["partial"] else "", hb(i["size"]), i["cls"], esc(i["notes"])))
    w("")
    w("## 6. Startup and background processes")
    w("")
    svc = [i for i in ITEMS if i["category"] in ("Background service", "Login item")]
    w("| ID | Label / item | Class | Program | State and triggers |")
    w("|---|---|---|---|---|")
    for i in sorted(svc, key=lambda x: (x["cls"], x["name"])):
        w("| %s | %s | %s | %s | %s |" % (i["id"], esc(i["name"]), i["cls"], esc(i["deps"]), esc(i["notes"])))
    w("")
    w("### Largest resident processes (memory)")
    w("")
    w("| PID | Memory | Process | Protected? |")
    w("|---|---|---|---|")
    for rss, pid, comm in procs:
        w("| %s | %s | %s | %s |" % (pid, hb(rss), esc(home_rel(comm)), "yes" if protected_reason_static(comm) else ""))
    w("")
    w("## 7. Files over 1 GB in the home folder")
    w("")
    if not large:
        w("- None found, or the search was skipped (--quick).")
    else:
        w("| Size | File | Covered by item |")
        w("|---|---|---|")
        for p, s in large[:60]:
            cov = next((i["id"] for i in sorted(ITEMS, key=lambda x: -len(x["path"])) if i["path"] and is_ancestor(i["path"], p)), "")
            w("| %s | %s | %s |" % (hb(s), esc(home_rel(p)), cov))
    w("")
    w("## 8. Gaps and limits")
    w("")
    if not GAPS:
        w("- None recorded.")
    for where, why in GAPS:
        w("- %s: %s" % (esc(where), esc(why)))
    w("- Apps launched only by helpers may show no last-used date; these are REVIEW, never REMOVE.")
    w("- Homebrew dependency data comes from `brew info --installed`; run `brew autoremove --dry-run` before removing formulae.")
    w("")
    w("## 9. Approval and next steps")
    w("")
    w("1. Approve REMOVE items by ID. Each approved item is removed with the method shown, one at a time, "
      "with before/after free space recorded.")
    w("2. Answer the REVIEW questions; each answered item becomes RETAIN or REMOVE.")
    w("3. Credentials, Keychain items, launchd production jobs, OpenClaw and the agent bus stay out of scope; "
      "any change there is escalated to Damian per CLAUDE.md.")
    (out / "report.md").write_text("\n".join(L) + "\n")

    with open(out / "inventory.csv", "w", newline="") as f:
        cw = csv.writer(f)
        cw.writerow(["id", "class", "category", "name", "path", "size_bytes", "size", "size_is_lower_bound",
                     "recoverable_bytes", "risk", "protected", "dependencies", "proposed_method", "notes"])
        for i in sorted(ITEMS, key=lambda x: (x["id"][:1], x["id"])):
            cw.writerow([i["id"], i["cls"], i["category"], i["name"], home_rel(i["path"]) if i["path"] else "",
                         i["size"], hb(i["size"]), i["partial"], recover_bytes(i) if i["cls"] == REMOVE else 0,
                         i["risk"], i["protected"], i["deps"], i["action"], i["notes"]])
    with open(out / "inventory.json", "w") as f:
        json.dump(dict(disk=disk, recoverable_bytes=recoverable, review_potential_bytes=review_pot,
                       gaps=GAPS, items=[{k: v for k, v in i.items() if k != "extra"} for i in ITEMS]),
                  f, indent=1, default=str)
    return recoverable, review_pot, len(rem), len(rev), len(ret)


# ---------------------------------------------------------------- main
def main():
    global HOME, SYS, APP_DIRS, OC_TEXT
    ap = argparse.ArgumentParser(description="Read-only Mac storage and software audit")
    ap.add_argument("--out", help="report folder (default ~/Desktop/Mac-Audit-<timestamp>)")
    ap.add_argument("--quick", action="store_true", help="skip the whole-home >1 GB file search")
    ap.add_argument("--no-login-items", action="store_true", help="skip the System Events login-item query")
    ap.add_argument("--home", help=argparse.SUPPRESS)       # test hooks
    ap.add_argument("--system-root", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.home:
        HOME = Path(args.home).resolve()
    if args.system_root:
        SYS = Path(args.system_root).resolve()
    APP_DIRS = [SYS / "Applications", HOME / "Applications"]
    if sys.platform != "darwin" and not args.home:
        print("This audit is for macOS. (Linux runs need --home and --system-root test paths.)")
        return 2
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out = Path(os.path.expanduser(args.out)) if args.out else HOME / "Desktop" / ("Mac-Audit-" + stamp)
    if out.exists() and any(out.iterdir()):
        print("Refusing to write into a non-empty folder: %s" % out)
        return 2
    try:
        with open(HOME / ".openclaw/openclaw.json", errors="replace") as f:
            OC_TEXT = f.read()
    except OSError:
        gap("~/.openclaw/openclaw.json", "not readable; model-in-use checks default to 'no'")

    def step(msg):
        print("[%s] %s" % (dt.datetime.now().strftime("%H:%M:%S"), msg), flush=True)

    step("launchd jobs (production references)")
    jobs = scan_launchd_prepass()
    step("Homebrew")
    cask_apps, _ = scan_brew()
    step("Library index")
    lib_idx = build_lib_index()
    step("applications and their Library files (sizes take a while)")
    claimed = scan_apps(cask_apps, lib_idx, jobs)
    app_items = [i for i in ITEMS if i["category"] == "Application"]
    step("development environments")
    scan_dev(jobs)
    step("local AI models")
    scan_models()
    step("repositories")
    scan_repos(jobs)
    step("caches and Library leftovers")
    scan_library(claimed, app_items)
    step("hidden folders and user data")
    scan_hidden()
    scan_home_data()
    step("background services and login items")
    scan_services(jobs, app_items)
    scan_login_items(app_items, not args.no_login_items)
    procs = top_processes()
    large = []
    if not args.quick:
        step("files over 1 GB (whole home folder)")
        large = scan_large_files()
    step("totals")
    home_total, _ = du(HOME)
    lib_total, _ = du(HOME / "Library")
    disk = disk_overview()
    out.mkdir(parents=True, exist_ok=True)
    rec, pot, nrem, nrev, nret = write_report(out, disk, procs, large, home_total, lib_total)
    step("done")
    print("\nRecoverable now (REMOVE): %s across %d items" % (hb(rec), nrem))
    print("Further potential (REVIEW): up to %s across %d items" % (hb(max(pot, 0)), nrev))
    print("Retained: %d items" % nret)
    print("Report: %s" % (out / "report.md"))
    print("Nothing was deleted, moved, uninstalled or disabled.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
