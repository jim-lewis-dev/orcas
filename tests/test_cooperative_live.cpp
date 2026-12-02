// Native mailbox regression checks without an OR-Tools dependency.
#define main orcas_main
#include "../source/main.cpp"
#undef main

#include <thread>

std::unique_ptr<ISolverBackend> make_solver(SolverBackend) { return {}; }
std::string cp_sat_solver_version() { return "CP-SAT bridge-test"; }

namespace {
void require(bool condition, const std::string &message) {
    if (!condition) throw std::runtime_error(message);
}

double monotonic_now() {
    timespec now{};
    require(::clock_gettime(CLOCK_MONOTONIC, &now) == 0, "monotonic clock unavailable");
    return now.tv_sec + now.tv_nsec / 1e9;
}

Json await_file(const std::filesystem::path &path, const std::function<bool(const Json &)> &ready) {
    const auto until = Clock::now() + std::chrono::seconds(5);
    while (Clock::now() < until) {
        try {
            const auto value = cooperative_task::load_json(path);
            if (ready(value)) return value;
        } catch (const std::exception &) {}
        std::this_thread::sleep_for(std::chrono::milliseconds(10));
    }
    throw std::runtime_error("Timed out waiting for " + path.filename().string());
}

const char *fixture = R"({
  "resource_dictionary": {"resources": [{"id": 1, "name": "stock", "min": 0, "max": 5}]},
  "event_dictionary": {"events": [{"id": 1, "name": "optional", "duration": 0, "utility": 1, "resource_use": {}}]},
  "simulation_duration": 1,
  "initial_resource_levels": {"1": 0}
})";

Json request(const std::filesystem::path &folder, const std::string &strategy = "shared") {
    return Json::object{{"version", 1}, {"task_id", "live_test"}, {"bounds", Json::array{}},
        {"cutoff", Json()}, {"settings", Json::object{{"backend", "cp_sat"}}}, {"strategy", strategy},
        {"progress_file", (folder / "progress.json").string()},
        {"live_file", (folder / "live.json").string()},
        {"incumbent_file", (folder / "incumbent.json").string()},
        {"exchange_file", (folder / "exchange.json").string()}};
}

Json values(const std::vector<std::int64_t> &assignment) {
    Json::array result;
    for (const auto value : assignment) result.push_back(static_cast<double>(value));
    return result;
}

