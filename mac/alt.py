"""Fetcher loop: pick which unnamed drafts this machine handles.

Selection priority: AQD_ID_SUFFIXES (the LAST DIGIT of the id, e.g. "1 3 5 7 9", also "1,3,5")
wins; when it is empty, fall back to AQD_PARITY (even|odd) exactly as before. So a machine can take
1,3,5,7,9 and another 2,4 without any even/odd meaning.
Queue file: queue_ids_<digits>.json for suffixes (digits ascending), queue_<parity>.json for parity.
Forever: list one page window of the unnamed drafts (AQD_LIST_MAX_PAGES pages per round, newest first, the next
round continues at the following pages and wraps to the top when the list ends) -> keep mine -> ascending ->
safe_run run (pre-check skips places already named/taken, SAFE_DONE markers kept, AQD_FETCH_LIMIT places per
round) -> when none left sleep 10 min and list again.
Stop: <root>/STOP_ALL (clean exit at a place boundary). Google limit -> honours fetch_backoff.txt like before.
Config by env or defaults: AQD_ROOT (dir of this file), AQD_ID_SUFFIXES, AQD_PARITY (even|odd),
AQD_LIST_MAX_PAGES (default 20; 0 or empty lists the whole list before the first fetch, the old behaviour),
AQD_FETCH_LIMIT (default 0 = every listed draft this round), AQD_CDP_PORT (default 9222; a missing env falls
back to aqd_config.json, which mac/install.sh writes)."""
import json, os, subprocess, sys, time
R = (os.environ.get("AQD_ROOT") or os.path.dirname(os.path.abspath(__file__))).replace("\\", "/")
PARITY = os.environ.get("AQD_PARITY") or ("even" if os.name == "nt" else "odd")
os.environ.setdefault("AQD_ROOT", R)


def fail(msg):
    try: open(R + "/alt.out", "a", encoding="utf-8").write(f"{time.strftime('%F %T')} ERROR {msg}\n")
    except OSError: pass
    sys.exit("aqd alt: " + msg)


def id_suffixes(raw):
    out = []
    for part in (raw or "").replace(",", " ").split():
        if len(part) != 1 or not part.isdigit(): fail(f"AQD_ID_SUFFIXES: {part!r} is not a single digit 0-9 (got {raw!r})")
        if int(part) not in out: out.append(int(part))
    return sorted(out)


SUFFIXES = id_suffixes(os.environ.get("AQD_ID_SUFFIXES"))
LABEL = ",".join(str(d) for d in SUFFIXES) if SUFFIXES else PARITY
if SUFFIXES:
    MINE = R + "/queue_ids_%s.json" % "".join(str(d) for d in SUFFIXES)
else:
    MINE = R + f"/queue_{PARITY}.json"
STATE = MINE + ".state.json"
SUFFIX_ARG = ["--id-suffix", ",".join(str(d) for d in SUFFIXES)] if SUFFIXES else []


def list_max_pages(raw):
    """AQD_LIST_MAX_PAGES: unset -> 20 pages per round; empty or 0 -> 0 = list the whole list first."""
    if raw is None: return 20
    raw = str(raw).strip()
    if not raw: return 0
    if not raw.isdigit(): fail(f"AQD_LIST_MAX_PAGES: {raw!r} is not a whole number of pages (0 or empty = all)")
    return int(raw)


def fetch_limit(raw):
    """AQD_FETCH_LIMIT: unset/empty/0 -> 0 = no per-round limit on how many places are fetched."""
    if raw is None: return 0
    raw = str(raw).strip()
    if not raw: return 0
    if not raw.isdigit(): fail(f"AQD_FETCH_LIMIT: {raw!r} is not a whole number of places (0 or empty = all)")
    return int(raw)


def page_window(state, max_pages):
    """(first_page, last_page|None) for one listing round."""
    first = max(1, int((state or {}).get("start_page") or 1))
    return (first, first + max_pages - 1) if max_pages else (first, None)


def advance(state, meta):
    """Next listing state. The server lists newest first, so a round that hit the page cap continues at the
    following pages, while a round that reached the end of the list starts the next one again from the top."""
    pages = int((meta or {}).get("pages") or 0)
    if not (meta or {}).get("capped") or pages <= 0: return {"start_page": 1}
    return {"start_page": max(1, int((state or {}).get("start_page") or 1)) + pages}


