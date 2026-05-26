"""
Centara Resorts — PDF Availability Extractor (Watch Folder)

Watches an inbox folder for PDF availability calendars from Centara resorts.
Staff drops ALL Centara PDFs into the inbox folder — the script identifies
which resort each PDF belongs to, parses availability, and updates MongoDB.

The inbox is NOT cleared — files stay there and are re-processed on every run.
Staff simply replaces old PDFs with new ones when they receive updates.

Usage:
    pip install -r requirements.txt

    # Watch mode (for staff — runs continuously, checks every 60s):
    python extract_availability.py --watch

    # One-shot mode (process all PDFs in inbox right now):
    python extract_availability.py --auto

    # Process a single PDF file:
    python extract_availability.py --file "path/to/calendar.pdf"
"""

import argparse
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pdfplumber
from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv()

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
INBOX_DIR = Path(__file__).parent

MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4,
    "may": 5, "jun": 6, "jul": 7, "aug": 8,
    "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

# PDF status codes → normalized status
STATUS_MAP = {
    "FS": "Free Sale",
    "SS": "Stop Sale",
    "OR": "On Request",
    "OR - N": "On Request",
    "OR-N": "On Request",
    "SS - N": "Stop Sale",
    "SS-N": "Stop Sale",
    "O": "Free Sale",
}

# ---------------------------------------------------------------------------
# Resort config — maps PDF filename keywords to DB search keywords and
# room name mappings (PDF name → DB name).
# Add new Centara resorts here.
# ---------------------------------------------------------------------------
RESORTS = {
    "ras fushi": {
        "name": "Centara Ras Fushi Resort & Spa",
        "search_keywords": ["Ras Fushi", "Centara Ras"],
        "rooms": {
            "Lagoon View Beach Villa":                  "Lagoon View Beach Villa",
            "Lagoon View Beach Villa with Swirl Pool":  "Lagoon View Beach Villa with Swirl Pool",
            "Overwater Villa":                          "Overwater Villa",
            "Sunset Overwater Villa":                   "Sunset Overwater Villa",
            "Overwater Villa with Swirl Pool":          "Overwater Villa with Swirl Pool",
            "Sunset Overwater Villa with a Swirl Pool": "Sunset Overwater Villa with Swirl Pool",
        },
    },
    "mirage lagoon": {
        "name": "Centara Mirage Lagoon Maldives",
        "search_keywords": ["Mirage Lagoon", "Centara Mirage"],
        "rooms": {
            "Panoramic Room with Open-Air Bath":            "Panoramic Room with Open-Air Bath",
            "Beachfront Room with Open-Air Bath":           "Beachfront Room with Open-Air Bath",
            "Mirage Panoramic Room":                        "Mirage Panoramic Room",
            "Mirage Beachfront Room":                       "Mirage Beachfront Room",
            "Mirage Panoramic Room with Jacuzzi":           "Mirage Panoramic Room with Jacuzzi",
            "Mirage Beachfront Room with Jacuzzi":          "Mirage Beachfront Room with Jacuzzi",
            "Overwater Villa with Jacuzzi":                 "Overwater Villa with Jacuzzi",
            "Overwater Sunrise Villa with Jacuzzi":         "Overwater Sunrise Villa with Jacuzzi",
            "Mirage Overwater Villa with Jacuzzi":          "Mirage Overwater Villa with Jacuzzi",
            "Mirage Overwater Sunrise Pool Villa":          "Mirage Overwater Sunrise Pool Villa",
            "Mirage Overwater Sunset Pool Villa":           "Mirage Overwater Sunset Pool Villa",
            "Mirage Overwater Sunset Villa with Jacuzzi":   "Mirage Overwater Sunset Villa with Jacuzzi",
            "Four-Bedroom Beach House":                     "Four-Bedroom Beach House",
            "Four-Bedroom Mirage Beach House":              "Four-Bedroom Mirage Beach House",
            "Four-Bedroom Mirage Beach House with Jacuzzi": "Four-Bedroom Mirage Beach House with Jacuzzi",
        },
    },
}


# ---------------------------------------------------------------------------
# MongoDB
# ---------------------------------------------------------------------------

def get_mongo_client():
    uri = os.getenv("MONGO_URI")
    if not uri:
        sys.exit("ERROR: Set MONGO_URI in .env")
    return MongoClient(uri)


def get_db(client):
    return client[os.getenv("MONGO_DB", "ResortsTestDB")]


def get_collection(db):
    return db[os.getenv("MONGO_COLLECTION", "resorts_master")]


def find_packages(db, search_keywords: list[str]) -> list[str]:
    col = get_collection(db)
    pattern = "|".join(search_keywords)
    docs = col.find(
        {"name": {"$regex": pattern, "$options": "i"}},
        {"name": 1, "_id": 0},
    )
    return [d["name"] for d in docs]


