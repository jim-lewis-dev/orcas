#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <limits>
#include <map>
#include <string>
#include <vector>

#include "solver_cbc.hpp"
#include "CbcConfig.h"
#include "CbcEventHandler.hpp"
#include "CbcModel.hpp"
#include "ClpEventHandler.hpp"
#include "CoinModel.hpp"
#include "OsiClpSolverInterface.hpp"

namespace {
struct CbcStopState {
    std::stop_token token;
    std::chrono::steady_clock::time_point started;
    double time_limit_seconds;
    std::atomic<bool> interrupted{false};

    bool requested() {
        if (token.stop_requested() ||
            (time_limit_seconds > 0 && std::chrono::duration<double>(
                std::chrono::steady_clock::now() - started).count() >= time_limit_seconds)) {
            interrupted.store(true, std::memory_order_relaxed);
            return true;
        }
        return false;
    }
};

class CbcStopHandler final : public CbcEventHandler {
public:
    explicit CbcStopHandler(CbcStopState &state) : state_(state) {}
    CbcEventHandler *clone() const override { return new CbcStopHandler(*this); }
    CbcAction event(CbcEvent) override { return state_.requested() ? stop : noAction; }
    CbcAction event(CbcEvent which, void *) override { return event(which); }
private:
    CbcStopState &state_;
};

class ClpStopHandler final : public ClpEventHandler {
public:
    explicit ClpStopHandler(CbcStopState &state) : state_(state) {}
    ClpEventHandler *clone() const override { return new ClpStopHandler(*this); }
    int event(Event) override { return state_.requested() ? 0 : -1; }
    int eventWithInfo(Event which, void *) override { return event(which); }
private:
    CbcStopState &state_;
};
}

