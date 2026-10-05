#ifndef SOLVER_API_HPP
#define SOLVER_API_HPP

#include <vector>
#include <string>
#include <utility>
#include <memory>
#include <unordered_map>
#include <cstdint>
#include <optional>

//---------------------------------------------------------------------
// 1. Core Solver API Definitions
//---------------------------------------------------------------------

enum class SolverBackend { CP_SAT, CBC, HIGHS , GLPK, SCIP };

struct SolveOptions {
	SolverBackend backend = SolverBackend::CP_SAT;
	int threads = 0;			   // 0 = solver default
	int time_limit_seconds = 0;	// 0 = unlimited
	std::optional<int> random_seed; // unset = backend default
	// NEW: logging controls
	bool log_search_progress = false;	   // huge per-iteration feed
	bool log_subsolver_statistics = false;  // the long Task timing / SAT stats blocks
	bool log_to_stdout = false;			 // route logs to stdout; otherwise stderr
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
};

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
