#ifndef SOLVER_CBC_HPP
#define SOLVER_CBC_HPP

#include <string>
#include "solver_api.hpp"

// CBC backend implementing ISolverBackend via OR-Tools MPSolver.
class CbcBackend : public ISolverBackend {
public:
	bool Solve(	const NeutralModel &model,
				const SolveOptions &opts,
				Solution &sol,
				std::string &err) override;
};

#endif