bool CbcBackend::Solve(const NeutralModel &model, const SolveOptions &opts,
                       Solution &sol, std::string &err)
{
    sol = Solution{};
    err.clear();
    sol.solver_version = "Cbc " CBC_VERSION;
    CbcStopState stop_state{opts.stop_token, std::chrono::steady_clock::now(),
                           opts.time_limit_seconds};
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
    if (stop_state.requested()) return stopped("Stopped before CBC search");
    if (opts.random_seed) {
        return fail(SolveStatus::Error, "CBC adapter does not support an explicit random seed");
    }
    if (opts.threads > 0) {
        return fail(SolveStatus::Error, "CBC adapter does not support an explicit thread count");
    }
    if (model.var_domain.size() != model.var_bounds.size() ||
        model.var_domain.size() >= static_cast<std::size_t>(std::numeric_limits<int>::max()) ||
        model.constraints.size() > static_cast<std::size_t>(std::numeric_limits<int>::max())) {
        return fail(SolveStatus::InvalidModel, "NeutralModel malformed: invalid variable or constraint arrays");
    }
    if (!validate_solution_hint(model, err)) return fail(SolveStatus::InvalidModel, err);
    // Keep the existing hint capability contract: CBC validates but ignores hints.

    // MPSolver's CBC interface neither supports InterruptSolve nor exposes its
    // CbcModel (it creates a private model inside Solve). Use the same native
    // callCbc entry point with cloned CBC/CLP event handlers. They poll on the
    // solver thread, including LP iterations, and return control cooperatively.
    const int n = static_cast<int>(model.var_domain.size());
    constexpr long long exact_integer_limit = 9007199254740992LL;
    auto exact_integer = [&](long long value) {
        return value >= -exact_integer_limit && value <= exact_integer_limit;
    };
    std::map<int, long long> coefficients;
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
    if (!collect_terms(model.objective)) return false;
    std::vector<double> costs(n, 0);
    for (const auto &[column, coefficient] : coefficients) costs[column] = static_cast<double>(coefficient);

    CoinModel build;
    // CBC expects a column even for constant models. Match the pinned OR-Tools
    // adapter's fixed dummy column, and omit it from the returned assignment.
    build.addColumn(0, nullptr, nullptr, 1.0, 1.0, 0.0, "dummy", false);
    for (int i = 0; i < n; ++i) {
        if (stop_state.requested()) return stopped("Stopped while preparing CBC model");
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
        build.addColumn(0, nullptr, nullptr, static_cast<double>(lb), static_cast<double>(ub),
                        costs[i], nullptr, true);
    }
    OsiClpSolverInterface linear;
    std::vector<int> indices;
    std::vector<double> values;
    bool impossible_constant = false;
    for (const auto &constraint : model.constraints) {
        if (stop_state.requested()) return stopped("Stopped while preparing CBC model");
        if (!exact_integer(constraint.rhs)) {
            return fail(SolveStatus::InvalidModel, "Constraint rhs is outside the MIP exact integer range");
        }
        double lb = -linear.getInfinity(), ub = linear.getInfinity();
        if (constraint.sense == '=') lb = ub = static_cast<double>(constraint.rhs);
        else if (constraint.sense == '<') ub = static_cast<double>(constraint.rhs);
        else if (constraint.sense == '>') lb = static_cast<double>(constraint.rhs);
        else return fail(SolveStatus::InvalidModel, "Unknown constraint sense");
        if (!collect_terms(constraint.terms)) return false;
        indices.clear();
        values.clear();
        for (const auto &[column, coefficient] : coefficients) {
            if (coefficient == 0) continue;
            indices.push_back(column + 1);
            values.push_back(static_cast<double>(coefficient));
        }
        if (indices.empty() && (lb > 0 || ub < 0)) impossible_constant = true;
        build.addRow(static_cast<int>(indices.size()), indices.data(), values.data(), lb, ub);
    }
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
    if (stop_state.requested()) return stopped("Stopped before CBC search");
    linear.loadFromCoinModel(build);
    linear.setObjSense(model.maximize ? -1 : 1);
    ClpStopHandler lp_stop(stop_state);
    linear.getModelPtr()->passInEventHandler(&lp_stop);
    // CBC borrows this handler; keep it alive through native model destruction.
    CoinMessageHandler messages;
    CbcModel native(linear);
    CbcStopHandler mip_stop(stop_state);
    native.passInEventHandler(&mip_stop);
    native.passInMessageHandler(&messages);
    for (int i = 0; i < 4; ++i) messages.setLogLevel(i, opts.log_to_stdout ? 1 : 0);
    native.setAllowableFractionGap(0);
    native.setAllowableGap(0);
    native.setTypePresolve(0);
    native.setUseElapsedTime(true);
    if (opts.time_limit_seconds > 0) {
        const double remaining = opts.time_limit_seconds - std::chrono::duration<double>(
            std::chrono::steady_clock::now() - stop_state.started).count();
        if (remaining <= 0) return stopped("CBC time limit reached while preparing model");
        native.setMaximumSeconds(remaining);
    }
    if (stop_state.requested()) return stopped("Stopped before CBC search");
    // The trailing space is required by the bundled CBC command parser.
    const int return_status = callCbc("-solve ", native);
    const bool interrupted = stop_state.interrupted.load(std::memory_order_relaxed);
    const double *incumbent = native.bestSolution();
    if (interrupted) {
        if (!incumbent) return stopped("CBC stopped without an integer solution");
        sol.status = SolveStatus::Feasible;
    } else if (native.isProvenOptimal()) {
        sol.status = SolveStatus::Optimal;
    } else if (native.isContinuousUnbounded()) {
        sol.status = SolveStatus::Unbounded;
    } else if (native.isProvenInfeasible()) {
        sol.status = SolveStatus::Infeasible;
    } else if (native.status() == 1 || native.status() == 5) {
        if (!incumbent) return stopped("CBC stopped without an integer solution");
        sol.status = SolveStatus::Feasible;
    } else if (return_status != 0 || native.isAbandoned()) {
        return fail(SolveStatus::Error, "CBC search failed");
    } else {
        return stopped("CBC returned no definitive solve result");
    }
    if (!sol.has_solution()) return true;
    if (!incumbent) return fail(SolveStatus::Error, "CBC returned a solution status without an assignment");
    sol.objective_value = native.getObjValue();
    if (!std::isfinite(sol.objective_value)) {
        return fail(SolveStatus::Error, "CBC returned a non-finite objective");
    }
    sol.best_bound = native.getBestPossibleObjValue();
    sol.var_values.reserve(n);
    for (int i = 0; i < n; ++i) {
        const double value = incumbent[i + 1];
        const long double rounded = std::round(static_cast<long double>(value));
        if (!std::isfinite(value) ||
            rounded < static_cast<long double>(std::numeric_limits<std::int64_t>::min()) ||
            rounded > static_cast<long double>(std::numeric_limits<std::int64_t>::max()) ||
            std::abs(static_cast<long double>(value) - rounded) > 1e-6L) {
            sol.var_values.clear();
            return fail(SolveStatus::Error, "CBC returned an invalid integer variable value");
        }
        sol.var_values.push_back(static_cast<std::int64_t>(rounded));
    }
    return true;
}
