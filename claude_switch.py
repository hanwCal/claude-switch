#!/usr/bin/python3
"""claude-switch: move the Claude desktop app to another account in one step.

Each run quits Claude, keeps the current account's sign-in, puts the chosen account's
saved sign-in in place, brings the newest copy of every Code session from every local
account into the chosen account's sidebar, and reopens Claude.

  claude-switch               pick an account (Enter takes the one with the most usage left)
  claude-switch work          switch straight to an account (label, email or id prefix)
  claude-switch sync          stay on this account; refresh its sidebar and reopen
  claude-switch add           sign in one more account once (the others stay signed in)
  claude-switch list          accounts, saved sign-ins, last usage the app saw
  claude-switch label 1a2b personal
Options: --dry-run shows the plan and changes nothing; --gui reports with notifications.

An account with no saved sign-in gets Claude's sign-in page once; the run finishes by
itself after you sign in. Do not use the app's own "Sign out" to change accounts: it ends
that sign-in on Anthropic's side, and that account then needs one more sign-in here.
"""
import argparse, base64, collections, ctypes, glob, json, os, re, shutil, sqlite3, subprocess, sys, time

HOME = os.path.expanduser("~")
APP = os.environ.get("CLAUDE_SWITCH_APP_DIR", f"{HOME}/Library/Application Support/Claude")
SESS = f"{APP}/claude-code-sessions"
COOKIES = f"{APP}/Cookies"
CONFIG = f"{APP}/config.json"
PRESETS = f"{APP}/ccd-session-presets.json"
USAGE = f"{APP}/plan-usage-history.json"
LOGS = os.environ.get("CLAUDE_SWITCH_LOG_DIR", f"{HOME}/Library/Logs/Claude")
MAINLOG = f"{LOGS}/main.log"
PROJECTS = f"{HOME}/.claude/projects"
STATE = os.environ.get("CLAUDE_SWITCH_STATE_DIR", f"{HOME}/Library/Application Support/claude-switch")
REGISTRY = f"{STATE}/accounts.json"
RUNLOG = f"{HOME}/Library/Logs/claude-switch.log"
BUNDLE = "com.anthropic.claudefordesktop"
APP_BIN = "/Applications/Claude.app/Contents/MacOS/Claude"
NO_APP = os.environ.get("CLAUDE_SWITCH_NO_APP") == "1"  # tests: never quit or open the real app
HOSTS = ("claude.ai", ".claude.ai")
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SIGNED_IN = re.compile(r"Login-state transition \(loggedOut: \w+ → false, uuid: \S+ → ([0-9a-f-]{36})\)")
CACHE_KEY = re.compile(r"cacheKey=acct:([0-9a-f-]{36})\|[^:]+:([0-9a-f-]{36})")
KEEP_BACKUPS = 10
GUI = False


# ---------- small helpers ----------

def say(msg):
    print(msg, flush=True)


def notify(msg):
    say(msg)
    if GUI:
        osa(f'display notification {aq(msg)} with title "Claude Switch"')


def fail(msg):
    if GUI:
        osa(f'display alert "Claude Switch" message {aq(msg)} as warning')
    sys.exit("claude-switch: " + msg)


