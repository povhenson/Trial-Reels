#!/usr/bin/env python3
"""Ledger helper for the brand outreach routine (see PLAYBOOK.md).

The tracker is a private Google Sheet. Each run exports it to CSV, loads it
here, reports what it saw in Gmail through `sync`, `mark` and `add`, asks for a
`payload` (the exact cells to write back to the sheet), and after writing has
`verify` compare a fresh export with what it wrote.

The status rules and all the date arithmetic live in this file, so a run never
works them out by hand. Nothing here touches the network; the working copy is
a JSON file in a scratch folder (--state, or the OUTREACH_STATE variable).

`check-draft` is the one command that needs no working copy: it reads an
email's text before the text is saved as a Gmail draft, and refuses anything
shaped like a web address (Gmail would rewrite it into a redirect link), a
placeholder left over from the model, or personal details.
"""

import argparse
import base64
import csv
import io
import json
import os
import re
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))

# key, header text in the sheet. Columns are found by header text, so the
# sheet's column order can change without breaking a run.
COLUMNS = [
    ("brand", "Brand"),
    ("status", "Status"),
    ("waiting", "Waiting on you"),
    ("category", "Category"),
    ("ask", "Product to ask for"),
    ("email", "Contact email"),
    ("website", "Website"),
    ("drafted", "Pitch drafted"),
    ("sent", "Pitch sent"),
    ("followups", "Follow-ups sent"),
    ("last_sent", "Last email sent"),
    ("next_due", "Next follow-up due"),
    ("reply_date", "Reply date"),
    ("reply", "What they said"),
    ("notes", "Notes"),
    ("link", "Gmail link"),
    ("email_source", "Email found at"),
    ("thread_id", "Thread ID"),
]
KEYS = [k for k, _ in COLUMNS]
HEADER = {k: h for k, h in COLUMNS}
DATE_KEYS = {"drafted", "sent", "last_sent", "next_due"}

STATUSES = {
    "drafted": "pitch draft is in Gmail, waiting for Henson to send it",
    "sent": "pitch sent, no reply yet; follow-ups are running",
    "replied": "the brand answered",
    "declined": "the brand said no or asked not to be contacted",
    "bounced": "the address did not work",
    "skipped": "Henson deleted the pitch draft; never contact",
    "stopped": "no more follow-ups (a follow-up draft was deleted, or set by hand)",
    "finished": "every follow-up was sent and nobody answered",
}
OPEN_STATUSES = {"drafted", "sent"}

WAIT_PITCH = "pitch draft"
WAIT_REPLY = "reply draft"

FREE_MAIL = {
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com",
    "yahoo.com", "ymail.com", "icloud.com", "me.com", "aol.com", "proton.me",
    "protonmail.com", "gmx.com", "mail.com", "qq.com", "163.com",
}
BLOCKED_LOCAL_PARTS = {
    "noreply", "no-reply", "donotreply", "do-not-reply", "privacy", "legal",
    "abuse", "postmaster", "mailer-daemon", "jobs", "careers", "hr",
    "recruiting", "billing", "invoices", "returns", "orders", "security",
    "dmca", "unsubscribe",
}
TWO_PART_SUFFIXES = {
    "co.uk", "org.uk", "com.au", "co.nz", "co.jp", "com.br", "co.kr",
    "com.mx", "co.za", "com.sg", "com.hk", "co.in", "com.cn", "com.tr",
}
# Websites that many brands share. Two brands on one of these are not the same
# brand, so these never count as "the brand's own domain".
SHARED_HOSTS = {
    "myshopify.com", "bigcartel.com", "etsy.com", "instagram.com", "tiktok.com",
    "facebook.com", "linktr.ee", "beacons.ai", "carrd.co", "square.site",
    "wixsite.com", "squarespace.com", "storenvy.com", "amazon.com", "amazon.ca",
}
# Columns whose text comes from a web page, an email or a person: always
# written to the sheet as text.
TEXT_KEYS = {"brand", "category", "ask", "reply", "notes", "email_source", "thread_id"}
MAX_BRIDGE = 6
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
THREAD_RE = re.compile(r"^[0-9a-f]{8,32}$")

# What `check-draft` looks for in an email before it is saved as a draft.
# The Gmail connector rewrites every web address it recognises into a Google
# redirect link when it saves a draft (plain text and HTML links alike), so a
# draft must not hold anything shaped like one: no scheme, no www, no name.tld.
# "3.1M", "9.3k", "U.S." and "e.g." are not addresses; an @handle is fine.
URL_RE = re.compile(r"(?i)(?:https?://|\bwww\.)\S*")
DOMAIN_RE = re.compile(r"(?<![A-Za-z0-9@._\-])(?:[A-Za-z0-9\-]+\.)+[A-Za-z]{2,}(?![A-Za-z0-9])")
ANGLE_RE = re.compile(r"<[^<>]{1,120}>")
SQUARE_RE = re.compile(r"\[[^\[\]\n]{1,80}\]")
PHONE_RE = re.compile(r"(?<![\d.])(?:\+?1[\s.\-]?)?\(?\d{3}\)?[\s.\-]\d{3}[\s.\-]\d{4}(?!\d)")
POSTAL_RE = re.compile(r"\b[A-Za-z]\d[A-Za-z][ \-]?\d[A-Za-z]\d\b")
STATE_ZIP_RE = re.compile(r"\b[A-Z]{2},?\s+\d{5}(?:-\d{4})?\b")
STREET_RE = re.compile(
    r"\b\d{1,6}\s+(?:[A-Z][A-Za-z']+\s+){1,3}"
    r"(?:Street|St|Avenue|Ave|Road|Rd|Drive|Dr|Boulevard|Blvd|Court|Crt|Crescent|Cres|Lane|Ln|Way)\b")
STALE_PHRASES = ("hope this finds you well", "hope this email finds you", "per my last email")
DRAFT_KINDS = ("pitch", "followup", "reply")


class Refused(Exception):
    """A request the ledger will not carry out. The message says why."""


# ---------- config, dates ----------

def load_config(path=None):
    with open(path or os.path.join(HERE, "config.json")) as f:
        return json.load(f)


CELL_FORMATS = (
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
    "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y",
    "%d-%b-%Y", "%b %d, %Y", "%B %d, %Y",
)


def parse_cell(text):
    """A date or date-time as a sheet shows it -> naive local datetime, or None."""
    text = (text or "").strip()
    if not text:
        return None
    for fmt in CELL_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            pass
    return None


def to_local(ts, tz):
    """A Gmail timestamp (ISO, usually UTC), or a plain date -> naive local datetime."""
    ts = (ts or "").strip()
    if not ts:
        raise Refused("a date or timestamp is required")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", ts):
        return datetime.strptime(ts, "%Y-%m-%d")
    try:
        parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        parsed = parse_cell(ts)
        if parsed is None:
            raise Refused(f"cannot read the date {ts!r}; use YYYY-MM-DD or an ISO timestamp")
    if parsed.tzinfo is None:
        return parsed
    return parsed.astimezone(ZoneInfo(tz)).replace(tzinfo=None)


def iso_day(dt):
    return dt.strftime("%Y-%m-%d")


def iso_minute(dt):
    return dt.strftime("%Y-%m-%d %H:%M")


def today_in(tz, override=None):
    if override:
        return to_local(override, tz).date()
    return datetime.now(timezone.utc).astimezone(ZoneInfo(tz)).date()


# ---------- domains ----------

def host_of(site):
    site = (site or "").strip().lower()
    site = re.sub(r"^[a-z]+://", "", site)
    site = site.split("/")[0].split("?")[0].split("#")[0].split(":")[0]
    return site[4:] if site.startswith("www.") else site


def registrable(host):
    parts = [p for p in host.split(".") if p]
    if len(parts) >= 3 and ".".join(parts[-2:]) in TWO_PART_SUFFIXES:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def email_domain(address):
    return address.strip().lower().rsplit("@", 1)[-1]


# ---------- state ----------

def state_path(args):
    path = getattr(args, "state", None) or os.environ.get("OUTREACH_STATE")
    if not path:
        raise Refused("say where the working copy is: --state <file> or OUTREACH_STATE")
    return path


def save(state, path):
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, path)


