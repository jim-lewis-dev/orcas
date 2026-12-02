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
    const auto candidate_revision = initial["candidate_revision"];
    bridge.bound(1);
    const auto improved = await_file(folder / "live.json", [](const Json &value) {
        return value["upper_bound"] == Json(1);
    });
    require(improved["candidate_revision"] == candidate_revision, "bound-only publication must not retransmit candidate");
    require(improved["improvement_monotonic"] == initial["improvement_monotonic"], "bound update changed improvement age");

    cooperative_task::write(folder / "exchange.json", Json::object{{"version", 1}, {"revision", 1},
        {"objective", 1}, {"values", values(candidate.var_values)}, {"upper_bound", 2}});
    await_file(folder / "live.json", [](const Json &value) {
        return value["sharing"]["received_envelopes"] == Json(1);
    });
    cooperative_task::write(folder / "exchange.json", Json::object{{"version", 1}, {"revision", 2},
        {"objective", Json()}, {"values", Json()}, {"upper_bound", 1}});
    await_file(folder / "live.json", [](const Json &value) {
        return value["sharing"]["received_envelopes"] == Json(2);
    });
    const auto update = bridge.poll();
    require(update && update->revision == 2 && update->objective == 1 && update->upper_bound == 1,
            "new bound lost the pending validated candidate");
    require(update->values == candidate.var_values, "pending assignment changed");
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

    const auto final = bridge.finish(Json::object{{"version", 1}, {"task_id", "live_test"},
        {"status", "unknown"}, {"objective", Json()}, {"values", Json()},
        {"problem_json", Json()}, {"upper_bound", 1}, {"message", "Stopped"}});
    require(final["status"] == Json("feasible") && final["objective"] == Json(1),
            "shutdown lost a published validated incumbent");
    require(final["candidate_revision"] == candidate_revision, "shutdown changed incumbent revision");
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
