#include "solver_api.hpp"
#include "cp_sat_live.hpp"
#include "ortools/sat/cp_model_solver.h"
#include "ortools/sat/util.h"
#include "absl/random/distributions.h"
#include <atomic>
#include <chrono>

#include <iostream>
#include <optional>
#include <stdexcept>
#include <string>
#include <vector>
#include <thread>

namespace {
std::uint64_t total_imports = 0;
void require(bool condition, const std::string& message) {
    if (!condition) throw std::runtime_error(message);
}

bool feasible(const NeutralModel& model, const std::vector<std::int64_t>& values) {
    for (const auto& constraint : model.constraints) {
        long long sum = 0;
        for (const auto& term : constraint.terms) sum += term.coef * values[term.v.idx];
        if ((constraint.sense == '<' && sum > constraint.rhs) ||
            (constraint.sense == '>' && sum < constraint.rhs) ||
            (constraint.sense == '=' && sum != constraint.rhs)) return false;
    }
    return true;
}

std::pair<long long, std::vector<std::int64_t>> enumerate(const NeutralModel& model) {
    std::optional<long long> best;
    std::vector<std::int64_t> answer;
    for (int mask = 0; mask < (1 << model.var_domain.size()); ++mask) {
        std::vector<std::int64_t> values(model.var_domain.size());
        bool valid = true;
        for (std::size_t i = 0; i < values.size(); ++i) {
            values[i] = (mask >> i) & 1;
            valid &= values[i] >= model.var_bounds[i].first && values[i] <= model.var_bounds[i].second;
        }
        if (!valid || !feasible(model, values)) continue;
        long long objective = 0;
        for (const auto& term : model.objective) objective += term.coef * values[term.v.idx];
        if (!best || (model.maximize ? objective > *best : objective < *best)) {
            best = objective;
            answer = values;
        }
    }
    require(best.has_value(), "Test model must be feasible");
    return {*best, answer};
}

void check_model(NeutralModel model, bool invalid = false) {
    const auto [best, values] = enumerate(model);
    SharedSearchUpdate update;
    update.revision = 1;
    update.objective = best;
    update.values = values;
    if (model.maximize) update.upper_bound = static_cast<double>(best);
    if (invalid) update.values[0] = 100;
    bool delivered = false;
    SharedSearchStats stats;
    SolveOptions options;
    options.threads = 2;
    options.time_limit_seconds = 5;
    if (model.maximize) {
        options.common_presolve_seed = 2;
        options.random_seed = 104731;
    }
    options.poll_shared = [&]() -> std::optional<SharedSearchUpdate> {
        if (delivered) return std::nullopt;
        delivered = true;
        return update;
    };
    options.on_shared_stats = [&](const SharedSearchStats& current) { stats = current; };
    Solution solution;
    std::string error;
    auto solver = make_solver(SolverBackend::CP_SAT);
    require(solver->Solve(model, options, solution, error), "Native shared solve failed: " + error);
    require(delivered, "Expected native exchange to be attached after presolve");
    require(solution.status == SolveStatus::Optimal && solution.objective_value == best,
            "Native shared objective/proof differs from exhaustive enumeration: " + error);
    require(feasible(model, solution.var_values), "Native shared answer violates original constraints");
    require(stats.received_updates == 1, "Native update was not measured");
    total_imports += stats.imported_solutions + stats.imported_bounds + stats.imported_cutoffs;
    if (invalid) require(stats.rejected_updates == 1 && stats.imported_solutions == 0 && stats.imported_cutoffs == 0,
                         "Invalid assignment entered native search");
    else require(stats.rejected_updates == 0, "Valid original assignment was rejected");
}

void check_cutoff_fallback() {
    using namespace operations_research::sat;
    CpModelProto original;
    for (int i = 0; i < 2; ++i) {
        auto* variable = original.add_variables();
        variable->add_domain(0);
        variable->add_domain(1);
        original.mutable_objective()->add_vars(i);
        original.mutable_objective()->add_coeffs(-100);
    }
    original.mutable_objective()->set_scaling_factor(-1);
    original.mutable_objective()->add_domain(-100);
    original.mutable_objective()->add_domain(0);
    auto* row = original.add_constraints()->mutable_linear();
    row->add_vars(0);
    row->add_vars(1);
    row->add_coeffs(1);
    row->add_coeffs(1);
    row->add_domain(0);
    row->add_domain(1);
    CpModelProto presolved = original;
    // Equivalent optimal search with one symmetry representative removed.
    presolved.mutable_variables(0)->set_domain(1, 0);
    Model model;
    model.Add(NewSatParameters(SatParameters()));
    auto* response = model.GetOrCreate<SharedResponseManager>();
    response->InitializeObjective(presolved);
    response->NewSolution(std::vector<std::int64_t>{0, 0}, "local_worse");
    const std::vector<int> mapping = {0, 1};
    SolveOptions invalid_options;
    bool invalid_sent = false;
    invalid_options.poll_shared = [&]() -> std::optional<SharedSearchUpdate> {
        if (invalid_sent) return std::nullopt;
        invalid_sent = true;
        SharedSearchUpdate update;
        update.revision = 1;
        update.upper_bound = -1;
        return update;
    };
    auto invalid_state = std::make_shared<orcas_cp_sat::ExchangeState>();
    invalid_state->options = &invalid_options;
    model.GetOrCreate<orcas_cp_sat::ExchangeConfig>()->state = invalid_state;
    auto invalid_exchange = orcas_cp_sat::start_live_exchange(original, presolved, mapping, response, &model);
    invalid_exchange.reset();
    require(invalid_state->stats.rejected_updates == 1 && invalid_state->stats.imported_bounds == 0 &&
            response->GetResponse().status() == CpSolverStatus::FEASIBLE,
            "An imported proof bound must not contradict a native feasible solution");
    SolveOptions options;
    bool sent = false;
    std::vector<Solution> reported;
    options.on_solution = [&](Solution candidate) { reported.push_back(std::move(candidate)); };
    options.poll_shared = [&]() -> std::optional<SharedSearchUpdate> {
        if (sent) return std::nullopt;
        sent = true;
        SharedSearchUpdate update;
        update.revision = 1;
        update.objective = 100;
        update.values = {1, 0};
        return update;
    };
    auto state = std::make_shared<orcas_cp_sat::ExchangeState>();
    state->options = &options;
    model.GetOrCreate<orcas_cp_sat::ExchangeConfig>()->state = state;
    auto exchange = orcas_cp_sat::start_live_exchange(original, presolved, mapping, response, &model);
    require(reported.size() == 1 && reported.front().objective_value == 100 &&
            reported.front().var_values == std::vector<std::int64_t>({1, 0}),
            "Cutoff-only incumbent must be published while the native exchange is still alive");
    require(reported.front().solver_version == cp_sat_solver_version() &&
            reported.front().status == SolveStatus::Feasible,
            "Imported incumbent publication must preserve solver metadata without claiming proof");
    exchange.reset();
    require(state->cutoff_applied && state->stats.imported_cutoffs == 1 &&
            state->stats.imported_solutions == 0, "Expected exact cutoff fallback for an unmappable candidate");
    require(state->external_best && state->external_best->objective_value == 100,
            "Cutoff fallback lost the original feasible candidate");
    require(response->GetResponse().status() == CpSolverStatus::OPTIMAL,
            "Cutoff must close only the improving search; adapter retains external optimal candidate");
}

std::pair<std::uint64_t, std::uint64_t> phase_draws(int search_seed) {
    using namespace operations_research::sat;
    Model model;
    SatParameters parameters;
    parameters.set_random_seed(search_seed);
    model.Add(NewSatParameters(parameters));
    SolveOptions opts;
    opts.random_seed = search_seed;
    opts.common_presolve_seed = 2;
    auto state = std::make_shared<orcas_cp_sat::ExchangeState>();
    state->options = &opts;
    model.GetOrCreate<orcas_cp_sat::ExchangeConfig>()->state = state;
    auto* generator = model.GetOrCreate<ModelRandomGenerator>();
    orcas_cp_sat::set_phase_seed(&model, true);
    const auto presolve = absl::Uniform<std::uint64_t>(*generator);
    orcas_cp_sat::set_phase_seed(&model, false);
    const auto search = absl::Uniform<std::uint64_t>(*generator);
    return {presolve, search};
}

void check_phase_seeds() {
    const auto a = phase_draws(2);
    const auto b = phase_draws(104731);
    require(a.first == b.first && a.second != b.second && a.first == a.second,
            "Participants need matching presolve RNGs and distinct search RNGs");

    NeutralModel model;
    model.var_domain = {Domain::Binary, Domain::Binary};
    model.var_bounds = {{0, 1}, {0, 1}};
    model.constraints.push_back({{{{0}, 1}, {{1}, 1}}, 1, '<'});
    model.objective = {{{0}, 3}, {{1}, 5}};
    model.maximize = true;
    SolveOptions opts;
    opts.common_presolve_seed = 2;
    opts.random_seed = 104731;
    opts.threads = 2;
    Solution solution;
    std::string error;
    auto solver = make_solver(SolverBackend::CP_SAT);
    require(solver->Solve(model, opts, solution, error) && solution.status == SolveStatus::Optimal &&
            solution.objective_value == 5 && solution.applied_seed == 104731,
            "Staged solo path must preserve optimality and report its search seed");
}

void check_native_witness(bool matching_coordinates, bool enable_schedule, bool corrupt, bool upgrade = false) {
    using namespace operations_research::sat;
    CpModelProto original;
    auto* x = original.add_variables();
    x->add_domain(0);
    x->add_domain(1);
    original.mutable_objective()->set_scaling_factor(-1);
    original.mutable_objective()->add_vars(0);
    original.mutable_objective()->add_coeffs(-1);
    original.mutable_objective()->add_domain(-1);
    original.mutable_objective()->add_domain(0);

    // Presolve here introduces a nonconstant auxiliary with no original slot.
    CpModelProto native = original;
    *native.add_variables() = original.variables(0);
    auto* row = native.add_constraints()->mutable_linear();
    row->add_vars(0);
    row->add_coeffs(1);
    row->add_vars(1);
    row->add_coeffs(-1);
    row->add_domain(0);
    row->add_domain(0);
    const std::vector<int> mapping = {0, 1};
    Model model;
    model.Add(NewSatParameters(SatParameters()));
    auto* response = model.GetOrCreate<SharedResponseManager>();
    response->InitializeObjective(native);
    SolveOptions options;
    options.import_schedule = enable_schedule;
    auto state = std::make_shared<orcas_cp_sat::ExchangeState>();
    state->options = &options;
    model.GetOrCreate<orcas_cp_sat::ExchangeConfig>()->state = state;
    std::atomic<int> polls = 0;
    std::atomic<bool> upgraded = false;
    options.on_shared_stats = [&](const SharedSearchStats& stats) {
        if (stats.imported_solutions) upgraded = true;
    };
    std::atomic<int> fallback_publications = 0;
    options.on_solution = [&](Solution) { ++fallback_publications; };
    options.poll_shared = [&]() -> std::optional<SharedSearchUpdate> {
        const int revision = ++polls;
        if (revision > (upgrade ? 2 : 1)) return std::nullopt;
        SharedSearchUpdate message;
        message.revision = revision;
        message.objective = 1;
        message.values = {1};
        if (!upgrade || revision == 2) {
            message.presolved_id = matching_coordinates ? state->presolved_id : "different";
            message.presolved_values = {1, corrupt ? 0 : 1};
        }
        return message;
    };
    auto exchange = orcas_cp_sat::start_live_exchange(original, native, mapping, response, &model);
    if (upgrade) {
        orcas_cp_sat::activate_live_exchange(&model);
        for (int i = 0; i < 50 && !upgraded; ++i)
            std::this_thread::sleep_for(std::chrono::milliseconds(10));
    }
    exchange.reset();
    const bool insert = matching_coordinates && enable_schedule && !corrupt;
    require(state->stats.imported_solutions == (insert ? 1u : 0u), "Native witness admission was incorrect");
    require(state->stats.imported_cutoffs == (insert && !upgrade ? 0u : 1u), "Validated witness fallback was lost");
    require(fallback_publications == (insert && !upgrade ? 0 : 1),
            "Publishing a fallback before native insertion creates duplicate exports");
    require(state->stats.last_candidate_score == 1, "Candidate receipt lost its score");
    require(state->stats.last_candidate_action == (insert ? "inserted_native" :
            !enable_schedule ? "cutoff_only" : corrupt ? "infeasible_native" : "native_coordinates_mismatch"), "Native receipt mislabeled");
    require(state->external_best && state->external_best->var_values == std::vector<std::int64_t>{1},
            "Original solution must survive every import policy");
}

void check_live_update_and_stop() {
    NeutralModel model;
    constexpr int n = 260;
    model.var_domain.assign(n, Domain::Binary);
    model.var_bounds.assign(n, {0, 1});
    unsigned random = 9137;
    std::vector<std::int64_t> candidate(n, 0);
    for (int i = 0; i < n; ++i) {
        model.objective.push_back({{i}, 100});
        bool choose = true;
        for (int j = 0; j < i; ++j) {
            random = random * 1664525u + 1013904223u;
            if (random % 5 == 0) {
                model.constraints.push_back({{{{i}, 1}, {{j}, 1}}, 1, '<'});
                if (candidate[j]) choose = false;
            }
        }
        candidate[i] = choose ? 1 : 0;
    }
    long long score = 0;
    for (auto value : candidate) score += value * 100;
    std::atomic<bool> sent = false;
    unsigned polls = 0;
    SharedSearchStats stats;
    std::stop_source stop;
    SolveOptions options;
    options.threads = 2;
    options.time_limit_seconds = 5;
    options.stop_token = stop.get_token();
    options.poll_shared = [&]() -> std::optional<SharedSearchUpdate> {
        if (++polls == 1 || sent.load()) return std::nullopt;
        SharedSearchUpdate update;
        update.revision = 1;
        update.objective = score;
        update.values = candidate;
        sent.store(true);
        return update;
    };
    options.on_shared_stats = [&](const SharedSearchStats& current) { stats = current; };
    std::jthread request([&] {
        for (int i = 0; i < 200 && !sent.load(); ++i)
            std::this_thread::sleep_for(std::chrono::milliseconds(10));
        std::this_thread::sleep_for(std::chrono::milliseconds(150));
        stop.request_stop();
    });
    Solution solution;
    std::string error;
    auto solver = make_solver(SolverBackend::CP_SAT);
    require(solver->Solve(model, options, solution, error), "Stopped live solve failed: " + error);
    require(sent && stats.received_updates == 1 && stats.rejected_updates == 0,
            "Native search did not consume an update after starting");
    require(solution.has_solution() && solution.objective_value >= score && feasible(model, solution.var_values),
            "Live stop failed to retain a validated candidate");
}
}

