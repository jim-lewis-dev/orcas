#include "cp_sat_live.hpp"

#include <algorithm>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <limits>
#include <thread>
#include "ortools/sat/cp_model_checker.h"
#include "ortools/sat/cp_model_utils.h"
#include "ortools/sat/integer_base.h"
#include "ortools/sat/util.h"

namespace orcas_cp_sat {
namespace {

using operations_research::sat::CpModelProto;
using operations_research::sat::CpObjectiveProto;
using operations_research::sat::IntegerValue;
using operations_research::sat::SharedResponseManager;
using operations_research::sat::SolutionIsFeasible;
__extension__ using Wide = __int128;

Wide ceil_div(Wide numerator, Wide denominator) {
    Wide quotient = numerator / denominator;
    if (numerator % denominator > 0) ++quotient;
    return quotient;
}

std::optional<std::int64_t> unscale_integer(const CpObjectiveProto& objective,
                                           Wide original_inner) {
    const auto scale = objective.integer_scaling_factor() == 0 ? 1 : objective.integer_scaling_factor();
    if (scale <= 0) return std::nullopt;
    const Wide after = objective.integer_scaling_factor() == 0 ? 0 : objective.integer_after_offset();
    const Wide result = ceil_div(original_inner - after, scale) -
                        objective.integer_before_offset();
    if (result <= std::numeric_limits<std::int64_t>::min() ||
        result >= std::numeric_limits<std::int64_t>::max()) return std::nullopt;
    return static_cast<std::int64_t>(result);
}

std::optional<std::int64_t> exact_objective(const CpModelProto& original,
                                           const std::vector<std::int64_t>& values) {
    Wide sum = 0;
    for (int i = 0; i < original.objective().vars_size(); ++i) {
        const int index = original.objective().vars(i);
        if (index < 0 || static_cast<std::size_t>(index) >= values.size()) return std::nullopt;
        sum += Wide(original.objective().coeffs(i)) * values[index];
    }
    if (sum <= std::numeric_limits<std::int64_t>::min() ||
        sum >= std::numeric_limits<std::int64_t>::max()) return std::nullopt;
    return static_cast<std::int64_t>(sum);
}

class NativeExchange final : public LiveExchange {
public:
    NativeExchange(const CpModelProto& original, const CpModelProto& presolved,
                   const std::vector<int>& mapping, SharedResponseManager* response,
                   operations_research::sat::Model* model,
                   std::shared_ptr<ExchangeState> state)
        : original_(original), presolved_(presolved), mapping_(mapping), response_(response),
          time_limit_(model->GetOrCreate<operations_research::sat::ModelSharedTimeLimit>()),
          state_(std::move(state)) {
        // A previously shared incumbent should seed the native portfolio before
        // its first search task. Later exchanges use the independent thread.
        if (auto update = state_->options->poll_shared()) apply(*update);
        thread_ = std::jthread([this](std::stop_token stop) { run(stop); });
    }

    ~NativeExchange() override {
        thread_.request_stop();
        wake_.notify_all();
        thread_.join();
    }

private:
    void publish_stats() {
        if (state_->options->on_shared_stats) state_->options->on_shared_stats(state_->stats);
    }

