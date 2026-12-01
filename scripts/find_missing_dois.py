"""Suggest missing DOIs and dates for Zotero items, using OpenAlex. DRY RUN: changes nothing in Zotero.

Run from the top folder of the repository: python scripts/find_missing_dois.py
It reads data/zotero_items.csv (written by fetch_zotero.py) and needs OPENALEX_API_KEY.

Writes two reports:
  data/doi_suggestions.csv   one row per item without a DOI: the best OpenAlex match and a decision
  data/date_suggestions.csv  one row per item with a DOI but no year: the date OpenAlex has for that DOI

Decisions in doi_suggestions.csv:
  add        near-certain match: later versions of this script will write it to Zotero
             (tag "doi-added-by-tracker")
  check      possible match: will be tagged "doi-to-check" with the DOI in the Extra field
  no match   nothing similar enough on OpenAlex
  skipped    the Zotero title is too short or not a real title, so it cannot be searched
"""
import csv
import html
import os
import re
import sys
import time
import unicodedata
from difflib import SequenceMatcher

import requests

API = "https://api.openalex.org"
API_KEY = os.environ.get("OPENALEX_API_KEY", "").strip()
GROUP_ID = os.environ.get("ZOTERO_LIBRARY_ID", "4530732")

# Thresholds: how similar titles must be (1.0 = identical after removing punctuation and case).
ADD_SIMILARITY = 0.95     # needed for "add", together with a matching first author and year
CHECK_SIMILARITY = 0.85   # needed for "check"
PREFIX_MIN = 25           # a Zotero title cut off after this many characters can still match as "check"
# OpenAlex types that are probably a different version of the same work (preprint, dataset, ...).
OTHER_VERSION_TYPES = {"preprint", "dataset", "other", "paratext", "peer-review"}
# Zotero types for which a preprint DOI is the right one.
PREPRINT_LIKE = {"preprint", "report", "manuscript", "document", "webpage"}

if not API_KEY:
    sys.exit("OPENALEX_API_KEY is not set (Settings -> Secrets and variables -> Actions)")


def norm(text):
    """Lower case, no accents, no punctuation: 'Well-Being’s' -> 'well being s'."""
    text = unicodedata.normalize("NFKD", html.unescape(re.sub(r"<[^>]+>", " ", text or "")))
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return " ".join(re.sub(r"[\W_]+", " ", text).split())


def similarity(a, b):
    return SequenceMatcher(None, norm(a), norm(b), autojunk=False).ratio()


def clean_title(title):
    """Remove website names that Zotero sometimes adds, e.g. '... - ProQuest'."""
    return re.sub(r"\s+[-|]\s+(ProQuest|ResearchGate|JSTOR|SSRN|Google Scholar|ScienceDirect)\s*$", "",
                  title or "", flags=re.I).strip()


def searchable(title, authors):
    """False for titles like 'Google Scholar', 'vanGils_masterthesis2526' or a bare URL.
    Short titles ('Cities and Tasks') are fine when the item has an author to match on."""
    words = norm(title).split()
    long_enough = len(words) >= 4 or (len(words) >= 2 and authors)
    return bool(long_enough) and not title.lower().startswith("http") and norm(title) != "google scholar"


def first_author(authors):
    """'Walasek, Vermeent, Frankenhuis' or 'Nunner et al.' -> 'walasek' / 'nunner'."""
    name = (authors or "").split(",")[0].replace(" et al.", "")
    return norm(name)


def openalex(path, **params):
    params["api_key"] = API_KEY
    for attempt in range(5):
        response = requests.get(API + path, params=params, timeout=60)
        if response.status_code == 404:
            return None
        if response.status_code == 429 or response.status_code >= 500:
            time.sleep(2 ** attempt)
            continue
        response.raise_for_status()
        time.sleep(0.1)
        return response.json()
    response.raise_for_status()


def doi_of(work):
    return (work.get("doi") or "").replace("https://doi.org/", "")


def author_names(work):
    return [norm(a["author"].get("display_name", "")) for a in work.get("authorships", [])]


