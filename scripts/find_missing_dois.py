"""Suggest missing DOIs and dates for Zotero items, using OpenAlex. DRY RUN: changes nothing in Zotero.

Run from the top folder of the repository: python scripts/find_missing_dois.py
It reads data/zotero_items.csv (written by fetch_zotero.py), and data/citations.csv if it exists.
It needs OPENALEX_API_KEY.

Writes three reports:
  data/doi_suggestions.csv    one row per item without a DOI: the best OpenAlex match and a decision
  data/date_suggestions.csv   one row per item with a DOI but no year: the date OpenAlex has for that DOI
  data/zotero_duplicates.csv  items that share a title with another item, and what to do about them

Decisions in doi_suggestions.csv:
  add        near-certain match: later versions of this script will write it to Zotero
             (tag "doi-added-by-tracker")
  check      possible match: will be tagged "doi-to-check" with the DOI in the Extra field
  duplicate  the matching DOI is already on another Zotero item: probably the same paper twice
  no match   nothing similar enough on OpenAlex
  skipped    the Zotero title is too short or not a real title, so it cannot be searched

Preprints and published versions are separate Zotero items, each with its own DOI. So a Zotero
preprint is matched to the preprint's DOI and a journal article to the article's DOI. The dashboard
counts the two as one paper when OpenAlex links them (it usually does); zotero_duplicates.csv lists
the pairs it doesn't link.
"""
import csv
import html
import os
import re
import sys
import time
import unicodedata
from collections import defaultdict
from difflib import SequenceMatcher

import requests

API = "https://api.openalex.org"
API_KEY = os.environ.get("OPENALEX_API_KEY", "").strip()
GROUP_ID = os.environ.get("ZOTERO_LIBRARY_ID", "4530732")

# Thresholds: how similar titles must be (1.0 = identical after removing punctuation and case).
ADD_SIMILARITY = 0.95     # needed for "add", together with a matching first author and year
CHECK_SIMILARITY = 0.85   # needed for "check"
PREFIX_MIN = 25           # a Zotero title cut off after this many characters can still match as "check"

# Zotero item types that are usually a preprint or working paper, not the published version.
ZOTERO_PREPRINT_TYPES = {"preprint", "manuscript", "document", "webpage", "report"}
# OpenAlex types and DOI prefixes that mean "preprint or working paper".
OPENALEX_PREPRINT_TYPES = {"preprint", "report"}
PREPRINT_DOI_PREFIXES = (
    "10.48550/",   # arXiv
    "10.31234/",   # PsyArXiv
    "10.31235/",   # SocArXiv
    "10.31219/",   # OSF Preprints
    "10.2139/",    # SSRN
    "10.1101/",    # bioRxiv, medRxiv
    "10.21203/",   # Research Square
    "10.5281/",    # Zenodo
)
# OpenAlex types that are a different kind of thing altogether.
OTHER_THING_TYPES = {"dataset", "other", "paratext", "peer-review", "erratum", "editorial", "letter"}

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
    """Return (title, cut_off). Removes website names that Zotero sometimes adds
    ('... - ProQuest', '... | Open Research Europe') and stops at '...' when the title was cut off."""
    title = (title or "").strip()
    title = re.sub(r"\s+-\s+(ProQuest|ResearchGate|JSTOR|SSRN|Google Scholar|ScienceDirect)\s*$", "",
                   title, flags=re.I)
    title = re.sub(r"\s+\|\s+[^|]{2,60}$", "", title)  # ' | Site name' at the end
    cut_off = False
    for dots in ("...", "…"):
        if dots in title:
            title, cut_off = title.split(dots)[0].strip(), True
    return title, cut_off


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


def doi_registered(doi):
    """True if doi.org knows this DOI. Some recent SSRN and OpenAlex DOIs aren't registered yet."""
    try:
        response = requests.get("https://doi.org/api/handles/" + doi, timeout=30)
        return response.status_code == 200 and response.json().get("responseCode") == 1
    except (requests.RequestException, ValueError):
        return True  # can't tell: don't block the match on a network hiccup


def doi_of(work):
    return (work.get("doi") or "").replace("https://doi.org/", "")


def doi_key(doi):
    """Compare DOIs without case or OSF version suffix: '10.31235/OSF.IO/X4KU2_v1' -> '10.31235/osf.io/x4ku2'."""
    return re.sub(r"_v\d+$", "", (doi or "").strip().lower())


def is_preprint(work):
    return (work.get("type") in OPENALEX_PREPRINT_TYPES
            or doi_of(work).lower().startswith(PREPRINT_DOI_PREFIXES))


def author_names(work):
    return [norm(a["author"].get("display_name", "")) for a in work.get("authorships", [])]


def title_match(title, cut_off, work):
    """Return (similarity, is_prefix) between a Zotero title and an OpenAlex record."""
    sim = similarity(title, work.get("title") or "")
    prefix = (len(norm(title)) >= PREFIX_MIN and norm(work.get("title") or "").startswith(norm(title)))
    return sim, prefix


