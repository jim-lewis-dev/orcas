// Fault-inject the CLI boundary: rejected results and concurrent edits must not overwrite input.
// Build without OR-Tools:
// g++ -std=c++20 -Iinclude -Ithird_party/json11 tests/test_save.cpp third_party/json11/json11.cpp -o build/test_save

#define main orcas_main
#include "../source/main.cpp"
#undef main

#include <exception>
#include <memory>
#include <optional>
#include <thread>

namespace {
bool corrupt_assignment = false;
std::optional<std::filesystem::path> edit_during_solve;
std::string edited_input;
SolveStatus primary_status = SolveStatus::Feasible;
std::optional<double> primary_bound;
SolveStatus check_status = SolveStatus::Unknown;
bool check_ok = true;
bool throw_during_check = false;
bool corrupt_alternative = false;
bool edit_only_during_check = false;
int fault_backend_calls = 0;
std::optional<std::filesystem::path> inspect_saved_primary;
std::string primary_saved_before_check;
std::function<void(const NeutralModel &, const SolveOptions &, Solution &)> during_primary;
std::function<void(const NeutralModel &, const SolveOptions &, Solution &)> during_check;

void require(bool condition, const std::string &message) {
	if (!condition) throw std::runtime_error(message);
}

void expect_stderr(const std::string &expected, const std::function<void()> &check) {
    std::ostringstream error;
    struct RestoreStderr {
        std::streambuf *previous;
        std::ostringstream &error;
        ~RestoreStderr() {
            std::cerr.rdbuf(previous);
            if (std::uncaught_exceptions()) std::cerr << error.str();
        }
    } restore{std::cerr.rdbuf(error.rdbuf()), error};
    check();
    require(error.str() == expected,
            "stderr did not match expected diagnostic: " + expected);
}

void put(const std::filesystem::path &path, const std::string &bytes) {
	std::ofstream stream(path, std::ios::binary);
	stream << bytes;
	require(static_cast<bool>(stream), "could not write test fixture");
}

std::string get(const std::filesystem::path &path) {
	std::string bytes;
	require(read_text(path, bytes), "could not read test fixture");
	return bytes;
}

class FaultBackend : public ISolverBackend {
public:
	bool Solve(const NeutralModel &model, const SolveOptions &options, Solution &sol, std::string &err) override {
		const bool secondary = ++fault_backend_calls > 1;
		if (secondary && inspect_saved_primary) primary_saved_before_check = get(*inspect_saved_primary);
		if (secondary && throw_during_check) throw std::runtime_error("injected uniqueness exception");
		// The small fixture permits an empty schedule and has zero initial resource levels.
		sol = Solution{};
		sol.status = secondary ? check_status : primary_status;
		sol.var_values.assign(model.var_bounds.size(), 0);
		sol.objective_value = 0;
		sol.solver_version = "save-test backend";
		if (!secondary) sol.best_bound = primary_bound;
		if (secondary && sol.has_solution())
			sol.var_values.at(model.maps.x_vars.at(0).at(0).idx) = corrupt_alternative ? 2 : 1;
		if (!secondary && corrupt_assignment) sol.var_values.at(model.maps.x_vars.at(0).at(0).idx) = 2;
		if (edit_during_solve && (!edit_only_during_check || secondary)) put(*edit_during_solve, edited_input);
		if (secondary && !check_ok) err = "injected uniqueness backend failure";
		if (!secondary && during_primary) during_primary(model, options, sol);
		if (secondary && during_check) during_check(model, options, sol);
		return !secondary || check_ok;
	}
};

struct Run {
	int code;
	std::string output, error;
};

Run run_cli(const std::filesystem::path &input, bool uniqueness = false,
            const std::vector<std::string> &extra = {}) {
	fault_backend_calls = 0;
	primary_saved_before_check.clear();
	std::vector<std::string> arguments{"orcas", input.string(), "--threads", "1"};
	arguments.insert(arguments.end(), extra.begin(), extra.end());
	if (uniqueness) { arguments.push_back("--uniqueness-time-limit"); arguments.push_back("1"); }
	std::vector<char *> argv;
	for (auto &argument : arguments) argv.push_back(argument.data());
	std::ostringstream output, error;
	auto *old_output = std::cout.rdbuf(output.rdbuf());
	auto *old_error = std::cerr.rdbuf(error.rdbuf());
	const int code = orcas_main(static_cast<int>(argv.size()), argv.data());
	std::cout.rdbuf(old_output);
	std::cerr.rdbuf(old_error);
	return {code, output.str(), error.str()};
}

void no_temporary_files(const std::filesystem::path &folder) {
	for (const auto &entry : std::filesystem::directory_iterator(folder))
		require(entry.path().filename().string().find(".tmp.") == std::string::npos,
				"temporary result was left behind");
}

const std::string fixture = R"({
  "resource_dictionary": {"resources": [{"id": 1, "name": "stock", "min": 0, "max": 5}]},
  "event_dictionary": {"events": [{"id": 1, "name": "optional", "duration": 0, "utility": 1, "resource_use": {}}]},
  "simulation_duration": 1,
  "initial_resource_levels": {"1": 0},
  "solution": {"note": "keep these original bytes if the new result fails"}
})";

Json saved_json(const std::filesystem::path &path) {
	std::string err;
	auto value = Json::parse(get(path), err);
	require(err.empty(), "saved result is not valid JSON: " + err);
	return value;
}