    void apply(const SharedSearchUpdate& update) {
        auto& stats = state_->stats;
        ++stats.received_updates;
        if (update.revision <= revision_) {
            ++stats.stale_updates;
            publish_stats();
            return;
        }
        revision_ = update.revision;
        const bool has_candidate = update.objective.has_value();
        std::optional<std::int64_t> original_inner;
        if (has_candidate) {
            if (update.values.size() != static_cast<std::size_t>(original_.variables_size()) ||
                !SolutionIsFeasible(original_, update.values)) {
                ++stats.rejected_updates;
                publish_stats();
                return;
            }
            original_inner = exact_objective(original_, update.values);
            if (!original_inner ||
                (state_->maximize ? -Wide(*original_inner) : Wide(*original_inner)) != *update.objective) {
                ++stats.rejected_updates;
                publish_stats();
                return;
            }
        } else if (!update.values.empty()) {
            ++stats.rejected_updates;
            publish_stats();
            return;
        }
        if (update.upper_bound && (!std::isfinite(*update.upper_bound) ||
            std::abs(*update.upper_bound) > 9007199254740991.0 ||
            (update.objective && *update.upper_bound < *update.objective))) {
            ++stats.rejected_updates;
            publish_stats();
            return;
        }
        if (update.upper_bound && state_->maximize) {
            const auto current = response_->BestSolutionInnerObjectiveValue();
            if (current.value() != std::numeric_limits<std::int64_t>::max() &&
                *update.upper_bound < operations_research::sat::ScaleObjectiveValue(presolved_.objective(), current.value())) {
                ++stats.rejected_updates;
                publish_stats();
                return;
            }
        }
        if (has_candidate) {
            bool better = false;
            std::optional<Solution> imported;
            {
                std::lock_guard lock(state_->mutex);
                better = !state_->external_best ||
                    (state_->maximize ? *update.objective > state_->external_best->objective_value :
                                        *update.objective < state_->external_best->objective_value);
                if (better) {
                    Solution best;
                    best.status = SolveStatus::Feasible;
                    best.objective_value = static_cast<double>(*update.objective);
                    best.var_values = update.values;
                    best.solver_version = cp_sat_solver_version();
                    if (state_->options->threads > 0) best.applied_threads = state_->options->threads;
                    best.applied_seed = state_->options->random_seed.value_or(1);
                    imported = best;
                    state_->external_best = std::move(best);
                }
            }
            if (better) {
                // An original-model incumbent remains a usable answer even
                // when presolve cannot accept its projected assignment. Make
                // that retained answer visible before applying its cutoff.
                // No native response-manager or adapter mutex is held while
                // observers copy it into their bounded publication mailbox.
                const auto local = response_->BestSolutionInnerObjectiveValue();
                const double local_value = operations_research::sat::ScaleObjectiveValue(
                    presolved_.objective(), local.value());
                if (local.value() == std::numeric_limits<std::int64_t>::max() ||
                    (state_->maximize ? imported->objective_value > local_value :
                                        imported->objective_value < local_value)) {
                    if (state_->options->on_solution) state_->options->on_solution(*imported);
                    if (state_->options->on_incumbent) state_->options->on_incumbent(imported->objective_value);
                }
                // Presolve can introduce variables or canonicalize symmetric
                // assignments. Import a projected assignment only if every
                // value is known and the complete presolved model accepts it.
                std::vector<std::int64_t> projected;
                projected.reserve(presolved_.variables_size());
                for (int i = 0; i < presolved_.variables_size(); ++i) {
                    const int source = i < static_cast<int>(mapping_.size()) ? mapping_[i] : i;
                    if (source >= 0 && static_cast<std::size_t>(source) < update.values.size()) {
                        projected.push_back(update.values[source]);
                    } else if (presolved_.variables(i).domain_size() == 2 &&
                               presolved_.variables(i).domain(0) == presolved_.variables(i).domain(1)) {
                        projected.push_back(presolved_.variables(i).domain(0));
                    } else {
                        projected.clear();
                        break;
                    }
                }
                bool inserted = false;
                if (projected.size() == static_cast<std::size_t>(presolved_.variables_size()) &&
                    SolutionIsFeasible(presolved_, projected)) {
                    const auto inner = exact_objective(presolved_, projected);
                    const auto& objective = presolved_.objective();
                    const Wide scale = objective.integer_scaling_factor() == 0 ? 1 : objective.integer_scaling_factor();
                    const Wide after = objective.integer_scaling_factor() == 0 ? 0 : objective.integer_after_offset();
                    if (inner && (Wide(*inner) + objective.integer_before_offset()) * scale +
                                     after == *original_inner &&
                        *inner < response_->BestSolutionInnerObjectiveValue().value()) {
                        response_->NewSolution(projected, "remote_incumbent");
                        ++stats.imported_solutions;
                        inserted = true;
                    }
                }
                if (!inserted) {
                    const auto threshold = unscale_integer(presolved_.objective(), *original_inner);
                    if (threshold && *threshold - 1 < response_->GetInnerObjectiveUpperBound().value()) {
                        // The original candidate remains owned by the adapter.
                        // An infeasible improving search must be reconciled
                        // with it, never reported as global infeasibility.
                        {
                            std::lock_guard lock(state_->mutex);
                            state_->cutoff_applied = true;
                        }
                        response_->UpdateInnerObjectiveBounds("remote_incumbent", IntegerValue(std::numeric_limits<std::int64_t>::min()),
                                                              IntegerValue(*threshold - 1));
                        ++stats.imported_cutoffs;
                    }
                }
            }
        }
        if (update.upper_bound && state_->maximize) {
            std::optional<double> known_best;
            {
                std::lock_guard lock(state_->mutex);
                if (state_->external_best) known_best = state_->external_best->objective_value;
            }
            if (known_best && *update.upper_bound < *known_best) {
                ++stats.rejected_updates;
            } else {
                const Wide original_lb = -Wide(static_cast<std::int64_t>(std::floor(*update.upper_bound)));
                const auto bound = unscale_integer(presolved_.objective(), original_lb);
                if (bound && *bound > response_->GetInnerObjectiveLowerBound().value()) {
                    response_->UpdateInnerObjectiveBounds("remote_bound", IntegerValue(*bound),
                                                          IntegerValue(std::numeric_limits<std::int64_t>::max()));
                    ++stats.imported_bounds;
                    std::lock_guard lock(state_->mutex);
                    state_->imported_bound = update.upper_bound;
                }
            }
        }
        publish_stats();
    }