def judge(row, title, cut_off, work, same_version_twin):
    """Return (decision, reason, similarity) for the chosen OpenAlex record of one Zotero item."""
    sim, prefix = title_match(title, cut_off, work)
    reasons, notes = [], []

    author = first_author(row["authors"])
    if not author:
        reasons.append("Zotero item has no author")
    elif not any(author in n for n in author_names(work)):
        reasons.append("first author not among OpenAlex authors")

    year, oa_year = row["year"], work.get("publication_year")
    if year and oa_year and abs(int(year) - int(oa_year)) > 1:
        reasons.append(f"year differs (Zotero {year}, OpenAlex {oa_year})")

    if sim < ADD_SIMILARITY:
        reasons.append(f"title similarity {sim:.2f}" + (" (Zotero title is cut off)" if prefix else ""))

    zotero_preprint = row["item_type"] in ZOTERO_PREPRINT_TYPES
    if zotero_preprint and not is_preprint(work):
        reasons.append(f"Zotero item is a {row['item_type']} (probably a preprint) but OpenAlex only has "
                       "the published version: find the preprint's own DOI, or change the item type")
    elif not zotero_preprint and is_preprint(work) and row["item_type"] in ("journalArticle", "bookSection"):
        reasons.append(f"Zotero says {row['item_type']} but OpenAlex only has a preprint: "
                       "the published version may not be on OpenAlex yet, or the Zotero type is wrong")
    if work.get("type") in OTHER_THING_TYPES:
        reasons.append(f"OpenAlex type is '{work.get('type')}'")
    if same_version_twin:
        reasons.append(f"a second OpenAlex record has the same title ({doi_of(same_version_twin)})")
    if not reasons and not doi_registered(doi_of(work)):
        reasons.append("this DOI is not registered at doi.org (yet), so the link doesn't work")

    # Harmless differences: keep "add", but say so.
    if work.get("type") in ("dissertation", "report") and row["item_type"] == "journalArticle":
        notes.append(f"OpenAlex calls this a {work.get('type')}: check the Zotero item type")

    if reasons:
        return "check", "; ".join(reasons + notes), sim
    return "add", "; ".join(["title, first author and year match"] + notes), sim


with open("data/zotero_items.csv", newline="", encoding="utf-8") as file:
    items = list(csv.DictReader(file))
keys_by_doi = defaultdict(list)
for r in items:
    if r["doi"]:
        keys_by_doi[doi_key(r["doi"])].append(r["zotero_key"])


def zotero_link(key):
    return f"zotero://select/groups/{GROUP_ID}/items/{key}"


# ---------------------------------------------------------------- 1. items without a DOI
doi_rows = []
for row in (r for r in items if not r["doi"]):
    title, cut_off = clean_title(row["title"])
    out = {"decision": "", "reason": "", "zotero_key": row["zotero_key"], "zotero_item_type": row["item_type"],
           "zotero_title": row["title"], "zotero_authors": row["authors"], "zotero_year": row["year"],
           "suggested_doi": "", "openalex_title": "", "openalex_authors": "", "openalex_date": "",
           "openalex_type": "", "openalex_venue": "", "title_similarity": "", "openalex_id": "",
           "open_in_zotero": zotero_link(row["zotero_key"])}
    if not searchable(title, row["authors"]):
        out.update(decision="skipped", reason="title too short or not a real title; fix it in Zotero")
        doi_rows.append(out)
        continue

    query = norm(title)  # punctuation (especially commas) would break the OpenAlex filter
    result = openalex("/works", filter=f"title.search:{query}", **{"per-page": 10})
    candidates = [w for w in (result or {}).get("results", []) if w.get("doi")]

    # Keep only records whose title matches; set aside those whose DOI is already in Zotero.
    matching, taken = [], []
    for work in candidates:
        sim, prefix = title_match(title, cut_off, work)
        if sim >= CHECK_SIMILARITY or prefix:
            (taken if doi_key(doi_of(work)) in keys_by_doi else matching).append((sim, work))

    if not matching and taken:
        sim, work = max(taken, key=lambda t: t[0])
        others = ", ".join(keys_by_doi[doi_key(doi_of(work))])
        out.update(decision="duplicate", title_similarity=f"{sim:.2f}",
                   reason=f"the matching DOI is already on Zotero item {others}: if it is the same version, "
                          "merge the two items; if one is the preprint, give it the preprint's DOI")
        best = work
    elif not matching:
        best_sim = max((title_match(title, cut_off, w)[0] for w in candidates), default=0)
        out.update(decision="no match", reason=f"no OpenAlex record with a similar title (best {best_sim:.2f})"
                   if candidates else "no OpenAlex record with a DOI found")
        doi_rows.append(out)
        print(f"  {out['decision']:9} {title[:80]}")
        continue
    else:
        # Prefer the record of the same version as the Zotero item, then the most similar title.
        wants_preprint = row["item_type"] in ZOTERO_PREPRINT_TYPES
        matching.sort(key=lambda t: (is_preprint(t[1]) == wants_preprint, t[0]), reverse=True)
        best = matching[0][1]
        twin = next((w for s, w in matching[1:] if s >= ADD_SIMILARITY
                     and is_preprint(w) == is_preprint(best)
                     and doi_key(doi_of(w)) != doi_key(doi_of(best))), None)
        decision, reason, sim = judge(row, title, cut_off, best, twin)
        out.update(decision=decision, reason=reason, title_similarity=f"{sim:.2f}")

    venue = ((best.get("primary_location") or {}).get("source") or {}).get("display_name") or ""
    names = [a["author"].get("display_name", "") for a in best.get("authorships", [])]
    out.update(suggested_doi=doi_of(best), openalex_title=best.get("title") or "",
               openalex_authors=", ".join(names[:3]) + (" et al." if len(names) > 3 else ""),
               openalex_date=best.get("publication_date") or "", openalex_type=best.get("type") or "",
               openalex_venue=venue, openalex_id=best["id"].replace("https://openalex.org/", ""))
    doi_rows.append(out)
    print(f"  {out['decision']:9} {title[:80]}")