void bound_checks(const std::filesystem::path &input) {
    const double inf = std::numeric_limits<double>::infinity();
    const double nan = std::numeric_limits<double>::quiet_NaN();
    auto check = [](SolveStatus status, bool maximize, long long score,
                    std::optional<double> raw, std::optional<double> observed,
                    bool valid, std::optional<double> expected = {}) {
        Solution solution;
        solution.status = status;
        solution.best_bound = raw;
        std::string error;
        require(finalize_solution_bound(solution, score, maximize, observed, error) == valid,
                "incorrect decision on a solver bound: " + error);
        require(valid ? solution.best_bound == expected && solution.status == status : !error.empty(),
                "incorrect final bound, status or diagnostic");
    };
    for (bool maximize : {false, true}) {
        const int sign = maximize ? 1 : -1;
        const auto optimal = SolveStatus::Optimal, feasible = SolveStatus::Feasible;
        // Exercise signed scores, including both ends of the supported JSON range.
        for (long long score : {-9007199254740991LL, -10LL, 0LL, 10LL, 9007199254740991LL}) {
            check(optimal, maximize, score, {}, {}, true, static_cast<double>(score));
            check(optimal, maximize, score, static_cast<double>(score + sign), {}, false);
            check(optimal, maximize, score, static_cast<double>(score - sign), {}, false);
        }
        const auto score = 10 * sign;
        const auto close_bound = std::nextafter(static_cast<double>(score), 0.0);
        check(optimal, maximize, score, close_bound, {}, true, score);
        check(optimal, maximize, score, score + sign * 0.75, score + sign * 100, true, score);
        check(optimal, maximize, score, score - sign * 0.01, {}, false);
        check(optimal, maximize, score, sign * inf, {}, false);
        check(optimal, maximize, score, nan, {}, false);
        check(feasible, maximize, score, {}, {}, true, {});
        check(feasible, maximize, score, sign * inf, {}, true, {});
        check(feasible, maximize, score, -sign * inf, {}, false);
        check(feasible, maximize, score, nan, score, false);
        check(feasible, maximize, score, close_bound, score, false);
        check(feasible, maximize, score, score + sign * 0.75, {}, true, score + sign * 0.75);
        check(feasible, maximize, score, score + sign * 1.5, score + sign * 0.5, true, score + sign * 0.5);
        check(feasible, maximize, score, score, score - sign, false);
    }
    // A contradictory fresh solve must leave the original bytes intact even
    // when there was no preexisting validated schedule to compare against.
    for (auto [status, bound] : {std::pair{SolveStatus::Feasible, -0.5},
                                 std::pair{SolveStatus::Optimal, 1.0}}) {
        put(input, fixture);
        primary_status = status;
        primary_bound = bound;
        const auto run = run_cli(input);
        require(run.code != 0 && run.error.find("bound") != std::string::npos && get(input) == fixture,
                "fresh solve saved an inconsistent objective bound");
    }
    primary_bound.reset();
    primary_status = SolveStatus::Feasible;
}

void uniqueness_save_checks(const std::filesystem::path &input) {
	// Zero utility makes the injected empty primary a real optimum, with a
	// distinct one-start schedule also optimal. Inject secondary outcomes to
	// exercise persistence independently of real solver search behavior.
	std::string parse_error;
	auto object = Json::parse(fixture, parse_error).object_items();
	require(parse_error.empty(), "uniqueness test fixture is invalid JSON");
	auto event = object.at("event_dictionary")["events"][0].object_items();
	event["utility"] = 0;
	object["event_dictionary"] = Json::object{{"events",Json::array{event}}};
	const std::string zero_utility_fixture = Json(object).dump();
	primary_status = SolveStatus::Optimal;
	inspect_saved_primary = input;
	auto run_check = [&](SolveStatus status, bool ok, const std::string &expected) {
		check_status = status;
		check_ok = ok;
		put(input, zero_utility_fixture);
		const auto run = run_cli(input, true);
		require(run.code == 0, "uniqueness analysis lost the valid primary: " + run.error);
		require(fault_backend_calls == 2, "uniqueness check did not perform one secondary solve");
		const auto saved = saved_json(input);
		const auto &solution = saved["solution"];
		const auto &report = solution["uniqueness"];
		require(solution["status"].string_value() == "optimal" && solution["objective"].number_value() == 0,
				"uniqueness outcome changed the primary status or objective");
		require(solution["event_timeline"]["starts"] == Json::array{Json::array{},Json::array{}},
				"uniqueness outcome replaced the primary schedule");
		require(report["status"].string_value() == expected,
				"wrong saved uniqueness status: expected " + expected + ", got " + report.dump());
		require(report["elapsed_seconds"].is_number() && report["elapsed_seconds"].number_value() >= 0,
				"saved uniqueness report lacks elapsed time");
		require(run.output.find("Uniqueness: " + expected) != std::string::npos,
				"console uniqueness status differs from the saved report");
		std::string err;
		const auto prior = Json::parse(primary_saved_before_check, err);
		require(err.empty() && prior["solution"]["status"].string_value() == "optimal" &&
				prior["solution"]["event_timeline"] == solution["event_timeline"],
				"primary result was not safely saved before optional analysis");
		if (expected == "multiple") {
			require(report["alternative_event_timeline"]["starts"] ==
					Json::array{Json::array{1},Json::array{}}, "validated alternative schedule was not persisted");
		} else {
			require(!report.object_items().count("alternative_event_timeline"),
					"non-multiple uniqueness report included an alternative schedule");
		}
	};
	run_check(SolveStatus::Unknown, true, "undetermined");
	run_check(SolveStatus::Error, false, "error");
	run_check(SolveStatus::InvalidModel, true, "error");
	run_check(SolveStatus::Infeasible, true, "unique");
	run_check(SolveStatus::Feasible, true, "multiple");
	corrupt_alternative = true;
	run_check(SolveStatus::Feasible, true, "error");
	corrupt_alternative = false;
	throw_during_check = true;
	run_check(SolveStatus::Unknown, true, "error");
	throw_during_check = false;

	// A writer arriving after the primary save still owns its exact bytes.
	put(input, zero_utility_fixture);
	check_status = SolveStatus::Unknown;
	check_ok = true;
	edit_during_solve = input;
	edit_only_during_check = true;
	edited_input = zero_utility_fixture + "\n\n";
	const auto edited = run_cli(input, true);
	require(edited.code != 0, "concurrent edit during uniqueness returned success");
	require(fault_backend_calls == 2 && !primary_saved_before_check.empty(),
			"concurrent edit test did not reach the optional check after primary save");
	require(get(input) == edited_input, "uniqueness report overwrote a concurrent edit");
	require(edited.error.find("input changed") != std::string::npos,
			"uniqueness save conflict was not explicitly reported");
	edit_during_solve.reset();
	edit_only_during_check = false;
	inspect_saved_primary.reset();
	primary_status = SolveStatus::Feasible;
}

