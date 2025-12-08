#include "solver_api.hpp"
#include "solver_cp_sat.hpp"
#include "solver_cbc.hpp"
#include "solver_highs.hpp"

std::unique_ptr<ISolverBackend> make_solver(SolverBackend backend) {
	if (backend == SolverBackend::CP_SAT)	{ return std::make_unique<CPSatBackend>();	}
	if (backend == SolverBackend::CBC)		{ return std::make_unique<CbcBackend>();	}
	if (backend == SolverBackend::HIGHS)	{ return std::make_unique<HighsBackend>();	}
	return nullptr;
}