# ---------------------------------------------------------------- 2. items with a DOI but no year
date_rows = []
for row in (r for r in items if r["doi"] and not r["year"]):
    work = openalex("/works/https://doi.org/" + row["doi"])  # DOI lookups are free on OpenAlex
    date = (work or {}).get("publication_date") or ""
    note = ""
    if date.endswith("-01-01"):
        # OpenAlex uses 1 January when it only knows the year: don't pretend to know the day.
        date, note = date[:4], "OpenAlex only knows the year"
    if date and doi_of(work or {}).lower().startswith("10.2139/"):
        note = (note + "; " if note else "") + "SSRN date: may be a later revision, not the first posting"
    date_rows.append({
        "decision": "add" if date else "no date found",
        "zotero_key": row["zotero_key"], "zotero_title": row["title"], "doi": row["doi"],
        "suggested_date": date, "note": note, "open_in_zotero": zotero_link(row["zotero_key"])})

# ---------------------------------------------------------------- 3. items that share a title
openalex_ids = {}
if os.path.exists("data/citations.csv"):
    with open("data/citations.csv", newline="", encoding="utf-8") as file:
        openalex_ids = {doi_key(r["doi"]): r["openalex_id"] for r in csv.DictReader(file)}

groups = defaultdict(list)
for row in items:
    title, _ = clean_title(row["title"])
    if len(norm(title)) > 15:
        groups[norm(title)].append(row)

STATUS = [  # (status, what to do), in order of urgency
    ("counted twice", "Different DOIs that OpenAlex treats as different works, so the dashboard counts "
                      "them twice. Check: two versions of one paper, or really two outputs?"),
    ("same DOI twice", "The same DOI is on two Zotero items. Merge them in Zotero "
                       "(select both, then Merge Items); one item can sit in several folders."),
    ("one has no DOI", "Give the item without a DOI the DOI of its own version (see doi_suggestions.csv), "
                       "or merge it into the other item if it is the same version."),
    ("counted once", "Preprint and published version, each with its own DOI. OpenAlex links them, "
                     "so the dashboard counts them once. Nothing to do."),
]
dup_rows = []
for number, group in enumerate((g for g in groups.values() if len(g) > 1), start=1):
    dois = [doi_key(r["doi"]) for r in group]
    if "" in dois:
        status = "one has no DOI"
    elif len(set(dois)) < len(dois):
        status = "same DOI twice"
    elif len({openalex_ids.get(d) or d for d in dois}) > 1:
        status = "counted twice"
    else:
        status = "counted once"
    for row in group:
        dup_rows.append({"group": number, "status": status, "what_to_do": dict(STATUS)[status],
                         "zotero_key": row["zotero_key"], "item_type": row["item_type"], "doi": row["doi"],
                         "openalex_id": openalex_ids.get(doi_key(row["doi"]), ""), "year": row["year"],
                         "title": row["title"], "folders": row["folders"],
                         "open_in_zotero": zotero_link(row["zotero_key"])})
rank = {s: i for i, (s, _) in enumerate(STATUS)}
dup_rows.sort(key=lambda r: (rank[r["status"]], r["title"].lower(), r["group"]))

# ---------------------------------------------------------------- reports
order = {"add": 0, "check": 1, "duplicate": 2, "no match": 3, "skipped": 4}
doi_rows.sort(key=lambda r: (order[r["decision"]], r["zotero_title"].lower()))
reports = (("data/doi_suggestions.csv", doi_rows), ("data/date_suggestions.csv", date_rows),
           ("data/zotero_duplicates.csv", dup_rows))
for path, rows in reports:
    if rows:
        with open(path, "w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)

count = lambda rows, field, value: sum(r[field] == value for r in rows)
print(f"\nItems without a DOI: {len(doi_rows)}")
for d in order:
    print(f"  {d:9} {count(doi_rows, 'decision', d)}")
print(f"Items with a DOI but no year: {len(date_rows)}; date found for {count(date_rows, 'decision', 'add')}")
print(f"Titles shared by several items: {len({r['group'] for r in dup_rows})}")
for status, _ in STATUS:
    print(f"  {status:15} {len({r['group'] for r in dup_rows if r['status'] == status})}")
print("DRY RUN: nothing was changed in Zotero.")
