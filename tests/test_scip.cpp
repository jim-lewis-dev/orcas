#include "solver_scip.hpp"

#include <algorithm>
#include <bit>
#include <cmath>
#include <cstdint>
#include <iostream>
#include <limits>
#include <stdexcept>
#include <string>
#include <unordered_map>
#include <vector>

namespace {
void require(bool condition, const std::string &message) {
    if (!condition) throw std::runtime_error(message);
}

long long evaluate(const NeutralModel &model, const std::vector<std::int64_t> &values) {
    long long objective = 0;
    for (const auto &term : model.objective) objective += term.coef * values[term.v.idx];
    return objective;
}

bool feasible(const NeutralModel &model, const std::vector<std::int64_t> &values) {
    if (values.size() != model.var_bounds.size()) return false;
    for (std::size_t i = 0; i < values.size(); ++i)
        if (values[i] < model.var_bounds[i].first || values[i] > model.var_bounds[i].second)
            return false;
    for (const auto &row : model.constraints) {
        long long value = 0;
        for (const auto &term : row.terms) value += term.coef * values[term.v.idx];
        if (row.sense == '=' && value != row.rhs) return false;
        if (row.sense == '<' && value > row.rhs) return false;
        if (row.sense == '>' && value < row.rhs) return false;
    }
    return true;
}

Solution solve(const NeutralModel &model, int threads, double seconds = 0) {
    SolveOptions options;
    options.threads = threads;
    options.time_limit_seconds = seconds;
    // A usable token that nobody requests must not change natural completion.
    std::stop_source stop;
    options.stop_token = stop.get_token();
    ScipBackend backend;
    Solution result;
    std::string error;
    require(backend.Solve(model, options, result, error), "SCIP failed: " + error);
    if (result.has_solution()) {
        require(feasible(model, result.var_values), "SCIP returned an infeasible assignment");
        require(result.objective_value == evaluate(model, result.var_values),
                "SCIP objective sign or value differs from the assignment");
        require(result.best_bound && std::isfinite(*result.best_bound), "SCIP bound is missing");
        require(model.maximize ? *result.best_bound >= result.objective_value - 1e-6
                               : *result.best_bound <= result.objective_value + 1e-6,
                "SCIP bound is on the wrong side of its incumbent");
    }
    return result;
}

NeutralModel independent_set(int n, std::vector<std::uint64_t> *edges = nullptr) {
    NeutralModel model;
    model.var_domain.assign(n, Domain::Binary);
    model.var_bounds.assign(n, {0, 1});
    if (edges) edges->assign(n, 0);
    unsigned state = 9137;
    for (int i = 0; i < n; ++i) {
        model.objective.push_back({{i}, 1});
        for (int j = 0; j < i; ++j) {
            state = state * 1664525u + 1013904223u;
            if (state % 5 == 0) {
                model.constraints.push_back({{{{i}, 1}, {{j}, 1}}, 1, '<'});
                if (edges) {
                    (*edges)[i] |= std::uint64_t{1} << j;
                    (*edges)[j] |= std::uint64_t{1} << i;
                }
            }
        }
    }
    return model;
}

int enumerate_independent_sets(std::uint64_t remaining, const std::vector<std::uint64_t> &edges,
                              std::unordered_map<std::uint64_t, int> &known) {
    if (!remaining) return 0;
    if (const auto found = known.find(remaining); found != known.end()) return found->second;
    int vertex = 0, degree = -1;
    for (auto candidates = remaining; candidates; candidates &= candidates - 1) {
        const int i = std::countr_zero(candidates);
        const int next_degree = std::popcount(edges[i] & remaining);
        if (next_degree > degree) vertex = i, degree = next_degree;
    }
    const auto without = remaining & ~(std::uint64_t{1} << vertex);
    const int result = std::max(enumerate_independent_sets(without, edges, known),
                               1 + enumerate_independent_sets(without & ~edges[vertex], edges, known));
    known.emplace(remaining, result);
    return result;
}

void check_concurrent_completion() {
    // SCIP 9.2.2's native concurrent maximization path could stop at its first
    // synchronization with an open gap, no limit hit and no requested stop.
    // Independent branch enumeration establishes the answer without a solver.
    std::vector<std::uint64_t> edges;
    auto model = independent_set(60, &edges);
    std::unordered_map<std::uint64_t, int> known;
    const int optimum = enumerate_independent_sets((std::uint64_t{1} << 60) - 1, edges, known);
    require(optimum == 17, "Independent-set fixture changed");
    for (int threads : {0, 1, 2}) {
        for (bool maximize : {true, false}) {
            model.maximize = maximize;
            for (auto &term : model.objective) term.coef = maximize ? 1 : -1;
            model.solution_hint.clear();
            // A valid all-zero incumbent must not become an objective cutoff.
            for (int i = 0; i < 60; ++i) model.solution_hint.push_back({{i}, 0});
            const auto result = solve(model, threads);
            const int expected = maximize ? optimum : -optimum;
            require(result.status == SolveStatus::Optimal && result.objective_value == expected &&
                    result.best_bound && std::abs(*result.best_bound - expected) < 1e-6,
                    "Concurrent SCIP must complete naturally with the independently proved objective");
        }
    }
}

void check_signed_objectives() {
    for (unsigned seed : {41u, 9137u, 48101u}) {
        auto model = independent_set(14);
        model.objective.clear();
        unsigned state = seed;
        for (int i = 0; i < 14; ++i) {
            state = state * 1664525u + 1013904223u;
            const int weight = static_cast<int>(state % 23) - 11;
            // Repeated terms also exercise aggregation under the sign change.
            model.objective.push_back({{i}, weight - 3});
            model.objective.push_back({{i}, 3});
        }
        for (bool maximize : {false, true}) {
            model.maximize = maximize;
            long long optimum = maximize ? std::numeric_limits<long long>::min()
                                         : std::numeric_limits<long long>::max();
            for (unsigned mask = 0; mask < (1u << 14); ++mask) {
                std::vector<std::int64_t> values(14);
                for (int i = 0; i < 14; ++i) values[i] = (mask >> i) & 1;
                if (!feasible(model, values)) continue;
                const auto objective = evaluate(model, values);
                optimum = maximize ? std::max(optimum, objective) : std::min(optimum, objective);
            }
            for (int threads : {0, 1, 2}) {
                const auto result = solve(model, threads);
                require(result.status == SolveStatus::Optimal && result.objective_value == optimum &&
                        result.best_bound && std::abs(*result.best_bound - optimum) < 1e-6,
                        "Signed SCIP objective differs from exhaustive enumeration");
            }
        }
    }
}

void check_no_solution() {
    NeutralModel model;
    model.var_domain = {Domain::Binary};
    model.var_bounds = {{0, 1}};
    model.constraints = {{{{{0}, 2}}, 1, '='}};
    for (bool maximize : {false, true}) {
        model.maximize = maximize;
        model.objective = {{{0}, maximize ? 7 : -7}};
        const auto result = solve(model, 2);
        require(result.status == SolveStatus::Infeasible && result.var_values.empty() && !result.best_bound,
                "An infeasible SCIP solve must not invent an incumbent or bound");
    }
}
}

int main() {
    try {
        check_concurrent_completion();
        check_signed_objectives();
        check_no_solution();
        std::cout << "SCIP concurrent objective regression checks passed\n";
        return 0;
    } catch (const std::exception &error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
