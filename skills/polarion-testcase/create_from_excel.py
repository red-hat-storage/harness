#!/usr/bin/env python3
"""Create Polarion test cases from a Test Plan Excel spreadsheet.

Usage:
    python create_from_excel.py \\
        --excel-path /path/to/TestPlan.xlsx \\
        --row 5 \\
        [--sheet "Test Plans  Cases"] \\
        [--dry-run]

    python create_from_excel.py \\
        --excel-path /path/to/TestPlan.xlsx \\
        --rows 2-10 \\
        [--sheet "Test Plans  Cases"] \\
        [--dry-run]

Reads test case data from the Excel sheet, creates Polarion work items
via the REST API, links them to Linked Work Items, and writes the new
Polarion ID back into the Polarion ID column of the spreadsheet.

Column mapping is discovered dynamically from the header row (row 1).
Works with any Test Plan spreadsheet that follows the standard column
naming convention.
"""

import argparse
import re
import sys
from pathlib import Path

from constants import VALID_CASEIMPORTANCE
from polarion_tc_helpers import (
    create_work_item,
    get_token,
    link_work_item,
    post_test_steps,
    print_preview,
    to_html,
    work_item_url,
)

DEFAULT_EXPECTED = "Step completes successfully."

# ── Column name patterns for dynamic discovery ──────────────────────────────
# Maps logical field name → list of regex patterns to match header text.
# First match wins. Patterns are case-insensitive.

COLUMN_PATTERNS = {
    "feature":          [r"feature\s*name", r"feature"],
    "test_case":        [r"^test\s*case$"],
    "steps":            [r"step\s*#", r"steps?$"],
    "expected":         [r"expected\s*result"],
    "tested":           [r"^tested$"],
    "automated":        [r"^automated$"],
    "importance":       [r"^importance$"],
    "tested_by_date":   [r"tested\s*by\s*date"],
    "automated_by_date": [r"automated\s*by\s*date"],
    "comments":         [r"^comments?$"],
    "linked_work_items": [r"linked\s*work\s*items?"],
    "customer_scenario": [r"customer\s*scenario"],
    "tags":             [r"^tags?$"],
    "description":      [r"^description$"],
    "title":            [r"^title$"],
    "automation":       [r"^automation$"],
    "polarion_id":      [r"polarion.*\(?\s*id\s*\)?", r"polarion\s*id", r"test\s*case.*link.*polarion"],
    "in_out":           [r"feature\s*in.*out", r"in\s*/\s*out"],
}

REQUIRED_COLUMNS = ["title", "polarion_id"]


def discover_columns(ws):
    """Read row 1 and return a dict mapping logical names to 1-based column indices.

    Matches header cell text against COLUMN_PATTERNS. Raises SystemExit
    if required columns are not found.
    """
    col_map = {}
    headers_found = {}

    for cell in ws[1]:
        header = cell.value
        if header is None:
            continue
        header_str = str(header).strip()
        header_lower = header_str.lower()

        for field, patterns in COLUMN_PATTERNS.items():
            if field in col_map:
                continue
            for pat in patterns:
                if re.search(pat, header_lower):
                    col_map[field] = cell.column
                    headers_found[field] = header_str
                    break

    print("Column mapping (from row 1 headers):")
    for field, col_idx in sorted(col_map.items(), key=lambda x: x[1]):
        from openpyxl.utils import get_column_letter
        letter = get_column_letter(col_idx)
        print(f"  {letter} ({col_idx:>2}): {headers_found[field]:<40} → {field}")

    missing = [c for c in REQUIRED_COLUMNS if c not in col_map]
    if missing:
        sys.exit(
            f"ERROR: Required column(s) not found in header row: {', '.join(missing)}\n"
            f"Looked for patterns: {', '.join(str(COLUMN_PATTERNS[c]) for c in missing)}\n"
            f"Check that the sheet has a header row with matching column names."
        )

    return col_map


# ── Step parsing (pure Python, no AI) ───────────────────────────────────────

_RE_NUMBERED = re.compile(r"^(\d+)\.\s*(.+)")
_RE_SUB_SCENARIO = re.compile(
    r"^(Sub-scenario\s+\w+)\s*:\s*(.*)$", re.IGNORECASE
)


