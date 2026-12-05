#!/usr/bin/python3
"""claude-switch: move the Claude desktop app to another account or plan in one step.

Each run quits Claude, keeps the current account's sign-in, puts the chosen account's
saved sign-in and plan in place, brings the newest copy of every Code session from every
local account into that plan's sidebar, and reopens Claude.

  claude-switch               pick an account and plan (Enter takes the one with the most usage left)
  claude-switch work-team     switch to an account on a plan, by its name in the list
  claude-switch work          switch to an account (label, email or id prefix), on its last plan
  claude-switch work team     the same as work-team (plan: its name, or org id prefix)
  claude-switch sync          stay where you are; refresh the sidebar and reopen
  claude-switch add           sign in one more account once (the others stay signed in)
  claude-switch list          accounts, their plans, saved sign-ins, last usage the app saw
  claude-switch label 1a2b team         name an account or a plan (id prefix or a list name)
Options: --dry-run shows the plan and changes nothing; --gui reports with notifications.

A plan is an organization the account works in; each has its own usage limits. The list names
each pair account-plan: the account's label or email name, and the plan's label, "personal"
for the account's own organization, or the organization name the Claude Code CLI saw. An account
with no saved sign-in gets Claude's sign-in page once; the run finishes by itself after you
sign in. Do not use the app's own "Sign out" to change accounts: it ends that sign-in on
Anthropic's side, and that account then needs one more sign-in here.
"""
import argparse, base64, bisect, collections, ctypes, glob, json, os, re, shutil, sqlite3, subprocess, sys, time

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
CLI_CONFIGS = [f"{HOME}/.claude.json", f"{HOME}/.claude.json.backup", f"{HOME}/.claude/backups/.claude.json.backup*"]
RUNLOG = f"{HOME}/Library/Logs/claude-switch.log"
BUNDLE = "com.anthropic.claudefordesktop"
APP_BIN = "/Applications/Claude.app/Contents/MacOS/Claude"
NO_APP = os.environ.get("CLAUDE_SWITCH_NO_APP") == "1"  # tests: never quit or open the real app
HOSTS = ("claude.ai", ".claude.ai")
PLAN_COOKIE = "lastActiveOrg"  # the claude.ai cookie that picks the organization (plan) at start
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SIGNED_IN = re.compile(r"Login-state transition \(loggedOut: \w+ → false, uuid: \S+ → ([0-9a-f-]{36})\)")
TRANSITION = re.compile(r"Login-state transition \(loggedOut: (\w+) → (\w+), uuid: (\S+) → (\S+)\)")
CACHE_KEY = re.compile(r"cacheKey=acct:([0-9a-f-]{36})\|[^:]+:([0-9a-f-]{36})")
PLAN_MIN_HOURS = 5  # an org counts as one of an account's plans after this many hours of use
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


def now_ms():
    return int(time.time() * 1000)


def ago(ms):
    s = time.time() - ms / 1000
    return f"{int(s / 60)}m ago" if s < 3600 else f"{int(s / 3600)}h ago" if s < 172800 else f"{int(s / 86400)}d ago"


def majority(items):
    return collections.Counter(items).most_common(1)[0][0] if items else None


# ---------- the Claude app and its log ----------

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


def last_run_log():
    text = log_since(0)
    i = text.rfind("] Starting app")
    return text[i:] if i >= 0 else text


def reads(text, acct):
    """Orgs Claude fetched tokens for, for this account, in order."""
    return [o for a, o in CACHE_KEY.findall(text) if a == acct]


_FACTS = {}