void job_budget_checks(const std::filesystem::path &folder, const std::filesystem::path &input) {
    std::string error;
    auto object = Json::parse(fixture, error).object_items();
    auto event = object.at("event_dictionary")["events"][0].object_items();
    event["utility"] = 0;
    object["event_dictionary"] = Json::object{{"events", Json::array{event}}};
    const auto zero_fixture = Json(object).dump();
    const auto stop_path = folder / "job-stop";
    auto await_stop = [](const SolveOptions &options) {
        const auto until = Clock::now() + std::chrono::seconds(3);
        while (!options.stop_token.stop_requested() && Clock::now() < until)
            std::this_thread::sleep_for(std::chrono::milliseconds(5));
        require(options.stop_token.stop_requested(), "job stop did not reach an active solve");
    };
    auto primary_retained = [&](const Run &run) {
        require(run.code == 0, "stopped uniqueness lost the primary: " + run.error);
        const auto saved = saved_json(input)["solution"];
        require(saved["status"].string_value() == "optimal" && saved["objective"] == Json(0) &&
                saved["event_timeline"]["starts"] == Json::array{Json::array{}, Json::array{}} &&
                saved["uniqueness"]["status"].string_value() == "undetermined",
                "stopped uniqueness changed the primary or claimed uniqueness");
    };

    // An already exhausted deadline must remain stopped; zero is unlimited.
    SolverJobControl expired(1, Clock::now() - std::chrono::seconds(2));
    require(expired.stop_requested() && expired.remaining_seconds() == 0,
            "expired job deadline was interpreted as unlimited");
    SolverJobControl unlimited(0, Clock::now() - std::chrono::hours(1));
    require(!unlimited.stop_requested() && !unlimited.remaining_seconds() &&
            !unlimited.stop_token().stop_possible(),
            "zero job budget without a stop marker must preserve unrestricted backend search");

    primary_status = SolveStatus::Optimal;
    check_status = SolveStatus::Unknown;
    inspect_saved_primary = input;
    for (const std::string backend : {"cp_sat", "cbc", "highs", "glpk", "scip"}) {
        double primary_budget = 0;
        during_primary = [&](const NeutralModel &, const SolveOptions &options, Solution &) {
            primary_budget = options.time_limit_seconds;
            require(primary_budget > 0 && primary_budget <= 1,
                    "primary solve did not receive the remaining whole-job budget");
            std::this_thread::sleep_for(std::chrono::milliseconds(120));
        };
        during_check = [&](const NeutralModel &, const SolveOptions &options, Solution &solution) {
            require(!primary_saved_before_check.empty(), "primary was not saved before timed analysis");
            require(options.time_limit_seconds > 0 && options.time_limit_seconds < primary_budget - 0.08,
                    "uniqueness received a fresh budget instead of the primary's remainder");
            require(!options.on_incumbent && !options.on_best_bound && !options.on_solution,
                    "uniqueness inherited primary progress observers");
            await_stop(options);
            solution = Solution{};
        };
        put(input, zero_fixture);
        const auto timed = run_cli(input, false,
            {"--backend", backend, "--time-limit", "1", "--uniqueness-time-limit", "2"});
        primary_retained(timed);
        require(fault_backend_calls == 2, "shared-budget test did not reach both phases");
        require(saved_json(input)["solution"]["settings"]["time_limit_seconds"] == Json(1),
                "saved settings must retain the requested total budget");

        // Remote workers use an unlimited native clock and one external stop
        // marker. The same marker must reach secondary search for every backend.
        during_primary = [&](const NeutralModel &, const SolveOptions &options, Solution &) {
            require(options.time_limit_seconds == 0 && !options.stop_token.stop_requested(),
                    "default job budget is not unlimited");
            require(!options.on_incumbent && !options.on_best_bound && !options.on_solution,
                    "a stop-only run enabled unsupported live observers");
        };
        during_check = [&](const NeutralModel &, const SolveOptions &options, Solution &solution) {
            require(options.time_limit_seconds == 0, "unlimited uniqueness acquired a hidden time limit");
            put(stop_path, "stop\n");
            await_stop(options);
            solution = Solution{};
        };
        put(input, zero_fixture);
        primary_retained(run_cli(input, false,
            {"--backend", backend, "--stop-file", stop_path.string(), "--uniqueness"}));
        during_primary = {};
        during_check = {};

        put(input, fixture);
        const auto no_candidate = run_cli(input, false,
            {"--backend", backend, "--stop-file", stop_path.string()});
        require(no_candidate.code != 0 && fault_backend_calls == 0 && get(input) == fixture &&
                no_candidate.error.find("unknown") != std::string::npos,
                "stop before any candidate must report unknown and retain the input bytes");
        auto seeded = object;
        seeded["solution"] = Json::object{{"event_timeline", Json::object{
            {"simulation_duration", 1}, {"starts", Json::array{Json::array{}, Json::array{}}}}}};
        put(input, Json(seeded).dump());
        const auto retained = run_cli(input, false,
            {"--backend", backend, "--stop-file", stop_path.string(), "--uniqueness"});
        require(retained.code == 0 && fault_backend_calls == 0 &&
                saved_json(input)["solution"]["status"].string_value() == "feasible" &&
                saved_json(input)["solution"]["uniqueness"]["status"].string_value() == "not_checked",
                "a stopped job discarded its validated embedded candidate or retained its old proof");
        std::filesystem::remove(stop_path);
    }

    // A smaller explicit analysis cap stays inside the larger total budget.
    during_check = [&](const NeutralModel &, const SolveOptions &options, Solution &) {
        require(options.time_limit_seconds > 0 && options.time_limit_seconds <= 1,
                "uniqueness cap was replaced by the larger overall budget");
    };
    put(input, zero_fixture);
    primary_retained(run_cli(input, true, {"--time-limit", "10"}));
    during_check = {};

    // Expiry after a valid primary is returned must still allow replay and both
    // atomic saves. It cannot start another search with zero meaning unlimited.
    during_primary = [&](const NeutralModel &, const SolveOptions &options, Solution &) { await_stop(options); };
    put(input, zero_fixture);
    primary_retained(run_cli(input, false, {"--time-limit", "1", "--uniqueness"}));
    require(fault_backend_calls == 1, "expired job started secondary search");
    primary_status = SolveStatus::Unknown;
    put(input, fixture);
    const auto empty = run_cli(input, false, {"--time-limit", "1"});
    require(empty.code != 0 && get(input) == fixture && empty.error.find("unknown") != std::string::npos,
            "budget expiry without a candidate changed the input or claimed a result");
    during_primary = {};
    primary_status = SolveStatus::Feasible;
    inspect_saved_primary.reset();
}