def parse_multi_line_steps(text):
    """Parse numbered steps from a multi-line cell value.

    Handles:
        1. Do something
        2. Do something else
    and sub-scenarios (numbering restarts per sub-scenario):
        Sub-scenario A: Enable Autoscaling
        1. Start with OCS cluster ...

    Sub-scenario headers are treated as prefix labels, not steps.
    """
    if not text:
        return []

    steps = []
    current_step = None
    sub_scenario_prefix = ""

    for line in str(text).splitlines():
        stripped = line.strip()
        if not stripped:
            continue

        m_sub = _RE_SUB_SCENARIO.match(stripped)
        if m_sub:
            if current_step:
                steps.append(current_step)
                current_step = None
            sub_scenario_prefix = m_sub.group(1).strip() + ": "
            continue

        m_num = _RE_NUMBERED.match(stripped)
        if m_num:
            if current_step:
                steps.append(current_step)
            step_text = m_num.group(2).strip()
            if sub_scenario_prefix:
                step_text = sub_scenario_prefix + step_text
            current_step = {"step": step_text}
        elif current_step:
            current_step["step"] += " " + stripped
        else:
            current_step = {"step": stripped}

    if current_step:
        steps.append(current_step)

    return steps


def parse_expected_results(text):
    """Parse expected results from a multi-line cell value.

    Returns a list of expected-result strings in the order they appear.
    Sub-scenario headers are skipped (same as step parser).
    """
    if not text:
        return []

    results = []
    current_text = None
    sub_prefix = ""

    for line in str(text).splitlines():
        stripped = line.strip()
        if not stripped:
            continue

        m_sub = _RE_SUB_SCENARIO.match(stripped)
        if m_sub:
            if current_text is not None:
                results.append(current_text.strip())
                current_text = None
            sub_prefix = m_sub.group(1).strip() + ": "
            continue

        m_num = _RE_NUMBERED.match(stripped)
        if m_num:
            if current_text is not None:
                results.append(current_text.strip())
            exp_text = m_num.group(2).strip()
            if sub_prefix:
                exp_text = sub_prefix + exp_text
            current_text = exp_text
        elif current_text is not None:
            current_text += " " + stripped

    if current_text is not None:
        results.append(current_text.strip())

    return results


def pair_steps_and_expected(steps_text, expected_text):
    """Pair parsed steps with their expected results by position.

    Returns list of {"step": ..., "expected": ...} dicts.
    """
    steps = parse_multi_line_steps(steps_text)
    expected_list = parse_expected_results(expected_text)

    paired = []
    for i, s in enumerate(steps):
        exp = expected_list[i] if i < len(expected_list) else DEFAULT_EXPECTED
        paired.append({"step": s["step"], "expected": exp})

    return paired


# ── Excel reading ───────────────────────────────────────────────────────────


def cell_str(value):
    """Convert a cell value to a stripped string, or empty string if None.

    Excel formula values (starting with '=') and error values (#NAME?,
    #REF!, etc.) are treated as empty so fallback logic can use the
    actual data from non-formula columns.
    """
    if value is None:
        return ""
    s = str(value).strip()
    if s.startswith("=") or s.startswith("#"):
        return ""
    return s


def get_cell(ws, row_idx, col_map, field):
    """Get a cell's string value by logical field name. Returns '' if column not mapped."""
    col_idx = col_map.get(field)
    if col_idx is None:
        return ""
    return cell_str(ws.cell(row=row_idx, column=col_idx).value)


def read_row_data(ws, row_idx, col_map):
    """Read a single row from the worksheet using the dynamic column map.

    row_idx is 1-based (matching Excel row numbers).
    """
    title = get_cell(ws, row_idx, col_map, "title")
    if not title:
        title = get_cell(ws, row_idx, col_map, "test_case")

    importance = get_cell(ws, row_idx, col_map, "importance").lower()
    if importance not in VALID_CASEIMPORTANCE:
        importance = "high"

    automated_val = get_cell(ws, row_idx, col_map, "automated")
    automation_col = get_cell(ws, row_idx, col_map, "automation")
    if automated_val.lower() in ("true", "yes", "automated"):
        caseautomation = "automated"
    elif automation_col.lower() in ("true", "yes", "automated"):
        caseautomation = "automated"
    else:
        caseautomation = "notautomated"

    description = get_cell(ws, row_idx, col_map, "description")
    if not description:
        feature = get_cell(ws, row_idx, col_map, "feature")
        test_case = get_cell(ws, row_idx, col_map, "test_case")
        if feature and test_case:
            description = f"{test_case} — part of {feature}"
        elif test_case:
            description = test_case

    return {
        "row": row_idx,
        "feature": get_cell(ws, row_idx, col_map, "feature"),
        "test_case": get_cell(ws, row_idx, col_map, "test_case"),
        "title": title,
        "steps_raw": get_cell(ws, row_idx, col_map, "steps"),
        "expected_raw": get_cell(ws, row_idx, col_map, "expected"),
        "importance": importance,
        "caseautomation": caseautomation,
        "description": description,
        "linked_work_items": get_cell(ws, row_idx, col_map, "linked_work_items"),
        "existing_polarion_id": get_cell(ws, row_idx, col_map, "polarion_id"),
        "tags": get_cell(ws, row_idx, col_map, "tags"),
        "customer_scenario": get_cell(ws, row_idx, col_map, "customer_scenario"),
    }