def log_facts():
    """From every kept Claude log: hours each account worked in each org, and who was signed in when."""
    if not _FACTS:
        hours, trans, start = collections.defaultdict(set), [], None
        for p in sorted(glob.glob(f"{LOGS}/main*.log"), key=os.path.getmtime):
            with open(p, errors="replace") as f:
                for line in f:
                    if start is None and line[:2] == "20":
                        try:
                            start = time.mktime(time.strptime(line[:19], "%Y-%m-%d %H:%M:%S"))
                        except ValueError:
                            pass
                    if "cacheKey=acct:" in line:
                        m = CACHE_KEY.search(line)
                        if m:
                            hours[(m.group(1), m.group(2))].add(line[:13])
                    elif "Login-state transition" in line:
                        m = TRANSITION.search(line)
                        try:
                            t = time.mktime(time.strptime(line[:19], "%Y-%m-%d %H:%M:%S"))
                        except ValueError:
                            continue
                        if m:  # (time, signed in after, signed in before)
                            trans.append((t, m.group(4) if m.group(2) == "false" else None,
                                          m.group(3) if m.group(1) == "false" else None))
        _FACTS.update(hours=hours, trans=trans, start=start or time.time())
    return _FACTS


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


def put_cookies(rows, replace_all=False):
    """Write saved claude.ai cookie rows (all of them, or just these names). Claude must be quit."""
    con = sqlite3.connect(COOKIES, timeout=10)
    try:
        info = con.execute("pragma table_info(cookies)").fetchall()
        cols = [c[1] for c in info]
        blank = {c[1]: (b"" if "BLOB" in c[2].upper() else "" if "TEXT" in c[2].upper() else 0) for c in info}
        if replace_all:
            con.execute("delete from cookies where host_key in (?,?)", HOSTS)
        else:
            for r in rows:
                con.execute("delete from cookies where host_key in (?,?) and name=?", HOSTS + (r["name"],))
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
                    f"or name in ('{PLAN_COOKIE}','routingHint'))", HOSTS)
        con.commit()
    finally:
        con.close()


def signin_path(acct):
    return f"{STATE}/signins/{acct}.json"


def same_cookie(a, b):
    """Claude encrypts with a fixed IV, so equal stored values mean equal cookie values."""
    key = lambda rows: sorted(json.dumps([r.get("value"), r.get("encrypted_value")]) for r in rows)
    return key(a) == key(b)


# ---------- accounts and plans ----------

def registry():
    reg = load(REGISTRY, {}) or {}
    accts = reg.setdefault("accounts", {})
    reg.setdefault("orgs", {})
    if os.path.isdir(SESS):
        for a in os.listdir(SESS):
            if UUID.match(a):
                accts.setdefault(a, {})
    return reg


def private_state():
    os.makedirs(STATE, exist_ok=True)
    os.chmod(STATE, 0o700)  # saved sign-ins and cookie backups live here


def save_registry(reg):
    private_state()
    dump(REGISTRY, reg)


_CLI = {}


def cli_logins():
    """What the Claude Code CLI recorded at each of its sign-ins on this Mac (~/.claude.json and
    its backups): account id -> email, org id -> org name, type and the account that signed in."""
    if not _CLI:
        files = [f for pat in CLI_CONFIGS for f in glob.glob(pat)]
        accts, orgs = {}, {}
        for f in sorted(files, key=lambda f: -os.path.getmtime(f)):  # newest record wins
            o = (load(f, {}) or {}).get("oauthAccount") or {}
            a, org = o.get("accountUuid"), o.get("organizationUuid")
            if a and o.get("emailAddress"):
                accts.setdefault(a, o["emailAddress"].lower())
            if org:
                orgs.setdefault(org, {"name": o.get("organizationName") or "", "acct": a})
        _CLI.update(accts=accts, orgs=orgs)
    return _CLI


def email_of(reg, acct):
    return reg["accounts"].get(acct, {}).get("email") or cli_logins()["accts"].get(acct) or ""


def name_of(reg, acct):
    return reg["accounts"].get(acct, {}).get("label") or email_of(reg, acct).split("@")[0] or acct[:8]


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:24]


def account_plans(reg):
    """Each account worth listing, with its plans (most used first; the current one included)."""
    cur = current_account()
    cur_org = org_now(cur)
    plans = {}
    for a, i in reg["accounts"].items():
        saved = os.path.exists(signin_path(a))
        if a != cur and not saved and not i.get("email") and not newest_folder(a):
            continue  # an account the app saw once and never used for Code
        ps = plans_of(reg, a)
        if a == cur and cur_org and cur_org not in ps:
            ps.insert(0, cur_org)
        plans[a] = ps
    return plans


