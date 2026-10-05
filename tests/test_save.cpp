// Fault-inject the CLI boundary: rejected results and concurrent edits must not overwrite input.
// Build without OR-Tools:
// g++ -std=c++20 -Iinclude -Ithird_party/json11 tests/test_save.cpp third_party/json11/json11.cpp -o build/test_save

#define main orcas_main
#include "../source/main.cpp"
#undef main

#include <memory>
#include <optional>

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

Run run_cli(const std::filesystem::path &input) {
	std::vector<std::string> arguments{"orcas", input.string(), "--threads", "1"};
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