void check_bridge(const std::filesystem::path &folder) {
    std::filesystem::create_directory(folder);
    std::string error;
    const auto root = Json::parse(fixture, error);
    require(error.empty(), "bad fixture");
    ProblemStatement problem;
    const auto model = cooperative_task::build(root, problem);
    SolveOptions options;
    options.share_variable_bounds = true;
    options.share_clauses = true;
    const auto spec = request(folder);
    cooperative_task::LiveBridge bridge(root, problem, model, options, spec, Clock::now());
    Solution candidate;
    candidate.status = SolveStatus::Feasible;
    candidate.solver_version = cp_sat_solver_version();
    candidate.var_values.assign(model.var_bounds.size(), 0);
    candidate.var_values[model.maps.x_vars.at(0).at(0).idx] = 1;
    candidate.objective_value = 1;
    const double before = monotonic_now();
    bridge.candidate(candidate);
    const double after = monotonic_now();
    bridge.bound(2);
    const auto initial = await_file(folder / "live.json", [](const Json &value) {
        return value["objective"] == Json(1);
    });
    const double captured = initial["improvement_monotonic"].number_value();
    require(captured >= before && captured <= after, "timestamp must reflect discovery, not publication");
    const auto progress = await_file(folder / "progress.json", [](const Json &value) {
        return value["objective"] == Json(1);
    });
    require(progress["last_improvement_monotonic"] == initial["improvement_monotonic"], "progress timestamp differs");
    require(initial["values"].array_items().size() == model.var_bounds.size(), "full assignment missing");
    require(initial["problem_json"].is_string(), "validated answer missing");
    candidate.presolved_id = "layout-A";
    candidate.presolved_values = {3, 5};
    bridge.candidate(candidate);
    const auto upgraded = await_file(folder / "live.json", [](const Json &value) {
        return value["presolved_id"] == Json("layout-A");
    });
    require(upgraded["presolved_values"] == values({3, 5}) &&
            upgraded["improvement_monotonic"] == initial["improvement_monotonic"] &&
            upgraded["sharing"]["exported_candidates"] == Json(1) &&
            upgraded["sharing"]["upgraded_candidates"] == Json(1),
            "same-score native coordinate upgrade changed score history or lost the witness");
    const auto candidate_revision = upgraded["candidate_revision"];
    bridge.bound(1);
    const auto improved = await_file(folder / "live.json", [](const Json &value) {
        return value["upper_bound"] == Json(1);
    });
    require(improved["candidate_revision"] == candidate_revision, "bound-only publication must not retransmit candidate");
    require(improved["improvement_monotonic"] == initial["improvement_monotonic"], "bound update changed improvement age");

    cooperative_task::write(folder / "exchange.json", Json::object{{"version", 1}, {"revision", 1},
        {"objective", 1}, {"values", values(candidate.var_values)}, {"upper_bound", 2},
        {"presolved_id", "layout-A"}, {"presolved_values", values({3, 5})},
        {"facts", Json::object{{"identity", "original-v1-0123456789abcdef"},
            {"bounds", Json::array{Json::array{0, 0, 4}}}, {"clauses", Json::array{Json::array{1, -3}}},
            {"suggestions", Json::array{Json::array{0, 2, 2}}}}}});
    await_file(folder / "live.json", [](const Json &value) {
        return value["sharing"]["received_envelopes"] == Json(1);
    });
    cooperative_task::write(folder / "exchange.json", Json::object{{"version", 1}, {"revision", 2},
        {"objective", Json()}, {"values", Json()}, {"upper_bound", 1},
        {"facts", Json::object{{"identity", "original-v1-0123456789abcdef"},
            {"bounds", Json::array{Json::array{0, 1, 3}}}, {"clauses", Json::array{}}}}});
    await_file(folder / "live.json", [](const Json &value) {
        return value["sharing"]["received_envelopes"] == Json(2);
    });
    const auto update = bridge.poll();
    require(update && update->revision == 2 && update->objective == 1 && update->upper_bound == 1,
            "new bound lost the pending validated candidate");
    require(update->values == candidate.var_values, "pending assignment changed");
    require(update->presolved_id == "layout-A" && update->presolved_values == candidate.presolved_values,
            "coalescing discarded the exact native witness");
    require(update->facts.bounds.size() == 1 && std::get<1>(update->facts.bounds.front()) == 1 &&
            std::get<2>(update->facts.bounds.front()) == 3 && update->facts.clauses.size() == 1 &&
            update->facts.suggestions.size() == 1 && std::get<1>(update->facts.suggestions.front()) == 2,
            "coalescing discarded facts or regressed a tighter domain");
    require(!bridge.poll(), "mailbox update was delivered twice");

    auto corrupt = candidate.var_values;
    corrupt[model.maps.x_vars.at(0).at(0).idx] = 2;
    cooperative_task::write(folder / "exchange.json", Json::object{{"version", 1}, {"revision", 3},
        {"objective", 2}, {"values", values(corrupt)}, {"upper_bound", 2}});
    const auto rejected = await_file(folder / "live.json", [](const Json &value) {
        return value["sharing"]["rejected_envelopes"] == Json(1);
    });
    require(!bridge.poll(), "invalid assignment entered native import mailbox");
    require(!rejected["sharing"]["last_rejection"].string_value().empty(), "rejection reason missing");

    SharedSearchStats receipts;
    receipts.last_candidate_score = -5;
    receipts.last_candidate_action = "already_known";
    bridge.stats(receipts);
    receipts.last_candidate_score = 1;
    receipts.last_candidate_action = "inserted_native";
    bridge.stats(receipts);
    const auto final = bridge.finish(Json::object{{"version", 1}, {"task_id", "live_test"},
        {"status", "unknown"}, {"objective", Json()}, {"values", Json()},
        {"problem_json", Json()}, {"upper_bound", 1}, {"message", "Stopped"}});
    require(final["status"] == Json("feasible") && final["objective"] == Json(1),
            "shutdown lost a published validated incumbent");
    require(final["candidate_revision"] == candidate_revision, "shutdown changed incumbent revision");
    require(final["sharing"]["candidate_receipts"] ==
            Json(Json::array{Json::array{-5, "already_known"}, Json::array{1, "inserted_native"}}),
            "per-score native receipts were lost");
    require(final["sharing"]["rejected_envelopes"] == Json(1), "final counters missing");
}

