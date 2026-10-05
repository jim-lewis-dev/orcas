#include <algorithm>
#include <cmath>
#include <dlfcn.h>
#include <limits>
#include <memory>
#include <string>
#include <vector>

#include "solver_highs.hpp"
#include "ortools/base/version.h"
#include "ortools/linear_solver/linear_solver.h"

bool HighsBackend::Solve(const NeutralModel &model, const SolveOptions &opts,
                  Solution &sol, std::string &err)
{
    using operations_research::MPSolver;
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
        return fail(SolveStatus::Error, "HiGHS adapter does not support an explicit random seed");
    }
    if (model.var_domain.size() != model.var_bounds.size() ||
        model.var_domain.size() > static_cast<std::size_t>(std::numeric_limits<int>::max())) {
        return fail(SolveStatus::InvalidModel, "NeutralModel malformed: invalid variable arrays");
    }
    if (!validate_solution_hint(model, err)) return fail(SolveStatus::InvalidModel, err);

    std::unique_ptr<MPSolver> solver(MPSolver::CreateSolver("HIGHS"));
    if (!solver) {
        return fail(SolveStatus::Error, "HiGHS solver not available in this OR-Tools build");
    }
    sol.solver_version = solver->SolverVersion();
    using HighsVersion = const char *(*)();
    const auto native_version = reinterpret_cast<HighsVersion>(dlsym(RTLD_DEFAULT, "Highs_version"));
    if (native_version) sol.solver_version = "HiGHS " + std::string(native_version());
    // The bundled MPSolver HiGHS interface ignores gap, time and thread options.
    // SolveWithProto below forwards these options to the native solver.
    std::string native_params = "mip_rel_gap=0\nmip_abs_gap=0";
    native_params += opts.log_to_stdout ? "\noutput_flag=true" : "\noutput_flag=false";
    if (opts.threads > 0) native_params += "\nthreads=" + std::to_string(opts.threads);
    if (sol.solver_version.find("HiGHS") == std::string::npos &&
        sol.solver_version.find("HIGHS") == std::string::npos) {
        // Older OR-Tools interfaces incorrectly identify HiGHS as PDLP.
        sol.solver_version = "HiGHS via OR-Tools " + operations_research::OrToolsVersionString();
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
        if (!vars.back()) return fail(SolveStatus::Error, "HiGHS failed to create a variable");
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

    operations_research::MPModelRequest request;
    solver->ExportModelToProto(request.mutable_model());
    // The bundled HighsSolveProto hint path writes through empty vectors and
    // crashes. Keep hints out of this request; the caller can guide completion
    // through neutral constraints and an incumbent objective cutoff.
    request.set_solver_type(operations_research::MPModelRequest::HIGHS_MIXED_INTEGER_PROGRAMMING);
    if (opts.time_limit_seconds > 0) request.set_solver_time_limit_seconds(opts.time_limit_seconds);
    request.set_solver_specific_parameters(native_params);
    request.set_enable_internal_solver_output(opts.log_to_stdout);
    operations_research::MPSolutionResponse response;
    MPSolver::SolveWithProto(request, &response);
    switch (response.status()) {
        case operations_research::MPSOLVER_OPTIMAL: sol.status = SolveStatus::Optimal; break;
        case operations_research::MPSOLVER_FEASIBLE: sol.status = SolveStatus::Feasible; break;
        case operations_research::MPSOLVER_INFEASIBLE: sol.status = SolveStatus::Infeasible; break;
        case operations_research::MPSOLVER_UNBOUNDED: sol.status = SolveStatus::Unbounded; break;
        case operations_research::MPSOLVER_NOT_SOLVED:
        case operations_research::MPSOLVER_UNKNOWN_STATUS:
            if (response.status_str().find("Error") != std::string::npos) {
                return fail(SolveStatus::Error, "HiGHS failed: " + response.status_str());
            }
            sol.status = SolveStatus::Unknown;
            err = "HiGHS returned no definitive result";
            if (!response.status_str().empty()) err += ": " + response.status_str();
            break;
        case operations_research::MPSOLVER_MODEL_INVALID:
        case operations_research::MPSOLVER_MODEL_INVALID_SOLUTION_HINT:
        case operations_research::MPSOLVER_MODEL_INVALID_SOLVER_PARAMETERS:
            return fail(SolveStatus::InvalidModel, "HiGHS rejected the model or solver parameters: " + response.status_str());
        case operations_research::MPSOLVER_ABNORMAL:
            return fail(SolveStatus::Error, "HiGHS terminated abnormally: " + response.status_str());
        default:
            return fail(SolveStatus::Error, "HiGHS returned an unsupported solve status: " + response.status_str());
    }
    // OR-Tools may compress native infeasible-or-unbounded into INFEASIBLE.
    if (sol.status == SolveStatus::Infeasible &&
        (response.status_str().find("unbounded") != std::string::npos ||
         response.status_str().find("Unbounded") != std::string::npos)) {
        sol.status = SolveStatus::Unknown;
        err = "HiGHS could not distinguish infeasible from unbounded: " + response.status_str();
    }
    if (opts.threads > 0 && sol.status != SolveStatus::Unknown) sol.applied_threads = opts.threads;
    if (!sol.has_solution()) return true;
    if (response.variable_value_size() != n || !response.has_objective_value()) {
        return fail(SolveStatus::Error, "HiGHS interface did not return its reported feasible solution");
    }
    sol.objective_value = response.objective_value();
    if (!std::isfinite(sol.objective_value)) {
        return fail(SolveStatus::Error, "HiGHS returned a non-finite objective");
    }
    if (response.has_best_objective_bound() && std::isfinite(response.best_objective_bound())) {
        sol.best_bound = response.best_objective_bound();
    }
    sol.var_values.reserve(n);
    for (int i = 0; i < n; ++i) {
        const double value = response.variable_value(i);
        const long double rounded = std::round(static_cast<long double>(value));
        if (!std::isfinite(value) ||
            rounded < static_cast<long double>(std::numeric_limits<std::int64_t>::min()) ||
            rounded > static_cast<long double>(std::numeric_limits<std::int64_t>::max()) ||
            std::abs(static_cast<long double>(value) - rounded) > 1e-6L) {
            sol.var_values.clear();
            return fail(SolveStatus::Error, "HiGHS returned an invalid integer variable value");
        }
        sol.var_values.push_back(static_cast<std::int64_t>(rounded));
    }
    return true;
}
