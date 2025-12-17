#include <cmath>
#include <memory>
#include <string>
#include <vector>
#include <iostream>
#include "solver_highs.hpp"
#include "ortools/linear_solver/linear_solver.h"

bool HighsBackend::Solve(	const NeutralModel &model,
							const SolveOptions &opts,
							Solution &sol,
							std::string &err)
{
	using operations_research::MPSolver;
	using operations_research::MPVariable;
	using operations_research::MPConstraint;
	using operations_research::MPObjective;

	if (model.var_domain.size() != model.var_bounds.size()) {
		err = "NeutralModel malformed: var_domain.size != var_bounds.size";
		return false;
	}

	// Create HiGHS solver via OR-Tools factory.
	std::unique_ptr<MPSolver> solver(MPSolver::CreateSolver("HIGHS"));
	if (!solver) {
		err = "HiGHS solver not available in this OR-Tools build";
		return false;
	}

	if (opts.time_limit_seconds > 0) {
		solver->set_time_limit(static_cast<int64_t>(opts.time_limit_seconds) * 1000);
	}

	if (opts.threads > 0) {
		const absl::Status st = solver->SetNumThreads(opts.threads);
		if (opts.log_to_stdout && !st.ok()) {
			std::cerr << "SetNumThreads ignored/rejected: " << st.ToString() << "\n";
		}
	}

	if (opts.threads > 0) {
		solver->SetNumThreads(opts.threads);
	}

	auto set_highs_kv = [&](const std::string& kv) -> bool {
		// OR-Tools expects solver-specific strings; for many backends newline-separated works.
		const bool ok = solver->SetSolverSpecificParametersAsString(kv + "\n");
		if (opts.log_to_stdout && !ok) {
			std::cerr << "HiGHS rejected solver-specific parameter: " << kv << "\n";
		}
		return ok;
	};

	// Time limit: keep the generic OR-Tools hook, and ALSO try HiGHS-native key.
	// If HiGHS ignores OR-Tools time limits in this build, the native key may work.
	if (opts.time_limit_seconds > 0) {
		solver->set_time_limit(static_cast<int64_t>(opts.time_limit_seconds) * 1000);

		// Try HiGHS time limit key (seconds as double).
		const std::string tl = "time_limit=" + std::to_string(static_cast<double>(opts.time_limit_seconds));
		(void)set_highs_kv(tl);
	}

	// Threads: capture the Status so you KNOW if it was ignored.
	if (opts.threads > 0) {
		const absl::Status st = solver->SetNumThreads(opts.threads);
		if (opts.log_to_stdout && !st.ok()) {
			std::cerr << "HiGHS SetNumThreads rejected: " << st.ToString() << "\n";
		}

		// Also try HiGHS-native thread key (some builds only honor one path).
		(void)set_highs_kv("threads=" + std::to_string(opts.threads));
		if (opts.threads > 1) {
			(void)set_highs_kv("parallel=on");
		}
	}

// Logging: EnableOutput is OR-Tools’ generic switch; HiGHS has output_flag.
// Try both boolean spellings because your build is clearly picky about parsing.
if (opts.log_to_stdout) {
	if (!set_highs_kv("output_flag=true")) {
		(void)set_highs_kv("output_flag=1");
	}
	solver->EnableOutput();
}

	const int n = static_cast<int>(model.var_domain.size());

	// 1) Variables
	std::vector<MPVariable*> vars;
	vars.reserve(n);

	for (int i = 0; i < n; ++i) {
		const auto &b = model.var_bounds[i];
		long long lb_ll = b.first;
		long long ub_ll = b.second;

		if (model.var_domain[i] == Domain::Binary) {
			if (lb_ll < 0) lb_ll = 0;
			if (ub_ll > 1) ub_ll = 1;
		}

		const double lb = static_cast<double>(lb_ll);
		const double ub = static_cast<double>(ub_ll);

		MPVariable *v = solver->MakeIntVar(lb, ub, "");
		if (!v) {
			err = "HiGHS backend failed to create variable";
			return false;
		}
		vars.push_back(v);
	}

	// 2) Constraints
	for (const auto &c : model.constraints) {
		double lb = -solver->infinity();
		double ub = solver->infinity();
		const double rhs = static_cast<double>(c.rhs);

		if (c.sense == '=') {
			lb = rhs; ub = rhs;
		} else if (c.sense == '<') {
			ub = rhs;
		} else if (c.sense == '>') {
			lb = rhs;
		} else {
			err = "unknown constraint sense";
			return false;
		}

		MPConstraint *ct = solver->MakeRowConstraint(lb, ub);
		for (const auto &t : c.terms) {
			const int vidx = t.v.idx;
			if (vidx < 0 || vidx >= n) {
				err = "constraint references invalid VarId";
				return false;
			}
			ct->SetCoefficient(vars[vidx], static_cast<double>(t.coef));
		}
	}

	// 3) Objective
	MPObjective *obj = solver->MutableObjective();
	for (const auto &t : model.objective) {
		const int vidx = t.v.idx;
		if (vidx < 0 || vidx >= n) {
			err = "objective references invalid VarId";
			return false;
		}
		obj->SetCoefficient(vars[vidx], static_cast<double>(t.coef));
	}
	if (model.maximize)	{
		obj->SetMaximization();
	} else {
		obj->SetMinimization();
	}

	// 4) Solve
	const MPSolver::ResultStatus status = solver->Solve();

	const bool feasible =
		(status == MPSolver::OPTIMAL) ||
		(status == MPSolver::FEASIBLE);

	sol.feasible = feasible;
	sol.optimal = (status == MPSolver::OPTIMAL);
	sol.objective_value = feasible ? obj->Value() : 0.0;

	sol.var_values.assign(n, 0);

	if (!feasible) {
		err = "infeasible or solver error";
		return false;
	}

	for (int i = 0; i < n; ++i) {
		const double v = vars[i]->solution_value();
		sol.var_values[i] = static_cast<int>(std::llround(v));
	}

	return true;
}