void check_portfolio(const std::filesystem::path &folder) {
    std::filesystem::create_directory(folder);
    std::string error;
    const auto root = Json::parse(fixture, error);
    ProblemStatement problem;
    const auto model = cooperative_task::build(root, problem);
    SolveOptions options;
    cooperative_task::write(folder / "exchange.json", Json::object{{"version", 1}, {"revision", 1},
        {"objective", Json()}, {"values", Json()}, {"upper_bound", 1}});
    cooperative_task::LiveBridge bridge(root, problem, model, options, request(folder, "portfolio"), Clock::now());
    bridge.bound(2);
    await_file(folder / "live.json", [](const Json &value) { return value["upper_bound"] == Json(2); });
    require(!bridge.poll(), "portfolio comparison imported shared information");
    const auto final = bridge.finish(Json::object{{"version", 1}, {"task_id", "live_test"},
        {"status", "unknown"}, {"objective", Json()}, {"values", Json()},
        {"problem_json", Json()}, {"upper_bound", 2}, {"message", ""}});
    require(final["sharing"]["received_envelopes"] == Json(0), "portfolio inbox was read");
}

void check_imported_incumbent(const std::filesystem::path &folder) {
    std::filesystem::create_directory(folder);
    std::string error;
    const auto root = Json::parse(fixture, error);
    ProblemStatement problem;
    const auto model = cooperative_task::build(root, problem);
    SolveOptions options;
    cooperative_task::LiveBridge bridge(root, problem, model, options, request(folder), Clock::now());
    bridge.bound(2);
    Solution imported;
    imported.status = SolveStatus::Feasible;
    imported.solver_version = cp_sat_solver_version();
    imported.objective_value = 1;
    imported.var_values.assign(model.var_bounds.size(), 0);
    imported.var_values[model.maps.x_vars.at(0).at(0).idx] = 1;
    auto send = [&](int revision, const Solution &candidate) {
        cooperative_task::write(folder / "exchange.json", Json::object{
            {"version", 1}, {"revision", revision}, {"objective", candidate.objective_value},
            {"values", values(candidate.var_values)}, {"upper_bound", 2}});
    };

    auto invalid = imported;
    invalid.objective_value = 2;
    invalid.var_values[model.maps.x_vars.at(0).at(0).idx] = 2;
    send(1, invalid);
    const auto rejected = await_file(folder / "live.json", [](const Json &value) {
        return value["sharing"]["rejected_envelopes"] == Json(1);
    });
    require(rejected["objective"].is_null() && !bridge.poll(),
            "Invalid shared candidate must not become a visible incumbent or native input");

    send(2, imported);
    await_file(folder / "live.json", [](const Json &value) {
        return value["sharing"]["received_envelopes"] == Json(1);
    });
    const auto first_update = bridge.poll();
    require(first_update && first_update->objective == 1, "Validated import did not reach native mailbox");
    // The native cutoff fallback reports its retained original assignment through
    // this same callback, even though it cannot insert a presolved assignment.
    const double before = monotonic_now();
    bridge.candidate(imported);
    const double after = monotonic_now();
    SharedSearchStats stats;
    stats.received_updates = 1;
    stats.imported_cutoffs = 1;
    bridge.stats(stats);
    const auto received = await_file(folder / "live.json", [](const Json &value) {
        return value["objective"] == Json(1);
    });
    const auto imported_at = received["improvement_monotonic"];
    require(imported_at.number_value() >= before && imported_at.number_value() <= after,
            "Imported incumbent age must begin at native acceptance");
    require(received["candidate_revision"] == Json(0) &&
            received["sharing"]["exported_candidates"] == Json(0) &&
            received["sharing"]["imported_solutions"] == Json(0) &&
            received["sharing"]["imported_cutoffs"] == Json(1),
            "Cutoff-only import must not be counted or echoed as a new local export");
    const auto progress = await_file(folder / "progress.json", [](const Json &value) {
        return value["objective"] == Json(1);
    });
    require(progress["last_improvement_monotonic"] == imported_at,
            "Live imported BEST must expose the same improvement timestamp");
    const auto snapshot = await_file(folder / "incumbent.json", [](const Json &value) {
        return value["objective"] == Json(1);
    });
    EventTimeline events;
    ResourceTimeline resources;
    long long score = 0;
    require(EventTimeline::from_json(snapshot["event_timeline"], events, error) &&
            ScheduleValidator::validate(problem, events, resources, score, error) && score == 1,
            "Imported incumbent must be retrievable as a validated schedule before shutdown");

    send(3, imported);
    await_file(folder / "live.json", [](const Json &value) {
        return value["sharing"]["received_envelopes"] == Json(2);
    });
    require(bridge.poll().has_value(), "Repeated exchange did not reach native mailbox");
    bridge.candidate(imported);
    stats.received_updates = 2;
    bridge.stats(stats);
    const auto duplicate = await_file(folder / "live.json", [](const Json &value) {
        return value["sharing"]["received"] == Json(2);
    });
    require(duplicate["improvement_monotonic"] == imported_at &&
            duplicate["sharing"]["exported_candidates"] == Json(0),
            "Equal imported incumbents must not reset age or create duplicate exports");

    auto local = imported;
    local.var_values[model.maps.x_vars.at(0).at(1).idx] = 1;
    local.objective_value = 2;
    bridge.candidate(local);
    const auto improved = await_file(folder / "live.json", [](const Json &value) {
        return value["objective"] == Json(2);
    });
    require(improved["candidate_revision"].number_value() > 0 &&
            improved["sharing"]["exported_candidates"] == Json(1),
            "A genuinely better local schedule must still be exported");
    send(4, imported);
    await_file(folder / "live.json", [](const Json &value) {
        return value["sharing"]["received_envelopes"] == Json(3);
    });
    require(bridge.poll().has_value(), "Older incumbent exchange missing");
    bridge.candidate(imported);
    stats.received_updates = 3;
    bridge.stats(stats);
    const auto older = await_file(folder / "live.json", [](const Json &value) {
        return value["sharing"]["received"] == Json(3);
    });
    require(older["objective"] == Json(2) && older["candidate_revision"] == improved["candidate_revision"] &&
            older["improvement_monotonic"] == improved["improvement_monotonic"],
            "An older import must not overwrite a better local incumbent or its age");
    const auto final = bridge.finish(Json::object{{"version", 1}, {"task_id", "live_test"},
        {"status", "unknown"}, {"objective", Json()}, {"values", Json()},
        {"problem_json", Json()}, {"upper_bound", 2}, {"message", "Stopped"}});
    require(final["objective"] == Json(2) && final["status"] == Json("feasible"),
            "Retaining imported incumbents must not invent an optimality proof");
}