def own_org(reg, acct, ps, members):
    """The account's personal plan: the org the CLI saw as "<email>'s Organization", else its
    only plan no other account on this Mac uses."""
    email = email_of(reg, acct)
    for o in ps:
        info = cli_logins()["orgs"].get(o)
        if info and email and info["name"].lower() == f"{email}'s organization":
            return o
    solo = [o for o in ps if members[o] == 1 and o not in cli_logins()["orgs"]]
    return solo[0] if len(solo) == 1 else None


def plan_names(reg, plans):
    """(account, org) -> plan name: your label, else "personal", else the org name the CLI saw,
    else the org id prefix."""
    members = collections.Counter(o for ps in plans.values() for o in ps)
    names = {}
    for a, ps in plans.items():
        own = own_org(reg, a, ps, members)
        for o in ps:
            n = reg["orgs"].get(o, {}).get("label") or ("personal" if o == own else "") \
                or slug(cli_logins()["orgs"].get(o, {}).get("name", "")) or o[:8]
            names[(a, o)] = n if n not in [names.get((a, x)) for x in ps] else f"{n}-{o[:4]}"
    return names, members


def plan_label(reg, org, acct=None):
    if not org:
        return "?"
    if acct:
        hit = plan_names(reg, account_plans(reg))[0].get((acct, org))
        if hit:
            return hit
    return reg["orgs"].get(org, {}).get("label") or slug(cli_logins()["orgs"].get(org, {}).get("name", "")) \
        or org[:8]


def pair(reg, acct, org):
    """The name the list shows for an account on a plan, such as work-personal."""
    return f"{name_of(reg, acct)}-{plan_label(reg, org, acct)}"


def plan_cookie(reg, org):
    return reg["orgs"].get(org, {}).get("cookie") if org else None


def account_matches(reg, q):
    q = q.lower()
    return [a for a, i in reg["accounts"].items()
            if q in ((i.get("label") or "").lower(), email_of(reg, a), email_of(reg, a).split("@")[0])
            or a.startswith(q)]


def resolve(reg, q):
    hits = account_matches(reg, q)
    if len(hits) != 1:
        fail(f"{q!r} matches {[name_of(reg, a) for a in hits] or 'no account'}; see claude-switch list")
    return hits[0]


def known_orgs(reg):
    folders = {os.path.basename(d) for d in glob.glob(f"{SESS}/*/*") if UUID.match(os.path.basename(d))}
    seen = {s.get("org") for s in (load(USAGE, {}) or {}).get("samples", []) if s.get("org")}
    return set(reg["orgs"]) | {o for _, o in log_facts()["hours"]} | folders | seen


def plan_matches(reg, q, among, acct=None):
    q = q.lower()
    return [o for o in among if q in ((reg["orgs"].get(o, {}).get("label") or "").lower(),
                                      plan_label(reg, o, acct).lower()) or o.startswith(q)]


def resolve_plan(reg, acct, q):
    if UUID.match(q):
        return q
    hits = plan_matches(reg, q, account_plans(reg).get(acct) or plans_of(reg, acct), acct) \
        or plan_matches(reg, q, known_orgs(reg))
    if len(hits) != 1:
        fail(f"plan {q!r} matches {[plan_label(reg, o, acct) for o in hits] or 'nothing'} for "
             f"{name_of(reg, acct)}; see claude-switch list")
    return hits[0]


def resolve_pair(reg, q):
    """A name from the list, such as work-personal: (account, org), or None."""
    plans = account_plans(reg)
    names = plan_names(reg, plans)[0]
    hits = [(a, o) for (a, o), n in names.items() if f"{name_of(reg, a)}-{n}".lower() == q.lower()]
    return hits[0] if len(hits) == 1 else None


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
    """The plan Claude is on for this account (or was on when it last quit): its latest token reads."""
    if not acct:
        return None
    org = majority(reads(last_run_log(), acct)[-30:])
    if org:
        return org
    if os.environ.get("CLAUDE_CODE_ACCOUNT_UUID") == acct and os.environ.get("CLAUDE_CODE_ORGANIZATION_UUID"):
        return os.environ["CLAUDE_CODE_ORGANIZATION_UUID"]
    return newest_folder(acct)


