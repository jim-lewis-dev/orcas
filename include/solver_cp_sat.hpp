#ifndef SOLVER_CP_SAT_HPP
#define SOLVER_CP_SAT_HPP

#include <memory>
#include <string>
#include "solver_api.hpp"

// CP-SAT backend implementing ISolverBackend
class CPSatBackend : public ISolverBackend {
public:
	bool Solve(	const NeutralModel &model,
				const SolveOptions &opts,
				Solution &sol,
				std::string &err) override;
};

#endif
