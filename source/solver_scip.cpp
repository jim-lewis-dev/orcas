#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <limits>
#include <memory>
#include <string>
#include <vector>

#include "solver_scip.hpp"
#include "ortools/base/version.h"
#include "ortools/linear_solver/linear_solver.h"
#include "scip/pub_event.h"
#include "scip/scip_event.h"
#include "scip/scip_general.h"
#include "scip/scip_solve.h"

namespace {
struct ScipStopState {
    std::stop_token token;
    std::atomic<bool> interrupted{false};
};

// SCIPcatchEvent registers a global filter. Changes to individual row
// coefficients and bounds require a separate subscription for each row.
constexpr SCIP_EVENTTYPE stop_events = SCIP_EVENTTYPE_PRESOLVEROUND | SCIP_EVENTTYPE_NODEEVENT |
    SCIP_EVENTTYPE_ROWADDEDSEPA | SCIP_EVENTTYPE_ROWDELETEDSEPA |
    SCIP_EVENTTYPE_ROWADDEDLP | SCIP_EVENTTYPE_ROWDELETEDLP |
    SCIP_EVENTTYPE_LPEVENT | SCIP_EVENTTYPE_SOLFOUND;
static_assert((stop_events & (SCIP_EVENTTYPE_VARCHANGED | SCIP_EVENTTYPE_ROWCHANGED)) == 0);

SCIP_RETCODE install_stop_handler(SCIP *scip, ScipStopState *state);

ScipStopState *stop_state(SCIP_EVENTHDLR *handler) {
    return reinterpret_cast<ScipStopState *>(SCIPeventhdlrGetData(handler));
}

SCIP_RETCODE poll_stop(SCIP *scip, SCIP_EVENTHDLR *handler) {
    auto *state = stop_state(handler);
    if (!state->token.stop_requested()) return SCIP_OKAY;
    const auto stage = SCIPgetStage(scip);
    if (stage == SCIP_STAGE_INIT || stage == SCIP_STAGE_FREE || stage == SCIP_STAGE_INITSOLVE)
        return SCIP_OKAY;
    // Each callback interrupts its own native SCIP instance on that instance's
    // solving thread, including copied concurrent workers and subproblems.
    const auto code = SCIPinterruptSolve(scip);
    if (code == SCIP_OKAY) state->interrupted.store(true);
    return code;
}

SCIP_DECL_EVENTCOPY(copy_stop_handler) {
    return install_stop_handler(scip, stop_state(eventhdlr));
}

SCIP_DECL_EVENTINIT(init_stop_handler) {
    const auto code = SCIPcatchEvent(scip, stop_events, eventhdlr, nullptr, nullptr);
    return code == SCIP_OKAY ? poll_stop(scip, eventhdlr) : code;
}

SCIP_DECL_EVENTEXIT(exit_stop_handler) {
    return SCIPdropEvent(scip, stop_events, eventhdlr, nullptr, -1);
}

SCIP_DECL_EVENTEXEC(execute_stop_handler) {
    (void)event;
    (void)eventdata;
    return poll_stop(scip, eventhdlr);
}

SCIP_RETCODE install_stop_handler(SCIP *scip, ScipStopState *state) {
    SCIP_EVENTHDLR *handler = nullptr;
    auto code = SCIPincludeEventhdlrBasic(scip, &handler, "orcas_cooperative_stop",
        "Poll the job stop token during presolve and search", execute_stop_handler,
        reinterpret_cast<SCIP_EVENTHDLRDATA *>(state));
    if (code == SCIP_OKAY) code = SCIPsetEventhdlrCopy(scip, handler, copy_stop_handler);
    if (code == SCIP_OKAY) code = SCIPsetEventhdlrInit(scip, handler, init_stop_handler);
    if (code == SCIP_OKAY) code = SCIPsetEventhdlrExit(scip, handler, exit_stop_handler);
    return code;
}
}

