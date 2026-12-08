#include <cstdint>
#include <atomic>
#include <string>
#include <vector>
#include <memory>
#include "solver_cp_sat.hpp"
#include "ortools/sat/cp_model.h"
#include "ortools/base/version.h"
#include "ortools/sat/swig_helper.h"
#include <limits>
#include <cmath>

namespace {
template <typename Value>
std::optional<int64_t> exact_objective(const NeutralModel &model, Value value) {
    __int128_t sum = 0;
    for (const auto &term : model.objective) {
        const auto product = static_cast<__int128_t>(term.coef) * value(term);
        if (__builtin_add_overflow(sum, product, &sum)) return std::nullopt;
    }
    if (sum < std::numeric_limits<int64_t>::min() || sum > std::numeric_limits<int64_t>::max())
        return std::nullopt;
    return static_cast<int64_t>(sum);
}

void publish_integer_bound(const operations_research::sat::CpSolverResponse &response,
                           const SolveOptions &options, bool observed_bound = false) {
    using Status = operations_research::sat::CpSolverStatus;
    if (!options.on_exact_upper || (response.status() != Status::FEASIBLE &&
                                    response.status() != Status::OPTIMAL &&
                                    !(observed_bound && response.status() == Status::UNKNOWN))) return;
    // Maximize(expr) negates the original integer coefficients. OR-Tools' response
    // maps its presolved integer bound back to that original expression, including
    // objective substitutions and GCD scaling. A presolve-only response can lack
    // objective metadata; require agreement before publishing a certificate.
    const int64_t lower = response.inner_objective_lower_bound();
    if (lower == std::numeric_limits<int64_t>::min() || (lower == 0 && !observed_bound)) return;
    const int64_t upper = -lower;
    if (static_cast<double>(upper) == response.best_objective_bound())
        options.on_exact_upper(upper);
}
} // namespace

std::string cp_sat_solver_version() {
    return "CP-SAT " + operations_research::OrToolsVersionString();
}