def update_package(db, package_name: str, room_availability_map: dict):
    col = get_collection(db)
    doc = col.find_one({"name": package_name})
    if not doc:
        print(f"  ✗ Package not found in DB: {package_name}")
        return

    avail_lower = {k.strip().lower(): v for k, v in room_availability_map.items()}

    updated = 0
    for i, rc in enumerate(doc.get("roomCategories", [])):
        rc_name = rc.get("name", "")
        match = avail_lower.get(rc_name.strip().lower())
        if match is not None:
            col.update_one(
                {"_id": doc["_id"]},
                {"$set": {
                    f"roomCategories.{i}.roomAvailability": match,
                    f"roomCategories.{i}.availabilityUpdatedAt": datetime.now(timezone.utc).isoformat(),
                }},
            )
            print(f"    ✓ {rc_name} — {len(match)} dates")
            updated += 1

    if updated == 0:
        print(f"  ⚠ No matching room categories in: {package_name}")


# ---------------------------------------------------------------------------
# PDF Parser
# ---------------------------------------------------------------------------

def detect_resort(filename: str) -> dict | None:
    """Match a PDF filename to a resort config."""
    fname_lower = filename.lower()
    for key, resort in RESORTS.items():
        if key in fname_lower:
            return resort
    return None


def parse_month_header(header_cell: str) -> tuple[int, int] | None:
    """
    Parse month header. Supports two formats:
      - 'May-26', 'Jan-27' (Ras Fushi style)
      - 'May 2026', 'January 2027' (Mirage Lagoon style)
    Returns (month_num, year) or None.
    """
    if not header_cell:
        return None
    cell = header_cell.strip()

    # Format 1: "May-26"
    match = re.match(r'([A-Za-z]{3})-(\d{2})$', cell)
    if match:
        month_str = match.group(1).lower()
        year_short = int(match.group(2))
        month_num = MONTH_MAP.get(month_str)
        if month_num:
            return (month_num, 2000 + year_short)

    # Format 2: "May 2026" or "January 2027"
    match = re.match(r'([A-Za-z]+)\s+(\d{4})$', cell)
    if match:
        month_str = match.group(1).lower()[:3]
        year = int(match.group(2))
        month_num = MONTH_MAP.get(month_str)
        if month_num:
            return (month_num, year)

    return None


def parse_date_header(header_cell: str) -> int | None:
    """
    Parse date column header. Supports two formats:
      - '1-May', '15-Jul' (Ras Fushi style)
      - '1', '15' (Mirage Lagoon style — plain day numbers)
    Returns day number or None.
    """
    if not header_cell:
        return None
    cell = header_cell.strip()

    # Format 1: "1-May"
    match = re.match(r'(\d{1,2})-[A-Za-z]{3}', cell)
    if match:
        return int(match.group(1))

    # Format 2: plain number "1", "15", "31"
    if cell.isdigit():
        day = int(cell)
        if 1 <= day <= 31:
            return day

    return None


def parse_pdf(pdf_path: str, room_mapping: dict) -> dict:
    """
    Parse a Centara availability PDF.
    Returns: {"DB Room Name": [{"date": "2026-05-15", "status": "Free Sale"}, ...]}
    """
    today = datetime.now(timezone.utc).date()
    max_date = today.replace(year=today.year + 1)

    # Invert room mapping
    pdf_to_db = {k.strip().lower(): v for k, v in room_mapping.items()}
    result = {db_name: [] for db_name in room_mapping.values()}

    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            tables = page.extract_tables()
            for table in tables:
                if not table or len(table) < 3:
                    continue

                # Find month header row (first row with "Mon-YY" pattern)
                month_info = None
                day_columns = {}  # col_index → day number
                data_start_row = 0

                for row_idx, row in enumerate(table):
                    if not row or not row[0]:
                        continue

                    month_info = parse_month_header(row[0])
                    if month_info:
                        # Parse day numbers from remaining columns
                        for col_idx in range(1, len(row)):
                            day = parse_date_header(row[col_idx]) if row[col_idx] else None
                            if day:
                                day_columns[col_idx] = day
                        data_start_row = row_idx + 2  # Skip "Room Type" row
                        break

                if not month_info or not day_columns:
                    continue

                month_num, year = month_info

                # Process data rows
                for row_idx in range(data_start_row, len(table)):
                    row = table[row_idx]
                    if not row or not row[0] or not row[0].strip():
                        # Empty row = section separator, look for next month
                        # Check if next rows have a new month header
                        continue

                    room_name = row[0].strip()

                    # Check if this is actually a new month header
                    new_month = parse_month_header(room_name)
                    if new_month:
                        month_num, year = new_month
                        day_columns = {}
                        for col_idx in range(1, len(row)):
                            day = parse_date_header(row[col_idx]) if row[col_idx] else None
                            if day:
                                day_columns[col_idx] = day
                        continue

                    # Skip "Room Type" / "Room Category" header rows
                    if room_name.lower() in ("room type", "room category"):
                        continue

                    db_name = pdf_to_db.get(room_name.lower())
                    if not db_name:
                        continue

                    # Extract statuses
                    for col_idx, day in day_columns.items():
                        if col_idx >= len(row):
                            continue

                        val = row[col_idx]
                        if not val:
                            continue

                        val_str = val.strip()
                        status = STATUS_MAP.get(val_str)
                        if not status:
                            continue

                        try:
                            d = datetime(year, month_num, day).date()
                        except ValueError:
                            continue

                        if d < today or d > max_date:
                            continue

                        result[db_name].append({"date": d.isoformat(), "status": status})

    # Sort dates
    for name in result:
        result[name].sort(key=lambda x: x["date"])

    return result


