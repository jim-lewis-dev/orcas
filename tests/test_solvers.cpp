#include "solver_api.hpp"

#include <algorithm>
#include <chrono>
#include <iostream>
#include <limits>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

namespace {
void require(bool condition, const std::string &message) {
    if (!condition) throw std::runtime_error(message);
}
struct Result {
    bool ok;
    Solution sol;
    std::string err;
};
Result solve(SolverBackend backend, const NeutralModel &model, SolveOptions opts = {}) {
    auto solver = make_solver(backend);
    require(static_cast<bool>(solver), "Backend factory failed");
    Result result;
    result.ok = solver->Solve(model, opts, result.sol, result.err);
    return result;
}
NeutralModel tiny() {
    NeutralModel model;
    model.var_domain = {Domain::Binary};
    model.var_bounds = {{0, 1}};
    model.objective = {{{0}, 3}, {{0}, 2}};
    return model;
}

void check_cooperative_stop(SolverBackend backend, int threads = 1, int variables = 260) {
    SolveOptions options;
    std::stop_source already_stopped;
    already_stopped.request_stop();
    options.stop_token = already_stopped.get_token();
    auto result = solve(backend, tiny(), options);
    require(result.ok && result.sol.status == SolveStatus::Unknown &&
            result.sol.var_values.empty() && !result.sol.best_bound,
            "An already requested stop must return unknown without inventing an incumbent");

    // This deterministic maximum-independent-set instance remains difficult
    // beyond the stop request, without relying on a solver progress callback.
    // In particular, the non-CP-SAT adapters do not support those observers.
    NeutralModel hard;
    hard.var_domain.assign(variables, Domain::Binary);
    hard.var_bounds.assign(variables, {0, 1});
    unsigned state = 9137;
    for (int i = 0; i < variables; ++i) {
        hard.objective.push_back({{i}, 1});
        for (int j = 0; j < i; ++j) {
            state = state * 1664525u + 1013904223u;
            if (state % 5 == 0)
                hard.constraints.push_back({{{{i}, 1}, {{j}, 1}}, 1, '<'});
        }
    }
    std::stop_source stop;
    options.stop_token = stop.get_token();
    options.time_limit_seconds = 10; // Bounds a regression; it must not be the stopping mechanism.
    if (backend != SolverBackend::CBC && backend != SolverBackend::GLPK) options.threads = threads;
    const auto started = std::chrono::steady_clock::now();
    std::jthread request([&] {
        std::this_thread::sleep_for(std::chrono::milliseconds(100));
        stop.request_stop();
    });
    result = solve(backend, hard, options);
    const double elapsed = std::chrono::duration<double>(std::chrono::steady_clock::now() - started).count();
    require(stop.stop_requested() && result.ok && elapsed < 5,
            "A stop during active search must finish cooperatively before the fallback time limit: " + result.err);
    require(result.sol.status == SolveStatus::Unknown || result.sol.status == SolveStatus::Feasible,
            "Interrupted search must report an unproved result");
    if (result.sol.has_solution()) {
        require(result.sol.var_values.size() == static_cast<std::size_t>(variables),
                "Stopped incumbent has incomplete values");
        long long objective = 0;
        for (const auto value : result.sol.var_values) {
            require(value == 0 || value == 1, "Stopped incumbent is not integral");
            objective += value;
        }
        for (const auto &row : hard.constraints)
            require(result.sol.var_values[row.terms[0].v.idx] + result.sol.var_values[row.terms[1].v.idx] <= 1,
                    "Stopped incumbent violates an edge constraint");
        require(result.sol.objective_value == objective,
                "Stopped incumbent objective differs from its assignment");
    } else {
        require(result.sol.var_values.empty(), "Unknown interruption must not expose candidate values");
    }
}
void check_cp_sat_integer_certificates() {
    // Maximize offset + 3x + 3y with x + y <= 1. Presolve can move the
    // offset or divide by the GCD. The source integers must survive both.
    for (const int64_t offset : {int64_t{-100}, int64_t{0}, (int64_t{1} << 53) + 2}) {
        NeutralModel model;
        model.var_domain = {Domain::Int, Domain::Binary, Domain::Binary};
        model.var_bounds = {{offset, offset}, {0, 1}, {0, 1}};
        model.objective = {{{0}, 1}, {{1}, 3}, {{2}, 3}};
        model.constraints.push_back({{{{1}, 1}, {{2}, 1}}, 1, '<'});
        SolveOptions opts;
        opts.threads = 1;
        std::vector<int64_t> bounds;
        opts.on_exact_upper = [&](int64_t bound) { bounds.push_back(bound); };
        auto result = solve(SolverBackend::CP_SAT, model, opts);
        require(result.ok && result.sol.status == SolveStatus::Optimal, "CP-SAT certificate fixture: " + result.err);
        require(!bounds.empty() && bounds.front() == offset + 6, "Missing original integer domain bound");
        for (const int64_t bound : bounds)
            require(bound >= offset + 3, "Integer certificate excluded the native optimum");
        require(std::find(bounds.begin(), bounds.end(), offset + 3) != bounds.end(),
                "CP-SAT missed the exact proof for offset " + std::to_string(offset) +
                ", last certified upper bound " + std::to_string(bounds.back()));
    }
}

void check_highs_integer_substitution() {
    // Presolve substitutes x3 = 4*z + 3 for this equation. Binary x3 then
    // gives rounded bounds 0 <= z <= -1: an empty domain, not a solution.
    NeutralModel model;
    model.var_domain.assign(4, Domain::Binary);
    model.var_bounds.assign(4, {0, 1});
    model.objective = {{{0}, 14}, {{0}, 2}, {{1}, -17}, {{1}, 0},
                       {{2}, 20}, {{2}, 1}, {{3}, 12}};
    model.constraints.push_back({{{{0}, 4}, {{1}, 0}, {{2}, -4}, {{3}, 3}}, 1, '='});
    SolveOptions options;
    options.threads = 1;
    std::stop_source unused_stop;
    options.stop_token = unused_stop.get_token();
    auto check = [&] {
        bool feasible = false;
        long long best = 0;
        // Exhaustive enumeration is independent of the presolve reductions.
        for (long long x0 = model.var_bounds[0].first; x0 <= model.var_bounds[0].second; ++x0)
            for (long long x1 = model.var_bounds[1].first; x1 <= model.var_bounds[1].second; ++x1)
                for (long long x2 = model.var_bounds[2].first; x2 <= model.var_bounds[2].second; ++x2)
                    for (long long x3 = model.var_bounds[3].first; x3 <= model.var_bounds[3].second; ++x3) {
                        if (4 * x0 - 4 * x2 + 3 * x3 != model.constraints[0].rhs) continue;
                        const long long objective = 16 * x0 - 17 * x1 + 21 * x2 + 12 * x3;
                        if (!feasible || (model.maximize ? objective > best : objective < best)) best = objective;
                        feasible = true;
                    }
        const auto result = solve(SolverBackend::HIGHS, model, options);
        require(result.ok && result.sol.status == (feasible ? SolveStatus::Optimal : SolveStatus::Infeasible),
                "HiGHS integer substitution must preserve feasibility: " + result.err);
        if (!feasible) {
            require(!result.sol.has_solution() && result.sol.var_values.empty(),
                    "An infeasible integer substitution must not expose an assignment");
            return;
        }
        require(result.sol.var_values.size() == 4, "HiGHS returned incomplete substitution values");
        const auto &x = result.sol.var_values;
        for (std::size_t i = 0; i < x.size(); ++i)
            require(x[i] >= model.var_bounds[i].first && x[i] <= model.var_bounds[i].second,
                    "HiGHS substituted values must respect the original bounds");
        require(4 * x[0] - 4 * x[2] + 3 * x[3] == model.constraints[0].rhs,
                "HiGHS substituted values must satisfy the original equation");
        require(result.sol.objective_value == best &&
                16 * x[0] - 17 * x[1] + 21 * x[2] + 12 * x[3] == best,
                "HiGHS substituted objective must match exhaustive enumeration");
    };
    check();
    model.var_domain.assign(4, Domain::Int);
    model.var_bounds = {{0, 2}, {0, 1}, {0, 2}, {1, 2}};
    model.constraints[0].rhs = 0; // x3 = 4*z also has an empty domain.
    check();
    for (const auto &bounds : std::vector<std::pair<long long, long long>>{
             {0, 1}, {1, 2}, {-2, -1}, {-3, 3}, {0, 0}, {1, 1}}) {
        model.var_bounds = {{-1, 2}, {0, 1}, {-1, 2}, bounds};
        for (int rhs = -5; rhs <= 8; ++rhs) {
            model.constraints[0].rhs = rhs;
            for (bool maximize : {false, true}) {
                model.maximize = maximize;
                check();
            }
        }
    }
}

void check_glpk_integer_objectives() {
    // Enumerating these choices proves a gain of 54. With its default native
    // objective tolerance, GLPK can accept only 50 beside a large fixed score.
    const std::vector<int> weights = {6, 17, 6, 15, 12, 6};
    const std::vector<int> gains = {18, 20, 3, 24, 5, 9};
    int best_gain = 0;
    for (unsigned mask = 0; mask < (1u << gains.size()); ++mask) {
        int weight = 0, gain = 0;
        for (std::size_t i = 0; i < gains.size(); ++i) {
            if (mask & (1u << i)) {
                weight += weights[i];
                gain += gains[i];
            }
        }
        if (weight <= 37) best_gain = std::max(best_gain, gain);
    }
    require(best_gain == 54, "Knapsack regression fixture must have exact optimum 54");
    for (bool maximize : {false, true}) {
        for (int offset : {-1000000000, 0, 1000000000}) {
            NeutralModel model;
            model.maximize = maximize;
            model.var_domain.assign(gains.size() + 1, Domain::Binary);
            model.var_bounds.assign(gains.size() + 1, {0, 1});
            model.var_bounds[0] = {1, 1};
            model.objective = {{{0}, offset}};
            LinearConstraint capacity{{}, 37, '<'};
            const int sign = maximize ? 1 : -1;
            for (std::size_t i = 0; i < gains.size(); ++i) {
                const VarId variable{static_cast<int>(i) + 1};
                model.objective.push_back({variable, sign * gains[i]});
                capacity.terms.push_back({variable, weights[i]});
            }
            model.constraints.push_back(capacity);
            const auto result = solve(SolverBackend::GLPK, model);
            require(result.ok && result.sol.status == SolveStatus::Optimal &&
                    result.sol.objective_value == offset + sign * best_gain &&
                    result.sol.best_bound == result.sol.objective_value,
                    "GLPK must prove the exact integer optimum despite a large objective offset");
            require(result.sol.var_values.size() == gains.size() + 1 &&
                    result.sol.var_values[0] == 1, "GLPK must retain the required baseline");
            long long actual_weight = 0, actual_gain = 0;
            for (std::size_t i = 0; i < gains.size(); ++i) {
                require(result.sol.var_values[i + 1] == 0 || result.sol.var_values[i + 1] == 1,
                        "GLPK must return binary knapsack choices");
                actual_weight += weights[i] * result.sol.var_values[i + 1];
                actual_gain += gains[i] * result.sol.var_values[i + 1];
            }
            require(actual_weight <= 37 && actual_gain == best_gain,
                    "GLPK's assignment must attain the independently enumerated optimum");
        }
    }
}

void check_glpk_time_limits() {
    SolveOptions opts;
    opts.time_limit_seconds = 2147483;
    auto result = solve(SolverBackend::GLPK, tiny(), opts);
    require(result.ok && result.sol.status == SolveStatus::Optimal,
            "GLPK must accept a representable native millisecond time limit");
    for (double limit : {2147484.0, static_cast<double>(std::numeric_limits<int>::max()),
                         std::numeric_limits<double>::max()}) {
        opts.time_limit_seconds = limit;
        result = solve(SolverBackend::GLPK, tiny(), opts);
        require(!result.ok && result.sol.status == SolveStatus::Error && !result.err.empty(),
                "Oversized GLPK time limits must fail safely instead of overflowing and aborting");
    }
}

void check_glpk_large_signed_terms() {
    for (int base : {0, 1000000000, 2147483570}) {
        for (int sign : {-1, 1}) {
            for (bool maximize : {false, true}) {
                NeutralModel model;
                model.maximize = maximize;
                model.var_domain = {Domain::Binary, Domain::Binary, Domain::Binary,
                                    Domain::Int, Domain::Int};
                model.var_bounds = {{0, 1}, {0, 1}, {0, 1}, {1000, 1000}, {1000, 1000}};
                model.constraints = {
                    {{{{0}, 5}, {{1}, 11}, {{2}, 6}}, 12, '<'},
                    {{{{0}, 7}, {{1}, 2}, {{2}, 6}}, 12, '<'},
                    {{{{0}, 1}, {{1}, 1}, {{2}, 1}}, 1, '='}
                };
                const std::vector<int> utilities = {
                    sign * (base + 43), sign * (base + 77), sign * (base + 69)
                };
                model.objective = {{{0}, utilities[0]}, {{1}, utilities[1]}, {{2}, utilities[2]},
                                   {{3}, 2000000000}, {{4}, -2000000000}};
                // Enumerate the eight subsets with integer arithmetic. The two
                // fixed contributions cancel, exercising large signed terms.
                long long expected = maximize ? std::numeric_limits<long long>::min()
                                              : std::numeric_limits<long long>::max();
                for (int mask = 0; mask < 8; ++mask) {
                    const int a = mask & 1, b = (mask >> 1) & 1, c = (mask >> 2) & 1;
                    if (a + b + c != 1 || 5 * a + 11 * b + 6 * c > 12 ||
                        7 * a + 2 * b + 6 * c > 12) continue;
                    const long long value = static_cast<long long>(a) * utilities[0] +
                                            static_cast<long long>(b) * utilities[1] +
                                            static_cast<long long>(c) * utilities[2];
                    if ((maximize && value > expected) || (!maximize && value < expected)) expected = value;
                }
                const auto result = solve(SolverBackend::GLPK, model);
                require(result.ok && result.sol.status == SolveStatus::Optimal &&
                        result.sol.objective_value == expected && result.sol.var_values.size() == 5,
                        "GLPK must retain exact integer improvements for both objective directions");
                long long actual = 0;
                for (const auto &term : model.objective) {
                    actual += static_cast<long long>(term.coef) * result.sol.var_values[term.v.idx];
                }
                require(actual == expected, "GLPK assignment must match the enumerated optimum");
            }
        }
    }
}

void check_glpk_native_boundaries() {
    NeutralModel model;
    auto result = solve(SolverBackend::GLPK, model);
    require(result.ok && result.sol.status == SolveStatus::Optimal &&
            result.sol.objective_value == 0 && result.sol.var_values.empty(),
            "GLPK must solve an empty model without creating native rows or columns");
    model.constraints = {{{}, 0, '='}};
    result = solve(SolverBackend::GLPK, model);
    require(result.ok && result.sol.status == SolveStatus::Optimal,
            "A satisfied constant constraint remains feasible");
    for (char sense : {'=', '<', '>'}) {
        model.constraints = {{{}, sense == '<' ? -1 : 1, sense}};
        result = solve(SolverBackend::GLPK, model);
        require(result.ok && result.sol.status == SolveStatus::Infeasible &&
                result.sol.var_values.empty(), "An impossible constant constraint is infeasible");
    }
    model = tiny();
    model.objective.clear();
    result = solve(SolverBackend::GLPK, model);
    require(result.ok && result.sol.status == SolveStatus::Optimal &&
            result.sol.objective_value == 0 && result.sol.var_values.size() == 1,
            "A zero objective still returns a feasible assignment");
    for (int fixed : {0, 1}) {
        model = tiny();
        model.var_bounds = {{fixed, fixed}};
        model.objective = {{{0}, fixed == 0 ? 5 : -5}};
        result = solve(SolverBackend::GLPK, model);
        require(result.ok && result.sol.status == SolveStatus::Optimal && result.sol.var_values.size() == 1 &&
                result.sol.var_values[0] == fixed, "Fixed binary bounds must survive native column setup");
    }
    model = tiny();
    model.var_domain = {Domain::Int};
    model.var_bounds = {{-2, -1}};
    result = solve(SolverBackend::GLPK, model);
    require(result.ok && result.sol.status == SolveStatus::Optimal && result.sol.var_values.size() == 1 &&
            result.sol.var_values[0] == -1 &&
            result.sol.objective_value == -5, "Negative integer bounds remain supported");

}

void check_backend(SolverBackend backend, const std::string &name) {
    // Configure HiGHS threads before its global scheduler is initialized.
    SolveOptions opts;
    opts.threads = 1;
    auto result = solve(backend, tiny(), opts);
    if (backend == SolverBackend::CBC || backend == SolverBackend::GLPK) {
        require(!result.ok && result.sol.status == SolveStatus::Error && !result.err.empty(),
                "Unsupported threads must fail explicitly");
    } else {
        require(result.ok && result.sol.status == SolveStatus::Optimal &&
                result.sol.applied_threads == 1, "Requested threads must be applied");
    }

    result = solve(backend, tiny());
    require(result.ok && result.sol.status == SolveStatus::Optimal && result.sol.has_solution(),
            "Tiny model should be optimal");
    require(result.sol.var_values.size() == 1 && result.sol.var_values[0] == 1 &&
            result.sol.objective_value == 5, "Duplicate objective terms must add");
    require(!result.sol.solver_version.empty(), "Solver version must be available");

    auto hinted = tiny();
    hinted.solution_hint = {{{0}, 0}};
    result = solve(backend, hinted);
    require(result.ok && result.sol.status == SolveStatus::Optimal &&
            result.sol.var_values[0] == 1, "A hint must permit a better solution");

    hinted.constraints = {{{{{0}, 1}}, 0, '='}};
    hinted.solution_hint = {{{0}, 1}};
    result = solve(backend, hinted);
    require(result.ok && result.sol.status == SolveStatus::Optimal &&
            result.sol.var_values[0] == 0, "An infeasible assignment is guidance, not a lock");

    hinted = tiny();
    hinted.var_domain.push_back(Domain::Binary);
    hinted.var_bounds.push_back({0, 1});
    hinted.constraints = {{{{{0}, 1}, {{1}, 1}}, 1, '='}};
    hinted.solution_hint = {{{1}, 1}};
    result = solve(backend, hinted);
    require(result.ok && result.sol.status == SolveStatus::Optimal &&
            result.sol.var_values[0] == 1 && result.sol.var_values[1] == 0,
            "Partial hints must preserve the original optimum");

    for (const auto &hint : std::vector<std::vector<std::pair<VarId, std::int64_t>>>{
             {{{-1}, 0}}, {{{1}, 0}}, {{{0}, 2}}, {{{0}, 0}, {{0}, 0}}}) {
        hinted = tiny();
        hinted.solution_hint = hint;
        result = solve(backend, hinted);
        require(!result.ok && result.sol.status == SolveStatus::InvalidModel && !result.err.empty(),
                "Malformed hints must fail on every backend, even without native support");
    }

    opts = SolveOptions{};
    opts.time_limit_seconds = 0.25;
    result = solve(backend, tiny(), opts);
    require(result.ok && result.sol.status == SolveStatus::Optimal,
            "A fractional time budget must be accepted");
    for (double limit : {std::numeric_limits<double>::infinity(),
                         std::numeric_limits<double>::quiet_NaN(), -0.1}) {
        opts.time_limit_seconds = limit;
        result = solve(backend, tiny(), opts);
        require(!result.ok && result.sol.status == SolveStatus::Error && !result.err.empty(),
                "Non-finite or negative time limits must be rejected");
    }

    auto model = tiny();
    model.constraints = {{{{{0}, 1}, {{0}, 1}}, 1, '<'}};
    result = solve(backend, model);
    require(result.ok && result.sol.status == SolveStatus::Optimal &&
            result.sol.var_values[0] == 0, "Duplicate constraint terms must add");

    model = tiny();
    model.constraints = {{{{{0}, 1}}, 2, '>'}};
    result = solve(backend, model);
    require(result.ok && result.sol.status == SolveStatus::Infeasible,
            "Infeasibility must be distinguished from errors");
    require(!result.sol.has_solution() && result.sol.var_values.empty(),
            "No incumbent values may be invented after an unsuccessful solve");

    model = tiny();
    model.objective = {{{2}, 1}};
    result = solve(backend, model);
    require(!result.ok && result.sol.status == SolveStatus::InvalidModel && !result.err.empty(),
            "Invalid objective references must be rejected");
    model = tiny();
    model.constraints = {{{{{2}, 1}}, 0, '='}};
    result = solve(backend, model);
    require(!result.ok && result.sol.status == SolveStatus::InvalidModel,
            "Invalid constraint references must be rejected");

    model = tiny();
    model.var_domain = {Domain::Int};
    model.var_bounds = {{3000000000LL, 3000000000LL}};
    model.objective = {{{0}, 1}};
    result = solve(backend, model);
    require(result.ok && result.sol.status == SolveStatus::Optimal &&
            result.sol.var_values[0] == 3000000000LL, "Values must survive beyond 32-bit range");

    opts = SolveOptions{};
    opts.random_seed = 0;
    result = solve(backend, tiny(), opts);
    if (backend == SolverBackend::CP_SAT) {
        require(result.ok && result.sol.status == SolveStatus::Optimal &&
                result.sol.applied_seed == 0, "An explicit zero seed must be honored");
    } else {
        require(!result.ok && result.sol.status == SolveStatus::Error && !result.err.empty(),
                "Unsupported seeds must fail explicitly");
    }
    if (backend == SolverBackend::GLPK) {
        check_glpk_integer_objectives();
        check_glpk_time_limits();
        check_glpk_large_signed_terms();
        check_glpk_native_boundaries();
    }
    if (backend == SolverBackend::CP_SAT) check_cp_sat_integer_certificates();
    if (backend == SolverBackend::HIGHS) check_highs_integer_substitution();
    check_cooperative_stop(backend);
    if (backend == SolverBackend::SCIP) {
        // Exercise a concurrent configuration while presolve is still active;
        // stopping must not rely on single-thread MIP callbacks or restarting
        // SCIPsolveConcurrent after a native timeout.
        check_cooperative_stop(backend, 2, 520);
    }
    std::cout << name << ": solver smoke tests passed\n";
}
}
int main() {
    for (const auto &[backend, name] : std::vector<std::pair<SolverBackend, std::string>>{
             {SolverBackend::CP_SAT, "cp_sat"}, {SolverBackend::CBC, "cbc"},
             {SolverBackend::HIGHS, "highs"}, {SolverBackend::GLPK, "glpk"},
             {SolverBackend::SCIP, "scip"}}) {
        try {
            check_backend(backend, name);
        } catch (const std::exception &error) {
            std::cerr << name << ": " << error.what() << '\n';
            return 1;
        }
    }
    return 0;
}