// Exercise the actual CLI handler and restoration at phase boundaries without
// depending on how long a particular native search happens to take.
void interrupt_checks(const std::filesystem::path &input) {
    const auto previous_handler = std::signal(SIGINT, SIG_IGN);
    struct RestoreSignal {
        decltype(previous_handler) previous;
        ~RestoreSignal() { std::signal(SIGINT, previous); }
    } restore{previous_handler};
    auto interrupt_search = [](const SolveOptions &options) {
        require(options.stop_token.stop_possible(), "local CLI did not provide a job stop token");
        std::raise(SIGINT);
        std::raise(SIGINT); // Repeated requests remain graceful through saving.
        const auto until = Clock::now() + std::chrono::seconds(3);
        while (!options.stop_token.stop_requested() && Clock::now() < until)
            std::this_thread::sleep_for(std::chrono::milliseconds(5));
        require(options.stop_token.stop_requested(), "Ctrl-C did not reach the active solve");
    };
    std::string error;
    auto zero = Json::parse(fixture, error).object_items();
    auto event = zero.at("event_dictionary")["events"][0].object_items();
    event["utility"] = 0;
    zero["event_dictionary"] = Json::object{{"events", Json::array{event}}};
    const auto zero_fixture = Json(zero).dump();
    for (const std::string backend : {"cp_sat", "cbc", "highs", "glpk", "scip"}) {
        // A primary incumbent survives interruption; optional analysis cannot
        // start another solve after the request.
        primary_status = SolveStatus::Optimal;
        during_primary = [&](const NeutralModel &, const SolveOptions &options, Solution &) {
            interrupt_search(options);
        };
        put(input, zero_fixture);
        auto result = run_cli(input, false, {"--backend", backend, "--uniqueness"});
        require(result.code == 0 && fault_backend_calls == 1 &&
                saved_json(input)["solution"]["status"] == Json("optimal") &&
                saved_json(input)["solution"]["uniqueness"]["status"] == Json("undetermined"),
                "Ctrl-C discarded primary or started another solve: " + result.error);
        require(std::signal(SIGINT, SIG_IGN) == SIG_IGN, "CLI failed to restore its signal handler");

        // No answer means no overwritten input or invented feasible result.
        primary_status = SolveStatus::Unknown;
        put(input, fixture);
        result = run_cli(input, false, {"--backend", backend});
        require(result.code != 0 && get(input) == fixture && fault_backend_calls == 1 &&
                result.error.find("unknown") != std::string::npos,
                "Ctrl-C without an incumbent changed input or invented a result");

        // Signal state is per invocation; a subsequent normal run must work.
        during_primary = {};
        primary_status = SolveStatus::Optimal;
        check_status = SolveStatus::Unknown;
        inspect_saved_primary = input;
        during_check = [&](const NeutralModel &, const SolveOptions &options, Solution &solution) {
            require(!primary_saved_before_check.empty(), "primary missing before interrupted uniqueness");
            interrupt_search(options);
            solution = Solution{};
        };
        put(input, zero_fixture);
        result = run_cli(input, false, {"--backend", backend, "--uniqueness"});
        require(result.code == 0 && fault_backend_calls == 2 &&
                saved_json(input)["solution"]["status"] == Json("optimal") &&
                saved_json(input)["solution"]["uniqueness"]["status"] == Json("undetermined"),
                "Ctrl-C during uniqueness lost the saved primary: " + result.error);
        require(std::signal(SIGINT, SIG_IGN) == SIG_IGN, "CLI did not restore the original signal disposition");
        during_check = {};
        inspect_saved_primary.reset();
    }
    primary_status = SolveStatus::Feasible;
    // A request recorded during preparation is visible immediately when the
    // job controller is created; it cannot become a fresh unrestricted solve.
    {
        SolverInterrupt interrupt;
        std::raise(SIGINT);
        SolverJobControl job(0, Clock::now(), {}, interrupt.flag());
        require(job.stop_requested() && job.stop_token().stop_requested(),
                "a Ctrl-C recorded during preparation was lost");
    }
}

