"""Check Python setup, Codex CLI compatibility, login and native MXC without model calls."""
import argparse
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from financial_agent_harness_lab.runtime import artifacts_dir, options, preflight, protected_location
from financial_agent_harness_lab.optimizer import campaign as camp


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="Check Python and repository files only")
    args = parser.parse_args()
    if sys.version_info < (3,10):
        parser.exit(1, "Python 3.10 or later is required.\n")
    try:
        problems = camp.solver_problems(camp.DEFAULT_SOLVER)
        if problems:
            raise ValueError("default baseline in solver/: " + "; ".join(problems))
        for name in camp.list_campaigns() + camp.list_references():
            problems = camp.reference(name).check()
            if problems:
                raise ValueError(f"campaign {name}: " + "; ".join(problems))
        settings = options()
        output = artifacts_dir(settings)
        if protected_location(output):
            raise ValueError("RUN_ARTIFACTS_DIR points into the publication tree")
        print(f"Python {sys.version.split()[0]}, repository files OK.")
        print(f"Default baseline: solver/ ({camp.SEED_HARNESS}). Campaigns: {', '.join(camp.list_campaigns()) or 'none'}; "
              f"reference campaigns: {', '.join(camp.list_references()) or 'none'}")
        print(f"Private raw evidence directory when withheld: {output / '.withheld'}")
        if not args.offline:
            runtime = preflight(settings)
            print(f'{runtime.metadata["codex_cli"]}, login status OK.')
            print("MXC confirmed task read, sibling read denial and task write denial with the lab profile.")
    except (OSError,ValueError) as exc:
        parser.exit(1,f"Setup check failed: {exc}\n")


if __name__=="__main__":
    main()
