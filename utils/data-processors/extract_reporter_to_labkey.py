#!/usr/bin/env python3
"""
Uniqueness is determined by appl_id alone: any record whose appl_id
already exists in LabKey will be skipped.

RePORTER usually publishes an award two to eight weeks after its
award_notice_date, so the routine sync selects records by the date
RePORTER added them, not by notice date.

Run the sync::

       python extract_reporter_to_labkey.py                    # awards added in the last 45 days
       python extract_reporter_to_labkey.py --lookback-days 90 # longer catch-up window
       python extract_reporter_to_labkey.py --start 2025-03-01 # back-fill by award_notice_date
       python extract_reporter_to_labkey.py --force            # back-fill 10 years

The script exits non-zero when any record is rejected by LabKey or is
still missing after the sync, so a failed import fails the workflow.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import re
import sys
import time
import traceback
from datetime import date, datetime, timedelta
from typing import Dict, Iterator, List, Set, Tuple, Any

import requests
from labkey.api_wrapper import APIWrapper
from labkey.exceptions import RequestError
from labkey.query import QueryFilter

# -------------------------- Configuration -------------------------- #

API_URL    = "https://api.reporter.nih.gov/v2/projects/search"
BATCH_SIZE = 500               # NIH API max
TEST_LIMIT = None              # set to small int for quick tests

# LABKEY_DOMAIN      = "openresearch.labkey.com"
# LABKEY_PROJECT     = "Reporter"       # container path
# CONTEXT_PATH       = ""               # '' if root context
# LABKEY_SCHEMA      = "lists"
# LABKEY_LIST        = "nih_reporter"   # your list name

LABKEY_DOMAIN      = "dholk.primate.wisc.edu"
LABKEY_PROJECT     = "dho/public/reporter"       # container path
CONTEXT_PATH       = ""               # '' if root context
LABKEY_SCHEMA      = "lists"
LABKEY_LIST        = "nih_reporter"   # your list name

# Add error output directory
ERROR_OUTPUT_DIR = "error_records"

# ------------------------------------------------------------------- #

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("ihireporter_sync")


# ------------------------ NIH RePORTER API ------------------------- #

REPORTER_MAX_OFFSET = 14999    # RePORTER rejects offsets beyond this
DEFAULT_LOOKBACK_DAYS = 45     # survives several missed weekly runs


def fetch_batch(field: str, from_date: str, to_date: str, offset: int) -> Tuple[List[dict], int]:
    """Fetch one page of RePORTER projects whose `field` falls in [from_date, to_date]."""
    payload = {
        "criteria": {field: {"from_date": from_date, "to_date": to_date}},
        "limit": BATCH_SIZE,
        "offset": offset,
    }
    for attempt in range(3):
        try:
            r = requests.post(API_URL, json=payload, timeout=120)
            r.raise_for_status()
            js = r.json()
            return js.get("results", []), js.get("meta", {}).get("total", 0)
        except requests.RequestException as e:
            log.error(f"RePORTER API error (attempt {attempt + 1}/3): {e}")
            if getattr(e, "response", None) is not None:
                log.error(f"Response status: {e.response.status_code}")
                log.error(f"Response content: {e.response.text[:500]}")
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))


def iter_reporter_awards(field: str, start: date, end: date) -> Iterator[dict]:
    """
    Yield every RePORTER award whose `field` falls in [start, end].

    The range is walked in 7-day chunks (1-day chunks if a week is too
    large for RePORTER's offset limit). RePORTER treats to_date as
    midnight, so each query runs one day past its chunk and records are
    kept only if `field` falls inside the chunk. Records without an
    award_notice_date are not awards and are skipped.
    """
    chunk_start = start
    while chunk_start <= end:
        chunk_end = min(chunk_start + timedelta(days=6), end)
        _, total = fetch_batch(field, str(chunk_start), str(chunk_end + timedelta(days=1)), 0)
        if total > REPORTER_MAX_OFFSET and chunk_end > chunk_start:
            days = [chunk_start + timedelta(days=i) for i in range((chunk_end - chunk_start).days + 1)]
        else:
            days = [None]
        for day in days:
            a, b = (day, day) if day else (chunk_start, chunk_end)
            offset = 0
            while True:
                batch, total = fetch_batch(field, str(a), str(b + timedelta(days=1)), offset)
                if total > REPORTER_MAX_OFFSET:
                    raise RuntimeError(f"{total} records for {field} {a}..{b} exceed RePORTER's offset limit")
                for rec in batch:
                    day = (rec.get(field) or "")[:10]
                    if rec.get("award_notice_date") and rec.get("appl_id") and str(a) <= day <= str(b):
                        yield rec
                offset += len(batch)
                if not batch or offset >= total:
                    break
                time.sleep(0.4)
        chunk_start = chunk_end + timedelta(days=1)


def compress(seq: List[str] | None) -> str | None:
    return ";".join(x for x in seq if x) if seq else None


def map_record(rec: dict) -> Dict[str, object]:
    org = rec.get("organization") or {}
    fs = rec.get("full_study_section") or {}
    admin_ic_obj = rec.get("agency_ic_admin") or {}
    funding_ics_list = rec.get("agency_ic_fundings") or []
    
    return {
        "appl_id":           rec.get("appl_id"),
        "fiscal_year":       rec.get("fiscal_year"),
        "subproject_id":     str(rec.get("subproject_id") or "0"),
        "project_serial_num":rec.get("project_serial_num"),
        "core_project_num":  rec.get("core_project_num"),
        "application_type_code": rec.get("award_type"),
        "activity_code":     rec.get("activity_code"),
        "project_num":       rec.get("project_num"),
        "project_title":     rec.get("project_title"),

        # Add NIH institute/center fields
        "administering_ic": admin_ic_obj.get("abbreviation") or admin_ic_obj.get("abbreviation"),
        "funding_ics": compress([ic.get("abbreviation") for ic in funding_ics_list]),

        "study_section_name":fs.get("name"),
        "study_section_code":fs.get("srg_code"),

        "project_start_date":rec.get("project_start_date"),
        "project_end_date":  rec.get("project_end_date"),
        "award_notice_date": rec.get("award_notice_date"),

        "opportunity_number":rec.get("opportunity_number"),
        "award_amount":      rec.get("award_amount"),
        "cfda_code":         rec.get("cfda_code"),
        "funding_mechanism": rec.get("funding_mechanism"),

        "direct_cost":       rec.get("direct_cost_amt"),
        "indirect_cost":     rec.get("indirect_cost_amt"),
        "budget_start_date": rec.get("budget_start"),
        "budget_end_date":   rec.get("budget_end"),

        "project_detail_url":rec.get("project_detail_url"),

        "org_name":          org.get("org_name"),
        "org_city":          org.get("org_city") or org.get("city"),
        "org_state":         org.get("org_state"),
        "org_zipcode":       org.get("org_zipcode"),
        "org_country":       org.get("org_country"),
        "org_department":    org.get("dept_type") or org.get("org_department"),
        "org_duns":          compress(org.get("org_duns")),
        "org_uei":           compress(org.get("org_ueis")),
        "external_org_id":   org.get("external_org_id"),

        "cong_dist":         rec.get("cong_dist"),

        "rcdc_terms": compress(re.findall(r"<([^>]+)>", rec.get("terms") or "")),
        "project_terms": compress(
            [t.strip() for t in (rec.get("pref_terms") or "").split(";") if t.strip()]
        ),
        "pi_names": compress(
            [pi.get("full_name") for pi in (rec.get("principal_investigators") or [])]
        ),
        "officer_names": compress(
            [po.get("full_name") for po in (rec.get("program_officers") or [])]
        ),

        "covid_response": json.dumps(rec.get("covid_response") or {}),
        "date_added":     rec.get("date_added"),
    }

# -------------------- LabKey APIWrapper Helpers -------------------- #

def fetch_existing_appl_ids(api: APIWrapper, appl_ids: Set[int]) -> Set[int]:
    """Return the subset of appl_ids that already exist in the LabKey list."""
    existing: Set[int] = set()
    ids = sorted(appl_ids)
    for i in range(0, len(ids), 200):
        chunk = ids[i:i + 200]
        resp = api.query.select_rows(
            LABKEY_SCHEMA,
            LABKEY_LIST,
            columns=["appl_id"],
            filter_array=[QueryFilter("appl_id", ";".join(map(str, chunk)), QueryFilter.Types.IN)],
            max_rows=-1,
        )
        existing.update(int(r["appl_id"]) for r in resp.get("rows", []))
    return existing


def insert_new_rows(api: APIWrapper, rows: List[Dict[str, object]]) -> Tuple[int, List[Dict[str, object]]]:
    """
    Insert rows via APIWrapper.  
    Returns tuple of (number of rows accepted, list of failed rows).
    If batch insert fails, attempts individual record uploads.
    """
    failed_rows = []
    
    # No rows to insert
    if not rows:
        return 0, failed_rows
        
    try:
        resp = api.query.insert_rows(LABKEY_SCHEMA, LABKEY_LIST, rows)
        inserted = len(resp.get("rows", []))
        return inserted, failed_rows
    except RequestError as err:
        msg = str(err).lower()
        log.warning(f"Batch insert failed: {err}")
        if hasattr(err, 'response') and err.response:
            log.warning(f"Response content: {err.response.text[:500]}")
        
        # Try inserting records individually to minimize failed records
        log.info(f"Attempting individual record insertion for {len(rows)} records...")
        total_inserted = 0
        
        for record in rows:
            try:
                single_resp = api.query.insert_rows(LABKEY_SCHEMA, LABKEY_LIST, [record])
                total_inserted += 1
            except Exception as e:
                # This individual record failed, add to failed_rows
                log.debug(f"Individual record insert failed: {e}")
                failed_rows.append(record)
        
        log.info(f"Individual insertion complete: {total_inserted} succeeded, {len(failed_rows)} failed")
        return total_inserted, failed_rows

def write_failed_records_to_csv(records: List[Dict[str, Any]], date_range: str) -> str:
    """Write failed records to a CSV file for manual processing"""
    if not records:
        return None
        
    # Create output directory if it doesn't exist
    os.makedirs(ERROR_OUTPUT_DIR, exist_ok=True)
    
    # Create filename with timestamp
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"{ERROR_OUTPUT_DIR}/failed_records_{date_range}_{timestamp}.csv"
    
    # Get field names from the first record
    fieldnames = list(records[0].keys())
    
    try:
        with open(filename, 'w', newline='') as csvfile:
            writer = csv.DictWriter(
                csvfile, 
                fieldnames=fieldnames,
                quoting=csv.QUOTE_NONNUMERIC,  # Quote all non-numeric fields
                quotechar='"',                 # Use double quotes
                escapechar='\\'                # Escape character for quotes within fields
            )
            writer.writeheader()
            for record in records:
                # Handle None values to avoid type errors
                cleaned_record = {k: ('' if v is None else v) for k, v in record.items()}
                writer.writerow(cleaned_record)
        
        log.info(f"Wrote {len(records)} failed records to {filename}")
        return filename
    except Exception as e:
        log.error(f"Error writing failed records to CSV: {e}")
        log.error(traceback.format_exc())  # Add full traceback for CSV writing errors
        return None

# ------------------------------ Sync Loop ------------------------------ #

def sync_window(api: APIWrapper, field: str, start: date, end: date, dry_run: bool) -> Tuple[int, int, int, List[Dict[str, Any]], Set[int]]:
    """
    Insert every RePORTER award in the window that LabKey lacks.

    Returns (awards found, already present, inserted, rejected rows, still missing appl_ids).
    """
    log.info(f"Syncing awards by {field} from {start} to {end}{' [DRY RUN]' if dry_run else ''}")
    found: Set[int] = set()
    already = inserted = 0
    failed: List[Dict[str, Any]] = []
    pending: Dict[int, dict] = {}

    def flush() -> None:
        nonlocal already, inserted
        if not pending:
            return
        existing = fetch_existing_appl_ids(api, set(pending))
        already += len(existing)
        rows = [map_record(rec) for appl, rec in pending.items() if appl not in existing]
        pending.clear()
        if not rows:
            return
        if dry_run:
            log.info(f"  Would insert {len(rows)} rows [DRY RUN]")
            inserted += len(rows)
            return
        n, bad = insert_new_rows(api, rows)
        inserted += n
        failed.extend(bad)
        log.info(f"  +{n} rows inserted (running total: {inserted})" + (f", {len(bad)} rejected" if bad else ""))

    for rec in iter_reporter_awards(field, start, end):
        appl = int(rec["appl_id"])
        if appl in found:
            continue
        found.add(appl)
        pending[appl] = rec
        if len(pending) >= BATCH_SIZE:
            flush()
    flush()

    missing = set() if dry_run else found - fetch_existing_appl_ids(api, found)
    log.info(f"RePORTER awards found: {len(found)}; already in LabKey: {already}; "
             f"inserted: {inserted}; rejected: {len(failed)}; still missing: {len(missing)}")
    if failed:
        log.error(f"First rejected appl_ids: {[r['appl_id'] for r in failed[:10]]}")
    if missing:
        log.error(f"First missing appl_ids: {sorted(missing)[:10]}")
    return len(found), already, inserted, failed, missing


def run_sync(field: str, start: date, end: date, dry_run: bool = False) -> int:
    api_key = os.environ.get("LABKEY_API_KEY")
    if not api_key:
        raise RuntimeError("LABKEY_API_KEY environment variable not set")

    api = APIWrapper(
        domain=LABKEY_DOMAIN,
        container_path=LABKEY_PROJECT,
        context_path=CONTEXT_PATH,
        use_ssl=True,
        api_key=api_key,
    )
    log.info(f"Connecting to {LABKEY_DOMAIN}/{LABKEY_PROJECT} with API key authentication")
    api.query.select_rows("core", "containers", max_rows=1)
    log.info("Connection successful")

    _, _, _, failed, missing = sync_window(api, field, start, end, dry_run)

    if failed:
        csv_file = write_failed_records_to_csv(failed, f"{field}_{start:%Y%m%d}_to_{end:%Y%m%d}")
        log.error(f"{len(failed)} records were rejected by LabKey; see {csv_file}")
    if failed or missing:
        return 1
    return 0


# ---------------------------- Entrypoint ---------------------------- #

if __name__ == "__main__":
    p = argparse.ArgumentParser(
        description="Sync NIH RePORTER → LabKey nih_reporter list (unique by appl_id)."
    )
    p.add_argument("--lookback-days", type=int, default=DEFAULT_LOOKBACK_DAYS,
                   help=f"Sync awards RePORTER added in the last N days (default {DEFAULT_LOOKBACK_DAYS})")
    p.add_argument("--start", type=date.fromisoformat,
                   help="Back-fill awards with award_notice_date on or after this date (YYYY-MM-DD)")
    p.add_argument("--end", type=date.fromisoformat, default=date.today(),
                   help="End of the back-fill window (default today)")
    p.add_argument("--force", action="store_true",
                   help="Back-fill ten years by award_notice_date")
    p.add_argument("--dry-run", "-n", action="store_true",
                   help="Simulate the sync without inserting records into LabKey")
    args = p.parse_args()

    if args.force:
        args.start = date(date.today().year - 10, 1, 1)
    if args.start:
        field, start, end = "award_notice_date", args.start, args.end
    else:
        field, end = "date_added", date.today()
        start = end - timedelta(days=args.lookback_days)

    try:
        sys.exit(run_sync(field, start, end, dry_run=args.dry_run))
    except KeyboardInterrupt:
        log.warning("Interrupted by user; partial progress kept.")
        sys.exit(130)
    except Exception as e:
        log.error(f"Unhandled exception: {e}")
        log.error(traceback.format_exc())
        sys.exit(1)