// Control the two solve stages independently. This verifies the provenance of
// a proof/bound and recovery behavior without relying on solver timing luck.
class GuidanceBackend : public ISolverBackend {
public:
	SolveStatus seed_status = SolveStatus::Optimal;
	SolveStatus main_status = SolveStatus::Unknown;
	std::optional<double> main_bound;
	bool main_ok = true;
	bool corrupt_seed = false;
	bool exhaust_budget = false;
    bool interrupt_seed = false;
	int calls = 0;
	std::vector<NeutralModel> models;
	std::vector<double> budgets;

	bool Solve(const NeutralModel &model, const SolveOptions &options,
			   Solution &sol, std::string &err) override {
		models.push_back(model);
		budgets.push_back(options.time_limit_seconds);
		const bool seed = calls++ == 0;
		sol = Solution{};
		sol.status = seed ? seed_status : main_status;
		sol.solver_version = seed ? "seed test backend" : "main test backend";
		if (sol.has_solution()) {
			sol.var_values.assign(model.var_bounds.size(), 0);
			if (seed) sol.var_values.at(model.maps.x_vars.at(0).at(0).idx) = corrupt_seed ? 2 : 1;
			sol.objective_value = seed ? -3 : 0;
		}
		if (seed) sol.best_bound = -3; // Conditional proof; never a global bound.
		else sol.best_bound = main_bound;
		if (seed && exhaust_budget) std::this_thread::sleep_for(std::chrono::milliseconds(60));
        if (seed && interrupt_seed) {
            std::raise(SIGINT);
            const auto until = Clock::now() + std::chrono::seconds(3);
            while (!options.stop_token.stop_requested() && Clock::now() < until)
                std::this_thread::sleep_for(std::chrono::milliseconds(5));
            require(options.stop_token.stop_requested(), "hint completion did not receive Ctrl-C");
        }
		if (!seed && !main_ok) err = "injected backend failure";
		return seed || main_ok;
	}
};

void guidance_checks() {
	ProblemStatement problem;
	problem.simulation_duration = 1;
	problem.event_dictionary.events.emplace_back(1, "optional cost", 0, -3);
	problem.event_maximum_occurrences[1] = 1;
	std::string err;
	require(problem.is_valid(err), "invalid guidance test fixture: " + err);
	const auto fresh = [&] {
		err.clear();
		auto model = ModelBuilder::build_formulation_A(problem, err);
		require(err.empty(), "could not build guidance fixture: " + err);
		model.solution_hint = {{model.maps.x_vars.at(0).at(0), 1}};
		return model;
	};
	SolveOptions options;
	options.time_limit_seconds = 10;
	for (const auto global_bound : std::vector<std::optional<double>>{std::nullopt, 0.0}) {
		auto model = fresh();
		const auto original_rows = model.constraints.size();
		GuidanceBackend backend;
		backend.main_bound = global_bound;
		Solution solution;
		require(solve_with_guidance(problem, model, options, backend, solution, err),
				"UNKNOWN main solve lost validated seed: " + err);
		require(solution.status == SolveStatus::Feasible && solution.objective_value == -3,
				"conditional optimal seed was not retained as feasible");
		require(solution.best_bound == global_bound, "conditional seed bound leaked into global result");
		require(backend.calls == 2 && backend.models[0].constraints.size() == original_rows + 1 &&
				backend.models[0].constraints.back().sense == '=' &&
				backend.models[1].constraints.size() == original_rows + 1 &&
				backend.models[1].constraints.back().sense == '>' &&
				backend.models[1].constraints.back().rhs == -3,
				"seed decisions leaked into the main model or signed objective floor was wrong");
		require(backend.budgets[0] == 1 && backend.budgets[1] > 0 && backend.budgets[1] < 10,
				"the two stages did not share the time budget");
		EventTimeline events;
		ResourceTimeline resources;
		long long objective = 0;
		require(validate_solution(problem, model, solution, events, resources, objective, err),
				"retained seed no longer satisfies the original model: " + err);
	}
	{
		auto model = fresh();
		const auto original_rows = model.constraints.size();
		GuidanceBackend backend;
		backend.seed_status = SolveStatus::Infeasible;
		backend.main_status = SolveStatus::Optimal;
		backend.main_bound = 0;
		Solution solution;
		require(solve_with_guidance(problem, model, options, backend, solution, err) &&
				solution.status == SolveStatus::Optimal && solution.objective_value == 0,
				"infeasible completion constrained the free main solve");
		require(backend.models[1].constraints.size() == original_rows,
				"failed completion added an objective restriction");
	}
	for (bool failure : {false, true}) {
		auto model = fresh();
		GuidanceBackend backend;
		backend.main_status = failure ? SolveStatus::Error : SolveStatus::Infeasible;
		backend.main_ok = !failure;
		Solution solution;
		require(!solve_with_guidance(problem, model, options, backend, solution, err) &&
				solution.status == SolveStatus::Error,
				"a backend error/contradiction was hidden by the retained incumbent");
	}
	{
		auto model = fresh();
		GuidanceBackend backend;
		backend.corrupt_seed = true;
		Solution solution;
		require(!solve_with_guidance(problem, model, options, backend, solution, err) &&
				backend.calls == 1 && solution.status == SolveStatus::Error,
				"an invalid seed assignment was accepted as an incumbent");
	}
	for (bool seed_found : {false, true}) {
		auto model = fresh();
		GuidanceBackend backend;
		backend.exhaust_budget = true;
		if (!seed_found) backend.seed_status = SolveStatus::Unknown;
		SolveOptions short_options;
		short_options.time_limit_seconds = 0.03;
		Solution solution;
		require(solve_with_guidance(problem, model, short_options, backend, solution, err),
				"budget exhaustion should return a truthful solve status");
		require(backend.calls == 1, "exhausted remaining time became an unlimited main solve");
		require(solution.status == (seed_found ? SolveStatus::Feasible : SolveStatus::Unknown) &&
				!solution.best_bound, "budget exhaustion retained a conditional proof or invented a result");
	}
    for (bool seed_found : {false, true}) {
        SolverInterrupt interrupt;
        require(interrupt.installed(), "could not install the test interrupt handler");
        SolverJobControl job(0, Clock::now(), {}, interrupt.flag());
        auto model = fresh();
        GuidanceBackend backend;
        backend.interrupt_seed = true;
        if (!seed_found) backend.seed_status = SolveStatus::Unknown;
        SolveOptions interrupted;
        interrupted.stop_token = job.stop_token();
        Solution solution;
        require(solve_with_guidance(problem, model, interrupted, backend, solution, err) &&
                backend.calls == 1 && !solution.best_bound &&
                solution.status == (seed_found ? SolveStatus::Feasible : SolveStatus::Unknown),
                "Ctrl-C during hint completion started a fresh solve or lost its validated incumbent");
    }

}