def aq(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def osa(script, wait=True):
    if wait:
        return subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    subprocess.Popen(["osascript", "-e", script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def load(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def dump(path, data, indent=1):
    tmp = path + ".claude-switch-tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=indent, ensure_ascii=False)
    os.replace(tmp, path)


def ago(ms):
    s = time.time() - ms / 1000
    return f"{int(s / 60)}m ago" if s < 3600 else f"{int(s / 3600)}h ago" if s < 172800 else f"{int(s / 86400)}d ago"


# ---------- the Claude app ----------

def app_running():
    if NO_APP:
        return False
    out = subprocess.run(["ps", "-axo", "comm="], capture_output=True, text=True).stdout
    return any(line.strip() == APP_BIN for line in out.splitlines())


def quit_app(timeout=150):
    if not app_running():
        return
    say("Quitting Claude...")
    osa(f'tell application id "{BUNDLE}" to quit', wait=False)
    t0, told = time.time(), False
    while app_running():
        if time.time() - t0 > timeout:
            fail("Claude is still open, so nothing was changed. If it asks whether to quit, "
                 "choose Quit anyway, then run claude-switch again.")
        if not told and time.time() - t0 > 6:
            notify("Waiting for Claude to quit. If it asks, choose Quit anyway (Cancel stops the switch).")
            told = True
        time.sleep(0.5)
    time.sleep(1)


def open_app():
    if not NO_APP:
        subprocess.run(["open", "-b", BUNDLE])


def current_account():
    return (load(CONFIG, {}) or {}).get("lastKnownAccountUuid")


def log_size():
    try:
        return os.path.getsize(MAINLOG)
    except OSError:
        return 0


def log_since(offset):
    try:
        with open(MAINLOG, "rb") as f:
            if os.path.getsize(MAINLOG) < offset:  # rotated
                offset = 0
            f.seek(offset)
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def log_org(acct, text):
    """The org Claude used most for this account in a stretch of its log."""
    c = collections.Counter(o for a, o in CACHE_KEY.findall(text) if a == acct)
    return c.most_common(1)[0][0] if c else None


def last_run_log():
    text = log_since(0)
    i = text.rfind("] Starting app")
    return text[i:] if i >= 0 else text


# ---------- sign-ins (claude.ai cookies) ----------

def read_signin():
    con = sqlite3.connect(COOKIES, timeout=10)
    try:
        con.row_factory = sqlite3.Row
        rows = con.execute("select * from cookies where host_key in (?,?)", HOSTS).fetchall()
    finally:
        con.close()
    return [{k: ({"b64": base64.b64encode(r[k]).decode()} if isinstance(r[k], bytes) else r[k])
             for k in r.keys()} for r in rows]


def signed_in(rows):
    return any(r.get("name", "").startswith("sessionKey") for r in rows)


def write_signin(rows):
    """Replace every claude.ai cookie with the saved set. Claude must be quit."""
    con = sqlite3.connect(COOKIES, timeout=10)
    try:
        info = con.execute("pragma table_info(cookies)").fetchall()
        cols = [c[1] for c in info]
        blank = {c[1]: (b"" if "BLOB" in c[2].upper() else "" if "TEXT" in c[2].upper() else 0) for c in info}
        con.execute("delete from cookies where host_key in (?,?)", HOSTS)
        for r in rows:
            vals = []
            for c in cols:
                v = r.get(c)
                if isinstance(v, dict):
                    v = base64.b64decode(v["b64"])
                vals.append(blank[c] if v is None else v)
            con.execute(f"insert or replace into cookies ({','.join(cols)}) values ({','.join('?' * len(cols))})", vals)
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def clear_signin():
    con = sqlite3.connect(COOKIES, timeout=10)
    try:
        con.execute("delete from cookies where host_key in (?,?) and (name like 'sessionKey%' "
                    "or name in ('lastActiveOrg','routingHint'))", HOSTS)
        con.commit()
    finally:
        con.close()


def signin_path(acct):
    return f"{STATE}/signins/{acct}.json"


# ---------- accounts ----------

def registry():
    reg = load(REGISTRY, {}) or {}
    accts = reg.setdefault("accounts", {})
    if os.path.isdir(SESS):
        for a in os.listdir(SESS):
            if UUID.match(a):
                accts.setdefault(a, {})
    return reg


def save_registry(reg):
    private_state()
    dump(REGISTRY, reg)


def name_of(reg, acct):
    i = reg["accounts"].get(acct, {})
    return i.get("label") or (i.get("email") or "").split("@")[0] or acct[:8]


def resolve(reg, q):
    q = q.lower()
    hits = [a for a, i in reg["accounts"].items()
            if q in ((i.get("label") or "").lower(), (i.get("email") or "").lower(),
                     (i.get("email") or "").split("@")[0].lower()) or a.startswith(q)]
    if len(hits) != 1:
        fail(f"{q!r} matches {[name_of(reg, a) for a in hits] or 'no account'}; see claude-switch list")
    return hits[0]


def find_email(acct):
    if os.environ.get("CLAUDE_CODE_ACCOUNT_UUID") == acct and os.environ.get("CLAUDE_CODE_USER_EMAIL"):
        return os.environ["CLAUDE_CODE_USER_EMAIL"]
    em = re.compile(rb"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
    count = collections.Counter()
    for root in ("Local Storage", "IndexedDB"):
        for dp, _, fs in os.walk(f"{APP}/{root}"):
            for f in fs:
                p = os.path.join(dp, f)
                try:
                    if os.path.getsize(p) > 50_000_000:
                        continue
                    with open(p, "rb") as fh:
                        b = fh.read()
                except OSError:
                    continue
                for m in re.finditer(re.escape(acct.encode()), b):
                    for e in em.findall(b[max(0, m.start() - 600):m.end() + 600]):
                        count[e.decode().lower()] += 1
    return count.most_common(1)[0][0] if count else None


def newest_folder(acct):
    best = None
    for f in glob.glob(f"{SESS}/{acct}/*/local_*.json"):
        m = os.path.getmtime(f)
        if best is None or m > best[0]:
            best = (m, os.path.basename(os.path.dirname(f)))
    return best[1] if best else None


def org_now(acct):
    """The org the app was just using for this account (the folder its sidebar reads)."""
    if os.environ.get("CLAUDE_CODE_ACCOUNT_UUID") == acct and os.environ.get("CLAUDE_CODE_ORGANIZATION_UUID"):
        return os.environ["CLAUDE_CODE_ORGANIZATION_UUID"]
    return log_org(acct, last_run_log()) or newest_folder(acct)


_ALL_LOGS = []


def all_logs():
    if not _ALL_LOGS:
        for p in glob.glob(f"{LOGS}/main*.log"):
            with open(p, errors="replace") as f:
                _ALL_LOGS.append(f.read())
    return "".join(_ALL_LOGS)


def org_guess(reg, acct):
    return reg["accounts"].get(acct, {}).get("org") or log_org(acct, all_logs()) or newest_folder(acct)


def save_current(reg, acct, org=None):
    rows = read_signin()
    if not signed_in(rows):
        say(f"Claude was not signed in, so no sign-in was saved for {name_of(reg, acct)}.")
        return False
    os.makedirs(f"{STATE}/signins", mode=0o700, exist_ok=True)
    dump(signin_path(acct), {"account": acct, "saved_at": int(time.time() * 1000), "cookies": rows})
    info = reg["accounts"].setdefault(acct, {})
    info["org"] = org or org_now(acct) or info.get("org")
    info["email"] = info.get("email") or find_email(acct)
    info["saved_at"] = int(time.time() * 1000)
    save_registry(reg)
    say(f"Saved the sign-in for {name_of(reg, acct)}.")
    return True


def usage(org):
    s = [x for x in (load(USAGE, {}) or {}).get("samples", []) if x.get("org") == org and x.get("u")]
    return max(s, key=lambda x: x["t"]) if s else None


def pressure(sample):
    """How close the last sample was to a limit, counting resets since then (0 = fresh)."""
    if not sample:
        return 50
    age_h = (time.time() * 1000 - sample["t"]) / 3_600_000
    u = sample["u"]
    return max(u.get("sd", 0) if age_h < 168 else 0, u.get("fh", 0) if age_h < 5 else 0)


def usage_text(sample):
    if not sample:
        return "usage not seen"
    u = sample["u"]
    parts = [f"week {u['sd']}%"] if "sd" in u else []
    parts += [f"5h {u['fh']}%"] if "fh" in u else []
    return f"{' · '.join(parts) or 'usage'} ({ago(sample['t'])})"


def rows_for_menu(reg):
    cur = current_account()
    out = []
    for a, i in reg["accounts"].items():
        saved = os.path.exists(signin_path(a))
        if a != cur and not saved and not i.get("email") and not newest_folder(a):
            continue  # an account the app saw once and never used for Code
        smp = usage(org_guess(reg, a))
        state = "signed in now" if a == cur else "ready" if saved else "needs one sign-in"
        out.append({"acct": a, "name": name_of(reg, a), "email": i.get("email") or "", "state": state,
                    "current": a == cur, "saved": saved, "usage": usage_text(smp), "pressure": pressure(smp)})
    out.sort(key=lambda r: (not r["current"], not r["saved"], r["pressure"]))
    return out


def default_target(rows):
    others = [r for r in rows if not r["current"]]
    ready = [r for r in others if r["saved"]] or others
    return min(ready, key=lambda r: r["pressure"]) if ready else None


# ---------- sessions ----------

_LIBC = []


def clone(src, dst, data=None):
    tmp = dst + ".claude-switch-tmp"
    if os.path.lexists(tmp):
        os.unlink(tmp)
    if data is not None:
        dump(tmp, data, indent=None)
    else:
        if not _LIBC:
            _LIBC.append(ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True))
        if _LIBC[0].clonefile(src.encode(), tmp.encode(), 0) != 0:
            shutil.copy2(src, tmp)
    st = os.stat(src)
    os.utime(tmp, (st.st_atime, st.st_mtime))
    os.replace(tmp, dst)


def sync_plan(acct, org):
    """Newest copy of every session, for each sidebar folder of this account."""
    folders = {org} if org else set()
    for d in glob.glob(f"{SESS}/{acct}/*"):
        if os.path.isdir(d) and glob.glob(f"{d}/local_*.json"):
            folders.add(os.path.basename(d))
    have = set()
    for d in glob.glob(f"{PROJECTS}/*"):
        try:
            have.update(n[:-6] for n in os.listdir(d) if n.endswith(".jsonl"))
        except OSError:
            pass
    copies = collections.defaultdict(dict)  # file name -> {folder path: (rank, path, meta)}
    for f in glob.glob(f"{SESS}/*/*/local_*.json"):
        d = load(f)
        if not isinstance(d, dict):
            continue
        meta = {k: d.get(k) for k in ("title", "cliSessionId", "isStarred", "isArchived", "lastActivityAt")}
        copies[os.path.basename(f)][os.path.dirname(f)] = ((d.get("lastActivityAt") or 0, os.path.getmtime(f)), f, meta)
    plan = []
    for folder in sorted(folders):
        out = f"{SESS}/{acct}/{folder}"
        deleted = {n[8:] for n in os.listdir(out) if n.startswith("deleted_")} if os.path.isdir(out) else set()
        for name, where in copies.items():
            rank, src, meta = max(where.values(), key=lambda x: x[0])
            if name[6:-5] in deleted or meta["cliSessionId"] not in have:
                continue
            mine = where.get(out)
            if mine is None:
                plan.append(("add", folder, name, src, meta, False))
            elif (meta["lastActivityAt"] or 0) > (mine[2]["lastActivityAt"] or 0):  # newer work elsewhere
                plan.append(("update", folder, name, src, meta, bool(mine[2]["isStarred"] and not meta["isStarred"])))
    return sorted(folders), plan


def per_folder(folders, plan):
    return ", ".join(f"{f[:8]} +{sum(1 for p in plan if p[1] == f and p[0] == 'add')} "
                     f"~{sum(1 for p in plan if p[1] == f and p[0] == 'update')}" for f in folders)


def apply_sync(acct, plan):
    for kind, folder, name, src, meta, keep_star in plan:
        out = f"{SESS}/{acct}/{folder}"
        os.makedirs(out, mode=0o700, exist_ok=True)
        data = None
        if keep_star:
            data = load(src)
            data["isStarred"] = True
        clone(src, f"{out}/{name}", data)


def presets_to_add(acct):
    p = load(PRESETS) or {}
    by = p.get("byAccount", {})
    have = {x.get("id") for x in by.get(acct, {}).get("presets", [])}
    new = []
    for a, v in by.items():
        for x in v.get("presets", []) if a != acct else []:
            if x.get("id") and x["id"] not in have:
                new.append(x)
                have.add(x["id"])
    return p, new


def apply_presets(acct):
    p, new = presets_to_add(acct)
    if new:
        t = p.setdefault("byAccount", {}).setdefault(acct, {"presets": [], "builtIns": {}, "seededFromDraft": True})
        t.setdefault("presets", []).extend(new)
        dump(PRESETS, p, indent="\t")
    return len(new)


def private_state():
    os.makedirs(STATE, exist_ok=True)
    os.chmod(STATE, 0o700)  # saved sign-ins and cookie backups live here


def backup(acct):
    private_state()
    bk = f"{STATE}/backups/{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    os.makedirs(f"{bk}/claude-code-sessions", mode=0o700)
    if os.path.isdir(f"{SESS}/{acct}"):
        subprocess.run(["cp", "-Rcp", f"{SESS}/{acct}", f"{bk}/claude-code-sessions/"], check=True)
    for p in (COOKIES, PRESETS):
        if os.path.exists(p):
            shutil.copy2(p, bk)
    old = sorted(glob.glob(f"{STATE}/backups/*"))[:-KEEP_BACKUPS]
    for o in old:
        shutil.rmtree(o, ignore_errors=True)
    return bk


def sync_into(reg, acct, org=None):
    org = org or org_guess(reg, acct)
    folders, plan = sync_plan(acct, org)
    if not folders:
        say(f"{name_of(reg, acct)} has no sidebar folder yet; open one Code session there, then run claude-switch sync.")
        return 0, 0
    apply_sync(acct, plan)
    added = sum(p[0] == "add" for p in plan)
    say(f"Sidebar of {name_of(reg, acct)}: {added} sessions added, {len(plan) - added} updated "
        f"(main folder {org[:8] if org else '?'}; {per_folder(folders, plan)}).")
    n = apply_presets(acct)
    if n:
        say(f"Added {n} project preset(s).")
    return added, len(plan) - added


# ---------- flows ----------

def detach_if_inside_claude():
    """Started from a chat inside Claude: keep running after Claude quits."""
    if not (os.environ.get("CLAUDECODE") or GUI) or NO_APP:
        return
    say(f"Claude will quit and reopen in a moment. Progress: {RUNLOG}")
    sys.stdout.flush()
    if os.fork():
        os._exit(0)
    os.setsid()
    if os.fork():
        os._exit(0)
    fd = os.open(RUNLOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
    say(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} claude-switch {' '.join(sys.argv[1:])}")


def wait_for(offset, want, timeout):
    """After opening Claude: 'ok' once it is signed in as want, 'login' at the sign-in page."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        text = log_since(offset)
        m = SIGNED_IN.findall(text)
        if (m and m[-1] == want) or (current_account() == want and "Account details received" in text):
            return "ok"
        if "at the login page" in text and want not in m:
            return "login"
        time.sleep(1)
    return "timeout"


def wait_for_sign_in(offset, before, timeout=900):
    """The account signed in after Claude showed its sign-in page (or any other account)."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        text = log_since(offset)
        i = text.find("at the login page")
        m = SIGNED_IN.findall(text[i:] if i >= 0 else text)
        if m and (i >= 0 or m[-1] != before):
            return m[-1]
        time.sleep(2)
    return None


def finish_after_sign_in(reg, offset, hint):
    notify(f"Sign in to {hint} in the Claude window. Claude restarts with all sessions once you are in.")
    acct = wait_for_sign_in(offset, current_account())
    if not acct:
        fail("No sign-in within 15 minutes. Run claude-switch again when ready.")
    notify(f"Signed in as {name_of(reg, acct)}. Restarting Claude with all sessions in a moment...")
    time.sleep(20)  # let it settle so the log shows which org it uses
    org = log_org(acct, log_since(offset))
    quit_app()
    save_current(reg, acct, org)
    sync_into(reg, acct, org)
    open_app()
    notify(f"Claude is on {name_of(reg, acct)} with all sessions in the sidebar.")


def switch(reg, target, dry):
    cur = current_account()
    if not cur:
        fail("Claude has no account on record. Open Claude, sign in, then run this again.")
    same, saved = target == cur, os.path.exists(signin_path(target))
    who = name_of(reg, target)
    if dry:
        org = org_guess(reg, target)
        folders, plan = sync_plan(target, org)
        added = sum(p[0] == "add" for p in plan)
        say(f"Now on {name_of(reg, cur)}; {'stay there' if same else 'switch to ' + who}"
            f"{'' if same or saved else ' (no saved sign-in yet: Claude will show its sign-in page once)'}.")
        say(f"Sidebar of {who}: main folder {org[:8] if org else 'unknown'}; add/update per folder: "
            f"{per_folder(folders, plan) or 'none yet'}; {len(presets_to_add(target)[1])} presets to add.")
        for kind, folder, name, src, meta, _ in sorted(plan, key=lambda p: -(p[4]['lastActivityAt'] or 0))[:12]:
            say(f"  {'+' if kind == 'add' else '~'} {folder[:8]} {meta['title']}")
        say("Dry run: nothing changed.")
        return
    detach_if_inside_claude()
    quit_app()
    bk = backup(target)
    if os.path.exists(COOKIES) and cur:
        save_current(reg, cur)
    offset = log_size()
    if same or saved:
        if not same:
            write_signin(load(signin_path(target))["cookies"])
        sync_into(reg, target)
        open_app()
        if NO_APP:
            return say(f"(test) {who} ready; backup {bk}")
        result = wait_for(offset, target, 90)
        if result == "ok":
            return notify(f"Claude is on {who} with all sessions in the sidebar.")
        if result == "login":
            return finish_after_sign_in(reg, offset, who)
        return notify(f"Claude reopened for {who}; check it signed in (backup: {bk}).")
    clear_signin()
    open_app()
    if NO_APP:
        return say(f"(test) sign-in page for {who}; backup {bk}")
    finish_after_sign_in(reg, offset, who)


def add(reg, dry):
    if dry:
        return say("Would save the current sign-in, show Claude's sign-in page, and finish after you sign in.")
    cur = current_account()
    detach_if_inside_claude()
    quit_app()
    backup(cur or "none")
    if cur:
        save_current(reg, cur)
    offset = log_size()
    clear_signin()
    open_app()
    if not NO_APP:
        finish_after_sign_in(reg, offset, "the other account")


def show_list(reg):
    for r in rows_for_menu(reg):
        say(f"{'*' if r['current'] else ' '} {r['name']:<10} {r['email']:<24} {r['acct'][:8]}  "
            f"{r['state']:<17} {r['usage']}")


def menu(reg):
    """For the Claude Switch app: default key, then key<TAB>label lines."""
    rows = rows_for_menu(reg)
    d = default_target(rows)
    cur = next((r for r in rows if r["current"]), None)
    lines = [(r["acct"], f"{r['name']}{'  ' + r['email'] if r['email'] else ''}  ·  {r['usage']}"
              + ("" if r["saved"] else "  ·  sign in once")) for r in rows if not r["current"]]
    lines.append(("sync", f"Stay on {cur['name'] if cur else 'this account'}, refresh the sidebar"))
    lines.append(("add", "Sign in another account..."))
    print(d["acct"] if d else "sync")
    for k, label in lines:
        print(f"{k}\t{label}")


def pick(reg):
    rows = rows_for_menu(reg)
    d = default_target(rows)
    others = [r for r in rows if not r["current"]]
    show_list(reg)
    say("")
    for n, r in enumerate(others, 1):
        say(f"  {n}) {r['name']}  {r['usage']}{'' if r['saved'] else '  (sign in once)'}")
    say("  s) stay here, refresh the sidebar\n  a) sign in another account")
    ans = input(f"Switch to [Enter = {d['name'] if d else 's'}]: ").strip().lower()
    if not ans:
        return d["acct"] if d else "sync"
    if ans in ("s", "a"):
        return {"s": "sync", "a": "add"}[ans]
    if ans.isdigit() and 1 <= int(ans) <= len(others):
        return others[int(ans) - 1]["acct"]
    return resolve(reg, ans)


def main():
    global GUI
    ap = argparse.ArgumentParser(prog="claude-switch", description=__doc__.split("\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="\n".join(__doc__.split("\n")[5:]))
    ap.add_argument("what", nargs="*", help="account | sync | add | list | label ACCOUNT NAME | menu")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--gui", action="store_true")
    a = ap.parse_args()
    GUI = a.gui
    reg = registry()
    cmd = a.what[0] if a.what else None
    if cmd == "list":
        return show_list(reg)
    if cmd == "menu":
        return menu(reg)
    if cmd == "label":
        if len(a.what) != 3:
            fail("usage: claude-switch label ACCOUNT NAME")
        reg["accounts"][resolve(reg, a.what[1])]["label"] = a.what[2]
        save_registry(reg)
        return show_list(reg)
    if cmd is None:
        if not sys.stdin.isatty():
            fail("name an account, or run this in a terminal to pick one")
        cmd = pick(reg)
    if cmd == "add":
        return add(reg, a.dry_run)
    target = current_account() if cmd == "sync" else cmd if UUID.match(cmd) else resolve(reg, cmd)
    if not target:
        fail("Claude has no account on record. Open Claude and sign in first.")
    switch(reg, target, a.dry_run)


if __name__ == "__main__":
    main()
