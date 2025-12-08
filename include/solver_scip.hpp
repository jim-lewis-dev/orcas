#ifndef SOLVER_SCIP_HPP
#define SOLVER_SCIP_HPP

#include <string>
#include "solver_api.hpp"

// SCIP backend implementing ISolverBackend via OR-Tools MPSolver.
class ScipBackend : public ISolverBackend {
public:
	bool Solve(	const NeutralModel &model,
				const SolveOptions &opts,
				Solution &sol,
				std::string &err) override;
};

#endif
