#ifndef SOLVER_API_HPP
#define SOLVER_API_HPP

#include <vector>
#include <string>
#include <utility>
#include <memory>
#include <unordered_map>
#include <cstdint>
#include <optional>
#include <functional>
#include <stop_token>
#include <tuple>

//---------------------------------------------------------------------
// 1. Core Solver API Definitions
//---------------------------------------------------------------------

enum class SolverBackend { CP_SAT, CBC, HIGHS , GLPK, SCIP };

// Metadata is available before presolve, including for a validated starting answer.
std::string cp_sat_solver_version();

// Capabilities of the pinned OR-Tools adapters, rather than of the native
// solvers in general. Hints guide search and do not constrain the answer.
inline bool backend_supports_solution_hint(SolverBackend backend) {
	// The pinned HiGHS proto hint path crashes with a nonempty assignment.
	return backend == SolverBackend::CP_SAT || backend == SolverBackend::SCIP;
}

struct Solution;

// Live cooperation exchanges use the original NeutralModel variable order.
// A candidate is checked again by the receiving native solver before use.
struct SharedSearchFacts {
	std::string identity;
	std::vector<std::tuple<int, std::int64_t, std::int64_t>> bounds;
	std::vector<std::pair<int, int>> clauses;
	// Unproven until the receiver certifies the suggested range under its own objective cutoff.
	std::vector<std::tuple<int, std::int64_t, std::int64_t>> suggestions;
};

struct SharedSearchUpdate {
	std::uint64_t revision = 0;
	std::optional<std::int64_t> objective;
	std::optional<double> upper_bound;
	std::vector<std::int64_t> values;
	std::vector<std::int64_t> presolved_values;
	std::string presolved_id;
	SharedSearchFacts facts;
};

struct SharedSearchStats {
	std::uint64_t received_updates = 0;
	std::uint64_t imported_solutions = 0;
	std::uint64_t imported_bounds = 0;
	std::uint64_t imported_cutoffs = 0;
	std::uint64_t rejected_updates = 0;
	std::uint64_t stale_updates = 0;
	std::uint64_t imported_variable_bounds = 0;
	std::uint64_t imported_clauses = 0;
	std::uint64_t fact_candidates = 0;
	std::uint64_t fact_certified = 0;
	std::uint64_t fact_suggestions = 0;
	std::uint64_t imported_conditional_bounds = 0;
	std::uint64_t conditional_probes = 0;
	std::uint64_t conditional_proofs = 0;
	std::uint64_t suggestions_already_known = 0;
	std::uint64_t mismatched_facts = 0;
	std::uint64_t pool_selections = 0;
	std::optional<std::int64_t> last_candidate_score;
	std::string last_candidate_action;
	bool operator==(const SharedSearchStats&) const = default;
};

struct SolveOptions {
	SolverBackend backend = SolverBackend::CP_SAT;
	int threads = 0;			   // 0 = solver default
	double time_limit_seconds = 0;	// 0 = unlimited; fractional remaining budget allowed
	std::optional<int> random_seed; // unset = backend default
	std::optional<int> common_presolve_seed; // cooperative presolve uses common coordinates; search keeps its own seed
	// NEW: logging controls
	bool log_search_progress = false;	   // huge per-iteration feed
	bool log_subsolver_statistics = false;  // the long Task timing / SAT stats blocks
	bool log_to_stdout = false;			 // route logs to stdout; otherwise stderr
	// Optional CP-SAT search observers, in public objective units.
	std::function<void(double)> on_incumbent;
	std::function<void(double)> on_best_bound;
	// Opt-in owned CP-SAT assignment. The observer must not retain callback state.
	std::function<void(Solution)> on_solution;
	// Each cooperative CP-SAT task polls its own mailbox. A region can import
	// only information valid under that task's restrictions.
	std::function<std::optional<SharedSearchUpdate>()> poll_shared;
	std::function<void(const SharedSearchStats&)> on_shared_stats;
	std::stop_token stop_token;
	bool import_schedule = true;
	bool share_variable_bounds = false;
	bool share_clauses = false;
	std::function<void(const SharedSearchFacts&)> on_shared_facts;
};

struct VarId {
	int idx = -1;
	bool operator==(const VarId &o) const noexcept { return idx == o.idx; }
};