def plans_of(reg, acct):
    """The orgs this account really works in, most used first."""
    used = {o: len(h) for (a, o), h in log_facts()["hours"].items() if a == acct}
    keep = {o for o, n in used.items() if n >= PLAN_MIN_HOURS}
    last = reg["accounts"].get(acct, {}).get("org")
    if last:
        keep.add(last)
    if not keep and newest_folder(acct):
        keep.add(newest_folder(acct))
    return sorted(keep, key=lambda o: -used.get(o, 0))


def default_plan(reg, acct):
    if acct == current_account():
        return org_now(acct)
    return (load(signin_path(acct), {}) or {}).get("org") or reg["accounts"].get(acct, {}).get("org") \
        or (plans_of(reg, acct) or [None])[0]


def save_current(reg, acct, org=None):
    """Keep the sign-in Claude holds now (Claude must be quit) and remember the plan cookie."""
    rows = read_signin()
    if not signed_in(rows):
        say(f"Claude was not signed in, so no sign-in was saved for {name_of(reg, acct)}.")
        return False
    org = org or org_now(acct)
    os.makedirs(f"{STATE}/signins", mode=0o700, exist_ok=True)
    dump(signin_path(acct), {"account": acct, "org": org, "saved_at": now_ms(), "cookies": rows})
    info = reg["accounts"].setdefault(acct, {})
    info["org"] = org or info.get("org")
    info["email"] = info.get("email") or find_email(acct)
    info["saved_at"] = now_ms()
    cookie = [r for r in rows if r.get("name") == PLAN_COOKIE]
    clash = [o for o, v in reg["orgs"].items() if o != org and v.get("cookie") and same_cookie(v["cookie"], cookie)]
    if org and cookie and not clash:  # a clash means the cookie did not follow an in-app plan change
        reg["orgs"].setdefault(org, {}).update(cookie=cookie, seen_at=now_ms())
    save_registry(reg)
    say(f"Saved the sign-in for {pair(reg, acct, org) if org else name_of(reg, acct)}.")
    return True


def compose(reg, acct, org):
    """The account's saved cookies, set to open on the given plan when that plan's cookie is known."""
    rows = load(signin_path(acct))["cookies"]
    cookie = plan_cookie(reg, org)
    if cookie:
        rows = [r for r in rows if r.get("name") != PLAN_COOKIE] + cookie
    return rows


# ---------- usage ----------

_USAGE = {}


def usage_by_pair():
    """Usage readings per (account, org). Claude stores them per org only, so each reading is
    credited to the account that was signed in when Claude took it."""
    if "_" not in _USAGE:
        facts = log_facts()
        trans = facts["trans"]
        times = [t[0] for t in trans]
        for s in (load(USAGE, {}) or {}).get("samples", []):
            if not s.get("u") or not s.get("org"):
                continue
            i = bisect.bisect_right(times, s["t"] / 1000) - 1
            if i >= 0:
                who = trans[i][1]
            elif s["t"] / 1000 < facts["start"]:
                who = None  # older than the kept logs: no way to tell who was signed in
            else:
                who = trans[0][2] if trans else current_account()
            if who:
                _USAGE.setdefault((who, s["org"]), []).append(s)
        _USAGE["_"] = True
    return _USAGE


def pressure(samples):
    """How close the latest reading was to a limit, counting resets since (0 = fresh, 50 = unknown)."""
    if not samples or not any(v for s in samples for v in s["u"].values()):
        return 50  # never seen above 0%: may not be a plan with these limits
    s = max(samples, key=lambda x: x["t"])
    age_h = (time.time() * 1000 - s["t"]) / 3_600_000
    return max(s["u"].get("sd", 0) if age_h < 168 else 0, s["u"].get("fh", 0) if age_h < 5 else 0)


