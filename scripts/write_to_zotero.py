"""Write the reviewed suggestions from the dry run to Zotero.

Run from the top folder of the repository: python scripts/write_to_zotero.py
It reads data/doi_suggestions.csv and data/date_suggestions.csv, written by find_missing_dois.py.

Settings (environment variables):
  ZOTERO_WRITE_API_KEY   the read/write key of the odisseitracker account
  ZOTERO_LIBRARY_ID      e.g. 4530732
  ZOTERO_LIBRARY_TYPE    "group" or "user"
  WHAT                   what to write: dois, dates, doi-to-check, or everything (default: dois)
  LIMIT                  at most this many items are changed in one run; 0 means no limit (default: 5)

What it writes:
  dois          rows marked "add":  the DOI, plus the tag doi-added-by-tracker
  dates         rows marked "add":  the date, plus the tag date-added-by-tracker
  doi-to-check  rows marked "check": the tag doi-to-check, plus a line in Extra:
                "Suggested DOI: 10.xxx (OpenAlex Wxxx; reason)". The DOI field is not touched.

Before every change it reads the item from Zotero again and skips it when someone has changed it
since the dry run: a DOI or date has been filled in, the title has changed, or the item has the tag
doi-rejected or doi-to-check. Each change is logged in data/zotero_changes.csv, and the item as it
was before the change is saved in data/zotero_backup/<date>.json, so it can always be put back.
"""
import csv
import datetime
import json
import os
import re
import sys
import time
import unicodedata

import requests

LIBRARY_ID = os.environ.get("ZOTERO_LIBRARY_ID", "")
LIBRARY_TYPE = os.environ.get("ZOTERO_LIBRARY_TYPE") or "group"
API_KEY = os.environ.get("ZOTERO_WRITE_API_KEY", "").strip()
WHAT = (os.environ.get("WHAT") or "dois").strip().lower()
LIMIT = int(os.environ.get("LIMIT") or 5)

if not LIBRARY_ID or not API_KEY:
    sys.exit("ZOTERO_LIBRARY_ID and ZOTERO_WRITE_API_KEY must be set")
if WHAT not in ("dois", "dates", "doi-to-check", "everything"):
    sys.exit(f"WHAT must be dois, dates, doi-to-check or everything, not '{WHAT}'")

BASE = f"https://api.zotero.org/{LIBRARY_TYPE}s/{LIBRARY_ID}"
HEADERS = {"Zotero-API-Version": "3", "Zotero-API-Key": API_KEY}
TODAY = datetime.date.today().isoformat()
STOP_TAGS = {"doi-rejected", "doi-to-check"}  # never touch the DOI of items with these tags
DOI_PATTERN = re.compile(r"10\.\d{4,9}/\S+", re.IGNORECASE)


def norm(text):
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return " ".join(re.sub(r"[\W_]+", " ", text).split())


def zotero(method, url, **kwargs):
    """One Zotero request, waiting when Zotero asks us to slow down."""
    for attempt in range(5):
        response = requests.request(method, url, headers={**HEADERS, **kwargs.pop("headers", {})},
                                    timeout=60, **kwargs)
        wait = response.headers.get("Retry-After") or response.headers.get("Backoff")
        if response.status_code in (429, 503):
            time.sleep(int(wait or 2 ** attempt))
            continue
        if wait:
            time.sleep(int(wait))
        return response
    return response


# Check the key before doing anything: it must be allowed to write to this library.
check = zotero("GET", f"https://api.zotero.org/keys/{API_KEY}")
if check.status_code != 200:
    sys.exit(f"Zotero does not accept ZOTERO_WRITE_API_KEY (HTTP {check.status_code})")
access = check.json().get("access", {})
group_access = access.get("groups", {}).get(LIBRARY_ID) or access.get("groups", {}).get("all") or {}
if LIBRARY_TYPE == "group" and not group_access.get("write"):
    sys.exit(f"ZOTERO_WRITE_API_KEY (account {check.json().get('username')}) "
             f"has no write access to group {LIBRARY_ID}")

field_cache = {}


def has_doi_field(item_type):
    """Some item types (books, theses, web pages ...) have no DOI field; then the DOI goes in Extra."""
    if item_type not in field_cache:
        template = zotero("GET", "https://api.zotero.org/items/new", params={"itemType": item_type})
        field_cache[item_type] = template.status_code == 200 and "DOI" in template.json()
    return field_cache[item_type]


def current_doi(data):
    """Same rule as fetch_zotero.py: DOI field, then 'DOI:' in Extra, then a doi.org URL."""
    texts = [data.get("DOI", "")]
    texts += [line for line in data.get("extra", "").splitlines() if line.lower().startswith("doi:")]
    if "doi.org" in data.get("url", ""):
        texts.append(data["url"])
    return next((m.group(0) for t in texts if (m := DOI_PATTERN.search(t or ""))), "")


def tags_of(data):
    return {t["tag"] for t in data.get("tags", [])}


def add_line(extra, line):
    return (extra.rstrip() + "\n" + line).strip()