def read_state(path):
    if not os.path.exists(path):
        raise Refused(f"no working copy at {path}; run `load` on a fresh export first")
    with open(path) as f:
        return json.load(f)


def read_export_text(path):
    """The sheet's CSV export as text.

    The Drive download tool hands the export over in one of three shapes: the
    CSV itself, the CSV in base64, or JSON with the base64 under "content".
    """
    with open(path, "rb") as f:
        text = f.read().decode("utf-8-sig", errors="replace")
    if text.lstrip().startswith("{"):
        try:
            content = json.loads(text).get("content")
        except (ValueError, AttributeError):
            content = None
        if isinstance(content, str):
            text = content
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    if "," not in first:
        try:
            text = base64.b64decode("".join(text.split()), validate=True).decode("utf-8-sig")
        except (ValueError, UnicodeDecodeError):
            pass
    return text


def parse_export(csv_path, cfg):
    """Read an export exactly as the sheet shows it. Changes nothing."""
    records = list(csv.reader(io.StringIO(read_export_text(csv_path), newline="")))
    if not records:
        raise Refused("the export is empty: the tracker has no header row")
    headers = [h.strip() for h in records[0]]
    lookup = {h.lower(): i for i, h in enumerate(headers) if h}
    col, missing = {}, []
    for key, title in COLUMNS:
        if title.lower() in lookup:
            col[key] = lookup[title.lower()]
        else:
            missing.append(title)
    if len(missing) == len(COLUMNS):
        raise Refused("this file is not the tracker's CSV export: its first row has none of "
                      "the tracker's column names. Pass the file the download saved, as it is.")
    if missing:
        raise Refused("the tracker is missing these columns: " + ", ".join(missing)
                      + ". Put them back (the names must match) before running.")
    rows, problems, last_row = [], [], 1
    for n, rec in enumerate(records[1:], start=2):
        if not any(c.strip() for c in rec):
            continue
        last_row = n
        v = {}
        for key in KEYS:
            i = col[key]
            v[key] = rec[i].strip() if i < len(rec) else ""
            if v[key].startswith("'") and key not in ("notes", "reply"):
                problems.append(f"row {n}: {HEADER[key]!r} starts with an apostrophe, which a "
                                "normal write never leaves behind")
                v[key] = v[key].lstrip("'")
        if not v["brand"]:
            problems.append(f"row {n}: no brand name; ignored")
            continue
        v["status"] = v["status"].lower()
        if v["status"] not in STATUSES:
            problems.append(f"row {n} ({v['brand']}): status {v['status']!r} is not one of "
                            + ", ".join(STATUSES) + "; left alone")
        for key in DATE_KEYS:
            parsed = parse_cell(v[key])
            if v[key] and parsed is None:
                problems.append(f"row {n} ({v['brand']}): cannot read the date in "
                                f"{HEADER[key]!r}: {v[key]!r}")
            elif parsed is not None:
                v[key] = iso_day(parsed)
        parsed = parse_cell(v["reply_date"])
        if parsed is not None:
            v["reply_date"] = iso_minute(parsed)
        try:
            v["followups"] = str(int(float(v["followups"] or 0)))
        except ValueError:
            problems.append(f"row {n} ({v['brand']}): {HEADER['followups']!r} is not a number")
            v["followups"] = "0"
        rows.append({"row": n, "v": v, "dirty": [], "new": False})
    return {
        "tab": cfg["tracker_tab"],
        "ncols": len(headers),
        "col": col,
        "last_row": last_row,
        "rows": rows,
        "problems": problems,
    }


def load_export(csv_path, cfg):
    """Start a working copy from an export."""
    state = parse_export(csv_path, cfg)
    for r in state["rows"]:
        # A row set back to "sent" by hand has no due date yet: give it one.
        if r["v"]["status"] == "sent" and not r["v"]["next_due"]:
            recompute_due(r, cfg)
    return state


def get_row(state, number):
    for r in state["rows"]:
        if r["row"] == number:
            return r
    raise Refused(f"there is no brand on row {number}")


def setv(r, key, value):
    value = "" if value is None else str(value)
    if r["v"].get(key, "") != value:
        r["v"][key] = value
        if key not in r["dirty"]:
            r["dirty"].append(key)


def clean(text):
    """One line of text: no line breaks, no doubled spaces, no leading apostrophe."""
    return " ".join((text or "").split()).lstrip("'")


def add_note(r, text):
    text = clean(text)
    if not text:
        return
    old = r["v"].get("notes", "")
    setv(r, "notes", f"{old} | {text}" if old else text)


def recompute_due(r, cfg):
    v = r["v"]
    schedule = cfg["followup_days"]
    done = int(v["followups"] or 0)
    sent = parse_cell(v["sent"])
    if v["status"] != "sent" or done >= len(schedule) or sent is None:
        setv(r, "next_due", "")
        return
    due = sent + timedelta(days=schedule[done])
    last = parse_cell(v["last_sent"]) or sent
    earliest = last + timedelta(days=cfg["min_days_between_emails"])
    setv(r, "next_due", iso_day(max(due, earliest)))


# ---------- what a run reports ----------

def sync_row(r, cfg, sent_count, first_sent, last_sent, pending):
    """Apply what Gmail shows for this row's thread.

    sent_count: emails from Henson in the thread (drafts do not count).
    pending: whether an unsent draft is still sitting on the thread.
    """
    v, tz = r["v"], cfg["timezone"]
    schedule = cfg["followup_days"]
    status, waiting = v["status"], v["waiting"]
    done = int(v["followups"] or 0)
    if sent_count > 0 and not (first_sent and last_sent):
        raise Refused("--first-sent and --last-sent are required when --sent-count is above 0")

    if status == "drafted":
        if sent_count >= 1:
            setv(r, "status", "sent")
            setv(r, "sent", iso_day(to_local(first_sent, tz)))
            setv(r, "last_sent", iso_day(to_local(last_sent, tz)))
            setv(r, "followups", min(sent_count - 1, len(schedule)))
            setv(r, "waiting", "")
            if int(r["v"]["followups"]) >= len(schedule):
                setv(r, "status", "finished")
            recompute_due(r, cfg)
            return "pitch was sent"
        if pending:
            setv(r, "waiting", WAIT_PITCH)
            return "pitch draft still waiting"
        setv(r, "status", "skipped")
        setv(r, "waiting", "")
        setv(r, "next_due", "")
        return "pitch draft was deleted: skipped, never contact"

    if status in ("sent", "finished", "stopped") and sent_count - 1 > done:
        setv(r, "followups", min(sent_count - 1, len(schedule)))
        setv(r, "last_sent", iso_day(to_local(last_sent, tz)))
        if not pending:
            setv(r, "waiting", "")
        if status == "sent" and int(r["v"]["followups"]) >= len(schedule):
            setv(r, "status", "finished")
        recompute_due(r, cfg)
        return f"follow-up {r['v']['followups']} was sent"

    if waiting.startswith("follow-up"):
        if pending:
            return f"{waiting} still waiting"
        setv(r, "waiting", "")
        if status == "sent":
            setv(r, "status", "stopped")
            setv(r, "next_due", "")
            return "follow-up draft was deleted: stopped, no more follow-ups"
        return "follow-up draft is gone"

    if waiting == WAIT_REPLY:
        if pending:
            return "reply draft still waiting"
        setv(r, "waiting", "")
        if sent_count >= 1 and last_sent:
            setv(r, "last_sent", iso_day(to_local(last_sent, tz)))
        return "reply draft is gone (sent or deleted)"

    if waiting and not pending:
        setv(r, "waiting", "")
        return "nothing is waiting any more"
    return "no change"