def plan_round(rows, state, meta, limit):
    """(queue, next_state, left) for one round: at most `limit` places, and the same page window is listed
    again until every id it holds has been tried once, so a small limit never starves the rest of a window."""
    tried = set((state or {}).get("tried") or [])
    fresh = [r for r in rows if r["id"] not in tried]
    queue = fresh[:limit] if limit else fresh
    left = len(fresh) - len(queue)
    if queue and left:
        return queue, {"start_page": max(1, int((state or {}).get("start_page") or 1)),
                       "tried": sorted(tried | {r["id"] for r in queue})}, left
    return queue, advance(state, meta), left


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f: return json.load(f) or default
    except (OSError, ValueError): return default


def write_json(path, data):
    with open(path + ".tmp", "w", encoding="utf-8") as f: json.dump(data, f, ensure_ascii=False)
    os.replace(path + ".tmp", path)


def config_value(key):
    """mac/install.sh writes aqd_config.json next to alt.py; the process env wins, this is the fallback so a
    manual run (launchd env missing) still uses the configured CDP port / list pages / fetch limit."""
    v = read_json(R + "/aqd_config.json", {}).get(key)
    return None if v is None or v == "" else str(v)


for _env, _key in (("AQD_CDP_PORT", "cdp_port"), ("AQD_LIST_MAX_PAGES", "list_max_pages"),
                   ("AQD_FETCH_LIMIT", "fetch_limit")):
    _v = config_value(_key)
    if _v is not None and not os.environ.get(_env): os.environ[_env] = _v

CREDS = R + "/creds.env"
if not os.path.exists(CREDS): fail(f"missing {CREDS} (run mac/install.sh first)")
for l in open(CREDS, encoding="utf-8"):
    l = l.strip()
    if l and not l.startswith("#") and "=" in l:
        k, v = l.split("=", 1); os.environ[k.strip()] = v.strip().strip('"').strip("'")
for k in ("PHOTOS_IDS", "PHOTOS_LIMIT", "AQD_MEET_STOP"): os.environ.pop(k, None)
os.environ.update(AQD_THROTTLE="2", AQD_UPLOAD_WORKERS="1", AQD_URL_BATCH_MAX="5", PYTHONIOENCODING="utf-8",
                  PYTHONUTF8="1", AQD_ALT="1", AQD_CDP="1", )
py = sys.executable; out = open(R + "/alt.out", "a", encoding="utf-8")
ALL = R + "/queue_all_unnamed.json"
IDLE = 600


def say(s):
    out.write(f"{time.strftime('%F %T')} {s}\n"); out.flush()


def stopall(): return os.path.exists(R + "/STOP_ALL")


def until(f): return float(open(f, encoding="utf-8").read()) if os.path.exists(f) else 0


def env_num(name, default):
    try: return float(os.environ.get(name, "") or default)
    except ValueError: return default


MIN_FREE_GB = env_num("AQD_MIN_FREE_GB", 5)          # an_uong_quanh_day#1085
DISK_PAUSE_MIN = env_num("AQD_DISK_PAUSE_MIN", 10)
EXIT_DISK, EXIT_SIGNED_OUT, SIGNED_OUT_PAUSE = 4, 5, 1800


def disk_free_gb(path=None):
    try: return __import__("shutil").disk_usage(path or R).free / 1e9
    except OSError: return None


def disk_low(free, min_gb=None):
    """True when `free` GB is known and below AQD_MIN_FREE_GB (0 disables the guard)."""
    min_gb = MIN_FREE_GB if min_gb is None else min_gb
    return min_gb > 0 and free is not None and free < min_gb


def photo_retry_due(path, now=None):
    """Ids in photo_retry.json (safe_run, #1084) whose next photo retry is due."""
    now = time.time() if now is None else now
    d = read_json(path, {})
    return sorted(int(k) for k, e in d.items() if k.isdigit() and isinstance(e, dict) and e.get("state") == "retry"
                  and float(e.get("next_at") or 0) <= now)


