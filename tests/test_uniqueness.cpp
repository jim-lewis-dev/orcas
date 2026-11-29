#include "schedule_uniqueness.hpp"

#include <climits>
#include <iostream>
#include <stdexcept>
#include <string>
#include <vector>

namespace {
using schedule_uniqueness::Outcome;
void require(bool condition, const std::string &message) {
    if (!condition) throw std::runtime_error(message);
}

struct Result { bool okay; Solution solution; std::string error; };
Result solve(SolverBackend backend, const NeutralModel &model) {
    auto solver = make_solver(backend);
    require(static_cast<bool>(solver), "backend must exist");
    SolveOptions options;
    options.time_limit_seconds = 1.0;
    if (backend != SolverBackend::CBC && backend != SolverBackend::GLPK) options.threads = 1;
    Result result;
    result.okay = solver->Solve(model, options, result.solution, result.error);
    return result;
}

NeutralModel two_starts() {
    NeutralModel model;
    model.T = 1;
    model.E = 1;
    model.maps.evt_ids = {7};
    model.maps.x_vars = {{{0}, {1}}};
    model.var_domain = {Domain::Binary, Domain::Binary};
    model.var_bounds = {{0, 1}, {0, 1}};
    model.constraints = {{{{{0}, 1}, {{1}, 1}}, 1, '='}};
    model.objective = {{{0}, 5}, {{1}, 5}};
    return model;
}

Outcome check(SolverBackend backend, NeutralModel model, std::int64_t objective) {
    const auto primary = solve(backend, model);
    require(primary.okay && primary.solution.status == SolveStatus::Optimal,
            "tiny primary problem must be proven optimal");
    model.solution_hint = {{{0}, primary.solution.var_values.at(0)}};
    NeutralModel second;
    std::string error;
    require(schedule_uniqueness::build_unique_check(model, primary.solution, objective, second, error), error);
    require(second.solution_hint.empty(), "excluded primary hint must be cleared");
    const auto result = solve(backend, second);
    error = result.error;
    const auto outcome = schedule_uniqueness::classify_unique_check(second, result.okay, result.solution, error);
    require(outcome != Outcome::Error, "uniqueness check failed: " + error);
    return outcome;
}

void require_unique(Outcome outcome) {
    require(outcome == Outcome::Unique, "unique projection needs an infeasibility proof");
}

void backend_tests(SolverBackend backend) {
    // These are the two final-boundary slots of one instantaneous public event.
    auto model = two_starts();
    {
        const auto primary = solve(backend, model);
        require(primary.okay && primary.solution.status == SolveStatus::Optimal,
                "stopped uniqueness fixture must have a proven primary optimum");
        NeutralModel second;
        std::string error;
        require(schedule_uniqueness::build_unique_check(model, primary.solution, 5, second, error), error);
        std::stop_source stopped;
        stopped.request_stop();
        SolveOptions options;
        options.stop_token = stopped.get_token();
        Solution alternative;
        const bool solved = make_solver(backend)->Solve(second, options, alternative, error);
        require(schedule_uniqueness::classify_unique_check(second, solved, alternative, error) == Outcome::Undetermined,
                "Stopped uniqueness search must remain undetermined for every backend");
        require(primary.solution.status == SolveStatus::Optimal && primary.solution.objective_value == 5,
                "Interrupted analysis must retain the primary optimum");
    }
    require(check(backend, model, 5) == Outcome::Multiple,
            "different equal-value start times must be recognized");
    model.maximize = false;
    require(check(backend, model, 5) == Outcome::Multiple,
            "the equality check must also handle minimization");

    model = two_starts();
    model.constraints.push_back({{{{0}, 1}}, 1, '='}); // An explicit committed start.
    require_unique(check(backend, model, 5));

    model = two_starts();
    model.var_domain.push_back(Domain::Int);
    model.var_bounds.push_back({0, 3}); // Free auxiliary has four possible values.
    model.constraints.push_back({{{{0}, 1}}, 1, '='});
    require_unique(check(backend, model, 5));

    model = two_starts();
    model.constraints = {{{{{0}, 1}}, 1, '='}};
    model.objective = {{{0}, 5}}; // An additional unrewarded start still changes the plan.
    require(check(backend, model, 5) == Outcome::Multiple,
            "unrewarded extra public starts count as alternate schedules");

    // No events, but a free non-public variable: the public schedule is empty.
    model = NeutralModel{};
    model.T = 1;
    model.var_domain = {Domain::Int};
    model.var_bounds = {{0, 3}};
    require_unique(check(backend, model, 0));

    // Pruned starts are constant zeros and must not turn an auxiliary into a start.
    model.E = 1;
    model.maps.evt_ids = {99};
    model.maps.x_vars = {{{-1}, {-1}}};
    require_unique(check(backend, model, 0));
}

void validation_tests() {
    auto model = two_starts();
    Solution primary;
    primary.status = SolveStatus::Optimal;
    primary.var_values = {1, 0};
    primary.objective_value = 5;
    NeutralModel second;
    std::string error;
    require(schedule_uniqueness::build_unique_check(model, primary, 5, second, error), error);
    require(second.constraints.size() == model.constraints.size() + 2,
            "check adds an objective equality and schedule exclusion");
    const auto &exclusion = second.constraints.back();
    require(exclusion.sense == '>' && exclusion.rhs == 0 && exclusion.terms.size() == 2 &&
            exclusion.terms[0].coef == -1 && exclusion.terms[1].coef == 1,
            "no-good must require at least one public binary decision to change");

    Solution alternative;
    alternative.status = SolveStatus::Feasible;
    alternative.var_values = {0, 1};
    require(schedule_uniqueness::classify_unique_check(second, true, alternative, error) == Outcome::Multiple,
            "a valid witness does not need a second optimality proof");
    alternative.var_values = primary.var_values;
    require(schedule_uniqueness::classify_unique_check(second, true, alternative, error) == Outcome::Error,
            "the excluded original schedule cannot be reported as an alternative");
    alternative.var_values = {0, 0};
    require(schedule_uniqueness::classify_unique_check(second, true, alternative, error) == Outcome::Error,
            "an invalid lower-score witness must be rejected");
    alternative.status = SolveStatus::Unknown;
    error = "time limit";
    require(schedule_uniqueness::classify_unique_check(second, true, alternative, error) == Outcome::Undetermined,
            "unfinished search cannot establish uniqueness");
    alternative.status = SolveStatus::Unbounded;
    require(schedule_uniqueness::classify_unique_check(second, true, alternative, error) == Outcome::Error,
            "unbounded status contradicts the fixed-objective check");
    alternative.status = SolveStatus::Infeasible;
    require(schedule_uniqueness::classify_unique_check(second, true, alternative, error) == Outcome::Unique,
            "proven infeasibility establishes uniqueness");
    error = "native failure";
    require(schedule_uniqueness::classify_unique_check(second, false, alternative, error) == Outcome::Error &&
            error == "native failure", "backend failure must retain its diagnostic");

    for (auto status : {SolveStatus::Feasible, SolveStatus::Infeasible, SolveStatus::Unknown}) {
        primary.status = status;
        second.T = 123;
        require(!schedule_uniqueness::build_unique_check(model, primary, 5, second, error) && second.T == 123,
                "primary needs optimality proof and failure must not mutate the output");
    }
    primary.status = SolveStatus::Optimal;
    require(!schedule_uniqueness::build_unique_check(model, primary, 4, second, error),
            "recomputed objective must match the requested score");
    primary.var_values = {1, 1};
    require(!schedule_uniqueness::build_unique_check(model, primary, 10, second, error),
            "a primary assignment violating constraints must be rejected");
    primary.var_values = {1, 0};
    for (int invalid : {-2, 2}) {
        auto broken = model;
        broken.maps.x_vars[0][0].idx = invalid;
        require(!schedule_uniqueness::build_unique_check(broken, primary, 5, second, error),
                "invalid public references must fail");
    }
    auto broken = model;
    broken.maps.evt_ids.clear();
    require(!schedule_uniqueness::build_unique_check(broken, primary, 5, second, error),
            "missing public mappings must not prove a false empty-schedule uniqueness");

    // Integer products exceed int64 individually, but cancel exactly.
    model.var_domain.push_back(Domain::Int);
    model.var_bounds.push_back({5000000000LL, 5000000000LL});
    model.objective.push_back({{2}, INT_MAX});
    model.objective.push_back({{2}, -INT_MAX});
    model.constraints.push_back({{{{2}, INT_MAX}, {{2}, -INT_MAX}}, 0, '='});
    primary.var_values.push_back(5000000000LL);
    require(schedule_uniqueness::build_unique_check(model, primary, 5, second, error),
            "integer verification must not overflow before cancellation");
    model.objective.pop_back();
    require(!schedule_uniqueness::build_unique_check(model, primary, 5, second, error),
            "an objective outside int64 must be rejected");
}
} // namespace

int main() {
    try {
        validation_tests();
        for (const auto backend : {SolverBackend::CP_SAT, SolverBackend::CBC, SolverBackend::HIGHS,
                                   SolverBackend::GLPK, SolverBackend::SCIP}) {
            backend_tests(backend);
        }
        std::cout << "Schedule uniqueness tests passed for all five adapters\n";
    } catch (const std::exception &error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
    return 0;
}
