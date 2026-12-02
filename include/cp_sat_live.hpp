#ifndef ORCAS_CP_SAT_LIVE_HPP
#define ORCAS_CP_SAT_LIVE_HPP

#include <memory>
#include <atomic>
#include <mutex>
#include <optional>
#include <string>
#include <vector>
#include "solver_api.hpp"
#include "ortools/sat/cp_model.pb.h"
#include "ortools/sat/model.h"
#include "ortools/sat/synchronization.h"

namespace orcas_cp_sat {

struct ExchangeState {
    std::mutex mutex;
    const SolveOptions* options = nullptr;
    bool maximize = true;
    std::optional<Solution> external_best;
    std::optional<double> imported_bound;
    bool cutoff_applied = false;
    std::atomic<bool> search_started = false;
    std::string presolved_id;
    std::vector<std::int64_t> pending_native_values;
    std::atomic<std::uint64_t> pool_selections = 0;
    SharedSearchStats stats;
    std::string error;
};

// Registered before native solving starts; the generated pinned solver
// attaches the exchange only once its presolved variable/objective maps exist.
struct ExchangeConfig {
    std::shared_ptr<ExchangeState> state;
};

class LiveExchange {
public:
    virtual ~LiveExchange() = default;
};

std::unique_ptr<LiveExchange> start_live_exchange(
    const operations_research::sat::CpModelProto& original,
    const operations_research::sat::CpModelProto& presolved,
    const std::vector<int>& postsolve_mapping,
    operations_research::sat::SharedResponseManager* response,
    operations_research::sat::Model* model,
    operations_research::sat::SharedBoundsManager* bounds = nullptr,
    operations_research::sat::SharedClausesManager* clauses = nullptr);

// Use the same seed for the initial presolve of all participants. Restore the
// participant's search seed before constructing its native subsolver portfolio.
void set_phase_seed(operations_research::sat::Model* model, bool presolving);

std::atomic<std::uint64_t>* selection_counter(operations_research::sat::Model* model);

// Called by the native main thread after its global model setup is complete.
void activate_live_exchange(operations_research::sat::Model* model);

}  // namespace orcas_cp_sat

namespace operations_research::sat {
CpSolverResponse OrcasSolveCpModel(const CpModelProto& model_proto, Model* model);
}

#endif