def slack(method, *args, **kw):
    """Slack status/alerts (an_uong_quanh_day#1388): no webhook -> no-op; best effort, never stops the loop.
    safe_run.py passes add their counts/alerts to the same <root>/slack_state.json."""
    global SLACK
    try:
        if SLACK is None:
            if R not in sys.path: sys.path.insert(0, R)
            import slack_notify
            SLACK = slack_notify.Notifier("gmaps", R, version=slack_notify.git_version(R))
        return getattr(SLACK, method)(*args, **kw)
    except Exception:
        return None


SLACK = None


HEARTBEAT = None


def beat():
    """Server heartbeat (script_google_map#33): at most every 5 min, plus one when the server pause starts/ends; the
    answer's `paused` puts the crawler into the shared pause. Best effort, never stops or slows the loop."""
    global HEARTBEAT
    try:
        if HEARTBEAT is None:
            if R not in sys.path: sys.path.insert(0, R)
            import heartbeat, ingest_pause, slack_notify
            HEARTBEAT = heartbeat.Heartbeat("script_google_map", R, env_file=CREDS, pause=ingest_pause.default_pause(),
                                            version=slack_notify.git_version(R))
        HEARTBEAT.tick("alt.py " + LABEL)
    except Exception:
        pass


def nap(sec):
    end = time.time() + sec
    while time.time() < end and not stopall(): beat(); time.sleep(10)


def run(args):
    if os.path.exists(R + "/STOP"): os.remove(R + "/STOP")
    pr = subprocess.Popen([py, R + "/safe_run.py"] + args, stdout=out, stderr=out, cwd=R)
    while pr.poll() is None:
        if stopall(): open(R + "/STOP", "w", encoding="utf-8").close()
        beat(); time.sleep(5)
    if os.path.exists(R + "/STOP"): os.remove(R + "/STOP")
    return pr.returncode


if SUFFIXES:
    keep = lambda r: r["id"] % 10 in SUFFIXES
    say(f"id suffixes: {LABEL} -> {os.path.basename(MINE)}")
else:
    keep = lambda r: r["id"] % 2 == (0 if PARITY == "even" else 1)
    say(f"parity loop start: {PARITY} ids, ascending")
MAX_PAGES = list_max_pages(os.environ.get("AQD_LIST_MAX_PAGES"))
FETCH_LIMIT = fetch_limit(os.environ.get("AQD_FETCH_LIMIT"))
say(f"config: queue={os.path.basename(MINE)} list_max_pages={MAX_PAGES or 'all'} fetch_limit={FETCH_LIMIT or 'none'}")
slack("start", "alt.py " + LABEL, extra=f"list_max_pages={MAX_PAGES or 'all'} fetch_limit={FETCH_LIMIT or 'none'}")
slack("install_crash_hook"); slack("start_timer")


def pause_blocked(sec, activity):
    end = time.time() + sec
    while time.time() < end and not stopall(): beat(); time.sleep(10)


