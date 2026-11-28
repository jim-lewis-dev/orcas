#include <algorithm>
#include <chrono>
#include <cmath>
#include <limits>
#include <map>
#include <memory>
#include <string>
#include <vector>

#include "solver_glpk.hpp"
#include "glpk.h"

namespace {
struct terminal_output_guard {
    int previous;
    explicit terminal_output_guard(bool enabled)
        : previous(glp_term_out(enabled ? GLP_ON : GLP_OFF)) {}
    ~terminal_output_guard() { glp_term_out(previous); }
};
}

bool GlpkBackend::Solve(const NeutralModel &model, const SolveOptions &opts,
                  Solution &sol, std::string &err)
{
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
        return fail(SolveStatus::Error, "GLPK adapter does not support an explicit random seed");
    }
    if (opts.threads > 0) {
        return fail(SolveStatus::Error, "GLPK adapter does not support an explicit thread count");
    }
    if (model.var_domain.size() != model.var_bounds.size() ||
        model.var_domain.size() > static_cast<std::size_t>(std::numeric_limits<int>::max()) ||
        model.constraints.size() > static_cast<std::size_t>(std::numeric_limits<int>::max())) {
        return fail(SolveStatus::InvalidModel, "NeutralModel malformed: invalid variable or constraint arrays");
    }
    if (!validate_solution_hint(model, err)) return fail(SolveStatus::InvalidModel, err);
    // Hints are validated above, but this adapter does not install a native hint.

    int time_limit_ms = std::numeric_limits<int>::max();
    if (opts.time_limit_seconds > 0) {
        if (opts.time_limit_seconds > std::numeric_limits<int>::max() / 1000.0) {
            return fail(SolveStatus::Error, "Time limit is too large for GLPK's millisecond limit");
        }
        const long double milliseconds = std::ceil(static_cast<long double>(opts.time_limit_seconds) * 1000);
        time_limit_ms = static_cast<int>(std::min(milliseconds,
            static_cast<long double>(std::numeric_limits<int>::max())));
    }
    const auto started = std::chrono::steady_clock::now();
    auto remaining_ms = [&]() {
        if (opts.time_limit_seconds == 0) return std::numeric_limits<int>::max();
        const auto elapsed = std::chrono::duration<double, std::milli>(
            std::chrono::steady_clock::now() - started).count();
        return static_cast<int>(std::max(0.0, std::ceil(time_limit_ms - elapsed)));
    };
    auto timed_out = [&]() {
        sol.status = SolveStatus::Unknown;
        err = "GLPK time limit reached without an integer solution";
        return true;
    };

    terminal_output_guard output(opts.log_to_stdout);
    std::unique_ptr<glp_prob, decltype(&glp_delete_prob)> problem(glp_create_prob(), &glp_delete_prob);
    if (!problem) return fail(SolveStatus::Error, "GLPK failed to create a problem");
    auto *native = problem.get();
    sol.solver_version = "GLPK " + std::string(glp_version());
    glp_set_obj_dir(native, model.maximize ? GLP_MAX : GLP_MIN);

    const int n = static_cast<int>(model.var_domain.size());
    const int rows = static_cast<int>(model.constraints.size());
    if (n > 0) glp_add_cols(native, n);
    if (rows > 0) glp_add_rows(native, rows);
    constexpr long long exact_integer_limit = 9007199254740992LL;
    auto exact_integer = [&](long long value) {
        return value >= -exact_integer_limit && value <= exact_integer_limit;
    };
    for (int i = 0; i < n; ++i) {
        auto [lower, upper] = model.var_bounds[i];
        if (model.var_domain[i] == Domain::Binary) {
            lower = std::max(0LL, lower);
            upper = std::min(1LL, upper);
        } else if (model.var_domain[i] != Domain::Int) {
            return fail(SolveStatus::InvalidModel, "NeutralModel contains an unknown domain");
        }
        if (lower > upper || !exact_integer(lower) || !exact_integer(upper)) {
            return fail(SolveStatus::InvalidModel, "Invalid bounds or integers outside the MIP exact range");
        }
        glp_set_col_kind(native, i + 1, GLP_IV);
        glp_set_col_bnds(native, i + 1, lower == upper ? GLP_FX : GLP_DB,
                         static_cast<double>(lower), static_cast<double>(upper));
    }

    // GLPK requires distinct column indices in each sparse row.
    std::map<int, long long> coefficients;
    auto collect_terms = [&](const std::vector<LinearTerm> &terms) {
        coefficients.clear();
        for (const auto &term : terms) {
            if (term.v.idx < 0 || term.v.idx >= n) {
                return fail(SolveStatus::InvalidModel, "Expression references an invalid VarId");
            }
            auto &coefficient = coefficients[term.v.idx + 1];
            coefficient += term.coef;
            if (!exact_integer(coefficient)) {
                return fail(SolveStatus::InvalidModel, "Combined coefficient is outside the MIP exact range");
            }
        }
        return true;
    };
    std::vector<int> indices;
    std::vector<double> values;
    for (int row = 0; row < rows; ++row) {
        const auto &constraint = model.constraints[row];
        if (!exact_integer(constraint.rhs)) {
            return fail(SolveStatus::InvalidModel, "Constraint rhs is outside the MIP exact integer range");
        }
        int type;
        if (constraint.sense == '=') type = GLP_FX;
        else if (constraint.sense == '<') type = GLP_UP;
        else if (constraint.sense == '>') type = GLP_LO;
        else return fail(SolveStatus::InvalidModel, "Unknown constraint sense");
        const double rhs = static_cast<double>(constraint.rhs);
        glp_set_row_bnds(native, row + 1, type, rhs, rhs);
        if (!collect_terms(constraint.terms)) return false;
        indices.assign(1, 0);
        values.assign(1, 0.0);
        for (const auto &[column, coefficient] : coefficients) {
            if (coefficient == 0) continue;
            indices.push_back(column);
            values.push_back(static_cast<double>(coefficient));
        }
        glp_set_mat_row(native, row + 1, static_cast<int>(indices.size() - 1),
                        indices.data(), values.data());
    }
    if (!collect_terms(model.objective)) return false;
    for (const auto &[column, coefficient] : coefficients) {
        glp_set_obj_coef(native, column, static_cast<double>(coefficient));
    }

    // Solve the root LP explicitly so it and the integer search share one budget.
    glp_scale_prob(native, GLP_SF_AUTO);
    glp_smcp lp_parameters;
    glp_init_smcp(&lp_parameters);
    lp_parameters.msg_lev = opts.log_to_stdout ? GLP_MSG_ALL : GLP_MSG_OFF;
    lp_parameters.presolve = GLP_ON;
    lp_parameters.tm_lim = remaining_ms();
    if (lp_parameters.tm_lim == 0) return timed_out();
    const int lp_result = glp_simplex(native, &lp_parameters);
    if (lp_result == GLP_ETMLIM) return timed_out();
    if (lp_result == GLP_ENOPFS || (lp_result == 0 && glp_get_status(native) == GLP_NOFEAS)) {
        sol.status = SolveStatus::Infeasible;
        return true;
    }
    if (lp_result != 0 || glp_get_status(native) != GLP_OPT) {
        return fail(SolveStatus::Error, "GLPK root LP failed (code " + std::to_string(lp_result) +
                    ", status " + std::to_string(glp_get_status(native)) + ")");
    }

    glp_iocp mip_parameters;
    glp_init_iocp(&mip_parameters);
    mip_parameters.msg_lev = lp_parameters.msg_lev;
    // The default relative objective allowance can discard a better integer
    // utility. Keep this allowance below 0.1 throughout signed 64-bit totals.
    mip_parameters.tol_obj = 1e-20;
    mip_parameters.mip_gap = 0.0;
    mip_parameters.tm_lim = remaining_ms();
    if (mip_parameters.tm_lim == 0) return timed_out();
    const int mip_result = glp_intopt(native, &mip_parameters);
    const int status = glp_mip_status(native);
    if (mip_result == 0 && status == GLP_OPT) sol.status = SolveStatus::Optimal;
    else if (mip_result == 0 && status == GLP_NOFEAS) sol.status = SolveStatus::Infeasible;
    else if (mip_result == GLP_ETMLIM || mip_result == GLP_ESTOP || mip_result == GLP_EMIPGAP) {
        if (status == GLP_FEAS) sol.status = SolveStatus::Feasible;
        else if (status == GLP_UNDEF) {
            if (mip_result == GLP_ETMLIM) return timed_out();
            sol.status = SolveStatus::Unknown;
            err = "GLPK search interrupted without an integer solution";
            return true;
        }
        else return fail(SolveStatus::Error, "GLPK returned an inconsistent interrupted result");
    } else {
        return fail(SolveStatus::Error, "GLPK integer search failed (code " + std::to_string(mip_result) +
                    ", status " + std::to_string(status) + ")");
    }
    if (!sol.has_solution()) return true;

    sol.objective_value = glp_mip_obj_val(native);
    if (!std::isfinite(sol.objective_value)) {
        return fail(SolveStatus::Error, "GLPK returned a non-finite objective");
    }
    if (sol.status == SolveStatus::Optimal) sol.best_bound = sol.objective_value;
    sol.var_values.reserve(n);
    for (int i = 0; i < n; ++i) {
        const double value = glp_mip_col_val(native, i + 1);
        const long double rounded = std::round(static_cast<long double>(value));
        if (!std::isfinite(value) ||
            rounded < static_cast<long double>(std::numeric_limits<std::int64_t>::min()) ||
            rounded > static_cast<long double>(std::numeric_limits<std::int64_t>::max()) ||
            std::abs(static_cast<long double>(value) - rounded) > 1e-6L) {
            sol.var_values.clear();
            return fail(SolveStatus::Error, "GLPK returned an invalid integer variable value");
        }
        sol.var_values.push_back(static_cast<std::int64_t>(rounded));
    }
    return true;
}
