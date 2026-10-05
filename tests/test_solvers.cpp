#include "solver_api.hpp"

#include <iostream>
#include <limits>
#include <stdexcept>
#include <string>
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
    // The pinned OR-Tools 9.14 GLPK wrapper reports this infeasible MIP as ABNORMAL.
    // Preserve that error; it cannot be used as an infeasibility proof.
    if (backend == SolverBackend::GLPK && result.sol.status == SolveStatus::Error) {
        require(!result.ok && !result.err.empty(), "GLPK abnormal result needs a diagnostic");
    } else {
        require(result.ok && result.sol.status == SolveStatus::Infeasible,
                "Infeasibility must be distinguished from errors");
    }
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
