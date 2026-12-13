"""Live SimpleFIN smoke test: fetch the last 3 days and print a summary.

Prints only org / account name / balance / transaction count. Never prints
the access URL, account ids, or transaction details.

Usage (from repo root):  python scripts/simplefin_smoke.py
"""
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services.simplefin_client import SimpleFINError, fetch_accounts  # noqa: E402


def main():
    end = date.today()
    start = end - timedelta(days=3)
    try:
        result = fetch_accounts(start, end)
    except SimpleFINError as e:
        print(f"ERROR: {e}")
        return 1

    print(f"SimpleFIN {start} .. {end}: {len(result.accounts)} account(s), "
          f"{len(result.errors)} error message(s)")
    for a in result.accounts:
        print(f"  {a.org_name or '?':<28} {a.name:<30} {a.balance:>12,.2f}  "
              f"txns={len(a.transactions)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
