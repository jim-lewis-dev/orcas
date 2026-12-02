#include "cp_sat_live.hpp"
#include "cooperative_facts.hpp"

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
                   std::shared_ptr<ExchangeState> state,
                   operations_research::sat::SharedBoundsManager* bounds,
                   operations_research::sat::SharedClausesManager* clauses)
        : original_(original), presolved_(presolved), mapping_(mapping), response_(response),
          time_limit_(model->GetOrCreate<operations_research::sat::ModelSharedTimeLimit>()),
          state_(std::move(state)), model_(model), bounds_(bounds), clauses_(clauses) {
        if (state_->options->import_schedule) {
            using namespace operations_research::sat;
            auto hash = FingerprintModel(presolved_, FingerprintModel(original_));
            for (int var : mapping_) hash = FingerprintSingleField(var, hash);
            state_->presolved_id = std::to_string(hash);
            if (state_->options->on_solution) {
                // Postprocessors run in reverse order under the manager's lock:
                // capture the native witness just before upstream postsolve.
                response_->AddSolutionPostprocessor([retained = state_](std::vector<std::int64_t>* values) {
                    std::lock_guard lock(retained->mutex);
                    retained->pending_native_values = *values;
                });
            }
        }
        // A previously shared incumbent should seed the native portfolio before
        // its first search task. Later exchanges use the independent thread.
        if (!wants_facts()) {
            if (auto update = state_->options->poll_shared()) apply(*update);
        }
        thread_ = std::jthread([this](std::stop_token stop) { run(stop); });
    }

    ~NativeExchange() override {
        thread_.request_stop();
        wake_.notify_all();
        thread_.join();
        if (state_->stats.pool_selections != state_->pool_selections.load()) publish_stats();
    }