def read_csv(path):
    if not os.path.exists(path):
        sys.exit(f"{path} not found: run 'Find missing DOIs (dry run)' first")
    with open(path, newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


# ---------------------------------------------------------------- what to do, item by item
# Each task: (zotero_key, title in the report, action, value, extra info)
tasks = []
if WHAT in ("dois", "everything"):
    tasks += [(r["zotero_key"], r["zotero_title"], "doi", r["suggested_doi"], r)
              for r in read_csv("data/doi_suggestions.csv") if r["decision"] == "add"]
if WHAT in ("dates", "everything"):
    tasks += [(r["zotero_key"], r["zotero_title"], "date", r["suggested_date"], r)
              for r in read_csv("data/date_suggestions.csv") if r["decision"] == "add" and r["suggested_date"]]
if WHAT in ("doi-to-check", "everything"):
    tasks += [(r["zotero_key"], r["zotero_title"], "doi-to-check", r["suggested_doi"], r)
              for r in read_csv("data/doi_suggestions.csv") if r["decision"] == "check" and r["suggested_doi"]]


def plan(action, value, row, data):
    """Return (changes to send to Zotero, log rows) or (None, reason to skip)."""
    tags = tags_of(data)
    if norm(data.get("title")) != norm(row["zotero_title"]):
        return None, "title changed since the dry run"
    log = []

    if action == "doi":
        if current_doi(data):
            return None, "already has a DOI"
        if tags & STOP_TAGS or "doi-added-by-tracker" in tags:
            return None, "tagged " + ", ".join(sorted(tags & (STOP_TAGS | {"doi-added-by-tracker"})))
        if has_doi_field(data["itemType"]):
            changes = {"DOI": value}
            log.append(("DOI", data.get("DOI", ""), value))
        else:
            changes = {"extra": add_line(data.get("extra", ""), f"DOI: {value}")}
            log.append(("Extra", "", f"DOI: {value}"))
        new_tag = "doi-added-by-tracker"

    elif action == "date":
        if data.get("date", "").strip():
            return None, "already has a date"
        if norm(current_doi(data)) != norm(row["doi"]):
            return None, "DOI changed since the dry run"
        changes = {"date": value}
        log.append(("Date", "", value))
        new_tag = "date-added-by-tracker"

    else:  # doi-to-check
        if current_doi(data):
            return None, "already has a DOI"
        if tags & STOP_TAGS:
            return None, "tagged " + ", ".join(sorted(tags & STOP_TAGS))
        if "suggested doi:" in data.get("extra", "").lower():
            return None, "already has a suggested DOI in Extra"
        # Keep each reason short: drop the advice after a colon ("...: find the preprint's own DOI").
        reason = "; ".join(part.split(":")[0] for part in row["reason"].split("; "))
        line = f"Suggested DOI: {value} (OpenAlex {row['openalex_id']}; {reason})"
        changes = {"extra": add_line(data.get("extra", ""), line)}
        log.append(("Extra", "", line))
        new_tag = "doi-to-check"

    changes["tags"] = data.get("tags", []) + [{"tag": new_tag}]
    log.append(("Tag", "", new_tag))
    return changes, log


# ---------------------------------------------------------------- do it
changed, skipped, failed = [], [], []
backup = []
for key, title, action, value, row in tasks:
    if LIMIT and len(changed) >= LIMIT:
        break
    response = zotero("GET", f"{BASE}/items/{key}")
    if response.status_code == 404:
        skipped.append((key, title, action, "item no longer in Zotero"))
        continue
    response.raise_for_status()
    item = response.json()
    data = item["data"]
    changes, log = plan(action, value, row, data)
    if changes is None:
        skipped.append((key, title, action, log))
        continue

    result = zotero("PATCH", f"{BASE}/items/{key}", json=changes,
                    headers={"If-Unmodified-Since-Version": str(item["version"])})
    if result.status_code == 204:
        backup.append(data)
        changed.append([{"date": TODAY, "zotero_key": key, "title": title, "action": action,
                         "field": field, "old_value": old, "new_value": new,
                         "open_in_zotero": f"zotero://select/{LIBRARY_TYPE}s/{LIBRARY_ID}/items/{key}"}
                        for field, old, new in log])
        print(f"  changed  {action:12} {title[:70]}")
    elif result.status_code == 412:
        skipped.append((key, title, action, "changed in Zotero while this run was going"))
    else:
        failed.append((key, title, action, f"HTTP {result.status_code}: {result.text[:200]}"))

# ---------------------------------------------------------------- log and backup
rows = [r for item_rows in changed for r in item_rows]
if rows:
    path = "data/zotero_changes.csv"
    new_file = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0].keys()))
        if new_file:
            writer.writeheader()
        writer.writerows(rows)

    os.makedirs("data/zotero_backup", exist_ok=True)
    backup_path = f"data/zotero_backup/{TODAY}.json"
    earlier = []
    if os.path.exists(backup_path):
        with open(backup_path, encoding="utf-8") as file:
            earlier = json.load(file)
    with open(backup_path, "w", encoding="utf-8") as file:
        json.dump(earlier + backup, file, ensure_ascii=False, indent=1)

print(f"\nWhat: {WHAT}, limit: {LIMIT or 'none'}")
print(f"Changed: {len(changed)} items. Skipped: {len(skipped)}. Failed: {len(failed)}.")
left = len(tasks) - len(changed) - len(skipped) - len(failed)
if left:
    print(f"{left} more items are waiting: run again (a higher limit, or 0 for no limit) to do them.")
for key, title, action, reason in skipped:
    print(f"  skipped  {action:12} {title[:60]}  ({reason})")
for key, title, action, reason in failed:
    print(f"  FAILED   {action:12} {title[:60]}  ({reason})")
if failed:
    sys.exit(1)