# ── Polarion creation ──────────────────────────────────────────────────────


def create_tc_from_row(token, row_data, dry_run=False):
    """Create a Polarion test case from one Excel row.

    Returns (wi_id, error_message). On dry_run, returns ("DRY-RUN", "").
    """
    title = row_data["title"]
    if not title:
        return "", "No title found (Title and Test Case columns are empty)"

    test_steps = pair_steps_and_expected(
        row_data["steps_raw"], row_data["expected_raw"]
    )

    attrs = {
        "type": "testcase",
        "title": title,
        "status": "draft",
        "caseautomation": row_data["caseautomation"],
        "caseimportance": row_data["importance"],
    }

    if row_data["description"]:
        attrs["description"] = {
            "type": "text/html",
            "value": to_html(row_data["description"]),
        }

    print_preview(attrs, test_steps, [], [])
    linked = row_data["linked_work_items"]
    if linked:
        print(f"  Will link to: {linked}")
    print()

    if dry_run:
        print("  [DRY RUN] Would create this test case.")
        return "DRY-RUN", ""

    print("  Creating work item...")
    wi_id, err = create_work_item(token, attrs)
    if err:
        return "", f"API error creating work item: {err}"
    print(f"  Created: {wi_id}")

    if test_steps:
        print(f"  Posting {len(test_steps)} test step(s)...")
        err = post_test_steps(token, wi_id, test_steps)
        if err:
            print(f"  WARNING: Failed to post steps: {err}")

    if linked:
        for wi_link in re.split(r"[,;\s]+", linked):
            wi_link = wi_link.strip()
            if not wi_link:
                continue
            print(f"  Linking to {wi_link}...")
            err = link_work_item(token, wi_id, wi_link)
            if err:
                print(f"  WARNING: Failed to link to {wi_link}: {err}")

    return wi_id, ""


def write_polarion_id_to_excel(ws, row_idx, col_map, wi_id):
    """Write the Polarion ID into the Polarion ID column of the given row."""
    col_idx = col_map.get("polarion_id")
    if col_idx is None:
        print("  WARNING: No Polarion ID column found — cannot write back.")
        return
    ws.cell(row=row_idx, column=col_idx, value=wi_id)


# ── Sheet detection ─────────────────────────────────────────────────────────


def find_test_plan_sheet(wb, sheet_name=None):
    """Find the test plan sheet in the workbook.

    If sheet_name is given, use it directly. Otherwise auto-detect by
    looking for a sheet whose name matches 'test plan' or 'test case'.
    """
    if sheet_name:
        if sheet_name in wb.sheetnames:
            return sheet_name
        sys.exit(
            f"ERROR: Sheet '{sheet_name}' not found.\n"
            f"Available sheets: {', '.join(wb.sheetnames)}"
        )

    for name in wb.sheetnames:
        lower = name.lower()
        if "test plan" in lower or "test case" in lower:
            return name

    sys.exit(
        "ERROR: Could not auto-detect a test plan sheet.\n"
        f"Available sheets: {', '.join(wb.sheetnames)}\n"
        "Use --sheet to specify the sheet name."
    )


# ── CLI ─────────────────────────────────────────────────────────────────────


def parse_args():
    """Parse command-line arguments."""
    p = argparse.ArgumentParser(
        description="Create Polarion test cases from a Test Plan Excel spreadsheet."
    )
    p.add_argument(
        "--excel-path",
        required=True,
        help="Path to the Excel file",
    )
    p.add_argument(
        "--row",
        type=int,
        default=None,
        help="Single row number to process (1-based, header is row 1)",
    )
    p.add_argument(
        "--rows",
        default=None,
        help="Row range to process, e.g. '2-10' (1-based)",
    )
    p.add_argument(
        "--sheet",
        default=None,
        help="Sheet name (auto-detected if not given)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview without creating anything in Polarion",
    )
    p.add_argument(
        "--skip-existing",
        action="store_true",
        default=True,
        help="Skip rows that already have a Polarion ID (default: True)",
    )
    p.add_argument(
        "--no-skip-existing",
        action="store_true",
        help="Process rows even if they already have a Polarion ID",
    )
    p.add_argument(
        "--no-link",
        action="store_true",
        help="Skip linking to Linked Work Items",
    )

    args = p.parse_args()

    if args.no_skip_existing:
        args.skip_existing = False

    if args.row is None and args.rows is None:
        p.error("Either --row or --rows is required.")
    if args.row is not None and args.rows is not None:
        p.error("Use either --row or --rows, not both.")

    return args


