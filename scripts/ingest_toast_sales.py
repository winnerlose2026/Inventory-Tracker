#!/usr/bin/env python3
"""RETIRED -- Toast sales now arrive through the nightly pull.

The app pulls Toast product mix itself: POST /api/toast/nightly-pull runs
daily at 08:15 UTC (in-process scheduler; see blueprints/reporting.py
api_toast_nightly_pull). It re-pulls the trailing 4 business days for every
store and any day in the last 21 that was never pulled or was pulled before
it was final. The Report tab's "Refresh from Toast" button pulls the week
on screen on demand.

This script used to print a hand-driven MCP workflow whose instructions
were wrong and would corrupt the store if followed:
  * min_quantity=2 dropped every item that sold once that day;
  * it said to exclude "Fulton Market", a real retail store;
  * it POSTed without replace_dates, so a re-pull merged into the day
    instead of replacing it.

For a one-off manual backfill beyond 21 days, POST the rows yourself to
/api/sales/ingest with "replace_dates": true, one whole (store, day) per
POST, every item (no minimum quantity), and every registry store in
inventory_tracker.TOAST_RETAIL_LOCATIONS.
"""
import sys


def main() -> int:
    print(__doc__.strip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