bool CPSatBackend::Solve(const NeutralModel &model,
						 const SolveOptions & opts,
						 Solution &sol,
						 std::string &err)
{
	using operations_research::sat::CpModelBuilder;
	using operations_research::sat::CpSolverResponse;
	using operations_research::sat::CpSolverStatus;
	using operations_research::sat::IntVar;
	using operations_research::sat::LinearExpr;
	using operations_research::sat::SolutionIntegerValue;

	sol = Solution{};
	err.clear();
	sol.solver_version = cp_sat_solver_version();
	auto fail = [&](SolveStatus status, const std::string &message) {
		sol.status = status;
		err = message;
		return false;
	};
	if (opts.threads < 0 || !std::isfinite(opts.time_limit_seconds) || opts.time_limit_seconds < 0 ||
		(opts.random_seed && *opts.random_seed < 0)) {
		return fail(SolveStatus::Error, "Invalid solver option: values must be finite and nonnegative");
	}
	if (opts.stop_token.stop_requested()) {
		if (opts.threads > 0) sol.applied_threads = opts.threads;
		sol.applied_seed = opts.random_seed.value_or(1);
		sol.status = SolveStatus::Unknown;
		err = "Stopped before CP-SAT search";
		return true;
	}
	if (model.var_domain.size() > static_cast<std::size_t>(std::numeric_limits<int>::max())) {
		return fail(SolveStatus::InvalidModel, "NeutralModel has too many variables");
	}
	CpModelBuilder builder;
	if (model.var_domain.size() != model.var_bounds.size()) {
		return fail(SolveStatus::InvalidModel, "NeutralModel malformed: var_domain.size != var_bounds.size");
	}
	if (!validate_solution_hint(model, err)) return fail(SolveStatus::InvalidModel, err);

	// -------------------------------------------------
	// 1. OR-Tools vars for each NeutralModel var
	// -------------------------------------------------
	std::vector<IntVar> vars;
	vars.reserve(model.var_domain.size());

	for (size_t i = 0; i < model.var_domain.size(); ++i) {
		const auto &bounds = model.var_bounds[i];
		const int64_t lb = static_cast<int64_t>(bounds.first);
		const int64_t ub = static_cast<int64_t>(bounds.second);

		// Always create IntVar with explicit domain.
		// For binary vars, clamp to [0,1] and respect tighter bounds (e.g. [0,0]).
		// Respect bounds for binary vars too.
		// This is required for hard-disabling starts via [0,0].
		if (model.var_domain[i] == Domain::Binary) {
			int64_t blb = lb;
			int64_t bub = ub;
			if (blb < 0) blb = 0;
			if (bub > 1) bub = 1;
			if (blb > bub) return fail(SolveStatus::InvalidModel, "Binary variable has an empty domain");
			IntVar v = builder.NewIntVar(operations_research::Domain(blb, bub));
			vars.push_back(v);
		} else {
			if (model.var_domain[i] != Domain::Int || lb > ub) {
				return fail(SolveStatus::InvalidModel, "Integer variable has an invalid domain");
			}
			IntVar v = builder.NewIntVar(operations_research::Domain(lb, ub));
			vars.push_back(v);
		}
	}
	for (const auto &[variable, value] : model.solution_hint) {
		builder.AddHint(vars[variable.idx], value);
	}

	// -------------------------------------------------
	// 2. Linear constraints
	//	sum(term.coef * x[term.v.idx]) (sense) rhs
	// -------------------------------------------------
	for (const auto &c : model.constraints) {
		LinearExpr lhs;

		for (const auto &t : c.terms) {
			const int vidx = t.v.idx;				 // VarId { int idx; }
			if (vidx < 0 || static_cast<std::size_t>(vidx) >= vars.size()) {
				return fail(SolveStatus::InvalidModel, "Constraint references an invalid VarId");
			}
			const int64_t coeff = static_cast<int64_t>(t.coef);
			lhs += coeff * vars[vidx];
		}

		const int64_t rhs = static_cast<int64_t>(c.rhs);

		switch (c.sense) {
			case '=':
				builder.AddEquality(lhs, rhs);
				break;
			case '<':
				builder.AddLessOrEqual(lhs, rhs);
				break;
			case '>':
				builder.AddGreaterOrEqual(lhs, rhs);
				break;
			default:
				return fail(SolveStatus::InvalidModel, "Unknown constraint sense");
		}
	}

	// -------------------------------------------------
	// 3. Objective
	// -------------------------------------------------
	{
		LinearExpr obj;
		for (const auto &t : model.objective) {
			const int vidx = t.v.idx;
			if (vidx < 0 || static_cast<std::size_t>(vidx) >= vars.size()) {
				return fail(SolveStatus::InvalidModel, "Objective references an invalid VarId");
			}
			const int64_t coeff = static_cast<int64_t>(t.coef);
			obj += coeff * vars[vidx];
		}

		if (model.maximize) {
			builder.Maximize(obj);
		} else {
			builder.Minimize(obj);
		}
	}

	// -------------------------------------------------
	// 4. Solve
	//
	// We use SolveCpModel with SatParameters so SolveOptions can control
	// threads/time/logging. This keeps CP-SAT behavior configurable.

	using operations_research::sat::Model;
	using operations_research::sat::SatParameters;
	using operations_research::sat::SolveCpModel;
	using operations_research::sat::NewSatParameters;

	SatParameters p;
	if (opts.threads > 0) {
		p.set_num_search_workers(opts.threads);
		sol.applied_threads = opts.threads;
	}
	if (opts.time_limit_seconds > 0)	p.set_max_time_in_seconds(opts.time_limit_seconds);
	// Keep optimality tied to proof, rather than a user-selected gap tolerance.
	p.set_absolute_gap_limit(0.0);
	p.set_relative_gap_limit(0.0);
	const int seed = opts.random_seed.value_or(1);
	p.set_random_seed(seed);
    // The CLI's stop token covers hint completion, the primary search and
    // uniqueness. Native SIGINT capture would stop just this Solve invocation
    // and swallow the request before the CLI can record it.
    if (opts.stop_token.stop_possible()) p.set_catch_sigint_signal(false);
	sol.applied_seed = seed;
	// Helpful: stream progress lines: bound, incumbent, gap, etc.
	
	
	// NEW: silence or enable logs
	p.set_log_search_progress(opts.log_search_progress);
	p.set_log_subsolver_statistics(opts.log_subsolver_statistics);
	p.set_log_to_stdout(opts.log_to_stdout);	// if false, logs go to stderr

    // The original objective box already gives an integer certificate before
    // either machine finds a schedule. Overflow simply leaves it unavailable.
    if (opts.on_exact_upper && model.maximize) {
        const auto upper = exact_objective(model, [&](const LinearTerm &term) {
            const auto &bounds = model.var_bounds[term.v.idx];
            return term.coef >= 0 ? bounds.second : bounds.first;
        });
        if (upper) opts.on_exact_upper(*upper);
    }
    std::atomic<bool> observed_bound{false};
    CpSolverResponse response;
    if (opts.stop_token.stop_possible() || opts.on_incumbent || opts.on_best_bound || opts.on_solution || opts.on_exact_upper) {
        // SolveWrapper owns the thread-safe time limit from construction. Its
        // StopSearch() can run independently of solution/bound callbacks.
        class IncumbentObserver final : public operations_research::sat::SolutionCallback {
        public:
            IncumbentObserver(const SolveOptions &opts, const std::vector<IntVar> &vars,
                              const Solution &metadata, bool maximize, const std::atomic<bool> &observed)
                : opts_(opts), vars_(vars), metadata_(metadata), maximize_(maximize), observed_(observed) {}
            void OnSolutionCallback() const override {
                if (maximize_) publish_integer_bound(Response(), opts_, observed_.load(std::memory_order_relaxed));
                if (opts_.on_solution) {
                    Solution candidate;
                    candidate.status = SolveStatus::Feasible;
                    candidate.objective_value = ObjectiveValue();
                    candidate.best_bound = BestObjectiveBound();
                    candidate.solver_version = metadata_.solver_version;
                    candidate.applied_threads = metadata_.applied_threads;
                    candidate.applied_seed = metadata_.applied_seed;
                    candidate.var_values.reserve(vars_.size());
                    // Read only during this callback; the publisher receives owned values.
                    for (const auto &var : vars_)
                        candidate.var_values.push_back(SolutionIntegerValue(var.index()));
                    opts_.on_solution(std::move(candidate));
                }
                if (opts_.on_incumbent) opts_.on_incumbent(ObjectiveValue());
            }
        private:
            const SolveOptions &opts_;
            const std::vector<IntVar> &vars_;
            const Solution &metadata_;
            bool maximize_;
            const std::atomic<bool> &observed_;
        } observer(opts, vars, sol, model.maximize, observed_bound);
        operations_research::sat::SolveWrapper search;
        search.SetParameters(p);
        if (opts.on_incumbent || opts.on_solution || opts.on_exact_upper) search.AddSolutionCallback(observer);
        if (opts.on_best_bound || opts.on_exact_upper) search.AddBestBoundCallback([&](double bound) {
            observed_bound.store(true, std::memory_order_relaxed);
            if (opts.on_best_bound) opts.on_best_bound(bound);
        });
        std::stop_callback interrupt(opts.stop_token, [&] { search.StopSearch(); });
        response = search.Solve(builder.Build());
    } else {
        Model m;
        m.Add(NewSatParameters(p));
        response = SolveCpModel(builder.Build(), &m);
    }

	if (model.maximize) publish_integer_bound(response, opts, observed_bound.load(std::memory_order_relaxed));
	switch (response.status()) {
		case CpSolverStatus::OPTIMAL: sol.status = SolveStatus::Optimal; break;
		case CpSolverStatus::FEASIBLE: sol.status = SolveStatus::Feasible; break;
		case CpSolverStatus::INFEASIBLE: sol.status = SolveStatus::Infeasible; break;
		case CpSolverStatus::UNKNOWN:
            sol.status = SolveStatus::Unknown;
            err = "CP-SAT returned UNKNOWN; no definitive solve result";
            if (!response.solution_info().empty()) err += ": " + response.solution_info();
            break;
		case CpSolverStatus::MODEL_INVALID:
			return fail(SolveStatus::InvalidModel, "CP-SAT rejected the model: " + response.solution_info());
		default:
			return fail(SolveStatus::Error, "CP-SAT returned an unsupported solve status");
	}
	if (!sol.has_solution()) return true;
	sol.var_values.reserve(vars.size());
	for (const auto &var : vars) {
		sol.var_values.push_back(SolutionIntegerValue(response, var));
	}
	sol.objective_value = response.objective_value();
	if (!std::isfinite(sol.objective_value)) {
		sol.var_values.clear();
		return fail(SolveStatus::Error, "CP-SAT returned a non-finite objective");
	}
    if (opts.on_exact_upper && model.maximize && sol.status == SolveStatus::Optimal) {
        // Presolve can eliminate the objective entirely. A native optimal
        // assignment still gives its exact score in the original model.
        const auto score = exact_objective(model, [&](const LinearTerm &term) {
            return sol.var_values[term.v.idx];
        });
        if (score) opts.on_exact_upper(*score);
    }
	sol.best_bound = response.best_objective_bound();
	return true;
}
