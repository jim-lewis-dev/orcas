// Fault-inject the CLI boundary: rejected results and concurrent edits must not overwrite input.
// Build without OR-Tools:
// g++ -std=c++20 -Iinclude -Ithird_party/json11 tests/test_save.cpp third_party/json11/json11.cpp -o build/test_save

#define main orcas_main
#include "../source/main.cpp"
#undef main

#include <memory>
#include <optional>
#include <thread>

namespace {
bool corrupt_assignment = false;
std::optional<std::filesystem::path> edit_during_solve;
std::string edited_input;

void require(bool condition, const std::string &message) {
	if (!condition) throw std::runtime_error(message);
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
	bool Solve(const NeutralModel &model, const SolveOptions &, Solution &sol, std::string &) override {
		// The small fixture permits an empty schedule and has zero initial resource levels.
		sol.status = SolveStatus::Feasible;
		sol.var_values.assign(model.var_bounds.size(), 0);
		sol.objective_value = 0;
		sol.solver_version = "save-test backend";
		if (corrupt_assignment) sol.var_values.at(model.maps.x_vars.at(0).at(0).idx) = 2;
		if (edit_during_solve) put(*edit_during_solve, edited_input);
		return true;
	}
};

struct Run {
	int code;
	std::string output, error;
};

Run run_cli(const std::filesystem::path &input, bool uniqueness = false) {
	std::vector<std::string> arguments{"orcas", input.string(), "--threads", "1"};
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
}
} // namespace

std::unique_ptr<ISolverBackend> make_solver(SolverBackend) {
	return std::make_unique<FaultBackend>();
}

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
		struct stat permissions{};
		require(::stat(input.c_str(), &permissions) == 0 && (permissions.st_mode & 0777) == 0640,
				"saving changed the input permissions");
		no_temporary_files(folder);

        put(input, fixture);
        const auto unproved = run_cli(input, true);
        require(unproved.code == 0 && unproved.output.find("Uniqueness: not_checked") != std::string::npos,
                "an unproved primary solution received a uniqueness claim");
        require(get(input) != fixture, "skipped uniqueness prevented saving the validated primary result");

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
