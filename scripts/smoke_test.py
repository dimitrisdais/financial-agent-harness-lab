"""Smoke test: two fixed Train questions with a campaign's seed strategy (S1), run through scripts/solve.py.

    python -B scripts/smoke_test.py --campaign my_campaign            (prepare only, no model call)
    python -B scripts/smoke_test.py --campaign my_campaign --execute  (two live solver tasks)

The run is recorded in the campaign like any other manual run (manual_runs.jsonl, ID m<NNN>-s1-train)."""
import argparse

import solve

SMOKE_UIDS = ("7202d4c6b74b4e7dbb3c8e9e61949583", "3a823bd715cb4099986c91a950d93e92")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--campaign", required=True, help="campaign name under experiments/campaigns")
    parser.add_argument("--execute", action="store_true", help="run the two solver tasks (live model calls)")
    args = parser.parse_args()
    argv = ["--campaign", args.campaign, "--harness", "S1", *(a for uid in SMOKE_UIDS for a in ("--uid", uid))]
    raise SystemExit(solve.main(argv + (["--execute"] if args.execute else [])))


if __name__ == "__main__":
    main()