void check_restrictions(const std::filesystem::path &folder) {
    std::filesystem::create_directory(folder);
    std::string error;
    const auto root = Json::parse(fixture, error);
    ProblemStatement problem;
    const auto model = cooperative_task::build(root, problem);
    auto spec = request(folder).object_items();
    spec["bounds"] = Json::array{Json::array{model.maps.x_vars.at(0).at(0).idx, 0, 0}};
    const auto input = folder / "problem.json";
    const auto task = folder / "task.json";
    cooperative_task::write(input, root);
    cooperative_task::write(task, spec);
    SolverInterrupt interrupt;
    std::ostringstream errors;
    auto *old = std::cerr.rdbuf(errors.rdbuf());
    const int code = cooperative_task::task(input, task, folder / "result.json", interrupt);
    std::cerr.rdbuf(old);
    require(code != 0 && errors.str().find("unrestricted CP-SAT") != std::string::npos,
            "restricted partition incorrectly enabled global sharing");
    require(!std::filesystem::exists(folder / "live.json"), "restricted task published global evidence");
}
}

int main() {
    char pattern[] = "/tmp/orcas-cooperative-live-XXXXXX";
    const char *created = ::mkdtemp(pattern);
    if (!created) return 1;
    const std::filesystem::path folder(created);
    try {
        check_bridge(folder / "bridge");
        check_imported_incumbent(folder / "imported");
        check_portfolio(folder / "portfolio");
        check_restrictions(folder / "restricted");
        std::filesystem::remove_all(folder);
        std::cout << "Cooperative live mailbox checks passed\n";
        return 0;
    } catch (const std::exception &error) {
        std::filesystem::remove_all(folder);
        std::cerr << error.what() << "\n";
        return 1;
    }
}