def usage_text(samples):
    if not samples:
        return "usage not seen"
    s = max(samples, key=lambda x: x["t"])
    u, age_h = s["u"], (time.time() * 1000 - s["t"]) / 3_600_000
    parts = ([f"week {u['sd']}%" if age_h < 168 else "week reset"] if "sd" in u else []) \
        + ([f"5h {u['fh']}%"] if "fh" in u and age_h < 5 else [])  # older 5-hour readings have reset
    zero = "" if any(v for x in samples for v in x["u"].values()) else ", never above 0"
    return f"{' · '.join(parts) or 'usage'} ({ago(s['t'])}{zero})"


def plan_rows(reg):
    cur = current_account()
    cur_org = org_now(cur)
    use = usage_by_pair()
    plans = account_plans(reg)
    names, members = plan_names(reg, plans)
    out = []
    for a, ps in plans.items():
        saved = os.path.exists(signin_path(a))
        last = (load(signin_path(a), {}) or {}).get("org") if saved else None
        for o in ps:
            here = a == cur and o == cur_org
            known = bool(plan_cookie(reg, o)) or o == last
            state = ("on it now" if here else "ready" if (saved or a == cur) and known
                     else "pick plan once" if saved or a == cur else "needs one sign-in")
            smp = use.get((a, o), [])
            out.append({"acct": a, "org": o, "name": name_of(reg, a), "plan": names[(a, o)],
                        "pair": f"{name_of(reg, a)}-{names[(a, o)]}",
                        "shared": members[o] > 1, "email": email_of(reg, a),
                        "state": state, "here": here, "usage": usage_text(smp), "pressure": pressure(smp)})
    rank = {"on it now": 0, "ready": 1, "pick plan once": 2, "needs one sign-in": 3}
    out.sort(key=lambda r: (rank[r["state"]], r["pressure"], r["pair"]))
    return out


def default_target(rows):
    others = [r for r in rows if not r["here"]]
    ready = [r for r in others if r["state"] in ("ready", "pick plan once")] or others
    return min(ready, key=lambda r: (r["pressure"], r["state"] != "ready")) if ready else None


def row_text(r):
    return r["pair"]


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


def backup(acct):
    private_state()
    bk = f"{STATE}/backups/{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    os.makedirs(f"{bk}/claude-code-sessions", mode=0o700)
    if os.path.isdir(f"{SESS}/{acct}"):
        subprocess.run(["cp", "-Rcp", f"{SESS}/{acct}", f"{bk}/claude-code-sessions/"], check=True)
    for p in (COOKIES, PRESETS, REGISTRY):
        if os.path.exists(p):
            shutil.copy2(p, bk)
    old = sorted(glob.glob(f"{STATE}/backups/*"))[:-KEEP_BACKUPS]
    for o in old:
        shutil.rmtree(o, ignore_errors=True)
    return bk


def sync_into(reg, acct, org):
    folders, plan = sync_plan(acct, org)
    if not folders:
        say(f"{name_of(reg, acct)} has no sidebar folder yet; open one Code session there, then run claude-switch sync.")
        return
    apply_sync(acct, plan)
    added = sum(p[0] == "add" for p in plan)
    say(f"Sidebar of {pair(reg, acct, org)}: {added} sessions added, {len(plan) - added} updated "
        f"({per_folder(folders, plan)}).")
    n = apply_presets(acct)
    if n:
        say(f"Added {n} project preset(s).")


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


def landed_on(offset, acct, timeout=30):
    """The plan Claude settled on for this account after opening."""
    t0 = time.time()
    while True:
        r = reads(log_since(offset), acct)
        if len(r) >= 8 or time.time() - t0 > timeout:
            return majority(r[-15:])
        time.sleep(1)


def open_on(reg, acct, org):
    """Claude is quit and acct has a saved sign-in: put it and the plan in place, sync, reopen, check."""
    put_cookies(compose(reg, acct, org), replace_all=True)
    sync_into(reg, acct, org)
    who = pair(reg, acct, org)
    offset = log_size()
    open_app()
    if NO_APP:
        return say(f"(test) ready on {who}")
    result = wait_for(offset, acct, 90)
    if result == "login":
        return finish_after_sign_in(reg, offset, name_of(reg, acct), org, want=acct)
    if result != "ok":
        return notify(f"Claude reopened for {who}; check that it signed in.")
    landed = landed_on(offset, acct)
    if landed in (None, org):
        return notify(f"Claude is on {who} with all sessions in the sidebar.")
    notify(f"Claude opened {pair(reg, acct, landed)}. Pick the {plan_label(reg, org, acct)} plan "
           "in Claude's account menu; the sessions are there and the next switch remembers it.")