    void run(std::stop_token stop) {
        try {
            while (!stop.stop_requested() && !state_->options->stop_token.stop_requested()) {
                // Native solution postprocessing reads its global Model
                // registry. Wait until main-thread portfolio construction has
                // finished mutating that registry before invoking callbacks.
                if (state_->search_started.load()) {
                    if (auto update = state_->options->poll_shared()) apply(*update);
                }
                std::unique_lock lock(wait_mutex_);
                wake_.wait_for(lock, std::chrono::milliseconds(100), [&] { return stop.stop_requested(); });
            }
        } catch (const std::exception& error) {
            {
                std::lock_guard lock(state_->mutex);
                state_->error = std::string("Live CP-SAT exchange failed: ") + error.what();
            }
            time_limit_->Stop();
        } catch (...) {
            {
                std::lock_guard lock(state_->mutex);
                state_->error = "Live CP-SAT exchange failed";
            }
            time_limit_->Stop();
        }
    }

    const CpModelProto& original_;
    const CpModelProto& presolved_;
    const std::vector<int>& mapping_;
    SharedResponseManager* response_;
    operations_research::sat::ModelSharedTimeLimit* time_limit_;
    std::shared_ptr<ExchangeState> state_;
    std::uint64_t revision_ = 0;
    std::mutex wait_mutex_;
    std::condition_variable wake_;
    std::jthread thread_;
};

}  // namespace

std::unique_ptr<LiveExchange> start_live_exchange(
    const CpModelProto& original, const CpModelProto& presolved,
    const std::vector<int>& postsolve_mapping, SharedResponseManager* response,
    operations_research::sat::Model* model) {
    const auto* config = model->Get<ExchangeConfig>();
    if (!config || !config->state || !config->state->options->poll_shared ||
        !original.has_objective() || !presolved.has_objective()) return {};
    return std::make_unique<NativeExchange>(original, presolved, postsolve_mapping, response, model, config->state);
}

void activate_live_exchange(operations_research::sat::Model* model) {
    const auto* config = model->Get<ExchangeConfig>();
    if (config && config->state) config->state->search_started.store(true);
}

}  // namespace orcas_cp_sat
