"""Build one reviewed OR-Tools 9.14 entry point with a live exchange hook.

The existing dependency is not modified. The generated compilation unit keeps
upstream presolve and the complete native portfolio. Public wrapper symbols and
flag definitions are not duplicated in the ORCAS executable.
"""

import hashlib
import os
from pathlib import Path
import re
import tempfile
import urllib.request


SOURCE_SHA256 = "d16b55e4fadbf0b4a28c9775434b9e9138884c414475e112564d2cda6c822ba4"
SOURCE_COMMIT = "0d60e8afe450ec817f510aae965ab8898310cb41"


def ensure_source(root):
    """Recover only the reviewed source omitted by older native build archives."""
    path = Path(root) / "third_party/or-tools/ortools/sat/cp_model_solver.cc"
    if path.exists():
        if hashlib.sha256(path.read_bytes()).hexdigest() != SOURCE_SHA256:
            raise ValueError("Existing CP-SAT source differs from the reviewed version; it was not replaced")
        return path
    url = f"https://raw.githubusercontent.com/google/or-tools/{SOURCE_COMMIT}/ortools/sat/cp_model_solver.cc"
    print("Downloading the pinned CP-SAT integration source for this cached native build.", flush=True)
    with urllib.request.urlopen(url, timeout=30) as response:
        data = response.read(2 * 1024 * 1024 + 1)
    if hashlib.sha256(data).hexdigest() != SOURCE_SHA256:
        raise ValueError("Downloaded CP-SAT source failed its pinned checksum; no source was installed")
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix="cp_model_solver-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return path


def generate(source):
    if hashlib.sha256(source).hexdigest() != SOURCE_SHA256:
        raise ValueError("Live CP-SAT integration requires the reviewed OR-Tools 9.14 cp_model_solver.cc")
    text = source.decode("utf-8")
    text = text.replace('#include "ortools/sat/cp_model_solver.h"',
                        '#include "ortools/sat/cp_model_solver.h"\n'
                        '#include "absl/flags/declare.h"\n#include "cp_sat_live.hpp"', 1)
    text, count = re.subn(r"ABSL_FLAG\(\s*([^,]+),\s*([a-zA-Z_][a-zA-Z_0-9]*),.*?\);",
                          r"ABSL_DECLARE_FLAG(\1, \2);", text, flags=re.S)
    if count != 10:
        raise ValueError("Pinned CP-SAT flag declarations changed")
    start = text.index("std::function<void(Model*)> NewFeasibleSolutionObserver(")
    end = text.index("namespace {\ntemplate <typename T>", start)
    text = text[:start] + text[end:]
    start = text.index("// TODO(user): Support it on android.")
    end = text.index("namespace {\nvoid RegisterSearchStatisticCallback", start)
    text = text[:start] + text[end:]
    start = text.index("CpSolverResponse Solve(const CpModelProto& model_proto)")
    text = text[:start] + "}  // namespace sat\n}  // namespace operations_research\n"
    for name in ("CpSatSolverVersion", "CpModelStats", "CpSolverResponseStats", "SolveCpModel"):
        text = re.sub(r"\b" + name + r"\b", "Orcas" + name, text)
    anchor = "  // Start counting the primal integral from the current deterministic time and\n"
    if text.count(anchor) != 1:
        raise ValueError("Pinned CP-SAT exchange hook location changed")
    text = text.replace(anchor,
        "  // ORCAS: retain presolve, search state and the native portfolio.\n"
        "  auto orcas_exchange = orcas_cp_sat::start_live_exchange(\n"
        "      model_proto, *new_cp_model_proto, postsolve_mapping,\n"
        "      shared_response_manager, model, shared.bounds.get(), shared.clauses.get());\n\n" + anchor, 1)
    for marker, presolving in (
            ("  AdaptGlobalParameters(model_proto, model);", "true"),
            ("  SharedClasses shared(new_cp_model_proto, model);", "false")):
        if text.count(marker) != 1:
            raise ValueError("Pinned CP-SAT root presolve boundary changed")
        text = text.replace(marker, f"  orcas_cp_sat::set_phase_seed(model, {presolving});\n" + marker)
    for call, model in (
            ("  LaunchSubsolvers(params, shared, subsolvers, name_filter.AllIgnored());", "global_model"),
            ("      LaunchSubsolvers(params, &shared, subsolvers, {});", "model")):
        if text.count(call) != 1:
            raise ValueError("Pinned CP-SAT search activation location changed")
        text = text.replace(call, f"  orcas_cp_sat::activate_live_exchange({model});\n" + call, 1)
    # Record a native neighborhood's actual selection of an imported pool member.
    # Multiple LNS generators use the same LnsSolver class in this pinned source.
    first = text.index("class LnsSolver : public SubSolver {")
    last = text.index("\n};", first)
    lns = text[first:last]
    for before, after in (
            ("NeighborhoodGeneratorHelper* helper, SharedClasses* shared)",
             "NeighborhoodGeneratorHelper* helper, SharedClasses* shared, std::atomic<uint64_t>* selections)"),
            ("shared_(shared) {}", "shared_(shared), orcas_selections_(selections) {}"),
            ("SharedClasses* shared_;", "SharedClasses* shared_;\n  std::atomic<uint64_t>* orcas_selections_;"),
            ("solution = repo.GetRandomBiasedSolution(random);",
             "solution = repo.GetRandomBiasedSolution(random);\n"
             '          if (orcas_selections_ && solution->info == "remote_incumbent") '
             "orcas_selections_->fetch_add(1, std::memory_order_relaxed);")):
        if lns.count(before) != 1:
            raise ValueError("Pinned CP-SAT LNS selection hook changed")
        lns = lns.replace(before, after)
    text = text[:first] + lns + text[last:]
    callers = "lns_params_stalling, helper, shared))"
    if text.count(callers) != text.count("std::make_unique<LnsSolver>"):
        raise ValueError("Pinned CP-SAT LNS construction changed")
    text = text.replace(callers, "lns_params_stalling, helper, shared, "
                        "orcas_cp_sat::selection_counter(global_model)))")
    return text.encode("utf-8")


def main():
    root = Path(__file__).resolve().parent
    source = root / "third_party/or-tools/ortools/sat/cp_model_solver.cc"
    target = root / "build/generated/cp_sat_live_solver.cpp"
    try:
        data = generate(source.read_bytes())
    except (OSError, ValueError) as error:
        raise SystemExit(f"Live CP-SAT build: {error}") from error
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists() or target.read_bytes() != data:
        target.write_bytes(data)


if __name__ == "__main__":
    main()