bool ScipBackend::Solve(const NeutralModel &model, const SolveOptions &opts,
                  Solution &sol, std::string &err)
{
    using operations_research::MPSolver;
    using operations_research::MPSolverParameters;
    using operations_research::MPVariable;

    sol = Solution{};
    err.clear();
    const auto started = std::chrono::steady_clock::now();
    auto fail = [&](SolveStatus status, const std::string &message) {
        sol.status = status;
        err = message;
        return false;
    };
    auto stopped = [&](const std::string &message) {
        sol.status = SolveStatus::Unknown;
        err = message;
        return true;
    };
    if (opts.threads < 0 || !std::isfinite(opts.time_limit_seconds) || opts.time_limit_seconds < 0 ||
        (opts.random_seed && *opts.random_seed < 0)) {
        return fail(SolveStatus::Error, "Invalid solver option: values must be finite and nonnegative");
    }
    if (opts.stop_token.stop_requested()) return stopped("Stopped before SCIP search");
    if (opts.random_seed) {
        return fail(SolveStatus::Error, "SCIP adapter does not support an explicit random seed");
    }
    if (model.var_domain.size() != model.var_bounds.size() ||
        model.var_domain.size() > static_cast<std::size_t>(std::numeric_limits<int>::max())) {
        return fail(SolveStatus::InvalidModel, "NeutralModel malformed: invalid variable arrays");
    }
    if (!validate_solution_hint(model, err)) return fail(SolveStatus::InvalidModel, err);

    // The native instances are destroyed before their shared callback state.
    ScipStopState stopping{opts.stop_token};
    std::unique_ptr<MPSolver> solver(MPSolver::CreateSolver("SCIP"));
    if (!solver) {
        return fail(SolveStatus::Error, "SCIP solver not available in this OR-Tools build");
    }
    sol.solver_version = solver->SolverVersion();
    if (opts.threads > 0) {
        const auto applied = solver->SetNumThreads(opts.threads);
        if (!applied.ok()) {
            return fail(SolveStatus::Error, "SCIP rejected the thread count: " + applied.ToString());
        }
        sol.applied_threads = opts.threads;
    }
    // A managed job owns SIGINT across hint completion, search and uniqueness.
    // Do not let SCIP replace its handler for only this native invocation.
    std::string parameters = "limits/absgap = 0\n";
    if (opts.stop_token.stop_possible()) parameters += "misc/catchctrlc = FALSE\n";
    if (!solver->SetSolverSpecificParametersAsString(parameters)) {
        return fail(SolveStatus::Error, "SCIP rejected exact stopping parameters");
    }
    if (opts.log_to_stdout) solver->EnableOutput();

    const int n = static_cast<int>(model.var_domain.size());
    std::vector<MPVariable *> vars;
    vars.reserve(n);
    // Double based MIP backends cannot represent every integer beyond 2^53.
    constexpr long long exact_integer_limit = 9007199254740992LL;
    auto exact_integer = [&](long long value) {
        return value >= -exact_integer_limit && value <= exact_integer_limit;
    };
    for (int i = 0; i < n; ++i) {
        if (opts.stop_token.stop_requested()) return stopped("Stopped while preparing SCIP model");
        auto [lb, ub] = model.var_bounds[i];
        if (model.var_domain[i] == Domain::Binary) {
            lb = std::max(0LL, lb);
            ub = std::min(1LL, ub);
        } else if (model.var_domain[i] != Domain::Int) {
            return fail(SolveStatus::InvalidModel, "NeutralModel contains an unknown domain");
        }
        if (lb > ub || !exact_integer(lb) || !exact_integer(ub)) {
            return fail(SolveStatus::InvalidModel, "Invalid bounds or integers outside the MIP exact range");
        }
        vars.push_back(solver->MakeIntVar(static_cast<double>(lb), static_cast<double>(ub), ""));
        if (!vars.back()) return fail(SolveStatus::Error, "SCIP failed to create a variable");
    }

    for (const auto &c : model.constraints) {
        if (opts.stop_token.stop_requested()) return stopped("Stopped while preparing SCIP model");
        if (!exact_integer(c.rhs)) {
            return fail(SolveStatus::InvalidModel, "Constraint rhs is outside the MIP exact integer range");
        }
        double lb = -solver->infinity(), ub = solver->infinity();
        if (c.sense == '=') lb = ub = static_cast<double>(c.rhs);
        else if (c.sense == '<') ub = static_cast<double>(c.rhs);
        else if (c.sense == '>') lb = static_cast<double>(c.rhs);
        else return fail(SolveStatus::InvalidModel, "Unknown constraint sense");
        auto *ct = solver->MakeRowConstraint(lb, ub);
        for (const auto &t : c.terms) {
            if (t.v.idx < 0 || t.v.idx >= n) {
                return fail(SolveStatus::InvalidModel, "Constraint references an invalid VarId");
            }
            // A neutral expression can mention the same variable more than once.
            const double coef = ct->GetCoefficient(vars[t.v.idx]) + static_cast<double>(t.coef);
            if (std::abs(coef) > exact_integer_limit) {
                return fail(SolveStatus::InvalidModel, "Combined coefficient is outside the MIP exact range");
            }
            ct->SetCoefficient(vars[t.v.idx], coef);
        }
    }
    // SCIP 9.2 concurrent synchronization assumes a minimization objective when
    // comparing the primal and dual bounds against its absolute-gap limit.
    // Express maximization as min(-objective), preserving the feasible set and
    // every search thread, then restore public objective/bound signs on return.
    const double objective_sign = model.maximize ? -1.0 : 1.0;
    auto *obj = solver->MutableObjective();
    for (const auto &t : model.objective) {
        if (t.v.idx < 0 || t.v.idx >= n) {
            return fail(SolveStatus::InvalidModel, "Objective references an invalid VarId");
        }
        const double coef = obj->GetCoefficient(vars[t.v.idx]) + objective_sign * static_cast<double>(t.coef);
        if (std::abs(coef) > exact_integer_limit) {
            return fail(SolveStatus::InvalidModel, "Combined objective coefficient is outside the MIP exact range");
        }
        obj->SetCoefficient(vars[t.v.idx], coef);
    }
    obj->SetMinimization();

    if (!model.solution_hint.empty()) {
        std::vector<std::pair<const MPVariable *, double>> hint;
        hint.reserve(model.solution_hint.size());
        for (const auto &[variable, value] : model.solution_hint) {
            if (!exact_integer(value)) {
                return fail(SolveStatus::InvalidModel, "Solution hint is outside the MIP exact integer range");
            }
            hint.emplace_back(vars[variable.idx], static_cast<double>(value));
        }
        solver->SetHint(std::move(hint));
    }

    MPSolverParameters params;
    params.SetDoubleParam(MPSolverParameters::RELATIVE_MIP_GAP, 0.0);
    // Keep the native instance on which the event handler is installed. The
    // pinned interface recreates it only if incrementality is disabled or its
    // MPSolver callback/branching priorities change; neither changes here.
    params.SetIntegerParam(MPSolverParameters::INCREMENTALITY, MPSolverParameters::INCREMENTALITY_ON);
    if (opts.stop_token.stop_possible() &&
        install_stop_handler(static_cast<SCIP *>(solver->underlying_solver()), &stopping) != SCIP_OKAY)
        return fail(SolveStatus::Error, "SCIP could not install cooperative stopping");
    if (opts.stop_token.stop_requested()) return stopped("Stopped before SCIP search");
    if (opts.time_limit_seconds > 0) {
        const double remaining = opts.time_limit_seconds - std::chrono::duration<double>(
            std::chrono::steady_clock::now() - started).count();
        if (remaining <= 0) return stopped("SCIP time limit reached while preparing model");
        const long double milliseconds = std::ceil(static_cast<long double>(remaining) * 1000);
        if (milliseconds > std::numeric_limits<std::int64_t>::max())
            return fail(SolveStatus::Error, "Time limit is too large for the SCIP interface");
        solver->set_time_limit(std::max<std::int64_t>(1, static_cast<std::int64_t>(milliseconds)));
    }
    const auto status = solver->Solve(params);
    switch (status) {
        case MPSolver::OPTIMAL: sol.status = SolveStatus::Optimal; break;
        case MPSolver::FEASIBLE: sol.status = SolveStatus::Feasible; break;
        case MPSolver::INFEASIBLE: sol.status = SolveStatus::Infeasible; break;
        case MPSolver::UNBOUNDED: sol.status = SolveStatus::Unbounded; break;
        case MPSolver::NOT_SOLVED:
            sol.status = SolveStatus::Unknown;
            err = "SCIP returned NOT_SOLVED; no definitive solve result";
            break;
        case MPSolver::MODEL_INVALID:
            return fail(SolveStatus::InvalidModel, "SCIP rejected the model");
        case MPSolver::ABNORMAL:
            // The pinned adapter maps SCIP's USERINTERRUPT without an
            // incumbent to ABNORMAL. Only normalize our actual interruption.
            if (stopping.interrupted.load() && opts.stop_token.stop_requested() &&
                SCIPgetStatus(static_cast<SCIP *>(solver->underlying_solver())) == SCIP_STATUS_USERINTERRUPT) {
                return stopped("SCIP stopped without an integer solution");
            }
            return fail(SolveStatus::Error, "SCIP reported ABNORMAL");
        default:
            // Proto based interfaces can return statuses outside ResultStatus.
            if (static_cast<int>(status) == operations_research::MPSOLVER_UNKNOWN_STATUS) {
                sol.status = SolveStatus::Unknown;
                break;
            }
            if (static_cast<int>(status) == operations_research::MPSOLVER_MODEL_INVALID_SOLUTION_HINT ||
                static_cast<int>(status) == operations_research::MPSOLVER_MODEL_INVALID_SOLVER_PARAMETERS) {
                return fail(SolveStatus::InvalidModel, "SCIP rejected the model or solver parameters");
            }
            return fail(SolveStatus::Error, "SCIP returned an unsupported solve status");
    }
    if (!sol.has_solution()) return true;

    sol.objective_value = objective_sign * obj->Value();
    if (!std::isfinite(sol.objective_value)) {
        return fail(SolveStatus::Error, "SCIP returned a non-finite objective");
    }
    sol.best_bound = objective_sign * obj->BestBound();
    sol.var_values.reserve(n);
    for (const auto *var : vars) {
        const double value = var->solution_value();
        const long double rounded = std::round(static_cast<long double>(value));
        if (!std::isfinite(value) ||
            rounded < static_cast<long double>(std::numeric_limits<std::int64_t>::min()) ||
            rounded > static_cast<long double>(std::numeric_limits<std::int64_t>::max()) ||
            std::abs(static_cast<long double>(value) - rounded) > 1e-6L) {
            sol.var_values.clear();
            return fail(SolveStatus::Error, "SCIP returned an invalid integer variable value");
        }
        sol.var_values.push_back(static_cast<std::int64_t>(rounded));
    }
    return true;
}