struct LinearTerm { VarId v; int coef; };

struct LinearConstraint {
	std::vector<LinearTerm> terms;
	long long rhs;
	char sense; // '=', '<', '>'
};

// Domain types
enum class Domain { Binary, Int };

//---------------------------------------------------------------------
// 2. Neutral (engine-agnostic) Model
//---------------------------------------------------------------------
struct NeutralModel {
	int T = 0;
	int R = 0;
	int E = 0;

	struct Maps {
		std::vector<int> res_ids;  // index -> resource_id
		std::vector<int> evt_ids;  // index -> event_id
		std::vector<std::vector<VarId>> x_vars; // event/time
		std::vector<std::vector<VarId>> L_vars; // resource/time
	} maps;

	std::vector<LinearConstraint> constraints;
	std::vector<LinearTerm> objective;
	bool maximize = true;

	// debug_var_name/var_domain/var_bounds are aligned by VarId.idx.
	std::vector<std::string> debug_var_name;
	std::vector<Domain> var_domain;
	std::vector<std::pair<long long,long long>> var_bounds;
	std::vector<std::pair<VarId, std::int64_t>> solution_hint;
};

// Validate even for an adapter without native hint support. An assignment may
// violate constraints (it is guidance), but must refer to distinct variables
// and assign values in their domains.
inline bool validate_solution_hint(const NeutralModel &model, std::string &err) {
	err.clear();
	if (model.var_domain.size() != model.var_bounds.size()) {
		err = "NeutralModel malformed: invalid variable arrays";
		return false;
	}
	if (model.solution_hint.empty()) return true;
	std::vector<bool> seen(model.var_domain.size(), false);
	for (const auto &[variable, value] : model.solution_hint) {
		if (variable.idx < 0 || static_cast<std::size_t>(variable.idx) >= seen.size()) {
			err = "Solution hint references an invalid VarId";
			return false;
		}
		if (seen[variable.idx]) {
			err = "Solution hint assigns the same VarId more than once";
			return false;
		}
		seen[variable.idx] = true;
		const auto [lower, upper] = model.var_bounds[variable.idx];
		const auto domain = model.var_domain[variable.idx];
		if ((domain != Domain::Binary && domain != Domain::Int) ||
			value < lower || value > upper ||
			(domain == Domain::Binary && (value < 0 || value > 1))) {
			err = "Solution hint value is outside its variable domain";
			return false;
		}
	}
	return true;
}

//---------------------------------------------------------------------
// 3. Generic Solution Container
//---------------------------------------------------------------------
enum class SolveStatus { Optimal, Feasible, Infeasible, Unbounded, Unknown, InvalidModel, Error };

inline const char *solve_status_name(SolveStatus status) {
	switch (status) {
		case SolveStatus::Optimal: return "optimal";
		case SolveStatus::Feasible: return "feasible";
		case SolveStatus::Infeasible: return "infeasible";
		case SolveStatus::Unbounded: return "unbounded";
		case SolveStatus::Unknown: return "unknown";
		case SolveStatus::InvalidModel: return "invalid_model";
		case SolveStatus::Error: return "error";
	}
	return "error";
}

struct Solution {
	SolveStatus status = SolveStatus::Unknown;
	double objective_value = 0.0;
	std::optional<double> best_bound;
	std::vector<std::int64_t> var_values; // aligned with var indices
	std::string solver_version;
	std::optional<int> applied_threads;
	std::optional<int> applied_seed;
	std::vector<std::int64_t> presolved_values;
	std::string presolved_id;

	bool has_solution() const {
		return status == SolveStatus::Optimal || status == SolveStatus::Feasible;
	}
};

//---------------------------------------------------------------------
// 4. Backend Interface
//---------------------------------------------------------------------
class ISolverBackend {
public:
	virtual ~ISolverBackend() = default;
	virtual bool Solve(	const NeutralModel &model,
						const SolveOptions &opts,
						Solution &sol,
						std::string &err) = 0;
};

//---------------------------------------------------------------------
// 5. Backend Factory (stub)
//---------------------------------------------------------------------
std::unique_ptr<ISolverBackend> make_solver(SolverBackend backend);

#endif