private:
    bool wants_facts() const {
        return state_->options->share_variable_bounds || state_->options->share_clauses;
    }

    void publish_stats() {
        state_->stats.pool_selections = state_->pool_selections.load();
        if (state_->options->on_shared_stats) state_->options->on_shared_stats(state_->stats);
    }

    enum class ImportResult { Inserted, Known, Incomplete, Infeasible, WrongObjective };

    ImportResult insert_witness(const std::vector<std::int64_t>& values, std::int64_t original_inner) {
        if (values.size() != static_cast<std::size_t>(presolved_.variables_size()))
            return ImportResult::Incomplete;
        if (!SolutionIsFeasible(presolved_, values)) return ImportResult::Infeasible;
        const auto inner = exact_objective(presolved_, values);
        const auto& objective = presolved_.objective();
        const Wide scale = objective.integer_scaling_factor() == 0 ? 1 : objective.integer_scaling_factor();
        const Wide after = objective.integer_scaling_factor() == 0 ? 0 : objective.integer_after_offset();
        if (!inner || (Wide(*inner) + objective.integer_before_offset()) * scale + after != original_inner)
            return ImportResult::WrongObjective;
        if (*inner >= response_->BestSolutionInnerObjectiveValue().value()) return ImportResult::Known;
        if (state_->cutoff_applied && *inner > response_->GetInnerObjectiveUpperBound().value()) {
            // We already published this verified original solution as a strict
            // cutoff. Its late-arriving full witness can guide LNS without
            // submitting it as a solution to the now stricter search.
            operations_research::sat::SharedSolutionRepository<std::int64_t>::Solution seed;
            seed.rank = *inner;
            seed.variable_values = values;
            seed.info = "remote_incumbent";
            auto entry = response_->MutableSolutionsRepository()->Add(std::move(seed));
            return entry ? ImportResult::Inserted : ImportResult::Known;
        }
        auto entry = response_->NewSolution(values, "remote_incumbent");
        return entry ? ImportResult::Inserted : ImportResult::Known;
    }

    std::vector<std::int64_t> project(const std::vector<std::int64_t>& values) const {
        std::vector<std::int64_t> projected;
        projected.reserve(presolved_.variables_size());
        for (int i = 0; i < presolved_.variables_size(); ++i) {
            const int source = i < static_cast<int>(mapping_.size()) ? mapping_[i] : i;
            if (source >= 0 && static_cast<std::size_t>(source) < values.size()) {
                projected.push_back(values[source]);
            } else if (presolved_.variables(i).domain_size() == 2 &&
                       presolved_.variables(i).domain(0) == presolved_.variables(i).domain(1)) {
                projected.push_back(presolved_.variables(i).domain(0));
            } else {
                return {};
            }
        }
        return projected;
    }

    bool import_schedule(const SharedSearchUpdate& update, std::int64_t original_inner) {
        auto& stats = state_->stats;
        if (!state_->options->import_schedule) {
            stats.last_candidate_action = "cutoff_only";
            return false;
        }
        // A sender may have a different presolve image. Even with matching
        // coordinates, validate the witness and its exact objective locally.
        std::string native_reason;
        const bool matching = !update.presolved_id.empty() && update.presolved_id == state_->presolved_id;
        if (matching) {
            const auto result = insert_witness(update.presolved_values, original_inner);
            if (result == ImportResult::Inserted) {
                stats.last_candidate_action = "inserted_native";
                ++stats.imported_solutions;
                return true;
            }
            if (result == ImportResult::Known) {
                stats.last_candidate_action = "already_known";
                return true;
            }
            native_reason = result == ImportResult::Incomplete ? "native_length_mismatch" :
                result == ImportResult::Infeasible ? "infeasible_native" : "native_objective_mismatch";
        } else if (!update.presolved_id.empty()) {
            native_reason = "native_coordinates_mismatch";
        }
        const auto result = insert_witness(project(update.values), original_inner);
        switch (result) {
            case ImportResult::Inserted:
                ++stats.imported_solutions;
                stats.last_candidate_action = "inserted_projected";
                return true;
            case ImportResult::Known:
                stats.last_candidate_action = "already_known";
                return true;
            case ImportResult::Incomplete: stats.last_candidate_action = "incomplete_projection"; break;
            case ImportResult::Infeasible: stats.last_candidate_action = "infeasible_projection"; break;
            case ImportResult::WrongObjective: stats.last_candidate_action = "projection_objective_mismatch"; break;
        }
        if (!native_reason.empty()) stats.last_candidate_action = std::move(native_reason);
        return false;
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
            stats.last_candidate_score = update.objective;
            stats.last_candidate_action = "invalid_original";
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
        if (facts_) facts_->accept(update.facts, stats);
        if (has_candidate) {
            stats.last_candidate_action = "already_known";
            bool better = false;
            bool retry_coordinates = false;
            std::optional<Solution> imported;
            {
                std::lock_guard lock(state_->mutex);
                better = !state_->external_best ||
                    (state_->maximize ? *update.objective > state_->external_best->objective_value :
                                        *update.objective < state_->external_best->objective_value);
                if (better) {
                    attempted_native_id_ = update.presolved_id;
                    Solution best;
                    best.status = SolveStatus::Feasible;
                    best.objective_value = static_cast<double>(*update.objective);
                    best.var_values = update.values;
                    best.solver_version = cp_sat_solver_version();
                    if (state_->options->threads > 0) best.applied_threads = state_->options->threads;
                    best.applied_seed = state_->options->random_seed.value_or(1);
                    imported = best;
                    state_->external_best = std::move(best);
                } else if (state_->options->import_schedule && !update.presolved_id.empty() &&
                           attempted_native_id_.empty() && state_->external_best->var_values == update.values &&
                           state_->external_best->objective_value == *update.objective) {
                    attempted_native_id_ = update.presolved_id;
                    retry_coordinates = true;
                }
            }
            if (better) {
                if (!import_schedule(update, *original_inner)) {
                    // A successful native insertion already triggered its own
                    // solution observer. Only publish the external fallback
                    // when the witness cannot enter that native portfolio.
                    const auto local = response_->BestSolutionInnerObjectiveValue();
                    const double local_value = operations_research::sat::ScaleObjectiveValue(
                        presolved_.objective(), local.value());
                    if (local.value() == std::numeric_limits<std::int64_t>::max() ||
                        (state_->maximize ? imported->objective_value > local_value :
                                            imported->objective_value < local_value)) {
                        if (state_->options->on_solution) state_->options->on_solution(*imported);
                        if (state_->options->on_incumbent) state_->options->on_incumbent(imported->objective_value);
                    }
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
            } else if (retry_coordinates) {
                import_schedule(update, *original_inner);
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
                    if (wants_facts() && !facts_)
                        facts_ = std::make_unique<FactExchange>(original_, presolved_, mapping_, model_,
                                                               bounds_, clauses_, *state_->options, response_);
                    if (facts_) {
                        const auto before = state_->stats;
                        facts_->publish(state_->stats);
                        if (before != state_->stats) publish_stats();
                    }
                    if (auto update = state_->options->poll_shared()) apply(*update);
                    if (state_->stats.pool_selections != state_->pool_selections.load()) publish_stats();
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
    operations_research::sat::Model* model_;
    operations_research::sat::SharedBoundsManager* bounds_;
    operations_research::sat::SharedClausesManager* clauses_;
    std::unique_ptr<FactExchange> facts_;
    std::string attempted_native_id_;
    std::uint64_t revision_ = 0;
    std::mutex wait_mutex_;
    std::condition_variable wake_;
    std::jthread thread_;
};

}  // namespace

std::unique_ptr<LiveExchange> start_live_exchange(
    const CpModelProto& original, const CpModelProto& presolved,
    const std::vector<int>& postsolve_mapping, SharedResponseManager* response,
    operations_research::sat::Model* model,
    operations_research::sat::SharedBoundsManager* bounds,
    operations_research::sat::SharedClausesManager* clauses) {
    const auto* config = model->Get<ExchangeConfig>();
    if (!config || !config->state || !config->state->options->poll_shared ||
        !original.has_objective() || !presolved.has_objective()) return {};
    return std::make_unique<NativeExchange>(original, presolved, postsolve_mapping, response, model, config->state, bounds, clauses);
}

void set_phase_seed(operations_research::sat::Model* model, bool presolving) {
    using namespace operations_research::sat;
    const auto* config = model->Get<ExchangeConfig>();
    if (!config || !config->state || !config->state->options->common_presolve_seed) return;
    const SolveOptions& options = *config->state->options;
    auto* params = model->GetOrCreate<SatParameters>();
    params->set_random_seed(presolving ? *options.common_presolve_seed : options.random_seed.value_or(1));
    if (model->Get<ModelRandomGenerator>()) {
        // The singleton takes its seed only at construction. Redirect its
        // BitGenRef to a freshly seeded generator with the same Model lifetime.
        auto* generator = model->TakeOwnership(new ModelRandomGenerator(*params));
        auto* current = model->GetOrCreate<ModelRandomGenerator>();
        static_cast<absl::BitGenRef&>(*current) = static_cast<absl::BitGenRef&>(*generator);
    }
}

std::atomic<std::uint64_t>* selection_counter(operations_research::sat::Model* model) {
    const auto* config = model->Get<ExchangeConfig>();
    return config && config->state ? &config->state->pool_selections : nullptr;
}

void activate_live_exchange(operations_research::sat::Model* model) {
    const auto* config = model->Get<ExchangeConfig>();
    if (config && config->state) config->state->search_started.store(true);
}

}  // namespace orcas_cp_sat