# ---------------------------------------------------------------------------
# File Processing
# ---------------------------------------------------------------------------

def process_pdf(pdf_path: str, db) -> bool:
    """Process a single PDF file: detect resort, parse, update DB."""
    filename = os.path.basename(pdf_path)
    print(f"\n  📄 {filename}")

    resort = detect_resort(filename)
    if not resort:
        print(f"  ⚠ Could not match to any resort config. Skipping.")
        print(f"    Known resorts: {list(RESORTS.keys())}")
        return False

    print(f"  → Matched: {resort['name']}")

    packages = find_packages(db, resort["search_keywords"])
    if not packages:
        print(f"  ⚠ No packages found in DB matching: {resort['search_keywords']}")
        return False
    print(f"  Found {len(packages)} package(s)")

    print(f"  Parsing PDF...")
    availability_map = parse_pdf(pdf_path, resort["rooms"])
    sample = next((v for v in availability_map.values() if v), [])
    if not sample:
        print(f"  ⚠ No availability data parsed.")
        return False
    print(f"  ✓ Up to {max(len(v) for v in availability_map.values())} dates per room")

    for pkg_name in packages:
        print(f"\n  📦 {pkg_name}")
        update_package(db, pkg_name, availability_map)

    return True


# ---------------------------------------------------------------------------
# Main modes
# ---------------------------------------------------------------------------

def process_inbox(db) -> int:
    """Process all PDFs in the folder. Returns count of successfully processed files."""
    pdfs = list(INBOX_DIR.glob("*.pdf"))
    if not pdfs:
        return 0

    print(f"Found {len(pdfs)} PDF(s)")
    success_count = 0

    for pdf_path in pdfs:
        print(f"\n{'='*60}")
        if process_pdf(str(pdf_path), db):
            success_count += 1

    return success_count


def run_watch():
    """Watch the folder — re-process all PDFs whenever a change is detected."""
    print(f"👁 Watching: {INBOX_DIR}")
    print(f"   Drop/replace Centara PDF files in this folder.")
    print(f"   All PDFs are re-processed when changes are detected.")
    print(f"   Press Ctrl+C to stop.\n")

    client = get_mongo_client()
    db = get_db(client)

    # Track file modification times to detect changes
    last_state = {}

    try:
        while True:
            current_state = {}
            for pdf in INBOX_DIR.glob("*.pdf"):
                current_state[pdf.name] = pdf.stat().st_mtime

            if current_state != last_state:
                if last_state:
                    print(f"\n🔄 Change detected!")
                count = process_inbox(db)
                print(f"\n✓ Processed {count} resort(s)")
                last_state = current_state

            time.sleep(30)
    except KeyboardInterrupt:
        print("\n\nStopping watcher...")
    finally:
        client.close()
        print("  ✓ MongoDB connection closed")


def run_auto():
    """Process all PDFs in the folder (one-shot)."""
    pdfs = list(INBOX_DIR.glob("*.pdf"))
    if not pdfs:
        print(f"No PDFs found in: {INBOX_DIR}")
        return

    client = get_mongo_client()
    try:
        db = get_db(client)
        count = process_inbox(db)
        print(f"\n✓ Processed {count} resort(s)")
    finally:
        client.close()
        print("  ✓ MongoDB connection closed")

    print("\nDone.")


def run_single(file_path: str):
    """Process a single PDF file."""
    if not os.path.exists(file_path):
        sys.exit(f"File not found: {file_path}")

    client = get_mongo_client()
    try:
        db = get_db(client)
        process_pdf(file_path, db)
    finally:
        client.close()
        print("\n  ✓ MongoDB connection closed")

    print("\nDone.")


def main():
    parser = argparse.ArgumentParser(description="Centara Resorts PDF availability extractor → MongoDB")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--watch", action="store_true", help="Watch inbox folder for new PDFs (continuous)")
    group.add_argument("--auto", action="store_true", help="Process all PDFs in inbox folder (one-shot)")
    group.add_argument("--file", type=str, help="Process a single PDF file")
    args = parser.parse_args()

    if args.watch:
        run_watch()
    elif args.auto:
        run_auto()
    elif args.file:
        run_single(args.file)


if __name__ == "__main__":
    main()