void embedded_candidate_checks(const std::filesystem::path &input) {
    std::string parse_error;
    auto object = Json::parse(fixture, parse_error).object_items();
    require(parse_error.empty(), "invalid embedded candidate test fixture");
    const Json timeline = Json::object{
        {"simulation_duration", 1}, {"starts", Json::array{Json::array{1}, Json::array{}}}};
    object["solution"] = Json::object{
        {"event_timeline", timeline}, {"objective", 999}, {"best_bound", 999},
        {"status", "optimal"}, {"solver_version", "old backend"},
        {"settings", Json::object{{"threads", 99}, {"random_seed", 99}, {"time_limit_seconds", 99}}},
        {"resource_timeline", "stale"}, {"uniqueness", Json::object{{"status", "unique"}}}};
    const auto bytes = Json(object).dump();
    primary_status = SolveStatus::Unknown;
    for (const auto bound : std::vector<std::optional<double>>{std::nullopt, 1.75, 2.0}) {
        primary_bound = bound;
        put(input, bytes);
        const auto run = run_cli(input);
        require(run.code == 0, "UNKNOWN solve lost the validated embedded schedule: " + run.error);
        require(fault_backend_calls == 1, "feasible embedded schedule invoked a completion solve");
        require(run.output.find("Embedded solution: validated candidate, objective 1") != std::string::npos &&
                run.output.find("Hint completion:") == std::string::npos,
                "embedded schedule was not validated directly");
        const auto solution = saved_json(input)["solution"];
        require(solution["status"].string_value() == "feasible" && solution["objective"].number_value() == 1,
                "old objective or optimality claim was reused");
        require(solution["best_bound"] == (bound ? Json(*bound) : Json(nullptr)),
                "bound does not belong to the current attempt");
        require(solution["solver_version"].string_value() == "save-test backend" &&
                solution["settings"]["threads"].is_null() &&
                solution["settings"]["random_seed"].is_null() &&
                solution["settings"]["time_limit_seconds"].is_null(),
                "old solver metadata or settings were imported");
        require(solution["event_timeline"] == timeline &&
                solution["resource_timeline"]["levels"]["1"] == Json::array{0, 0, 0},
                "the retained schedule was not replayed from current resources");
        require(!solution.object_items().count("uniqueness"), "old uniqueness claim was retained");
    }
    // A contradictory backend status or bound must not be disguised by a
    // perfectly valid starting schedule.
    for (bool contradictory_bound : {false, true}) {
        primary_status = contradictory_bound ? SolveStatus::Unknown : SolveStatus::Infeasible;
        primary_bound = contradictory_bound ? std::optional<double>{0} : std::nullopt;
        put(input, bytes);
        const auto run = run_cli(input);
        require(run.code != 0 && get(input) == bytes && fault_backend_calls == 1,
                "contradictory solve silently replaced the input with its starting schedule");
        require(run.error.find("contradicts") != std::string::npos,
                "contradictory backend status/bound was not reported");
    }
    // Removing solution is the only operation needed for a genuinely fresh
    // solve; an UNKNOWN response must not invent a candidate from prior runs.
    object.erase("solution");
    const auto fresh = Json(object).dump();
    primary_status = SolveStatus::Unknown;
    primary_bound.reset();
    put(input, fresh);
    const auto run = run_cli(input);
    require(run.code != 0 && get(input) == fresh && fault_backend_calls == 1,
            "a fresh solve reused a candidate from outside its problem document");
    require(run.output.find("Embedded solution") == std::string::npos &&
            run.output.find("Hints:") == std::string::npos,
            "a problem without solution received implicit guidance");
    primary_status = SolveStatus::Feasible;
}
void incumbent_snapshot_checks(const std::filesystem::path &folder,
                               const std::filesystem::path &input) {
    const auto progress = folder / "progress.json", stop = folder / "stop";
    const auto candidate = folder / "incumbent.json", output = folder / "snapshot.json";
    const std::vector<std::string> flags{"--progress-file", progress.string(), "--stop-file", stop.string(),
                                         "--incumbent-file", candidate.string()};
    auto clean = [&] {
        for (const auto &path : {progress, stop, candidate, output}) std::filesystem::remove(path);
    };
    auto wait_for = [&](const std::function<bool()> &ready) {
        const auto deadline = Clock::now() + std::chrono::seconds(4);
        while (!ready() && Clock::now() < deadline) std::this_thread::sleep_for(std::chrono::milliseconds(5));
        require(ready(), "timed out waiting for native incumbent publication");
    };
    clean();
    put(input, fixture);
    during_primary = [&](const NeutralModel &model, const SolveOptions &options, Solution &solution) {
        require(options.on_solution && !options.on_incumbent, "capture did not own scalar publication");
        options.on_solution(solution); // Feasible empty schedule, score zero.
        wait_for([&] { return std::filesystem::exists(candidate); });
        require(get(input) == fixture && !options.stop_token.stop_requested(),
                "capturing a live incumbent modified the input or stopped search");
        require(export_incumbent(input, candidate, output) == 0, "live zero answer could not be exported");
        require(saved_json(output)["solution"]["objective"] == Json(0), "zero incumbent was lost");
        std::filesystem::remove(output);
        solution.var_values.at(model.maps.x_vars.at(0).at(0).idx) = 1;
        solution.objective_value = 1;
        options.on_solution(solution);
        wait_for([&] {
            const auto reported = saved_json(progress)["objective"];
            if (reported == Json(1)) {
                require(saved_json(candidate)["objective"] == Json(1), "progress was ahead of its complete answer");
                return true;
            }
            return false;
        });
        require(export_incumbent(input, candidate, output) == 0, "improved live answer could not be exported");
        const auto answer = saved_json(output)["solution"];
        require(answer["status"] == Json("feasible") && answer["objective"] == Json(1) &&
                answer["resource_timeline"].is_object() && !answer.object_items().count("uniqueness"),
                "snapshot inherited proof claims or omitted independent replay");
        require(get(input) == fixture && !options.stop_token.stop_requested(),
                "export changed live solver state");
    };
    const auto running = run_cli(input, false, flags);
    during_primary = {};
    require(running.code == 0, "live capture failed: " + running.error);
    // Export checks the source model independently; changing solution metadata
    // is harmless, changing requirements or a candidate's score is not.
    const auto valid_candidate = get(candidate);
    put(input, fixture);
    const auto retained_output = get(output);
    expect_stderr("Incumbent export failed: cannot atomically create fresh output file\n", [&] {
        require(export_incumbent(input, candidate, output) != 0 && get(output) == retained_output,
                "export overwrote an existing output");
    });
    std::filesystem::remove(output);
    auto tampered = saved_json(candidate).object_items();
    tampered["objective"] = 2;
    put(candidate, Json(tampered).dump());
    expect_stderr("Incumbent export failed: candidate objective differs from schedule replay\n", [&] {
        require(export_incumbent(input, candidate, output) != 0 && !std::filesystem::exists(output),
                "export accepted a false score");
    });
    tampered = Json::parse(valid_candidate, edited_input).object_items();
    tampered["best_bound"] = 0;
    put(candidate, Json(tampered).dump());
    expect_stderr("Incumbent export failed: candidate bound contradicts schedule replay\n", [&] {
        require(export_incumbent(input, candidate, output) != 0, "export accepted a contradictory bound");
    });
    tampered = Json::parse(valid_candidate, edited_input).object_items();
    tampered["event_timeline"] = Json::object{{"simulation_duration", 1},
        {"starts", Json::array{Json::array{9999}, Json::array{}}}};
    put(candidate, Json(tampered).dump());
    expect_stderr("Incumbent export failed: candidate schedule is invalid: "
                  "EventTimeline::validate_base(..):  unknown event id 9999 at t=0\n", [&] {
        require(export_incumbent(input, candidate, output) != 0, "export accepted an invalid timeline");
    });
    put(candidate, valid_candidate);
    auto changed = saved_json(input).object_items();
    changed["simulation_duration"] = 2;
    put(input, Json(changed).dump());
    expect_stderr("Incumbent export failed: candidate format or original requirements do not match\n", [&] {
        require(export_incumbent(input, candidate, output) != 0, "export accepted different original requirements");
    });

    // A valid saved zero answer is on disk before the backend enters presolve.
    clean();
    auto seeded = Json::parse(fixture, edited_input).object_items();
    seeded["solution"] = Json::object{{"event_timeline", EventTimeline(1).to_json()},
        {"objective", 999}, {"status", "optimal"}, {"uniqueness", Json::object{{"status", "unique"}}}};
    const auto seed_bytes = Json(seeded).dump();
    put(input, seed_bytes);
    primary_status = SolveStatus::Unknown;
    during_primary = [&](const NeutralModel &, const SolveOptions &options, Solution &) {
        require(std::filesystem::exists(candidate) && saved_json(candidate)["objective"] == Json(0),
                "zero seed was not published before search");
        require(export_incumbent(input, candidate, output) == 0 && get(input) == seed_bytes &&
                !options.stop_token.stop_requested(), "seed export changed search or its source");
    };
    const auto seeded_run = run_cli(input, false, flags);
    during_primary = {};
    require(seeded_run.code == 0, "seed capture failed: " + seeded_run.error);
    clean();
    put(input, fixture);
    const auto empty = run_cli(input, false, flags);
    require(empty.code != 0 && !std::filesystem::exists(candidate) && saved_json(progress)["objective"].is_null(),
            "a solve with no incumbent invented an answer");
    primary_status = SolveStatus::Feasible;

    // Reject path aliases and preexisting files without overwriting them.
    clean();
    put(candidate, "existing incumbent");
    require(run_cli(input, false, flags).code != 0 && get(candidate) == "existing incumbent",
            "capture overwrote a preexisting incumbent file");
    clean();
    auto alias_flags = flags;
    alias_flags.back() = input.string();
    require(run_cli(input, false, alias_flags).code != 0 && get(input) == fixture,
            "capture accepted its input as a sidecar path");

    // A rendering failure leaves the last complete candidate and score intact;
    // a burst of queued improvements coalesces to the best, without regression.
    std::vector<double> published;
    expect_stderr("Could not publish incumbent snapshot: injected snapshot validation failure\n", [&] {
        incumbent_snapshot::Publisher<int> publisher(candidate, true,
            [](int &value, std::string &error) -> Json {
                if (value == 2) { error = "injected snapshot validation failure"; return {}; }
                return Json::object{{"objective", value}};
            }, [&](double score) {
                require(saved_json(candidate)["objective"] == Json(score), "score preceded atomic candidate");
                published.push_back(score);
            });
        publisher.submit(1, 1);
        publisher.flush();
        const auto before = get(candidate);
        publisher.submit(2, 2);
        publisher.flush();
        require(get(candidate) == before && published == std::vector<double>{1},
                "failed publication destroyed the previous answer or advanced its score");
        for (int value = 3; value < 100; ++value) publisher.submit(value, value);
        publisher.submit(0, 0);
        publisher.flush();
        require(saved_json(candidate)["objective"] == Json(99) && published.back() == 99,
                "coalesced candidates regressed or failed to flush");
    });
    clean();
    no_temporary_files(folder);
}
} // namespace

