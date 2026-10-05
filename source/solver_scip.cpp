#include <algorithm>
#include <cmath>
#include <limits>
#include <memory>
#include <string>
#include <vector>

#include "solver_scip.hpp"
#include "ortools/base/version.h"
#include "ortools/linear_solver/linear_solver.h"

bool ScipBackend::Solve(const NeutralModel &model, const SolveOptions &opts,
                  Solution &sol, std::string &err)
{
    using operations_research::MPSolver;
    using operations_research::MPSolverParameters;
    using operations_research::MPVariable;

    sol = Solution{};
    err.clear();
    auto fail = [&](SolveStatus status, const std::string &message) {
        sol.status = status;
        err = message;
        return false;
    };
    if (opts.threads < 0 || !std::isfinite(opts.time_limit_seconds) || opts.time_limit_seconds < 0 ||
        (opts.random_seed && *opts.random_seed < 0)) {
        return fail(SolveStatus::Error, "Invalid solver option: values must be finite and nonnegative");
    }
    if (opts.random_seed) {
        return fail(SolveStatus::Error, "SCIP adapter does not support an explicit random seed");
    }
    if (model.var_domain.size() != model.var_bounds.size() ||
        model.var_domain.size() > static_cast<std::size_t>(std::numeric_limits<int>::max())) {
        return fail(SolveStatus::InvalidModel, "NeutralModel malformed: invalid variable arrays");
    }
    if (!validate_solution_hint(model, err)) return fail(SolveStatus::InvalidModel, err);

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
    if (!solver->SetSolverSpecificParametersAsString("limits/absgap = 0")) {
        return fail(SolveStatus::Error, "SCIP rejected exact stopping parameters");
    }
    if (opts.time_limit_seconds > 0) {
        const long double milliseconds = std::ceil(static_cast<long double>(opts.time_limit_seconds) * 1000);
        if (milliseconds > std::numeric_limits<std::int64_t>::max()) {
            return fail(SolveStatus::Error, "Time limit is too large for the SCIP interface");
        }
        solver->set_time_limit(std::max<std::int64_t>(1, static_cast<std::int64_t>(milliseconds)));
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
    auto *obj = solver->MutableObjective();
    for (const auto &t : model.objective) {
        if (t.v.idx < 0 || t.v.idx >= n) {
            return fail(SolveStatus::InvalidModel, "Objective references an invalid VarId");
        }
        const double coef = obj->GetCoefficient(vars[t.v.idx]) + static_cast<double>(t.coef);
        if (std::abs(coef) > exact_integer_limit) {
            return fail(SolveStatus::InvalidModel, "Combined objective coefficient is outside the MIP exact range");
        }
        obj->SetCoefficient(vars[t.v.idx], coef);
    }
    if (model.maximize) obj->SetMaximization();
    else obj->SetMinimization();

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

    sol.objective_value = obj->Value();
    if (!std::isfinite(sol.objective_value)) {
        return fail(SolveStatus::Error, "SCIP returned a non-finite objective");
    }
    const double bound = obj->BestBound();
    if (std::isfinite(bound)) sol.best_bound = bound;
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
