#include "solver_api.hpp"
#include "solver_cp_sat.hpp"
#include "solver_cbc.hpp"
#include "solver_highs.hpp"
#include "solver_glpk.hpp"
#include "solver_scip.hpp"

std::unique_ptr<ISolverBackend> make_solver(SolverBackend backend) {
	if (backend == SolverBackend::CP_SAT)	{ return std::make_unique<CPSatBackend>();	}
	if (backend == SolverBackend::CBC)		{ return std::make_unique<CbcBackend>();	}
	if (backend == SolverBackend::HIGHS)	{ return std::make_unique<HighsBackend>();	}
	if (backend == SolverBackend::GLPK)		{ return std::make_unique<GlpkBackend>();	}
	if (backend == SolverBackend::SCIP)		{ return std::make_unique<ScipBackend>();	}
	return nullptr;
}