def mark_row(r, cfg, event, when=None, text=None, draft=False):
    v, tz = r["v"], cfg["timezone"]
    schedule = cfg["followup_days"]
    if event == "followup-drafted":
        if v["status"] != "sent":
            raise Refused(f"row {r['row']} is {v['status']!r}; follow-ups are only for 'sent'")
        if v["waiting"]:
            raise Refused(f"row {r['row']} already has a draft waiting ({v['waiting']})")
        number = int(v["followups"] or 0) + 1
        if number > len(schedule):
            raise Refused(f"row {r['row']} has had every follow-up")
        setv(r, "waiting", f"follow-up {number} draft")
        return f"follow-up {number} draft recorded"
    if event in ("replied", "declined"):
        setv(r, "status", event)
        setv(r, "reply_date", iso_minute(to_local(when, tz)))
        setv(r, "reply", clean(text))
        setv(r, "next_due", "")
        setv(r, "waiting", WAIT_REPLY if (draft and event == "replied") else "")
        return f"marked {event}"
    if event == "bounced":
        setv(r, "status", "bounced")
        setv(r, "next_due", "")
        setv(r, "waiting", "")
        setv(r, "reply_date", iso_minute(to_local(when, tz)))
        setv(r, "reply", "Bounced" + (f": {clean(text)}" if text else ""))
        return "marked bounced"
    if event == "auto-reply":
        # The reply date is also the "handled up to here" mark that `seen` reads.
        setv(r, "reply_date", iso_minute(to_local(when, tz)))
        if v["status"] == "replied":
            add_note(r, f"auto-reply {iso_day(to_local(when, tz))}")
        else:
            setv(r, "reply", "Auto-reply" + (f": {clean(text)}" if text else ""))
        return "auto-reply noted; follow-ups continue"
    if event == "stop":
        setv(r, "status", "stopped")
        setv(r, "next_due", "")
        if text:
            add_note(r, text)
        return "stopped"
    if event == "note":
        add_note(r, text)
        return "note added"
    raise Refused(f"unknown event {event!r}")


def seen(r, cfg, ts):
    """Has an incoming message with this timestamp already been handled?"""
    handled = parse_cell(r["v"]["reply_date"])
    if handled is None:
        return False
    return to_local(ts, cfg["timezone"]).replace(second=0, microsecond=0) <= handled


def due_rows(state, cfg, today):
    out = []
    for r in state["rows"]:
        v = r["v"]
        if v["status"] != "sent" or v["waiting"] or r["new"]:
            continue
        due = parse_cell(v["next_due"])
        done = int(v["followups"] or 0)
        if due is None or done >= len(cfg["followup_days"]):
            continue
        if due.date() <= today:
            out.append((r, done + 1))
    out.sort(key=lambda x: (x[0]["v"]["next_due"], x[0]["row"]))
    return out


def pending_followups(state):
    return sum(1 for r in state["rows"] if r["v"]["waiting"].startswith("follow-up"))


def due_allowed(state, cfg, today):
    """(follow-ups to draft now, how many are held back because drafts piled up)."""
    rows = due_rows(state, cfg, today)
    room = max(0, cfg.get("max_unsent_followup_drafts", 40) - pending_followups(state))
    return rows[:room], len(rows[room:])


def unsent_pitches(state):
    return sum(1 for r in state["rows"] if r["v"]["status"] == "drafted")


def new_allowed(state, cfg):
    room = cfg["max_unsent_pitch_drafts"] - unsent_pitches(state)
    return max(0, min(cfg["new_pitches_per_run"], room))


def site_domain(website):
    """The brand's own domain, or "" when the site is on a host many brands share."""
    site = registrable(host_of(website))
    return "" if site in SHARED_HOSTS or "." not in site else site


def row_domains(v):
    out = {site_domain(v["website"])}
    dom = email_domain(v["email"])
    if dom not in FREE_MAIL:
        out.add(registrable(dom))
    return {d for d in out if "." in d}


def check_candidate(state, brand, website, email, allow_freemail=False,
                    allow_other_domain=False):
    problems = []
    email = (email or "").strip()
    if not EMAIL_RE.match(email):
        return [f"{email!r} is not a valid email address"]
    if "." not in registrable(host_of(website)):
        return [f"{website!r} is not a website address"]
    site = site_domain(website)
    local, dom = email.lower().split("@")
    mine = {site} if site else set()
    if local in BLOCKED_LOCAL_PARTS:
        problems.append(f"{email} is not an inbox for pitches ({local}@)")
    if dom in FREE_MAIL:
        if not allow_freemail:
            problems.append(f"{email} is a free-mail address; accept it only when the "
                            "brand's own website shows it (then pass --allow-freemail)")
    else:
        mine.add(registrable(dom))
        if registrable(dom) != site and not allow_other_domain:
            problems.append(f"{email} is not on the brand's own domain "
                            f"({site or 'its site is on a shared host'}); accept it "
                            "only when a second, separate search confirms the brand's own "
                            "contact page shows it (then pass --allow-other-domain)")
    for r in state["rows"]:
        v = r["v"]
        if v["email"].lower() == email.lower():
            problems.append(f"{email} is already in the tracker (row {r['row']}, {v['brand']})")
        elif mine & row_domains(v):
            problems.append(f"{', '.join(sorted(mine & row_domains(v)))} is already in the "
                            f"tracker (row {r['row']}, {v['brand']})")
        elif v["brand"].strip().lower() == (brand or "").strip().lower():
            problems.append(f"{brand} is already in the tracker (row {r['row']})")
    return problems


def add_row(state, cfg, today, brand, category, ask, website, email, source,
            thread_id, link, allow_freemail=False, allow_other_domain=False):
    problems = check_candidate(state, brand, website, email, allow_freemail, allow_other_domain)
    if not THREAD_RE.match(thread_id or ""):
        problems.append(f"{thread_id!r} is not a Gmail thread id")
    if not clean(brand):
        problems.append("the brand name is empty")
    if problems:
        raise Refused("; ".join(problems))
    state["last_row"] += 1
    v = {k: "" for k in KEYS}
    v.update(brand=clean(brand), status="drafted", waiting=WAIT_PITCH,
             category=clean(category), ask=clean(ask),
             email=email.strip(), website=host_of(website), drafted=iso_day(today),
             followups="0", link=(link or "").strip(),
             email_source=clean(source), thread_id=thread_id)
    r = {"row": state["last_row"], "v": v, "dirty": list(KEYS), "new": True}
    state["rows"].append(r)
    return r


# ---------- writing back ----------

def col_letter(index):
    out, n = "", index + 1
    while n:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def cell_value(key, value):
    """The value to hand to the Sheets write tool, which parses input like the UI.

    Anything that came from a web page or an email is text and must stay text:
    a leading apostrophe stops Sheets reading it as a formula, number or date,
    and is not shown in the cell.
    """
    if key == "followups":
        return int(value or 0)
    if value == "":
        return ""
    if key in DATE_KEYS or key == "reply_date":
        return value
    if key in TEXT_KEYS or value[0] in "=+-@'" or value.upper() in ("TRUE", "FALSE") \
            or re.fullmatch(r"[\d\s/.,:\-]+", value):
        return "'" + value
    return value


def payload(state):
    """The cells to write, in as few ranges as possible.

    Changed cells that sit close together on a row go out as one range, which
    rewrites the unchanged cells between them with the values they already
    had. The Notes column is only written when a note was added, and a column
    this file does not know is never written.
    """
    tab = "'" + state["tab"].replace("'", "''") + "'"
    col = state["col"]
    by_index = {i: k for k, i in col.items()}
    spans = []
    for r in state["rows"]:
        if not r["dirty"]:
            continue
        indexes = sorted(col[k] for k in r["dirty"])
        runs = [[indexes[0], indexes[0]]]
        for i in indexes[1:]:
            gap = range(runs[-1][1] + 1, i)
            if len(gap) <= MAX_BRIDGE and all(by_index.get(g, "notes") != "notes" for g in gap):
                runs[-1][1] = i
            else:
                runs.append([i, i])
        for a, b in runs:
            values = [cell_value(by_index[i], r["v"][by_index[i]]) for i in range(a, b + 1)]
            spans.append((a, b, r["row"], values))
    blocks = []
    for a, b, row, values in sorted(spans, key=lambda x: x[:3]):
        last = blocks[-1] if blocks else None
        if last and (last["a"], last["b"], last["end"]) == (a, b, row - 1):
            last["end"] = row
            last["values"].append(values)
        else:
            blocks.append({"a": a, "b": b, "start": row, "end": row, "values": [values]})
    out = []
    for blk in sorted(blocks, key=lambda x: (x["start"], x["a"])):
        a1 = f"{col_letter(blk['a'])}{blk['start']}"
        if (blk["a"], blk["start"]) != (blk["b"], blk["end"]):
            a1 += f":{col_letter(blk['b'])}{blk['end']}"
        out.append({"range": f"{tab}!{a1}", "values": blk["values"]})
    return out