while not stopall():
    beat()
    _free = disk_free_gb()
    if disk_low(_free):
        say(f"DISK LOW {_free:.1f} GB free < {MIN_FREE_GB:g} GB; pause {DISK_PAUSE_MIN:g} min (no fetch/push)")
        slack("error", "disk_low", f"Ổ dữ liệu còn {_free:.1f} GB (< {MIN_FREE_GB:g} GB) → tạm ngừng {DISK_PAUSE_MIN:g} phút")
        pause_blocked(DISK_PAUSE_MIN * 60, f"ổ đĩa còn {_free:.1f} GB"); continue
    _due = photo_retry_due(R + "/photo_retry.json")
    if _due:
        say(f"PHOTO RETRY: {len(_due)} places with picked-but-unsent photos are due (#1084)")
        rc = run(["push", "--photo-retry", "--ignore-peak"])
        if stopall(): break
        if rc == EXIT_DISK: continue
        if rc != 0: say(f"photo retry rc={rc}; go on")
    if time.time() < until(R + "/fetch_backoff.txt"):
        say(f"fetch backoff; sleep {int(until(R + '/fetch_backoff.txt') - time.time())}s"); nap(until(R + "/fetch_backoff.txt") - time.time()); continue
    pf = R + "/refetch_priority.txt"
    if os.path.exists(pf):
        _done = {l.split()[0] for l in open(pf + ".done", encoding="utf-8")} if os.path.exists(pf + ".done") else set()
        _tr = read_json(pf + ".tries.json", {})
        _pend = [t[0] for t in (l.split() for l in open(pf, encoding="utf-8")) if t and t[0].isdigit() and int(t[0]) % 2 == (0 if PARITY == "even" else 1)
                 and t[0] not in _done and _tr.get(t[0], 0) < 3]
        if _pend:
            say(f"PRIORITY refetch: {len(_pend)} ids pending in refetch_priority.txt (full Chrome re-fetch first)")
            rc = run(["refetch", "--limit", "10"])
            if stopall(): break
            if rc == 3: say("Google limited -> backoff (kept)")
            elif rc != 0: say(f"refetch rc={rc}; retry in 60s"); nap(60)
            continue
    state = read_json(STATE, {"start_page": 1})
    first, last = page_window(state, MAX_PAGES)
    span = f"pages {first}..{last}" if last else "pages from %d to the end of the list" % first
    say(f"listing {span} of unnamed {LABEL} drafts ({MAX_PAGES or 'all'} pages this round"
        + (f", ~{MAX_PAGES * 3 // 60} min of listing" if MAX_PAGES else "") + ") - fetching starts right after")
    rc = run(["list", "--floor", "0", "--ceil", "999999999", "--queue", ALL, "--start-page", str(first),
              "--max-pages", str(MAX_PAGES), "--per-page", "50", "--unnamed"] + SUFFIX_ARG)
    if rc != 0 or not os.path.exists(ALL):
        say(f"list failed rc={rc}; retry in 5 min"); nap(300); continue
    meta = read_json(ALL + ".meta.json", {})
    rows = [r for r in json.load(open(ALL, encoding="utf-8")) if keep(r)]
    rows.sort(key=lambda r: r["id"])
    rows = [r for r in rows if not os.path.exists(f"{R}/aqd_data/{r['id']}/SAFE_DONE")]
    tried = set(state.get("tried") or [])
    fresh = [r for r in rows if r["id"] not in tried]
    tf = R + "/parity_tries.json"; tries = json.load(open(tf, encoding="utf-8")) if os.path.exists(tf) else {}
    skipped = [r["id"] for r in fresh if tries.get(str(r["id"]), 0) >= 3]
    queue, next_state, left = plan_round([r for r in fresh if tries.get(str(r["id"]), 0) < 3], state, meta, FETCH_LIMIT)
    for r in queue: tries[str(r["id"])] = tries.get(str(r["id"]), 0) + 1
    json.dump(tries, open(tf, "w", encoding="utf-8"))
    if skipped: say(f"{len(skipped)} {LABEL} ids skipped after 3 failed passes (parity_tries.json)")
    json.dump(queue, open(MINE, "w", encoding="utf-8"), ensure_ascii=False)
    if left:
        say(f"{left} of {left + len(queue)} {LABEL} drafts in this window left for the next round (fetch limit {FETCH_LIMIT})")
    write_json(STATE, next_state)
    if not queue:
        if int(next_state.get("start_page") or 1) <= 1:
            say(f"no unnamed {LABEL} drafts left in pages {first}..{last or 'end'}; sleep {IDLE//60} min"); nap(IDLE)
        continue
    say(f"FETCH {len(queue)} {LABEL} drafts #{queue[0]['id']}..#{queue[-1]['id']}")
    slack("position", f"gmaps {LABEL}, list {span}, đang cào #{queue[0]['id']}..#{queue[-1]['id']} ({len(queue)} quán)")
    rc = run(["run", "--ignore-peak", "--sleep", "0", "--floor", "0", "--queue", MINE, "--limit", str(FETCH_LIMIT)])
    if stopall(): break
    if rc == 3: say("Google limited -> backoff (kept)")
    elif rc == EXIT_DISK: say("disk low -> pause (checked at the top of the loop)")
    elif rc == EXIT_SIGNED_OUT:
        say("Chrome is NOT signed in to Google -> no fetch (thin data is never validated); sign in, re-check in 30 min")
        pause_blocked(SIGNED_OUT_PAUSE, "Chrome chưa đăng nhập Google")
    elif rc != 0: say(f"fetcher rc={rc}; retry in 60s"); nap(60)
    else: say("pass done; re-list")
say("fetcher loop stopped (STOP_ALL)")
slack("stop", "thấy file STOP_ALL")