std::unique_ptr<ISolverBackend> make_solver(SolverBackend) {
	return std::make_unique<FaultBackend>();
}

std::string cp_sat_solver_version() { return "CP-SAT save-test"; }

int main() {
	std::string pattern = (std::filesystem::temp_directory_path() / "orcas-save-test-XXXXXX").string();
	std::vector<char> name(pattern.begin(), pattern.end());
	name.push_back('\0');
	if (!::mkdtemp(name.data())) {
		std::cerr << "cannot create test directory\n";
		return 1;
	}
	const std::filesystem::path folder(name.data());
	try {
		guidance_checks();
		const auto input = folder / "problem with spaces.json";
        bound_checks(input);
        embedded_candidate_checks(input);
        incumbent_snapshot_checks(folder, input);
        job_budget_checks(folder, input);
        interrupt_checks(input);
		put(input, fixture);
		corrupt_assignment = true;
		const auto rejected = run_cli(input);
		require(rejected.code != 0, "invalid assignment returned success");
		require(rejected.error.find("Invalid solver assignment") != std::string::npos,
				"invalid assignment was not explicitly reported");
		require(get(input) == fixture, "invalid assignment overwrote the original input");
		no_temporary_files(folder);

		corrupt_assignment = false;
		edit_during_solve = input;
		edited_input = fixture + "\n\n";
		const auto concurrent = run_cli(input);
		require(concurrent.code != 0, "concurrent edit returned success");
		require(concurrent.error.find("input changed during the solve") != std::string::npos,
				"concurrent edit was not reported");
		require(get(input) == edited_input, "solver overwrote the edit made during its run");
		no_temporary_files(folder);

		edit_during_solve.reset();
		put(input, fixture);
		require(::chmod(input.c_str(), 0640) == 0, "could not set fixture permissions");
		const auto accepted = run_cli(input);
		require(accepted.code == 0, "valid assignment failed: " + accepted.error);
		std::string parse_error;
		const auto saved = Json::parse(get(input), parse_error);
		require(parse_error.empty(), "accepted result produced malformed JSON");
		require(saved["solution"]["status"].string_value() == "feasible", "result status was not saved");
		require(saved["solution"]["event_timeline"].is_object(), "validated schedule was not saved");
		require(!saved["solution"].object_items().count("uniqueness"), "unrequested uniqueness report was saved");
		struct stat permissions{};
		require(::stat(input.c_str(), &permissions) == 0 && (permissions.st_mode & 0777) == 0640,
				"saving changed the input permissions");
		no_temporary_files(folder);

        put(input, fixture);
        const auto unproved = run_cli(input, true);
        require(unproved.code == 0 && unproved.output.find("Uniqueness: not_checked") != std::string::npos,
                "an unproved primary solution received a uniqueness claim");
        require(get(input) != fixture, "skipped uniqueness prevented saving the validated primary result");
		const auto skipped = saved_json(input)["solution"]["uniqueness"];
		require(skipped["status"].string_value() == "not_checked" && skipped["elapsed_seconds"].is_number() &&
				skipped["elapsed_seconds"].number_value() == 0 &&
				!skipped.object_items().count("alternative_event_timeline") && fault_backend_calls == 1,
				"requested but unproved uniqueness was not saved as not_checked with zero elapsed time");
		uniqueness_save_checks(input);
		no_temporary_files(folder);

		const auto link = folder / "problem-link.json";
		std::filesystem::create_symlink(input, link);
		put(input, fixture);
		const auto linked = run_cli(link);
		require(linked.code == 0, "valid symlink input failed: " + linked.error);
		require(std::filesystem::is_symlink(link), "saving replaced the input symlink");
		require(get(input) != fixture, "saving through a symlink did not update its target");
		no_temporary_files(folder);
		std::filesystem::remove_all(folder);
		std::cout << "Save regression checks passed\n";
		return 0;
	} catch (const std::exception &error) {
		std::cerr << "Save regression failed: " << error.what() << "\n";
		std::filesystem::remove_all(folder);
		return 1;
	}
}
