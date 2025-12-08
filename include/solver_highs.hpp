#ifndef SOLVER_HIGHS_HPP
#define SOLVER_HIGHS_HPP

#include <string>
#include "solver_api.hpp"

// HiGHS backend implementing ISolverBackend via OR-Tools MPSolver.
class HighsBackend : public ISolverBackend {
public:
	bool Solve(	const NeutralModel &model,
				const SolveOptions &opts,
				Solution &sol,
				std::string &err) override;
};

#endif