int main() {
    try {
        // Different objective signs, a coefficient GCD, and a fixed variable
        // force native presolve scaling and offsets. The independent oracle
        // enumerates original assignments, not presolved solver state.
        for (int seed = 1; seed <= 24; ++seed) {
            NeutralModel model;
            model.var_domain.assign(8, Domain::Binary);
            model.var_bounds.assign(8, {0, 1});
            model.var_bounds[7] = {1, 1};
            unsigned random = static_cast<unsigned>(seed);
            for (int i = 0; i < 8; ++i) {
                random = random * 1664525u + 1013904223u;
                model.objective.push_back({{i}, (static_cast<int>(random % 9) - 4) * 100});
                for (int j = 0; j < i; ++j) {
                    random = random * 1664525u + 1013904223u;
                    if (random % 4 == 0)
                        model.constraints.push_back({{{{i}, 1}, {{j}, 1}}, 1, '<'});
                }
            }
            // Fixed x7=1 can force neighbours to zero but always permits a solution.
            model.maximize = seed % 3 != 0;
            check_model(model);
            if (seed % 4 == 0) check_model(model, true);
        }
        require(total_imports > 0, "Tests did not exercise actual native imports");
        check_phase_seeds();
        check_cutoff_fallback();
        check_native_witness(true, true, false);
        check_native_witness(false, true, false);
        check_native_witness(true, true, true);
        check_native_witness(true, false, false);
        check_native_witness(true, true, false, true);
        check_live_update_and_stop();
        std::cout << "Live CP-SAT imports preserve exact objectives and proofs\n";
        return 0;
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
