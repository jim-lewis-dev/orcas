#include <cstdint>
#include <string>
#include <vector>
#include <memory>
#include "solver_cp_sat.hpp"
#include "cp_sat_live.hpp"
#include "ortools/sat/cp_model.h"
#include "ortools/base/version.h"
#include "ortools/sat/swig_helper.h"
#include <limits>
#include <cmath>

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
		(opts.random_seed && *opts.random_seed < 0) ||
        (opts.common_presolve_seed && *opts.common_presolve_seed < 0)) {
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

    CpSolverResponse response;
    std::shared_ptr<orcas_cp_sat::ExchangeState> exchange;
    if (opts.poll_shared || opts.common_presolve_seed) {
        exchange = std::make_shared<orcas_cp_sat::ExchangeState>();
        exchange->options = &opts;
        exchange->maximize = model.maximize;
        Model native;
        native.Add(NewSatParameters(p));
        native.GetOrCreate<orcas_cp_sat::ExchangeConfig>()->state = exchange;
        if (opts.on_solution || opts.on_incumbent) {
            native.Add(operations_research::sat::NewFeasibleSolutionObserver(
                [&](const CpSolverResponse& current) {
                    if (opts.on_solution) {
                        Solution candidate;
                        candidate.status = SolveStatus::Feasible;
                        candidate.objective_value = current.objective_value();
                        candidate.best_bound = current.best_objective_bound();
                        candidate.solver_version = sol.solver_version;
                        candidate.applied_threads = sol.applied_threads;
                        candidate.applied_seed = sol.applied_seed;
                        candidate.var_values.assign(current.solution().begin(), current.solution().end());
                        // A cutoff-only import may leave the native repository
                        // holding an older candidate. Do not publish a bound
                        // below the externally validated best schedule.
                        {
                            std::lock_guard lock(exchange->mutex);
                            if (!exchange->pending_native_values.empty()) {
                                candidate.presolved_values = std::move(exchange->pending_native_values);
                                candidate.presolved_id = exchange->presolved_id;
                            }
                            if (exchange->external_best && model.maximize)
                                candidate.best_bound = std::max(*candidate.best_bound,
                                    exchange->external_best->objective_value);
                        }
                        opts.on_solution(std::move(candidate));
                    }
                    if (opts.on_incumbent) opts.on_incumbent(current.objective_value());
                }));
        }
        if (opts.on_best_bound) {
            native.Add(operations_research::sat::NewBestBoundCallback([&](double bound) {
                {
                    std::lock_guard lock(exchange->mutex);
                    if (exchange->external_best && model.maximize)
                        bound = std::max(bound, exchange->external_best->objective_value);
                }
                opts.on_best_bound(bound);
            }));
        }
        auto* time_limit = native.GetOrCreate<operations_research::sat::ModelSharedTimeLimit>();
        std::stop_callback interrupt(opts.stop_token, [time_limit] { time_limit->Stop(); });
        try {
            response = operations_research::sat::OrcasSolveCpModel(builder.Build(), &native);
        } catch (const std::exception& error) {
            return fail(SolveStatus::Error, std::string("Live CP-SAT exchange failed: ") + error.what());
        }
        if (!exchange->error.empty()) return fail(SolveStatus::Error, exchange->error);
    } else if (opts.stop_token.stop_possible() || opts.on_incumbent || opts.on_best_bound || opts.on_solution) {
        // SolveWrapper owns the thread-safe time limit from construction. Its
        // StopSearch() can run independently of solution/bound callbacks.
        class IncumbentObserver final : public operations_research::sat::SolutionCallback {
        public:
            IncumbentObserver(const SolveOptions &opts, const std::vector<IntVar> &vars,
                              const Solution &metadata) : opts_(opts), vars_(vars), metadata_(metadata) {}
            void OnSolutionCallback() const override {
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
        } observer(opts, vars, sol);
        operations_research::sat::SolveWrapper search;
        search.SetParameters(p);
        if (opts.on_incumbent || opts.on_solution) search.AddSolutionCallback(observer);
        if (opts.on_best_bound) search.AddBestBoundCallback(opts.on_best_bound);
        std::stop_callback interrupt(opts.stop_token, [&] { search.StopSearch(); });
        response = search.Solve(builder.Build());
    } else {
        Model m;
        m.Add(NewSatParameters(p));
        response = SolveCpModel(builder.Build(), &m);
    }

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

    if (exchange && exchange->external_best) {
        const bool external_better = !sol.has_solution() ||
            (model.maximize ? exchange->external_best->objective_value > response.objective_value() :
                              exchange->external_best->objective_value < response.objective_value());
        if (external_better) {
            const bool proved = response.status() == CpSolverStatus::OPTIMAL ||
                (response.status() == CpSolverStatus::INFEASIBLE && exchange->cutoff_applied);
            const auto version = sol.solver_version;
            const auto threads = sol.applied_threads;
            const auto applied_seed = sol.applied_seed;
            sol = *exchange->external_best;
            sol.solver_version = version;
            sol.applied_threads = threads;
            sol.applied_seed = applied_seed;
            sol.status = proved ? SolveStatus::Optimal : SolveStatus::Feasible;
            if (proved) sol.best_bound = sol.objective_value;
            else if (std::isfinite(response.best_objective_bound()))
                sol.best_bound = model.maximize ? std::max(sol.objective_value, response.best_objective_bound()) :
                                                 std::min(sol.objective_value, response.best_objective_bound());
            err.clear();
            return true;
        }
    }
	if (!sol.has_solution()) return true;
	sol.var_values.reserve(vars.size());
	for (const auto &var : vars) {
		sol.var_values.push_back(SolutionIntegerValue(response, var));
	}
    if (exchange && !exchange->pending_native_values.empty()) {
        sol.presolved_values = std::move(exchange->pending_native_values);
        sol.presolved_id = exchange->presolved_id;
    }
	sol.objective_value = response.objective_value();
	if (!std::isfinite(sol.objective_value)) {
		sol.var_values.clear();
		return fail(SolveStatus::Error, "CP-SAT returned a non-finite objective");
	}
	sol.best_bound = response.best_objective_bound();
	return true;
}