def differences(state, fresh):
    """What a fresh export shows differently from what this run wrote."""
    by_row = {r["row"]: r for r in fresh["rows"]}
    out = [p for p in fresh["problems"] if p not in state["problems"]]
    for r in state["rows"]:
        name, f = r["v"]["brand"], by_row.get(r["row"])
        if f is None:
            out.append(f"row {r['row']} ({name}): the sheet has no brand on this row")
            continue
        check = set(r["dirty"]) | {"brand", "thread_id"}
        for key in KEYS:
            if key in check and f["v"][key] != r["v"][key]:
                out.append(f"row {r['row']} ({name}): {HEADER[key]!r} is {f['v'][key]!r} in "
                           f"the sheet, expected {r['v'][key]!r}")
    return out


def committed(state):
    for r in state["rows"]:
        r["dirty"], r["new"] = [], False


# ---------- draft text ----------

def address_like(text):
    """Everything in the text that Gmail could take for a web address."""
    found = [m.group(0) for m in URL_RE.finditer(text)]
    rest = URL_RE.sub(" ", text)
    found += [m.group(0) for m in DOMAIN_RE.finditer(rest)]
    return found


def check_draft(cfg, kind, subject, body):
    """Problems that stop an email from being saved as a draft; [] when it is fine."""
    problems = []
    subject = (subject or "").strip()
    text = body.replace("\r\n", "\n").strip()
    if not text:
        return ["the body is empty"]

    for where, value in (("subject", subject), ("body", text)):
        hits = address_like(value)
        if hits:
            problems.append(
                f"the {where} has something shaped like a web address ({', '.join(hits[:4])}). "
                "Gmail would turn it into a Google redirect link. Take it out and point to "
                "the handle instead, or put a space after the full stop if it is a typo")
        left = [" ".join(x.split()) for x in ANGLE_RE.findall(value)]
        if left:
            problems.append(f"the {where} still has a placeholder from the model: {', '.join(left[:4])}")

    if kind != "reply":
        left = SQUARE_RE.findall(subject + "\n" + text)
        if left:
            problems.append(f"square-bracket placeholders belong in answers only: {', '.join(left[:4])}")

    for name, rx in (("a phone number", PHONE_RE), ("a postal code", POSTAL_RE),
                     ("a postal code", STATE_ZIP_RE), ("a street address", STREET_RE)):
        m = rx.search(text)
        if m:
            problems.append(f"the body has what looks like {name} ({m.group(0)}). Nothing personal "
                            "goes into a draft: use a placeholder such as [ADD SHIPPING ADDRESS]")

    lines = [ln.strip() for ln in text.split("\n")]
    if any(ln.startswith(("#", "* ", "- ", "\u2022")) for ln in lines) or "**" in text:
        problems.append("plain text only: no headings, bullet lists or bold")
    if "!!" in text:
        problems.append("no exclamation marks in a row")
    lowered = text.lower()
    for phrase in STALE_PHRASES:
        if phrase in lowered:
            problems.append(f"drop the phrase {phrase!r}")
    # config "banned_words": word stems that mark a text as machine-written;
    # "elevat" catches elevate, elevates, elevating
    for stem in cfg.get("banned_words") or []:
        hit = re.search(r"\b" + re.escape(stem.lower()) + r"\w*", lowered)
        if hit:
            problems.append(f"drop the word {hit.group(0)!r}: it reads as machine-written")

    signoff = cfg.get("signoff") or []
    filled = [ln for ln in lines if ln]
    if signoff and filled[-len(signoff):] != signoff:
        problems.append("the body must end with the sign-off, one per line: " + " / ".join(signoff))

    words = len(text.split())
    limit = (cfg.get("max_words") or {}).get(kind)
    if limit and words > limit:
        problems.append(f"{words} words; a {kind} is at most {limit}")

    if "\n" in subject or len(subject) > 100:
        problems.append("the subject must be one line of at most 100 characters")
    if kind == "pitch":
        markers = [m.lower() for m in cfg.get("subject_markers") or []]
        if not subject:
            problems.append("a pitch needs a subject")
        elif markers and not any(m in subject.lower() for m in markers):
            problems.append("the subject must contain one of: " + ", ".join(markers)
                            + " (replies are found by those words)")
    return problems


# ---------- command line ----------

def line(r, extra=""):
    v = r["v"]
    return f"row {r['row']:>4} | {v['brand']} | {v['email']} | thread {v['thread_id']}{extra}"


def cmd_load(args, cfg):
    state = load_export(args.csv, cfg)
    save(state, state_path(args))
    cmd_summary(args, cfg, state)


def cmd_summary(args, cfg, state=None):
    state = state or read_state(state_path(args))
    today = today_in(cfg["timezone"], args.today)
    counts = {}
    for r in state["rows"]:
        counts[r["v"]["status"]] = counts.get(r["v"]["status"], 0) + 1
    waiting = [r for r in state["rows"] if r["v"]["waiting"]]
    by_cat = {}
    for r in state["rows"]:
        cat = r["v"]["category"] or "(none)"
        by_cat[cat] = by_cat.get(cat, 0) + 1
    print(f"Today: {today} ({cfg['timezone']})")
    print(f"Brands in the tracker: {len(state['rows'])}"
          + "".join(f" | {s} {counts[s]}" for s in STATUSES if s in counts))
    print(f"Drafts waiting on Henson: {len(waiting)}")
    allowed, held = due_allowed(state, cfg, today)
    print(f"Follow-ups to draft: {len(allowed)}"
          + (f" ({held} more are due but held back: {pending_followups(state)} follow-up "
             "drafts are already waiting)" if held else ""))
    print(f"New pitches allowed this run: {new_allowed(state, cfg)} "
          f"(up to {cfg['new_pitches_per_run']} a run; {unsent_pitches(state)} of "
          f"{cfg['max_unsent_pitch_drafts']} unsent pitch drafts)")
    print("By category: " + (", ".join(f"{c} {n}" for c, n in sorted(by_cat.items())) or "none yet"))
    for p in state["problems"]:
        print("PROBLEM: " + p)


def todo_rows(state):
    """Rows that had a draft waiting when the tracker was last written."""
    return [r for r in state["rows"]
            if (r["v"]["waiting"] or r["v"]["status"] == "drafted") and not r["new"]]


def todo_line(r):
    v = r["v"]
    return line(r, f" | {v['status']} | waiting: {v['waiting'] or WAIT_PITCH}"
                   f" | follow-ups sent: {v['followups']}")


def cmd_todo(args, cfg):
    state = read_state(state_path(args))
    rows = todo_rows(state)
    if not rows:
        print("Nothing is waiting on a draft.")
    for r in rows:
        print(todo_line(r))


def cmd_drafts(args, cfg):
    """Record which threads still hold an unsent draft (from Gmail's draft list)."""
    path = state_path(args)
    state = read_state(path)
    ids = sorted(set(args.thread_ids))
    bad = [t for t in ids if not THREAD_RE.match(t)]
    if bad:
        raise Refused("these are not Gmail thread ids: " + ", ".join(bad))
    state["draft_threads"] = ids
    still, check = [], []
    for r in todo_rows(state):
        (still if r["v"]["thread_id"] in ids else check).append(r)
    for r in still:
        if r["v"]["status"] == "drafted":
            setv(r, "waiting", WAIT_PITCH)
    save(state, path)
    print(f"{len(still)} of this agent's drafts are still waiting to be sent.")
    if check:
        print("These drafts are gone (sent or deleted). Open each thread with get_thread, "
              "then `sync` its row:")
        for r in check:
            print(todo_line(r))
    else:
        print("No thread needs checking.")


def cmd_sync(args, cfg):
    path = state_path(args)
    state = read_state(path)
    r = get_row(state, args.row)
    if args.pending:
        pending = args.pending == "yes"
    elif "draft_threads" in state:
        pending = r["v"]["thread_id"] in state["draft_threads"]
    else:
        raise Refused("run `drafts` with the thread ids from Gmail's draft list first")
    result = sync_row(r, cfg, args.sent_count, args.first_sent, args.last_sent, pending)
    save(state, path)
    print(f"row {r['row']} ({r['v']['brand']}): {result}")


