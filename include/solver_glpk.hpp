#ifndef SOLVER_GLPK_HPP
#define SOLVER_GLPK_HPP

#include <string>
#include "solver_api.hpp"

// GLPK backend implementing ISolverBackend via OR-Tools MPSolver.
class GlpkBackend : public ISolverBackend {
public:
	bool Solve(	const NeutralModel &model,
				const SolveOptions &opts,
				Solution &sol,
				std::string &err) override;
};

#endif
