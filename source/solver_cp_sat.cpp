#include <cstdint>
#include <string>
#include <vector>
#include <memory>
#include "solver_cp_sat.hpp"
#include "ortools/sat/cp_model.h"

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
	using operations_research::sat::Solve;
	using operations_research::sat::SolutionIntegerValue;

	CpModelBuilder builder;
	if (model.var_domain.size() != model.var_bounds.size()) {
		err = "NeutralModel malformed: var_domain.size != var_bounds.size";
		return false;
	}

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
		// For binary vars, force [0,1] instead of using BoolVar.
		if (model.var_domain[i] == Domain::Binary) {
			IntVar v = builder.NewIntVar(operations_research::Domain(0, 1));
			vars.push_back(v);
		} else {
			IntVar v = builder.NewIntVar(operations_research::Domain(lb, ub));
			vars.push_back(v);
		}
	}

	// -------------------------------------------------
	// 2. Linear constraints
	//	sum(term.coef * x[term.v.idx]) (sense) rhs
	// -------------------------------------------------
	for (const auto &c : model.constraints) {
		LinearExpr lhs;

		for (const auto &t : c.terms) {
			const int vidx = t.v.idx;				 // VarId { int idx; }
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
				err = "unknown constraint sense";
				return false;
		}
	}

	// -------------------------------------------------
	// 3. Objective
	// -------------------------------------------------
	{
		LinearExpr obj;
		for (const auto &t : model.objective) {
			const int vidx = t.v.idx;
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
	// NOTE: We're using the simple Solve(model_proto) path,
	// which uses default CP-SAT params. Later you can
	// reintroduce advanced parameters with SolveCpModel()
	// and SatParameters if you want tuning.
	// -------------------------------------------------
	//CpSolverResponse response = Solve(builder.Build());

	// --- new ---
	using operations_research::sat::Model;
	using operations_research::sat::SatParameters;
	using operations_research::sat::SolveCpModel;
	using operations_research::sat::NewSatParameters;

	Model m;
	SatParameters p;
	if (opts.threads > 0)			p.set_num_search_workers(opts.threads);
	if (opts.time_limit_seconds > 0)	p.set_max_time_in_seconds(opts.time_limit_seconds);
	// If you ever want to allow early stop when within a gap, set these > 0:
	if (opts.mip_gap > 0.0)		 p.set_absolute_gap_limit(opts.mip_gap);
	// Optional: different search path
	if (opts.random_seed > 0)		p.set_random_seed(opts.random_seed);
	// Helpful: stream progress lines: bound, incumbent, gap, etc.
	
	
	// NEW: silence or enable logs
	p.set_log_search_progress(opts.log_search_progress);
	p.set_log_subsolver_statistics(opts.log_subsolver_statistics);
	p.set_log_to_stdout(opts.log_to_stdout);	// if false, logs go to stderr

	m.Add(NewSatParameters(p));

	CpSolverResponse response = SolveCpModel(builder.Build(), &m);

	CpSolverStatus status = response.status();
	bool feasible =
		(status == operations_research::sat::CpSolverStatus::OPTIMAL) ||
		(status == operations_research::sat::CpSolverStatus::FEASIBLE);

	sol.feasible = feasible;
	sol.optimal = (status == operations_research::sat::CpSolverStatus::OPTIMAL);

	sol.var_values.clear();
	sol.var_values.resize(vars.size(), 0);

	if (feasible) {
		for (size_t i = 0; i < vars.size(); ++i) {
			const long long v = SolutionIntegerValue(response, vars[i]);
			sol.var_values[i] = static_cast<int>(v);
		}

		// objective_value() is double in CP-SAT
		sol.objective_value = response.objective_value();

		return true;
	} else {
		err = "infeasible or solver error";
		return false;
	}
}

// Factory that the rest of the code calls
std::unique_ptr<ISolverBackend> make_solver(SolverBackend backend) {
	if (backend == SolverBackend::CP_SAT) {
		return std::make_unique<CPSatBackend>();
	}
	return nullptr;
}

