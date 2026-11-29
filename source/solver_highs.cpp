#include <algorithm>
#include <chrono>
#include <cmath>
#include <limits>
#include <map>
#include <memory>
#include <stop_token>
#include <string>
#include <vector>

#include "solver_highs.hpp"
#include "interfaces/highs_c_api.h"

namespace {
void stop_highs_search(int, const char *, const HighsCallbackDataOut *,
                       HighsCallbackDataIn *input, void *context)
{
    const auto &token = *static_cast<const std::stop_token *>(context);
    if (input && token.stop_requested()) input->user_interrupt = 1;
}
}

bool HighsBackend::Solve(const NeutralModel &model, const SolveOptions &opts,
                  Solution &sol, std::string &err)
{
    sol = Solution{};
    err.clear();
    sol.solver_version = "HiGHS " + std::string(Highs_version());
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
    if (opts.stop_token.stop_requested()) return stopped("Stopped before HiGHS search");
    if (opts.random_seed) {
        return fail(SolveStatus::Error, "HiGHS adapter does not support an explicit random seed");
    }
    if (model.var_domain.size() != model.var_bounds.size() ||
        model.var_domain.size() > static_cast<std::size_t>(std::numeric_limits<HighsInt>::max()) ||
        model.constraints.size() > static_cast<std::size_t>(std::numeric_limits<HighsInt>::max())) {
        return fail(SolveStatus::InvalidModel, "NeutralModel malformed: invalid variable or constraint arrays");
    }
    if (!validate_solution_hint(model, err)) return fail(SolveStatus::InvalidModel, err);

    // OR-Tools' HiGHS proto solver does not support interruption. Its bundled
    // hint path also writes into empty vectors, and its response omits values
    // for feasible-but-unproved incumbents. Use the supported native C API so
    // all three search callbacks can stop cooperatively and retain incumbents.
    // Hints remain validated but deliberately uninstalled, as in this adapter's
    // former proto path; the caller supplies constraints and an objective cutoff.
    std::unique_ptr<void, decltype(&Highs_destroy)> problem(Highs_create(), &Highs_destroy);
    if (!problem) return fail(SolveStatus::Error, "HiGHS failed to create a problem");
    auto *native = problem.get();
    if (Highs_getSizeofHighsInt(native) != sizeof(HighsInt)) {
        return fail(SolveStatus::Error, "HiGHS header/library integer-width mismatch");
    }
    if (Highs_setBoolOptionValue(native, "output_flag", opts.log_to_stdout) != kHighsStatusOk ||
        Highs_setDoubleOptionValue(native, "mip_rel_gap", 0) != kHighsStatusOk ||
        Highs_setDoubleOptionValue(native, "mip_abs_gap", 0) != kHighsStatusOk ||
        (opts.threads > 0 && Highs_setIntOptionValue(native, "threads", opts.threads) != kHighsStatusOk)) {
        return fail(SolveStatus::Error, "HiGHS rejected solver options");
    }
    if (opts.threads > 0) sol.applied_threads = opts.threads;

    const auto n = static_cast<HighsInt>(model.var_domain.size());
    const auto rows = static_cast<HighsInt>(model.constraints.size());
    std::vector<double> costs(n, 0), lower(n), upper(n), row_lower, row_upper;
    std::vector<HighsInt> integrality(n, kHighsVarTypeInteger), starts{0}, indices;
    std::vector<double> values;
    // Double based MIP backends cannot represent every integer beyond 2^53.
    constexpr long long exact_integer_limit = 9007199254740992LL;
    auto exact_integer = [&](long long value) {
        return value >= -exact_integer_limit && value <= exact_integer_limit;
    };
    for (HighsInt i = 0; i < n; ++i) {
        if (opts.stop_token.stop_requested()) return stopped("Stopped while preparing HiGHS model");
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
        lower[i] = static_cast<double>(lb);
        upper[i] = static_cast<double>(ub);
    }

    std::map<HighsInt, long long> coefficients;
    auto collect_terms = [&](const std::vector<LinearTerm> &terms) {
        coefficients.clear();
        for (const auto &term : terms) {
            if (term.v.idx < 0 || term.v.idx >= n) {
                return fail(SolveStatus::InvalidModel, "Expression references an invalid VarId");
            }
            auto &coefficient = coefficients[term.v.idx];
            coefficient += term.coef;
            if (!exact_integer(coefficient)) {
                return fail(SolveStatus::InvalidModel, "Combined coefficient is outside the MIP exact range");
            }
        }
        return true;
    };
    const double infinity = std::numeric_limits<double>::infinity();
    bool impossible_constant = false;
    for (const auto &constraint : model.constraints) {
        if (opts.stop_token.stop_requested()) return stopped("Stopped while preparing HiGHS model");
        if (!exact_integer(constraint.rhs)) {
            return fail(SolveStatus::InvalidModel, "Constraint rhs is outside the MIP exact integer range");
        }
        double lb = -infinity, ub = infinity;
        if (constraint.sense == '=') lb = ub = static_cast<double>(constraint.rhs);
        else if (constraint.sense == '<') ub = static_cast<double>(constraint.rhs);
        else if (constraint.sense == '>') lb = static_cast<double>(constraint.rhs);
        else return fail(SolveStatus::InvalidModel, "Unknown constraint sense");
        row_lower.push_back(lb);
        row_upper.push_back(ub);
        if (!collect_terms(constraint.terms)) return false;
        for (const auto &[column, coefficient] : coefficients) {
            if (coefficient == 0) continue;
            if (indices.size() == static_cast<std::size_t>(std::numeric_limits<HighsInt>::max())) {
                return fail(SolveStatus::InvalidModel, "HiGHS matrix has too many nonzero coefficients");
            }
            indices.push_back(column);
            values.push_back(static_cast<double>(coefficient));
        }
        if (indices.size() == static_cast<std::size_t>(starts.back()) && (lb > 0 || ub < 0)) {
            impossible_constant = true;
        }
        starts.push_back(static_cast<HighsInt>(indices.size()));
    }
    if (!collect_terms(model.objective)) return false;
    for (const auto &[column, coefficient] : coefficients) costs[column] = static_cast<double>(coefficient);
    if (impossible_constant) {
        sol.status = SolveStatus::Infeasible;
        return true;
    }
    if (n == 0) {
        sol.status = SolveStatus::Optimal;
        sol.objective_value = 0;
        sol.best_bound = 0;
        return true;
    }
    if (opts.stop_token.stop_requested()) return stopped("Stopped before HiGHS search");
    if (Highs_passMip(native, n, rows, static_cast<HighsInt>(indices.size()),
                      kHighsMatrixFormatRowwise,
                      model.maximize ? kHighsObjSenseMaximize : kHighsObjSenseMinimize,
                      0, costs.data(), lower.data(), upper.data(), row_lower.data(), row_upper.data(),
                      starts.data(), indices.data(), values.data(), integrality.data()) == kHighsStatusError) {
        return fail(SolveStatus::InvalidModel, "HiGHS rejected the model");
    }
    auto stop_token = opts.stop_token;
    if (stop_token.stop_possible()) {
        if (Highs_setCallback(native, &stop_highs_search, &stop_token) != kHighsStatusOk ||
            Highs_startCallback(native, kHighsCallbackSimplexInterrupt) != kHighsStatusOk ||
            Highs_startCallback(native, kHighsCallbackIpmInterrupt) != kHighsStatusOk ||
            Highs_startCallback(native, kHighsCallbackMipInterrupt) != kHighsStatusOk) {
            return fail(SolveStatus::Error, "HiGHS could not install cooperative stop callbacks");
        }
    }
    if (stop_token.stop_requested()) return stopped("Stopped before HiGHS search");
    if (opts.time_limit_seconds > 0) {
        const double remaining = opts.time_limit_seconds - std::chrono::duration<double>(
            std::chrono::steady_clock::now() - started).count();
        if (remaining <= 0) return stopped("HiGHS time limit reached while preparing model");
        if (Highs_setDoubleOptionValue(native, "time_limit", remaining) != kHighsStatusOk) {
            return fail(SolveStatus::Error, "HiGHS rejected the time limit");
        }
    }
    const auto run_result = Highs_run(native);
    const auto status = Highs_getModelStatus(native);
    if (run_result == kHighsStatusError) {
        return fail(SolveStatus::Error, "HiGHS search failed (status " + std::to_string(status) + ")");
    }
    HighsInt primal_status = kHighsSolutionStatusNone;
    const bool has_incumbent = Highs_getIntInfoValue(native, "primal_solution_status", &primal_status) ==
        kHighsStatusOk && primal_status == kHighsSolutionStatusFeasible;
    if (status == kHighsModelStatusOptimal) sol.status = SolveStatus::Optimal;
    else if (status == kHighsModelStatusInfeasible) sol.status = SolveStatus::Infeasible;
    else if (status == kHighsModelStatusUnbounded) sol.status = SolveStatus::Unbounded;
    else if (status == kHighsModelStatusUnboundedOrInfeasible) {
        return stopped("HiGHS could not distinguish infeasible from unbounded");
    } else if (status == kHighsModelStatusTimeLimit || status == kHighsModelStatusInterrupt ||
               status == kHighsModelStatusIterationLimit || status == kHighsModelStatusSolutionLimit ||
               status == kHighsModelStatusObjectiveBound || status == kHighsModelStatusObjectiveTarget ||
               status == kHighsModelStatusUnknown || status == kHighsModelStatusNotset) {
        if (has_incumbent) sol.status = SolveStatus::Feasible;
        else return stopped("HiGHS search ended without an integer solution (status " + std::to_string(status) + ")");
    } else {
        return fail(SolveStatus::Error, "HiGHS returned an unsupported solve status: " + std::to_string(status));
    }
    if (!sol.has_solution()) return true;
    if (!has_incumbent) return fail(SolveStatus::Error, "HiGHS did not retain its reported feasible solution");
    std::vector<double> solution_values(n);
    if (Highs_getSolution(native, solution_values.data(), nullptr, nullptr, nullptr) != kHighsStatusOk) {
        return fail(SolveStatus::Error, "HiGHS failed to return its integer solution");
    }
    sol.objective_value = Highs_getObjectiveValue(native);
    if (!std::isfinite(sol.objective_value)) {
        return fail(SolveStatus::Error, "HiGHS returned a non-finite objective");
    }
    double bound;
    if (sol.status == SolveStatus::Optimal) sol.best_bound = sol.objective_value;
    else if (Highs_getDoubleInfoValue(native, "mip_dual_bound", &bound) == kHighsStatusOk && std::isfinite(bound)) {
        sol.best_bound = bound;
    }
    sol.var_values.reserve(n);
    for (HighsInt i = 0; i < n; ++i) {
        const double value = solution_values[i];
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