def finish_after_sign_in(reg, offset, hint, org=None, want=None):
    on = f" (plan {plan_label(reg, org, want)})" if org else ""
    notify(f"Sign in to {hint}{on} in the Claude window. Claude restarts with all sessions once you are in.")
    acct = wait_for_sign_in(offset, current_account())
    if not acct:
        fail("No sign-in within 15 minutes. Run claude-switch again when ready.")
    notify(f"Signed in as {name_of(reg, acct)}. Restarting Claude with all sessions in a moment...")
    time.sleep(20)  # let it settle so the log shows which plan it opened on
    landed = landed_on(offset, acct, timeout=20)
    quit_app()
    save_current(reg, acct, landed)
    open_on(reg, acct, org if org and want in (None, acct) else landed)  # another account: its own plan


def switch(reg, acct, org, dry):
    cur = current_account()
    if not cur:
        fail("Claude has no account on record. Open Claude, sign in, then run this again.")
    cur_org = org_now(cur)
    saved = os.path.exists(signin_path(acct))
    who = pair(reg, acct, org)
    if dry:
        last = (load(signin_path(acct), {}) or {}).get("org")
        if not saved and acct != cur:
            how = "no saved sign-in yet: Claude shows its sign-in page once" + (
                ", then opens on this plan" if plan_cookie(reg, org) else "")
        elif plan_cookie(reg, org) or org == last or (acct == cur and org == cur_org):
            how = "opens straight on this plan"
        else:
            how = "this plan is new to claude-switch: pick it once in Claude's account menu after the switch"
        say(f"Now on {pair(reg, cur, cur_org)}; "
            f"{'stay there' if (acct, org) == (cur, cur_org) else 'switch to ' + who} ({how}).")
        folders, plan = sync_plan(acct, org)
        say(f"Sidebar of {name_of(reg, acct)}, add/update per folder: {per_folder(folders, plan) or 'none yet'}; "
            f"{len(presets_to_add(acct)[1])} presets to add.")
        for kind, folder, name, src, meta, _ in sorted(plan, key=lambda p: -(p[4]['lastActivityAt'] or 0))[:12]:
            say(f"  {'+' if kind == 'add' else '~'} {folder[:8]} {meta['title']}")
        say("Dry run: nothing changed.")
        return
    detach_if_inside_claude()
    quit_app()
    backup(acct)
    save_current(reg, cur)
    if os.path.exists(signin_path(acct)):
        return open_on(reg, acct, org)
    clear_signin()
    if plan_cookie(reg, org):
        put_cookies(plan_cookie(reg, org))
    offset = log_size()
    open_app()
    if NO_APP:
        return say(f"(test) sign-in page for {who}")
    finish_after_sign_in(reg, offset, name_of(reg, acct), org, want=acct)


def add(reg, dry):
    if dry:
        return say("Would save the current sign-in, show Claude's sign-in page, and finish after you sign in.")
    cur = current_account()
    detach_if_inside_claude()
    quit_app()
    backup(cur or "none")
    if cur:
        save_current(reg, cur)
    clear_signin()
    offset = log_size()
    open_app()
    if not NO_APP:
        finish_after_sign_in(reg, offset, "the other account")


def show_list(reg):
    rows = plan_rows(reg)
    w = max([len(r["pair"]) for r in rows] + [4])
    for r in rows:
        say(f"{'*' if r['here'] else ' '} {r['pair']:<{w}}  {r['state']:<18} {r['usage']}")


