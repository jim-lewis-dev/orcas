#include <cmath>
#include <memory>
#include <string>
#include <vector>

#include "solver_cbc.hpp"
#include "ortools/linear_solver/linear_solver.h"

bool CbcBackend::Solve(	const NeutralModel &model,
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

	// Create CBC solver via OR-Tools factory.
	std::unique_ptr<MPSolver> solver(MPSolver::CreateSolver("CBC"));
	if (!solver) {
		err = "CBC solver not available in this OR-Tools build";
		return false;
	}

	// Optional, safe-ish controls. If your OR-Tools build lacks these,
	// comment them out.
	if (opts.time_limit_seconds > 0) {
		solver->set_time_limit(static_cast<int64_t>(opts.time_limit_seconds) * 1000);
	}

	if (opts.threads > 0) {
		const absl::Status st = solver->SetNumThreads(opts.threads);
		if (opts.log_to_stdout && !st.ok()) {
			std::cerr << "SetNumThreads ignored/rejected: " << st.ToString() << "\n";
		}
	}

	if (opts.log_to_stdout) {
		// Let underlying CBC/OR-Tools print its progress and stats.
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
			// Respect bounds for restricted starts.
			if (lb_ll < 0) lb_ll = 0;
			if (ub_ll > 1) ub_ll = 1;
		}

		const double lb = static_cast<double>(lb_ll);
		const double ub = static_cast<double>(ub_ll);

		// Name is optional; keep empty to avoid noise.
		MPVariable *v = nullptr;
		if (model.var_domain[i] == Domain::Binary) {
			v = solver->MakeIntVar(lb, ub, "");
		} else {
			v = solver->MakeIntVar(lb, ub, "");
		}

		if (!v) {
			err = "CBC backend failed to create variable";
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
