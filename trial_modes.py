"""Experimental CP-SAT comparisons. The same names drive the CLI and benchmark."""

import subprocess
from pathlib import Path

SCREEN_MODES = (
    "portfolio", "cutoff", "solutions", "bounds", "domains", "clauses",
    "split", "split_trail", "all_info", "split_all", "probe", "all"
)

MODE_DESCRIPTIONS = {
    "shared": "continuous CP-SAT searches with live sharing",
    "portfolio": "continuous CP-SAT searches without sharing (benchmark control)",
    "solutions": "share validated schedules and incumbent cutoffs",
    "cutoff": "share incumbent cutoffs",
    "bounds": "share objective proof bounds",
    "domains": "share variable bounds",
    "clauses": "share short logical deductions",
    "split": "divide the search into disjoint regions",
    "split_trail": "divide the search and transfer scoped deductions",
    "all_info": "full-model searches exchanging schedules, bounds and logical deductions",
    "split_all": "divide the search and exchange compatible discoveries",
    "probe": "run a global search alongside an objective feasibility probe",
    "all": "combine divided search, scoped deductions, information exchange and objective probing",
    "partition": "experimental partition reference",
    "neighborhood": "experimental neighborhood reference"
}

# A worker advertises the experiment only when its executable speaks this protocol.
NATIVE_PROTOCOL = "orcas-cooperative-trials-1"


def trial_revision():
    """Record the checked-out revision when the worker starts, if installed from Git."""
    root = Path(__file__).resolve().parent
    if not (root / ".git").exists():
        return None
    try:
        command = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "HEAD"],
                                 text=True, capture_output=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return command.stdout.strip() if command.returncode == 0 else None