def menu(reg):
    """For the Claude Switch app: default key, then key<TAB>label lines."""
    rows = plan_rows(reg)
    d = default_target(rows)
    here = next((r for r in rows if r["here"]), None)
    lines = [(f"{r['acct']}:{r['org']}", f"{row_text(r)}  ·  {r['usage']}"
              + {"pick plan once": "  ·  pick plan once", "needs one sign-in": "  ·  sign in once"}.get(r["state"], ""))
             for r in rows if not r["here"]]
    lines.append(("sync", f"Stay on {row_text(here) if here else 'this account'}, refresh the sidebar"))
    lines.append(("add", "Sign in another account..."))
    print(f"{d['acct']}:{d['org']}" if d else "sync")
    for k, label in lines:
        print(f"{k}\t{label}")


def pick(reg):
    rows = plan_rows(reg)
    d = default_target(rows)
    others = [r for r in rows if not r["here"]]
    show_list(reg)
    say("")
    for n, r in enumerate(others, 1):
        say(f"  {n}) {row_text(r)}  {r['usage']}"
            + {"pick plan once": "  (pick plan once)", "needs one sign-in": "  (sign in once)"}.get(r["state"], ""))
    say("  s) stay here, refresh the sidebar\n  a) sign in another account")
    ans = input(f"Switch to [Enter = {row_text(d) if d else 's'}]: ").strip().lower()
    if not ans:
        return [f"{d['acct']}:{d['org']}"] if d else ["sync"]
    if ans in ("s", "a"):
        return [{"s": "sync", "a": "add"}[ans]]
    if ans.isdigit() and 1 <= int(ans) <= len(others):
        return [f"{others[int(ans) - 1]['acct']}:{others[int(ans) - 1]['org']}"]
    return ans.split()


def label(reg, what, name):
    hit = resolve_pair(reg, what)
    if hit:  # a name from the list names its plan
        reg["orgs"].setdefault(hit[1], {})["label"] = name
        return save_registry(reg)
    accts = account_matches(reg, what)
    if len(accts) == 1:
        reg["accounts"][accts[0]]["label"] = name
    else:
        orgs = plan_matches(reg, what, known_orgs(reg))
        if len(orgs) != 1:
            fail(f"{what!r} matches no single account or plan; see claude-switch list")
        reg["orgs"].setdefault(orgs[0], {})["label"] = name
    save_registry(reg)


def main():
    global GUI
    ap = argparse.ArgumentParser(prog="claude-switch", description=__doc__.split("\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="\n".join(__doc__.split("\n")[5:]))
    ap.add_argument("what", nargs="*", help="account [plan] | sync | add | list | label NAME-OR-ID NEW-NAME | menu")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--gui", action="store_true")
    a = ap.parse_args()
    GUI = a.gui
    reg = registry()
    what = a.what
    cmd = what[0] if what else None
    if cmd == "list":
        return show_list(reg)
    if cmd == "menu":
        return menu(reg)
    if cmd == "label":
        if len(what) != 3:
            fail("usage: claude-switch label ACCOUNT-OR-PLAN NAME")
        label(reg, what[1], what[2])
        return show_list(reg)
    if cmd is None:
        if not sys.stdin.isatty():
            fail("name an account, or run this in a terminal to pick one")
        what = pick(reg)
        cmd = what[0]
    if cmd == "add":
        return add(reg, a.dry_run)
    if cmd == "sync":
        acct = current_account()
        if not acct:
            fail("Claude has no account on record. Open Claude and sign in first.")
        return switch(reg, acct, org_now(acct), a.dry_run)
    hit = resolve_pair(reg, cmd) if ":" not in cmd and len(what) == 1 else None
    if hit:
        return switch(reg, hit[0], hit[1], a.dry_run)
    acct_q, plan_q = (cmd.split(":", 1) + [None])[:2] if ":" in cmd else (cmd, what[1] if len(what) > 1 else None)
    acct = acct_q if UUID.match(acct_q) else resolve(reg, acct_q)
    org = resolve_plan(reg, acct, plan_q) if plan_q else default_plan(reg, acct)
    switch(reg, acct, org, a.dry_run)


if __name__ == "__main__":
    try:
        main()
    except BrokenPipeError:  # output cut short, e.g. piped into head
        os._exit(0)