def cmd_due(args, cfg):
    state = read_state(state_path(args))
    today = today_in(cfg["timezone"], args.today)
    rows, held = due_allowed(state, cfg, today)
    if not rows:
        print("No follow-ups to draft.")
    for r, number in rows:
        v = r["v"]
        print(line(r, f" | follow-up {number} of {len(cfg['followup_days'])}"
                      f" | pitch sent {v['sent']} | last email {v['last_sent']}"))
    if held:
        print(f"HELD BACK: {held} more are due, but {pending_followups(state)} follow-up drafts "
              "are already waiting to be sent. Say so in the report.")


def cmd_reply_queries(args, cfg):
    state = read_state(state_path(args))
    today = today_in(cfg["timezone"], args.today)
    senders = []
    for r in state["rows"]:
        v = r["v"]
        sent, replied = parse_cell(v["sent"]), parse_cell(v["reply_date"])
        recent = (sent is not None and (today - sent.date()).days <= 75) \
            or (replied is not None and (today - replied.date()).days <= 45)
        if v["status"] not in ("sent", "finished", "stopped", "replied") or not recent:
            continue
        terms = sorted(row_domains(v))
        if email_domain(v["email"]) in FREE_MAIL:
            terms.append(v["email"].lower())
        senders += [t for t in terms if t not in senders]
    if not senders:
        print("NONE: no pitch has gone out yet, so there is nothing to search for.")
        return
    days = args.days
    label = cfg["gmail_label"].lower().replace(" ", "-").replace("/", "-")
    # 1. anything new in a labelled outreach thread, whoever sent it
    print(f"label:{label} -from:me newer_than:{days}d")
    # 2. the same, found by the pitch subject, in case a thread lost its label
    markers = " OR ".join(f'"{m}"' for m in cfg.get("subject_markers", []))
    if markers:
        print(f"subject:({markers}) -from:me newer_than:{days}d")
    # 3. bounces
    print(f"from:(mailer-daemon OR postmaster) newer_than:{days}d")
    # 4. a brand writing back in a thread of its own
    for i in range(0, len(senders), 25):
        chunk = " OR ".join(senders[i:i + 25])
        print(f"from:({chunk}) newer_than:{days}d -category:promotions "
              "-from:(newsletter OR news OR noreply OR no-reply)")


def cmd_find(args, cfg):
    state = read_state(state_path(args))
    domain = registrable(host_of(args.domain)) if args.domain else ""
    if domain in FREE_MAIL:
        raise Refused(f"{domain} is a free-mail domain; look the sender up with "
                      "--email <the address, copied from get_thread>")
    hits = []
    for r in state["rows"]:
        v = r["v"]
        if args.thread_id and v["thread_id"] == args.thread_id:
            hits.append(r)
        elif args.email and v["email"].lower() == args.email.lower():
            hits.append(r)
        elif domain and domain in row_domains(v):
            hits.append(r)
    if not hits:
        print("not in the tracker")
    for r in hits:
        v = r["v"]
        print(line(r, f" | {v['status']} | waiting: {v['waiting'] or '-'}"
                      f" | reply date: {v['reply_date'] or '-'}"))


def cmd_seen(args, cfg):
    state = read_state(state_path(args))
    r = get_row(state, args.row)
    print("already handled" if seen(r, cfg, args.ts) else "new")


def cmd_mark(args, cfg):
    path = state_path(args)
    state = read_state(path)
    r = get_row(state, args.row)
    if args.event == "followup-drafted":
        today = today_in(cfg["timezone"], args.today)
        if not any(x is r for x, _ in due_allowed(state, cfg, today)[0]):
            if any(x is r for x, _ in due_rows(state, cfg, today)):
                raise Refused("too many follow-up drafts are already waiting to be sent")
            raise Refused(f"row {r['row']} has no follow-up to draft today (status "
                          f"{r['v']['status']!r}, next due {r['v']['next_due'] or 'never'}, "
                          f"waiting on {r['v']['waiting'] or 'nothing'})")
    result = mark_row(r, cfg, args.event, args.date, args.text, args.draft)
    save(state, path)
    print(f"row {r['row']} ({r['v']['brand']}): {result}")


def cmd_rethread(args, cfg):
    path = state_path(args)
    state = read_state(path)
    r = get_row(state, args.row)
    if not THREAD_RE.match(args.thread_id):
        raise Refused(f"{args.thread_id!r} is not a Gmail thread id")
    setv(r, "thread_id", args.thread_id)
    if args.link:
        setv(r, "link", args.link)
    save(state, path)
    print(f"row {r['row']} ({r['v']['brand']}): now on thread {args.thread_id}")


def cmd_check_new(args, cfg):
    state = read_state(state_path(args))
    problems = check_candidate(state, args.brand, args.website, args.email,
                               args.allow_freemail, args.allow_other_domain)
    if problems:
        raise Refused("; ".join(problems))
    print("ok")


def cmd_add(args, cfg):
    path = state_path(args)
    state = read_state(path)
    today = today_in(cfg["timezone"], args.today)
    r = add_row(state, cfg, today, args.brand, args.category, args.ask, args.website,
                args.email, args.source, args.thread_id, args.link, args.allow_freemail,
                args.allow_other_domain)
    save(state, path)
    print(f"added {r['v']['brand']} on row {r['row']}")


def cmd_domains(args, cfg):
    state = read_state(state_path(args))
    seen_domains = []
    for r in state["rows"]:
        for d in sorted(row_domains(r["v"])):
            if d not in seen_domains:
                seen_domains.append(d)
    print("\n".join(seen_domains) if seen_domains else "(none yet)")


def cmd_payload(args, cfg):
    state = read_state(state_path(args))
    print(json.dumps(payload(state), indent=1, ensure_ascii=False))


def cmd_verify(args, cfg):
    path = state_path(args)
    state = read_state(path)
    diffs = differences(state, parse_export(args.csv, cfg))
    if diffs:
        raise Refused("the sheet does not show what this run wrote:\n  " + "\n  ".join(diffs))
    fresh = load_export(args.csv, cfg)
    if "draft_threads" in state:
        fresh["draft_threads"] = state["draft_threads"]
    save(fresh, path)
    print(f"The sheet matches. Working copy refreshed from it: {len(fresh['rows'])} brands.")


def cmd_committed(args, cfg):
    path = state_path(args)
    state = read_state(path)
    committed(state)
    save(state, path)
    print("working copy marked as written")


def cmd_localdate(args, cfg):
    print(iso_minute(to_local(args.ts, cfg["timezone"])))


def cmd_check_draft(args, cfg):
    if args.file:
        with open(args.file, encoding="utf-8") as f:
            body = f.read()
    else:
        body = sys.stdin.read()
    problems = check_draft(cfg, args.kind, args.subject, body)
    if problems:
        raise Refused("do not save this draft yet:\n  - " + "\n  - ".join(problems))
    print(f"ok: {args.kind}, {len(body.split())} words")