def judge(row, work, runner_up, known_dois):
    """Return (decision, reason) for the best OpenAlex match of one Zotero item."""
    zotero_title = clean_title(row["title"])
    sim = similarity(zotero_title, work.get("title") or "")
    prefix = (len(norm(zotero_title)) >= PREFIX_MIN
              and norm(work.get("title") or "").startswith(norm(zotero_title)))
    if sim < CHECK_SIMILARITY and not prefix:
        return "no match", f"best title similarity only {sim:.2f}", sim

    reasons = []
    author = first_author(row["authors"])
    names = author_names(work)
    if not author:
        reasons.append("Zotero item has no author")
    elif not any(author in n for n in names):
        reasons.append("first author not among OpenAlex authors")

    year = row["year"]
    oa_year = work.get("publication_year")
    if year and oa_year and abs(int(year) - int(oa_year)) > 1:
        reasons.append(f"year differs (Zotero {year}, OpenAlex {oa_year})")

    if sim < ADD_SIMILARITY:
        reasons.append(f"title similarity {sim:.2f}" + (" (Zotero title is cut off)" if prefix else ""))
    if work.get("type") in OTHER_VERSION_TYPES and row["item_type"] not in PREPRINT_LIKE:
        reasons.append(f"OpenAlex type is '{work.get('type')}', Zotero type is '{row['item_type']}'")
    if row["item_type"] == "preprint" and work.get("type") not in OTHER_VERSION_TYPES:
        reasons.append("Zotero says preprint, OpenAlex has the published version")
    if doi_of(work).lower() in known_dois:
        reasons.append("this DOI is already on another Zotero item (duplicate?)")
    if runner_up and similarity(zotero_title, runner_up.get("title") or "") >= ADD_SIMILARITY:
        reasons.append(f"a second OpenAlex record has the same title ({doi_of(runner_up)})")

    return ("check", "; ".join(reasons), sim) if reasons else ("add", "title, first author and year match", sim)


with open("data/zotero_items.csv", newline="", encoding="utf-8") as file:
    items = list(csv.DictReader(file))
known_dois = {r["doi"].lower() for r in items if r["doi"]}

# ---------------------------------------------------------------- 1. items without a DOI
doi_rows = []
for row in (r for r in items if not r["doi"]):
    title = clean_title(row["title"])
    out = {"decision": "", "reason": "", "zotero_key": row["zotero_key"], "zotero_item_type": row["item_type"],
           "zotero_title": row["title"], "zotero_authors": row["authors"], "zotero_year": row["year"],
           "suggested_doi": "", "openalex_title": "", "openalex_authors": "", "openalex_date": "",
           "openalex_type": "", "openalex_venue": "", "title_similarity": "", "openalex_id": "",
           "open_in_zotero": f"zotero://select/groups/{GROUP_ID}/items/{row['zotero_key']}"}
    if not searchable(title, row["authors"]):
        out.update(decision="skipped", reason="title too short or not a real title; fix it in Zotero")
        doi_rows.append(out)
        continue

    query = norm(title)  # punctuation (especially commas) would break the OpenAlex filter
    result = openalex("/works", filter=f"title.search:{query}", **{"per-page": 10})
    candidates = [w for w in (result or {}).get("results", []) if w.get("doi")]
    candidates.sort(key=lambda w: similarity(title, w.get("title") or ""), reverse=True)
    if not candidates:
        out.update(decision="no match", reason="no OpenAlex record with a DOI found")
        doi_rows.append(out)
        continue

    best = candidates[0]
    runner_up = next((w for w in candidates[1:] if doi_of(w).lower() != doi_of(best).lower()), None)
    decision, reason, sim = judge(row, best, runner_up, known_dois)
    out.update(decision=decision, reason=reason, title_similarity=f"{sim:.2f}")
    if decision != "no match":
        venue = ((best.get("primary_location") or {}).get("source") or {}).get("display_name") or ""
        names = [a["author"].get("display_name", "") for a in best.get("authorships", [])]
        out.update(suggested_doi=doi_of(best), openalex_title=best.get("title") or "",
                   openalex_authors=", ".join(names[:3]) + (" et al." if len(names) > 3 else ""),
                   openalex_date=best.get("publication_date") or "", openalex_type=best.get("type") or "",
                   openalex_venue=venue, openalex_id=best["id"].replace("https://openalex.org/", ""))
    doi_rows.append(out)
    print(f"  {decision:8} {title[:80]}")

# ---------------------------------------------------------------- 2. items with a DOI but no year
date_rows = []
for row in (r for r in items if r["doi"] and not r["year"]):
    work = openalex("/works/https://doi.org/" + row["doi"])  # DOI lookups are free on OpenAlex
    date_rows.append({
        "decision": "add" if work and work.get("publication_date") else "no date found",
        "zotero_key": row["zotero_key"], "zotero_title": row["title"], "doi": row["doi"],
        "suggested_date": (work or {}).get("publication_date") or "",
        "open_in_zotero": f"zotero://select/groups/{GROUP_ID}/items/{row['zotero_key']}"})

# ---------------------------------------------------------------- reports
order = {"add": 0, "check": 1, "no match": 2, "skipped": 3}
doi_rows.sort(key=lambda r: (order[r["decision"]], r["zotero_title"].lower()))
for path, rows in (("data/doi_suggestions.csv", doi_rows), ("data/date_suggestions.csv", date_rows)):
    if rows:
        with open(path, "w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)

count = lambda rows, d: sum(r["decision"] == d for r in rows)
print(f"\nItems without a DOI: {len(doi_rows)}")
for d in order:
    print(f"  {d:9} {count(doi_rows, d)}")
print(f"Items with a DOI but no year: {len(date_rows)}; date found for {count(date_rows, 'add')}")
print("DRY RUN: nothing was changed in Zotero.")