def parse_row_range(rows_str):
    """Parse a row range string like '2-10' into (start, end)."""
    m = re.match(r"^(\d+)\s*-\s*(\d+)$", rows_str.strip())
    if not m:
        sys.exit(f"ERROR: Invalid row range '{rows_str}'. Expected format: '2-10'")
    start, end = int(m.group(1)), int(m.group(2))
    if start > end:
        sys.exit(f"ERROR: Start row ({start}) > end row ({end})")
    if start < 2:
        sys.exit("ERROR: Row 1 is the header. Start from row 2.")
    return start, end


def main():
    """Create Polarion test cases from Excel rows."""
    args = parse_args()

    try:
        import openpyxl
    except ImportError:
        sys.exit(
            "ERROR: openpyxl not installed.\n"
            "Run: pip install openpyxl"
        )

    excel_path = Path(args.excel_path).resolve()
    if not excel_path.exists():
        sys.exit(f"ERROR: File not found: {excel_path}")

    if args.row is not None:
        start_row, end_row = args.row, args.row
    else:
        start_row, end_row = parse_row_range(args.rows)

    wb = openpyxl.load_workbook(str(excel_path))
    sheet_name = find_test_plan_sheet(wb, args.sheet)
    ws = wb[sheet_name]

    print(f"Excel file: {excel_path.name}")
    print(f"Sheet:      {sheet_name}")
    print(f"Rows:       {start_row}" + (f"-{end_row}" if end_row != start_row else ""))
    if args.dry_run:
        print("Mode:       DRY RUN (no Polarion changes)")
    print()

    col_map = discover_columns(ws)
    print()

    max_row = ws.max_row
    if end_row > max_row:
        sys.exit(f"ERROR: End row {end_row} exceeds sheet max row {max_row}")

    token = None
    if not args.dry_run:
        token = get_token()

    results = []
    for row_idx in range(start_row, end_row + 1):
        print(f"\n{'=' * 70}")
        print(f"ROW {row_idx}")
        print("=" * 70)

        row_data = read_row_data(ws, row_idx, col_map)

        if not row_data["title"] and not row_data["test_case"]:
            print("  Skipping: empty row (no title or test case name)")
            results.append({"row": row_idx, "status": "skipped", "reason": "empty"})
            continue

        if args.skip_existing and row_data["existing_polarion_id"]:
            print(
                f"  Skipping: already has Polarion ID"
                f" '{row_data['existing_polarion_id']}'"
            )
            results.append({
                "row": row_idx,
                "status": "skipped",
                "reason": f"existing:{row_data['existing_polarion_id']}",
            })
            continue

        if args.no_link:
            row_data["linked_work_items"] = ""

        if not row_data["linked_work_items"]:
            print(
                "  WARNING: No Linked Work Items for this row."
            )

        print(f"  Title: {row_data['title']}")
        print(f"  Feature: {row_data['feature']}")

        wi_id, err = create_tc_from_row(token, row_data, dry_run=args.dry_run)

        if err:
            print(f"  ERROR: {err}")
            results.append({"row": row_idx, "status": "failed", "error": err})
            continue

        if wi_id and wi_id != "DRY-RUN":
            write_polarion_id_to_excel(ws, row_idx, col_map, wi_id)
            wb.save(str(excel_path))
            wi_url = work_item_url(wi_id)
            print(f"\n  Written '{wi_id}' to Polarion ID column, row {row_idx}")
            print(f"  URL: {wi_url}")

        results.append({
            "row": row_idx,
            "status": "created" if wi_id != "DRY-RUN" else "dry-run",
            "wi_id": wi_id,
        })

    wb.close()

    # ── Summary ──
    print(f"\n{'=' * 70}")
    print("SUMMARY")
    print("=" * 70)
    created = [r for r in results if r["status"] == "created"]
    skipped = [r for r in results if r["status"] == "skipped"]
    failed = [r for r in results if r["status"] == "failed"]
    dry_runs = [r for r in results if r["status"] == "dry-run"]

    if created:
        print(f"\n  Created ({len(created)}):")
        for r in created:
            print(f"    Row {r['row']}: {r['wi_id']} — {work_item_url(r['wi_id'])}")

    if dry_runs:
        print(f"\n  Dry run ({len(dry_runs)}):")
        for r in dry_runs:
            print(f"    Row {r['row']}: would create")

    if skipped:
        print(f"\n  Skipped ({len(skipped)}):")
        for r in skipped:
            print(f"    Row {r['row']}: {r['reason']}")

    if failed:
        print(f"\n  Failed ({len(failed)}):")
        for r in failed:
            print(f"    Row {r['row']}: {r['error']}")

    print("=" * 70)
    total = len(created)
    if total:
        print(f"\n  {total} test case(s) created and written to Excel.")
        print(f"  Excel saved: {excel_path}")
    elif dry_runs:
        print(f"\n  Dry run complete. {len(dry_runs)} row(s) would be created.")
    print("\nDone.")


if __name__ == "__main__":
    main()