def cmd_selftest(args, cfg):
    cfg = dict(cfg, followup_days=[3, 7, 14, 30, 60], min_days_between_emails=2,
               new_pitches_per_run=7, max_unsent_pitch_drafts=21,
               timezone="America/Toronto", tracker_tab="Tracker")
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "export.csv")
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            # A different column order, and an extra column, must not matter.
            order = ["Notes", "Brand", "Mine"] + [h for _, h in COLUMNS if h not in ("Notes", "Brand")]
            w.writerow(order)
            row = {h: "" for h in order}
            row.update({"Brand": "Acme Audio", "Status": "Sent", "Contact email": "hi@acme.com",
                        "Website": "https://www.acme.com/", "Pitch sent": "12/01/2026",
                        "Last email sent": "12/01/2026", "Follow-ups sent": "0",
                        "Next follow-up due": "12/04/2026", "Thread ID": "1a2b3c4d5e6f7a8b"})
            w.writerow([row[h] for h in order])
            w.writerow([])
        state = load_export(path, cfg)
        assert not state["problems"], state["problems"]
        acme = get_row(state, 2)
        assert acme["v"]["sent"] == "2026-12-01" and acme["v"]["status"] == "sent"
        assert not acme["dirty"], "loading must not mark anything changed"

        day = lambda s: datetime.strptime(s, "%Y-%m-%d").date()
        assert [r["row"] for r, _ in due_rows(state, cfg, day("2026-12-03"))] == []
        assert [(r["row"], n) for r, n in due_rows(state, cfg, day("2026-12-04"))] == [(2, 1)]

        # follow-up 1 drafted, then sent late on day 6: follow-up 2 waits for the gap
        mark_row(acme, cfg, "followup-drafted")
        assert due_rows(state, cfg, day("2026-12-10")) == []
        assert sync_row(acme, cfg, 1, "2026-12-01T15:00:00Z", "2026-12-01T15:00:00Z", True) \
            == "follow-up 1 draft still waiting"
        sync_row(acme, cfg, 2, "2026-12-01T15:00:00Z", "2026-12-07T15:00:00Z", False)
        assert acme["v"]["followups"] == "1" and acme["v"]["waiting"] == ""
        assert acme["v"]["next_due"] == "2026-12-09", acme["v"]["next_due"]

        # timestamps become Toronto dates (03:30 UTC is the evening before)
        assert iso_day(to_local("2026-12-08T03:30:00Z", cfg["timezone"])) == "2026-12-07"

        # deleting a follow-up draft stops the brand
        mark_row(acme, cfg, "followup-drafted")
        sync_row(acme, cfg, 2, "2026-12-01T15:00:00Z", "2026-12-07T15:00:00Z", False)
        assert acme["v"]["status"] == "stopped" and acme["v"]["next_due"] == ""

        # a new brand: duplicates and off-domain addresses are refused
        today = day("2026-12-19")
        for bad in (("Acme", "acme.com", "x@acme.com"),          # domain already tracked
                    ("Zed", "zed.com", "zed@gmail.com"),          # free-mail
                    ("Zed", "zed.com", "pr@other.com"),           # not the brand's domain
                    ("Zed", "zed.com", "noreply@zed.com")):       # not an inbox
            assert check_candidate(state, *bad), bad
        assert not check_candidate(state, "Zed", "shop.zed.co.uk", "pr@zed.co.uk")
        assert not check_candidate(state, "Zed", "zed.com", "pr@zedgroup.com", allow_other_domain=True)
        assert check_candidate(state, "Other", "other.com", "pr@acme.com", allow_other_domain=True), \
            "an address on a tracked brand's domain is a duplicate"
        zed = add_row(state, cfg, today, "Zed", "clothing", "=HYPERLINK(1)", "https://zed.co.uk/x",
                      "pr@zed.co.uk", "https://zed.co.uk/contact", "19e1234567890123", "https://mail")
        assert zed["row"] == 3 and zed["v"]["status"] == "drafted"
        try:
            add_row(state, cfg, today, "Zed", "", "", "zed.co.uk", "pr@zed.co.uk", "", "19e1234567890123", "")
            raise AssertionError("a duplicate was added")
        except Refused:
            pass

        # pitch lifecycle: waiting -> sent -> five follow-ups -> finished
        assert sync_row(zed, cfg, 0, None, None, True) == "pitch draft still waiting"
        sync_row(zed, cfg, 1, "2026-12-20T14:00:00Z", "2026-12-20T14:00:00Z", False)
        assert zed["v"]["status"] == "sent" and zed["v"]["next_due"] == "2026-12-23"
        expect = ["2026-12-27", "2027-01-03", "2027-01-19", "2027-02-18", ""]
        for n in range(1, 6):
            due = zed["v"]["next_due"]
            mark_row(zed, cfg, "followup-drafted")
            sync_row(zed, cfg, n + 1, "2026-12-20T14:00:00Z", due + "T14:00:00Z", False)
            assert zed["v"]["next_due"] == expect[n - 1], (n, zed["v"]["next_due"])
        assert zed["v"]["status"] == "finished" and zed["v"]["followups"] == "5"

        # replies: handled once, never twice
        mark_row(zed, cfg, "replied", "2027-03-01T15:04:00Z", "Yes, send your address", draft=True)
        assert zed["v"]["waiting"] == WAIT_REPLY and zed["v"]["reply_date"] == "2027-03-01 10:04"
        assert seen(zed, cfg, "2027-03-01T15:04:30Z") and not seen(zed, cfg, "2027-03-02T09:00:00Z")
        sync_row(zed, cfg, 7, "2026-12-20T14:00:00Z", "2027-03-01T16:00:00Z", False)
        assert zed["v"]["waiting"] == ""

        # a deleted pitch draft is never contacted
        sam = add_row(state, cfg, today, "Sam", "", "", "sam.io", "hello@sam.io", "", "aaaaaaaaaaaaaaaa", "")
        sync_row(sam, cfg, 0, None, None, False)
        assert sam["v"]["status"] == "skipped"

        # the payload writes only changed cells, and keeps risky text as text
        writes = {w["range"]: w["values"][0] for w in payload(state)}
        flat = [x for vals in writes.values() for x in vals]
        assert "'19e1234567890123" in flat and "'=HYPERLINK(1)" in flat
        assert not any(k.startswith("'Tracker'!A2") for k in writes), "Notes on row 2 were not touched"
        assert all(":" in k or re.search(r"![A-Z]+\d+$", k) for k in writes)
        committed(state)
        assert payload(state) == []

        # room for new pitches shrinks while drafts pile up
        for i in range(21):
            add_row(state, cfg, today, f"B{i}", "", "", f"b{i}.com", f"hi@b{i}.com", "", "bbbbbbbbbbbbbbbb", "")
        assert new_allowed(state, cfg) == 0

        # ---- a whole run against a sheet in the normal column order ----
        grid = {(1, i): h for i, (_, h) in enumerate(COLUMNS)}

        def dump():
            with open(path, "w", newline="") as f:
                w = csv.writer(f)
                for n in range(1, max(n for n, _ in grid) + 1):
                    w.writerow([grid.get((n, c), "") for c in range(len(COLUMNS))])

        def write(writes):
            """Put a payload into the grid the way Sheets would show it afterwards."""
            for item in writes:
                cells = re.fullmatch(r"'Tracker'!([A-Z]+)(\d+)(?::([A-Z]+)(\d+))?", item["range"])
                assert cells, item["range"]
                c0 = sum((ord(ch) - 64) * 26 ** i for i, ch in enumerate(reversed(cells.group(1)))) - 1
                r0 = int(cells.group(2))
                if cells.group(3):
                    c1 = sum((ord(ch) - 64) * 26 ** i
                             for i, ch in enumerate(reversed(cells.group(3)))) - 1
                    assert len(item["values"]) == int(cells.group(4)) - r0 + 1, item["range"]
                    assert all(len(vals) == c1 - c0 + 1 for vals in item["values"]), item["range"]
                else:
                    assert [len(vals) for vals in item["values"]] == [1], item["range"]
                for dr, vals in enumerate(item["values"]):
                    for dc, val in enumerate(vals):
                        text = str(val)
                        grid[(r0 + dr, c0 + dc)] = text[1:] if text.startswith("'") else text

        dump()
        run = load_export(path, cfg)
        assert run["rows"] == [] and new_allowed(run, cfg) == 7
        for i, name in enumerate(("Aa", "Bb", "Cc"), start=1):
            add_row(run, cfg, today, name, "clothing", "A hoodie", f"{name}.com", f"hi@{name}.com",
                    f"https://{name}.com/contact", f"aaaaaaaaaaaaaaa{i}", f"https://mail/{i}")
        writes = payload(run)
        assert [w["range"] for w in writes] == ["'Tracker'!A2:R4"], "new rows go out as one block"
        write(writes)
        dump()
        assert differences(run, parse_export(path, cfg)) == []
        run = load_export(path, cfg)
        assert payload(run) == [] and [r["row"] for r in run["rows"]] == [2, 3, 4]

        # the export may arrive as plain CSV, as base64, or as JSON holding base64
        plain = open(path, "rb").read()
        for name, body in (("b64.txt", base64.b64encode(plain)),
                           ("wrapped.json", json.dumps(
                               {"id": "x", "content": base64.b64encode(plain).decode()}).encode())):
            other = os.path.join(tmp, name)
            with open(other, "wb") as f:
                f.write(body)
            assert parse_export(other, cfg)["rows"] == run["rows"], name
        with open(os.path.join(tmp, "note.json"), "w") as f:
            json.dump({"content": "(file sent separately)"}, f)
        try:
            parse_export(os.path.join(tmp, "note.json"), cfg)
            raise AssertionError("a file that is not the export was accepted")
        except Refused:
            pass

        # two pitches sent: one range, and the cells in between keep their values
        for n in (2, 3):
            sync_row(get_row(run, n), cfg, 1, "2026-12-20T14:00:00Z", "2026-12-20T14:00:00Z", False)
        writes = payload(run)
        assert [w["range"] for w in writes] == ["'Tracker'!B2:L3"], [w["range"] for w in writes]
        before = dict(grid)
        write(writes)
        assert {k for k in grid if grid[k] != before.get(k, "")} == {
            (n, c) for n in (2, 3) for c in (1, 2, 8, 10, 11)}, "only the changed cells differ"
        dump()
        assert differences(run, parse_export(path, cfg)) == []
        run = load_export(path, cfg)
        aa, bb, cc = (get_row(run, n) for n in (2, 3, 4))
        assert aa["v"]["next_due"] == "2026-12-23" and cc["v"]["status"] == "drafted"

        # a write that did not land, or landed on the wrong row, is reported
        sync_row(cc, cfg, 0, None, None, False)
        assert differences(run, parse_export(path, cfg)), "an unwritten change went unnoticed"
        write(payload(run))
        grid[(3, 0)], keep = "Someone else", grid[(3, 0)]
        dump()
        assert any("'Brand'" in d for d in differences(run, parse_export(path, cfg)))
        grid[(3, 0)] = keep
        dump()
        run = load_export(path, cfg)
        aa, bb, cc = (get_row(run, n) for n in (2, 3, 4))
        assert cc["v"]["status"] == "skipped"

        # automatic replies and bounces are handled once, and do not stop follow-ups
        mark_row(aa, cfg, "auto-reply", "2026-12-21T15:00:00Z", "out of office until January")
        assert aa["v"]["status"] == "sent" and aa["v"]["next_due"] == "2026-12-23"
        assert aa["v"]["reply"].startswith("Auto-reply") and seen(aa, cfg, "2026-12-21T15:00:20Z")
        assert not seen(aa, cfg, "2026-12-22T15:00:00Z")
        mark_row(bb, cfg, "bounced", "2026-12-20T14:01:00Z", "address not found")
        assert bb["v"]["status"] == "bounced" and seen(bb, cfg, "2026-12-20T14:01:00Z")
        assert [(r["row"], n) for r, n in due_rows(run, cfg, day("2026-12-23"))] == [(2, 1)]

        # a reply, then a new thread id: Notes sits between and is left alone
        mark_row(aa, cfg, "replied", "2026-12-22T15:00:00Z", "'Send your address", draft=True)
        assert aa["v"]["reply"] == "Send your address"
        setv(aa, "thread_id", "bbbbbbbbbbbbbbb1")
        setv(aa, "link", "https://mail/9")
        assert [w["range"] for w in payload(run)] == [
            "'Tracker'!B2:C2", "'Tracker'!L2:N3", "'Tracker'!P2:R2", "'Tracker'!B3"], \
            [w["range"] for w in payload(run)]
        write(payload(run))
        dump()
        assert differences(run, parse_export(path, cfg)) == []

        # the command line refuses a follow-up draft for a row that is not due
        import contextlib
        work = os.path.join(tmp, "state.json")
        quiet = io.StringIO()
        with contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
            assert main(["--state", work, "load", path, "--today", "2026-12-22"]) == 0
            assert main(["--state", work, "mark", "2", "followup-drafted",
                         "--today", "2026-12-22"]) == 2
            assert main(["--state", work, "sync", "2", "--sent-count", "1", "--first-sent",
                         "2026-12-20T14:00:00Z", "--last-sent", "2026-12-20T14:00:00Z"]) == 2, \
                "sync needs the draft list first"
            assert main(["--state", work, "drafts", "bbbbbbbbbbbbbbb1", "eeeeeeeeeeeeeee1"]) == 0
            assert main(["--state", work, "sync", "2", "--sent-count", "2", "--first-sent",
                         "2026-12-20T14:00:00Z", "--last-sent", "2026-12-22T16:00:00Z"]) == 0
            assert "reply draft still waiting" in quiet.getvalue()
            assert main(["--state", work, "drafts", "not-an-id"]) == 2
            assert main(["--state", work, "verify", path]) == 0
            assert main(["--state", work, "reply-queries", "--today", "2026-12-22"]) == 0
        assert "label:brand-outreach -from:me" in quiet.getvalue()
        assert "from:(aa.com OR bb.com)" not in quiet.getvalue(), "a bounced brand is not searched"
        assert "from:(aa.com)" in quiet.getvalue()

        # follow-ups come oldest first, and stop piling up when nobody sends them
        pile = load_export(path, cfg)
        for i, sent_on in enumerate(("2026-12-10", "2026-12-08", "2026-12-09"), start=1):
            r = add_row(pile, cfg, today, f"P{i}", "", "", f"p{i}.com", f"hi@p{i}.com", "",
                        f"ccccccccccccccc{i}", "")
            sync_row(r, cfg, 1, sent_on + "T15:00:00Z", sent_on + "T15:00:00Z", False)
        assert due_rows(pile, cfg, day("2026-12-19")) == [], "a pitch added this run is not due"
        committed(pile)
        tight = dict(cfg, max_unsent_followup_drafts=2)
        allowed, held = due_allowed(pile, tight, day("2026-12-19"))
        assert [r["v"]["brand"] for r, _ in allowed] == ["P2", "P3"] and held == 1
        mark_row(allowed[0][0], tight, "followup-drafted")
        allowed, held = due_allowed(pile, tight, day("2026-12-19"))
        assert [r["v"]["brand"] for r, _ in allowed] == ["P3"] and held == 1

        # a row set back to "sent" by hand gets its due date again
        grid[(3, 1)], grid[(3, 11)], grid[(3, 12)], grid[(3, 13)] = "sent", "", "", ""
        dump()
        again = load_export(path, cfg)
        assert get_row(again, 3)["v"]["next_due"] == "2026-12-23"
        assert get_row(again, 3)["dirty"] == ["next_due"]

        # brands on a shared host are told apart by their address, not by the host
        shop = load_export(path, cfg)
        assert check_candidate(shop, "Knit", "etsy.com/shop/knit", "knit@gmail.com")
        assert not check_candidate(shop, "Knit", "etsy.com/shop/knit", "knit@gmail.com",
                                   allow_freemail=True)
        add_row(shop, cfg, today, "Knit", "", "", "etsy.com/shop/knit", "knit@gmail.com", "",
                "ddddddddddddddd1", "", allow_freemail=True)
        assert not check_candidate(shop, "Purl", "etsy.com/shop/purl", "purl@gmail.com",
                                   allow_freemail=True)
        assert check_candidate(shop, "Knit Two", "knit.co", "knit@gmail.com", allow_freemail=True)
        assert check_candidate(shop, "Tee", "tee.myshopify.com", "hi@tee.com")

        # draft text: nothing shaped like a web address, no leftovers, nothing personal
        dcfg = dict(cfg, subject_markers=["gifted collab", "story feature"],
                    signoff=["Henson", "@pov_henson"], max_words={"pitch": 150, "followup": 70},
                    banned_words=["delv", "testament", "thrill", "elevat"])
        good = ("Hey Acme team,\n\nI'm Henson. I make short POV videos as @pov_henson (9.3k "
                "followers). 8 of my reels passed 1M views, and the biggest is at 3.1M, e.g. in "
                "the U.S. at 9 a.m.\n\nWould you be open to sending one over?\n\n"
                "You can see the videos on Instagram or TikTok at @pov_henson.\n\n"
                "Thanks,\nHenson\n@pov_henson")
        subj = "gifted collab? @pov_henson"
        assert check_draft(dcfg, "pitch", subj, good) == []
        assert check_draft(dcfg, "followup", "", good) == []
        assert check_draft(dcfg, "reply", "", good.replace("\n", "\r\n")) == []
        for bad in ("https://www.instagram.com/pov_henson/", "www.instagram.com/pov_henson",
                    "instagram.com/pov_henson", "tiktok.com/@pov_henson", "maple.ca",
                    "Booking.com", "gifted.Thanks", "HTTP://x"):
            assert check_draft(dcfg, "pitch", subj, good.replace("Would you", bad + " Would you")), bad
        assert check_draft(dcfg, "pitch", "story feature at acme.com?", good)
        assert check_draft(dcfg, "pitch", "quick question", good), "a pitch subject needs a marker"
        assert check_draft(dcfg, "pitch", "", good)
        for bad in ("I'm thrilled.", "Let me delve in.", "It Elevates everything.",
                    "A testament to you."):
            for kind in DRAFT_KINDS:
                assert check_draft(dcfg, kind, subj, good.replace("Would you", bad + " Would you")), bad
        assert check_draft(dict(dcfg, banned_words=[]), "pitch", subj,
                           good.replace("Would you", "I'm thrilled. Would you")) == []
        assert check_draft(dcfg, "pitch", subj, good.replace("Acme", "<Brand>"))
        assert check_draft(dcfg, "pitch", subj, good.replace("Would you", "<one reason\nfrom the product> Would you"))
        sized = good.replace("one over?", "one over? [ADD SIZE]")
        assert check_draft(dcfg, "pitch", subj, sized) and check_draft(dcfg, "followup", "", sized)
        assert check_draft(dcfg, "reply", "", sized) == []
        assert check_draft(dcfg, "reply", "", good.replace("one over?", "Write to hi@acme.com.")) == []
        assert check_draft(dcfg, "pitch", subj, good.replace("\nHenson\n@pov_henson", "\nHenson"))
        assert check_draft(dcfg, "pitch", subj, good.replace("Would you", "word " * 100 + "Would you"))
        assert check_draft(dcfg, "followup", "", good.replace("Would you", "word " * 20 + "Would you"))
        assert check_draft(dcfg, "reply", "", good.replace("Would you", "word " * 200 + "Would you")) == []
        for personal in ("Call me at 416-555-0123.", "Ship to 12 Maple Grove Road.",
                         "It is L3R 0A1.", "Flushing, NY 11355."):
            assert check_draft(dcfg, "reply", "", good.replace("Would you", personal + " Would you")), personal
        assert check_draft(dcfg, "reply", "", good.replace("Would you", "- one\n- two\nWould you"))
        assert check_draft(dcfg, "reply", "", good.replace("over?", "over!!"))
        assert check_draft(dcfg, "reply", "", "  \n ") == ["the body is empty"]
        body_file = os.path.join(tmp, "body.txt")
        with open(body_file, "w", encoding="utf-8") as f:
            f.write(good)
        with contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
            assert main(["check-draft", "--kind", "pitch", "--subject", subj, "--file", body_file]) == 0
            assert main(["check-draft", "--kind", "pitch", "--subject", "hello", "--file", body_file]) == 2
        assert "do not save this draft yet" in quiet.getvalue()

        # a missing column stops the run
        with open(path, "w", newline="") as f:
            csv.writer(f).writerow(["Brand", "Status"])
        try:
            load_export(path, cfg)
            raise AssertionError("a broken header row was accepted")
        except Refused:
            pass
    print("selftest passed")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--state", help="working copy file (or set OUTREACH_STATE)")
    p.add_argument("--config", help="config file (default: config.json beside this script)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("load", help="start a run from a fresh CSV export of the tracker")
    s.add_argument("csv", help="the export, as the download saved it")
    s.add_argument("--today")
    s.set_defaults(fn=cmd_load)

    s = sub.add_parser("summary", help="counts, drafts waiting, room for new pitches")
    s.add_argument("--today")
    s.set_defaults(fn=cmd_summary)

    s = sub.add_parser("todo", help="rows whose Gmail thread has to be checked")
    s.set_defaults(fn=cmd_todo)

    s = sub.add_parser("drafts", help="record the thread ids of every draft Gmail lists")
    s.add_argument("thread_ids", nargs="*")
    s.set_defaults(fn=cmd_drafts)

    s = sub.add_parser("sync", help="record what Gmail shows for a row's thread")
    s.add_argument("row", type=int)
    s.add_argument("--sent-count", type=int, required=True,
                   help="emails from Henson in the thread (drafts do not count)")
    s.add_argument("--first-sent", help="timestamp of his first email in the thread")
    s.add_argument("--last-sent", help="timestamp of his newest email in the thread")
    s.add_argument("--pending", choices=["yes", "no"],
                   help="is an unsent draft still on the thread? (default: what `drafts` recorded)")
    s.set_defaults(fn=cmd_sync)

    s = sub.add_parser("due", help="follow-ups to draft today")
    s.add_argument("--today")
    s.set_defaults(fn=cmd_due)

    s = sub.add_parser("reply-queries", help="Gmail searches that find brand replies")
    s.add_argument("--today")
    s.add_argument("--days", type=int, default=10)
    s.set_defaults(fn=cmd_reply_queries)

    s = sub.add_parser("find", help="look a thread, address or domain up in the tracker")
    s.add_argument("--thread-id")
    s.add_argument("--email")
    s.add_argument("--domain")
    s.set_defaults(fn=cmd_find)

    s = sub.add_parser("seen", help="was an incoming message already handled?")
    s.add_argument("row", type=int)
    s.add_argument("--ts", required=True)
    s.set_defaults(fn=cmd_seen)

    s = sub.add_parser("mark", help="record an event on a row")
    s.add_argument("row", type=int)
    s.add_argument("event", choices=["followup-drafted", "replied", "declined", "bounced",
                                     "auto-reply", "stop", "note"])
    s.add_argument("--date", help="when it happened (Gmail timestamp)")
    s.add_argument("--text", help="one line: what they said, or the note")
    s.add_argument("--draft", action="store_true", help="a reply draft was created")
    s.add_argument("--today")
    s.set_defaults(fn=cmd_mark)

    s = sub.add_parser("rethread", help="the email went out on a different thread")
    s.add_argument("row", type=int)
    s.add_argument("--thread-id", required=True)
    s.add_argument("--link")
    s.set_defaults(fn=cmd_rethread)

    for name, fn in (("check-new", cmd_check_new), ("add", cmd_add)):
        s = sub.add_parser(name, help="check a new brand" if name == "check-new"
                           else "add a brand whose pitch draft now exists")
        s.add_argument("--brand", required=True)
        s.add_argument("--website", required=True)
        s.add_argument("--email", required=True)
        s.add_argument("--allow-freemail", action="store_true")
        s.add_argument("--allow-other-domain", action="store_true")
        if name == "add":
            s.add_argument("--category", default="")
            s.add_argument("--ask", default="", help="the product the pitch asks for")
            s.add_argument("--source", default="", help="page where the address was found")
            s.add_argument("--thread-id", required=True)
            s.add_argument("--link", default="", help="the draft's viewUrl")
            s.add_argument("--today")
        s.set_defaults(fn=fn)

    s = sub.add_parser("domains", help="every domain already in the tracker")
    s.set_defaults(fn=cmd_domains)

    s = sub.add_parser("payload", help="the cells to write back, as JSON")
    s.set_defaults(fn=cmd_payload)

    s = sub.add_parser("verify", help="after writing: check a fresh export shows the changes")
    s.add_argument("csv")
    s.set_defaults(fn=cmd_verify)

    s = sub.add_parser("committed", help="mark the working copy as written without checking")
    s.set_defaults(fn=cmd_committed)

    s = sub.add_parser("localdate", help="a Gmail timestamp in local time")
    s.add_argument("ts")
    s.set_defaults(fn=cmd_localdate)

    s = sub.add_parser("check-draft", help="check an email's text before it is saved as a draft")
    s.add_argument("--kind", required=True, choices=DRAFT_KINDS)
    s.add_argument("--subject", default="", help="the subject line (a pitch needs one)")
    s.add_argument("--file", help="file holding the body (default: read it from standard input)")
    s.set_defaults(fn=cmd_check_draft)

    s = sub.add_parser("selftest", help="check the rules still behave")
    s.set_defaults(fn=cmd_selftest)

    args = p.parse_args(argv)
    try:
        args.fn(args, load_config(args.config))
    except Refused as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
