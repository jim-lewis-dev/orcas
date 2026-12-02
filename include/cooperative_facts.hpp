// Native proof facts are translated to original variable indices. Candidate
// bounds from an optimization worker can depend on a cutoff, symmetry fixing,
// or a local assumption. Check logical entailment before publishing them.
#ifndef ORCAS_COOPERATIVE_FACTS_HPP
#define ORCAS_COOPERATIVE_FACTS_HPP

#include "solver_api.hpp"
#include "ortools/sat/cp_model.pb.h"
#include "ortools/sat/synchronization.h"

#include <algorithm>
#include <cstdint>
#include <deque>
#include <iomanip>
#include <limits>
#include <map>
#include <memory>
#include <optional>
#include <set>
#include <sstream>
#include <tuple>
#include <vector>

namespace orcas_cp_sat {

using FactModel = operations_research::sat::CpModelProto;
using FactBounds = std::pair<std::int64_t, std::int64_t>;
using FactWide = __int128_t;

inline int fact_index(int literal) { return literal >= 0 ? literal : ~literal; }

// A conservative, bounded reverse propagation check. Unsupported constraints,
// holes in domains, and reified linear rows may be omitted: a contradiction
// in this relaxation proves the assumption impossible in the full model.
// It never uses the objective or solution-preserving presolve reductions.
class FactVerifier {
    struct Term { int index; std::int64_t coefficient; };
    struct Row { std::vector<Term> terms; FactWide lower, upper; };
    static constexpr FactWide infinity = static_cast<FactWide>(1) << 100;
public:
    explicit FactVerifier(const FactModel& model, bool with_objective = false) : watchers_(model.variables_size()) {
        for (const auto& v : model.variables()) {
            ranges_.emplace_back(v.domain(0), v.domain(v.domain_size() - 1));
        }
        for (const auto& constraint : model.constraints()) {
            if (constraint.has_linear() && constraint.enforcement_literal().empty()) {
                const auto& row = constraint.linear();
                if (!row.domain_size() || row.vars_size() != row.coeffs_size()) continue;
                std::vector<Term> terms;
                for (int i = 0; i < row.vars_size(); ++i) {
                    terms.push_back({row.vars(i), row.coeffs(i)});
                }
                add_row(std::move(terms), row.domain(0), row.domain(row.domain_size() - 1));
            } else if (constraint.has_bool_or()) {
                std::vector<int> literals;
                for (int l : constraint.enforcement_literal()) literals.push_back(~l);
                for (int l : constraint.bool_or().literals()) literals.push_back(l);
                add_bool_row(literals, 1, infinity);
            } else if (constraint.enforcement_literal().empty() &&
                       (constraint.has_at_most_one() || constraint.has_exactly_one())) {
                const auto& literals = constraint.has_exactly_one() ?
                    constraint.exactly_one().literals() : constraint.at_most_one().literals();
                add_bool_row(std::vector<int>(literals.begin(), literals.end()),
                    constraint.has_exactly_one() ? 1 : 0, 1);
            }
        }
        if (with_objective && model.has_objective()) {
            // SharedResponseManager owns a witness and reports its *inner*
            // minimization objective. Exactly like ComputeInnerObjective(),
            // this row contains the signed integer terms before any external
            // display scaling, offset, or postsolve conversion.
            const auto& obj = model.objective();
            std::vector<Term> terms;
            if (obj.vars_size() == obj.coeffs_size()) {
                for (int i = 0; i < obj.vars_size(); ++i) terms.push_back({obj.vars(i), obj.coeffs(i)});
            }
            auto old_size = rows_.size();
            add_row(std::move(terms), -infinity, infinity);
            if (rows_.size() > old_size) objective_row_ = static_cast<int>(old_size);
        }
        queued_.resize(rows_.size());
        for (int i = 0; i < static_cast<int>(rows_.size()); ++i) enqueue(i);
        usable_ = propagate(500000);
        reset_queue();
        trail_.clear();
    }

    // Only this dedicated verifier uses a local witness. An incumbent is kept
    // by the native solver and its value can only improve during this search.
    // The non-strict comparison preserves the witness and all better solutions.
    bool limit_to_incumbent(std::int64_t inner) {
        if (!usable_ || objective_row_ < 0 || inner == std::numeric_limits<std::int64_t>::max()) return false;
        auto& objective = rows_[objective_row_];
        if (inner > objective.upper) return false;
        if (inner < objective.upper) {
            objective.upper = inner;
            enqueue(objective_row_);
            usable_ = propagate(500000);
            reset_queue();
            trail_.clear();
        }
        return usable_;
    }

    bool bound(int index, std::int64_t value, bool lower) {
        if (!usable_ || !valid(index)) return false;
        const auto [lo, hi] = ranges_[index];
        if (lower ? value <= lo : value >= hi) return true;
        if (lower ? value > hi : value < lo) return false;
        return contradict({{index, lower ? lo : value + 1, lower ? value - 1 : hi}});
    }

    bool clause(int a, int b) {
        const int i = fact_index(a), j = fact_index(b);
        if (!usable_ || !is_boolean(i) || !is_boolean(j) || i == j) return false;
        const std::int64_t av = a < 0, bv = b < 0;
        return contradict({{i, av, av}, {j, bv, bv}});
    }

private:
    bool valid(int i) const { return i >= 0 && i < static_cast<int>(ranges_.size()); }
    bool is_boolean(int i) const {
        return valid(i) && ranges_[i].first >= 0 && ranges_[i].second <= 1;
    }
    void add_bool_row(const std::vector<int>& literals, FactWide lower, FactWide upper) {
        std::vector<Term> terms;
        for (int l : literals) {
            if (!is_boolean(fact_index(l))) return;
            if (l < 0) { --lower; --upper; }
            terms.push_back({fact_index(l), l < 0 ? -1 : 1});
        }
        add_row(std::move(terms), lower, upper);
    }
    void add_row(std::vector<Term> terms, FactWide lower, FactWide upper) {
        if (terms.empty() || terms.size() > 1024) return;
        std::set<int> seen;
        FactWide max_sum = 0;
        for (auto t : terms) {
            if (!valid(t.index) || !t.coefficient || !seen.insert(t.index).second) return;
            const auto [lo, hi] = ranges_[t.index];
            FactWide magnitude = std::max(FactWide(hi), -FactWide(lo));
            max_sum += std::max(FactWide(t.coefficient), -FactWide(t.coefficient)) * magnitude;
            if (max_sum >= infinity / 4) return;
        }
        int id = static_cast<int>(rows_.size());
        for (auto t : terms) watchers_[t.index].push_back(id);
        rows_.push_back({std::move(terms), lower, upper});
    }
    void enqueue(int row) {
        if (!queued_[row]) { queued_[row] = true; queue_.push_back(row); }
    }
    void reset_queue() {
        for (int row : queue_) queued_[row] = false;
        queue_.clear();
    }
    bool restrict_to(int i, FactWide lo, FactWide hi) {
        const auto old = ranges_[i];
        lo = std::max(lo, FactWide(old.first));
        hi = std::min(hi, FactWide(old.second));
        if (lo > hi) return false;
        if (lo != old.first || hi != old.second) {
            trail_.push_back({i, old});
            ranges_[i] = {static_cast<std::int64_t>(lo), static_cast<std::int64_t>(hi)};
            for (int row : watchers_[i]) enqueue(row);
        }
        return true;
    }
    static FactWide floor_div(FactWide a, FactWide b) { return a / b - (a % b < 0); }
    static FactWide ceil_div(FactWide a, FactWide b) { return a / b + (a % b > 0); }
    bool propagate(int budget) {
        while (!queue_.empty() && budget > 0) {
            const int id = queue_.front();
            queue_.pop_front();
            queued_[id] = false;
            const Row& row = rows_[id];
            budget -= static_cast<int>(row.terms.size());
            FactWide low = 0, high = 0;
            for (auto t : row.terms) {
                const auto [l, h] = ranges_[t.index];
                const FactWide c = t.coefficient;
                low += c * (c > 0 ? l : h);
                high += c * (c > 0 ? h : l);
            }
            if (row.lower > high || row.upper < low) return false;
            if (row.lower <= low && row.upper >= high) continue;
            for (auto t : row.terms) {
                const auto [l, h] = ranges_[t.index];
                const FactWide c = t.coefficient;
                const FactWide min_term = row.lower - high + c * (c > 0 ? h : l);
                const FactWide max_term = row.upper - low + c * (c > 0 ? l : h);
                const bool ok = c > 0 ?
                    restrict_to(t.index, ceil_div(min_term, c), floor_div(max_term, c)) :
                    restrict_to(t.index, ceil_div(-max_term, -c), floor_div(-min_term, -c));
                if (!ok) return false;
            }
        }
        return true;
    }
    void rollback(std::size_t mark) {
        reset_queue();
        while (trail_.size() > mark) {
            const auto& [index, previous] = trail_.back();
            ranges_[index] = previous;
            trail_.pop_back();
        }
    }

    // A relaxed row may require one of several choices without forcing any
    // single choice. Split on a neighboring Boolean and prove *both* branches
    // contradictory. Only try one split per candidate and cap propagation.
    int neighboring_boolean() const {
        int inspected = 0;
        for (auto it = trail_.rbegin(); it != trail_.rend() && inspected < 96; ++it) {
            for (int id : watchers_[it->first]) {
                const Row& row = rows_[id];
                if (++inspected >= 96) return -1;
                if (row.terms.size() > 12) continue;
                FactWide lo = 0, hi = 0;
                int choice = -1;
                for (auto t : row.terms) {
                    const auto [l, h] = ranges_[t.index];
                    const FactWide c = t.coefficient;
                    lo += c * (c > 0 ? l : h);
                    hi += c * (c > 0 ? h : l);
                    if (l == 0 && h == 1) choice = t.index;
                }
                if (choice >= 0 && (lo < row.lower || hi > row.upper)) return choice;
            }
        }
        return -1;
    }

    bool contradict(std::initializer_list<std::tuple<int, std::int64_t, std::int64_t>> assumptions) {
        bool ok = true;
        for (const auto& [i, l, h] : assumptions) {
            if (!restrict_to(i, l, h)) { ok = false; break; }
        }
        if (ok) ok = propagate(8000);
        if (ok && queue_.empty()) {
            const int choice = neighboring_boolean();
            if (choice >= 0) {
                const auto mark = trail_.size();
                const bool zero_possible = restrict_to(choice, 0, 0) && propagate(2000);
                rollback(mark);
                if (!zero_possible) ok = restrict_to(choice, 1, 1) && propagate(2000);
            }
        }
        rollback(0);
        return !ok;
    }
    std::vector<Row> rows_;
    std::vector<FactBounds> ranges_;
    std::vector<std::vector<int>> watchers_;
    std::vector<std::pair<int, FactBounds>> trail_;
    std::vector<bool> queued_;
    std::deque<int> queue_;
    int objective_row_ = -1;
    bool usable_ = false;
};

inline std::string fact_identity(const FactModel& model) {
    // An identity mismatch filters differently encoded jobs. The proof check
    // at the receiving model is still required even on matching identities.
    std::uint64_t hash = 14695981039346656037ULL;
    auto mix = [&](const std::string& s) {
        for (unsigned char c : s) { hash ^= c; hash *= 1099511628211ULL; }
        hash ^= 0xff; hash *= 1099511628211ULL;
    };
    mix(std::to_string(model.variables_size()));
    for (const auto& ct : model.constraints()) mix(ct.SerializeAsString());
    std::ostringstream out;
    out << "original-v1-" << std::hex << std::setw(16) << std::setfill('0') << hash;
    return out.str();
}

class FactExchange {
    using BoundsManager = operations_research::sat::SharedBoundsManager;
    using ClausesManager = operations_research::sat::SharedClausesManager;
    using ResponseManager = operations_research::sat::SharedResponseManager;
public:
    FactExchange(const FactModel& original, const FactModel& native, const std::vector<int>& map,
                 operations_research::sat::Model*, BoundsManager* bounds, ClausesManager* clauses,
                 const SolveOptions& options, ResponseManager* response = nullptr)
        : original_(original), native_(native), options_(options), identity_(fact_identity(original)),
          verify_source_(original), verify_receiver_(native),
          bounds_(options.share_variable_bounds ? bounds : nullptr),
          clauses_(options.share_clauses ? clauses : nullptr), response_(response),
          to_source_(native.variables_size(), -1), to_native_(original.variables_size(), -1) {
        for (int i = 0; i < native.variables_size(); ++i) {
            const int slot = map.empty() ? i : i < static_cast<int>(map.size()) ? map[i] : -1;
            if (slot >= 0 && slot < original.variables_size()) {
                to_source_[i] = slot;
                to_native_[slot] = i;
            }
            known_bounds_.push_back(range(native, i));
        }
        if (bounds_) bounds_id_ = bounds_->RegisterNewId();
        if (clauses_) {
            // Observer cannot keep CP-SAT's finite-lived subsolvers alive.
            clauses_id_ = clauses_->RegisterNewId(true);
            clauses_->SetWorkerNameForId(clauses_id_, "orcas_peer");
        }
    }

    void publish(SharedSearchStats& stats) {
        SharedSearchFacts out;
        out.identity = identity_;
        read_changes(stats);
        try_suggestions(stats);
        // Cap reverse-propagation work per exchange cycle and drain queued
        // observations in their native arrival order.
        for (int n = 0; n < 8 && !pending_bounds_.empty(); ++n) {
            auto [v, lo, hi] = pending_bounds_.front();
            pending_bounds_.pop_front();
            const int i = to_source_[v];
            auto [ol, oh] = range(original_, i);
            bool lower = lo > ol && verify_source_.bound(i, lo, true);
            bool upper = hi < oh && verify_source_.bound(i, hi, false);
            const auto proven_lo = lower ? lo : ol, proven_hi = upper ? hi : oh;
            if ((lower || upper) && wire_range(proven_lo, proven_hi)) {
                out.bounds.emplace_back(i, proven_lo, proven_hi);
                ++stats.fact_certified;
            }
            const auto suggested_lo = !lower && lo > ol ? lo : ol;
            const auto suggested_hi = !upper && hi < oh ? hi : oh;
            if ((suggested_lo > ol || suggested_hi < oh) && wire_range(suggested_lo, suggested_hi)) {
                // A native optimization fixing may depend on its objective or
                // presolve choices. Send it as an untrusted probe suggestion.
                out.suggestions.emplace_back(i, suggested_lo, suggested_hi);
                ++stats.fact_suggestions;
            }
        }
        for (int n = 0; n < 8 && !pending_clauses_.empty(); ++n) {
            auto [a, b] = pending_clauses_.front();
            pending_clauses_.pop_front();
            if (verify_source_.clause(a, b)) {
                out.clauses.emplace_back(a, b);
                ++stats.fact_certified;
            }
        }
        if ((!out.bounds.empty() || !out.clauses.empty() || !out.suggestions.empty()) && options_.on_shared_facts)
            options_.on_shared_facts(out);
    }

    void accept(const SharedSearchFacts& facts, SharedSearchStats& stats) {
        if (facts.bounds.empty() && facts.clauses.empty() && facts.suggestions.empty()) return;
        if (facts.identity != identity_) { ++stats.mismatched_facts; return; }
        for (auto [v, lo, hi] : facts.bounds) {
            if (!bounds_ || !source_slot(v) || lo > hi) continue;
            const int n = to_native_[v];
            auto [l, h] = known_bounds_[n];
            if (l > hi || lo > h) continue;
            const bool lower = lo > l && verify_receiver_.bound(n, lo, true);
            const bool upper = hi < h && verify_receiver_.bound(n, hi, false);
            if (!lower && !upper) continue;
            l = lower ? lo : l;
            h = upper ? hi : h;
            if (tighten_native(n,l,h)) ++stats.imported_variable_bounds;
        }
        for (auto [v, lo, hi] : facts.suggestions) {
            if (!bounds_ || !response_ || !source_slot(v) || lo > hi) continue;
            const int n = to_native_[v];
            auto found = suggestions_.find(n);
            if (found == suggestions_.end()) {
                if (suggestions_.size() == 256) {
                    auto oldest = std::min_element(suggestions_.begin(), suggestions_.end(),
                        [](const auto& a, const auto& b) { return a.second.order < b.second.order; });
                    suggestions_.erase(oldest);
                }
                suggestions_.emplace(n, Suggested{lo, hi, std::nullopt, ++suggestion_order_});
            } else if (found->second.lower != lo || found->second.upper != hi) {
                found->second = Suggested{lo, hi, std::nullopt, ++suggestion_order_};
            }
        }
        try_suggestions(stats);
        for (auto [a, b] : facts.clauses) {
            if (!clauses_ || !source_slot(fact_index(a)) || !source_slot(fact_index(b))) continue;
            int na = translate(a, to_native_), nb = translate(b, to_native_);
            if (!boolean_slot(original_, fact_index(a)) || !boolean_slot(original_, fact_index(b)) ||
                !boolean_slot(native_, fact_index(na)) || !boolean_slot(native_, fact_index(nb))) continue;
            auto key = std::minmax(na, nb);
            if (known_clauses_.count(key) || !verify_receiver_.clause(na, nb)) continue;
            clauses_->AddBinaryClause(clauses_id_, na, nb);
            remember_clause(key);
            ++stats.imported_clauses;
        }
    }

private:
    struct Suggested {
        std::int64_t lower, upper;
        std::optional<std::int64_t> tested_incumbent;
        std::uint64_t order;
        bool known = false;
    };

    bool tighten_native(int var, std::int64_t lower, std::int64_t upper) {
        const auto before = bounds_->NumBoundsExported("orcas_peer");
        bounds_->ReportPotentialNewBounds("orcas_peer", {var}, {lower}, {upper});
        known_bounds_[var] = {lower,upper};
        return bounds_->NumBoundsExported("orcas_peer") > before;
    }

    void try_suggestions(SharedSearchStats& stats) {
        if (!bounds_ || !response_ || suggestions_.empty()) return;
        const auto inner = response_->BestSolutionInnerObjectiveValue().value();
        if (inner == std::numeric_limits<std::int64_t>::max()) return;
        if (!conditional_) conditional_ = std::make_unique<FactVerifier>(native_, true);
        if (!conditional_->limit_to_incumbent(inner)) return;
        auto it = suggestions_.upper_bound(last_suggestion_);
        int checked = 0;
        for (std::size_t visits = 0; visits < suggestions_.size() && checked < 8; ++visits) {
            if (it == suggestions_.end()) it = suggestions_.begin();
            const int var = it->first;
            auto& suggestion = (it++)->second;
            last_suggestion_ = var;
            if (suggestion.known || suggestion.tested_incumbent == inner) continue;
            suggestion.tested_incumbent = inner;
            auto [lower, upper] = known_bounds_[var];
            if (suggestion.lower <= lower && suggestion.upper >= upper) {
                suggestion.known = true;
                ++stats.suggestions_already_known;
                continue;
            }
            if (suggestion.lower > upper || suggestion.upper < lower) continue;
            ++checked;
            ++stats.conditional_probes;
            const bool lb = suggestion.lower > lower && conditional_->bound(var,suggestion.lower,true);
            const bool ub = suggestion.upper < upper && conditional_->bound(var,suggestion.upper,false);
            if (!(lb || ub)) continue;
            ++stats.conditional_proofs;
            if (tighten_native(var,lb ? suggestion.lower : lower, ub ? suggestion.upper : upper)) {
                ++stats.imported_variable_bounds;
                ++stats.imported_conditional_bounds;
            }
        }
    }

    static bool wire_range(std::int64_t lo, std::int64_t hi) {
        constexpr std::int64_t largest_exact_json_integer = (std::int64_t{1} << 53) - 1;
        return lo <= hi && lo >= -largest_exact_json_integer && hi <= largest_exact_json_integer;
    }
    static FactBounds range(const FactModel& model, int i) {
        const auto& d = model.variables(i).domain();
        return {d.Get(0), d.Get(d.size() - 1)};
    }
    static bool boolean_slot(const FactModel& model, int i) {
        // A domain that happens to tighten to [0,1] during verification does
        // not guarantee a Boolean literal exists in the receiving native SAT model.
        const auto [lo, hi] = range(model, i);
        return lo >= 0 && hi <= 1;
    }
    bool source_slot(int v) const {
        return v >= 0 && v < static_cast<int>(to_native_.size()) && to_native_[v] >= 0;
    }
    static int translate(int literal, const std::vector<int>& map) {
        int v = map[fact_index(literal)];
        return literal < 0 ? ~v : v;
    }
    void remember_clause(std::pair<int,int> key) {
        if (known_clauses_.size() >= 32768) known_clauses_.erase(known_clauses_.begin());
        known_clauses_.insert(key);
    }
    void read_changes(SharedSearchStats& stats) {
        if (bounds_) {
            std::vector<int> slots;
            std::vector<std::int64_t> lows, highs;
            bounds_->GetChangedBounds(bounds_id_, &slots, &lows, &highs);
            for (std::size_t i = 0; i < slots.size(); ++i) {
                int v = slots[i];
                if (v < 0 || v >= static_cast<int>(to_source_.size())) continue;
                const auto old = known_bounds_[v];
                known_bounds_[v] = {std::max(old.first, lows[i]), std::min(old.second, highs[i])};
                if (to_source_[v] < 0 || old == known_bounds_[v]) continue;
                ++stats.fact_candidates;
                if (pending_bounds_.size() < 256) pending_bounds_.emplace_back(v, lows[i], highs[i]);
            }
        }
        if (clauses_) {
            std::vector<std::pair<int,int>> clauses;
            clauses_->GetUnseenBinaryClauses(clauses_id_, &clauses);
            for (auto [a, b] : clauses) {
                const int i = fact_index(a), j = fact_index(b);
                if (i >= native_.variables_size() || j >= native_.variables_size() ||
                    to_source_[i] < 0 || to_source_[j] < 0 || i == j ||
                    !boolean_slot(original_, to_source_[i]) || !boolean_slot(original_, to_source_[j])) continue;
                auto key = std::minmax(a,b);
                if (known_clauses_.count(key)) continue;
                remember_clause(key);
                ++stats.fact_candidates;
                if (pending_clauses_.size() < 256)
                    pending_clauses_.emplace_back(translate(a,to_source_), translate(b,to_source_));
            }
        }
    }
    const FactModel& original_;
    const FactModel& native_;
    const SolveOptions& options_;
    std::string identity_;
    FactVerifier verify_source_, verify_receiver_;
    BoundsManager* bounds_;
    ClausesManager* clauses_;
    ResponseManager* response_;
    std::unique_ptr<FactVerifier> conditional_;
    std::map<int,Suggested> suggestions_;
    int last_suggestion_ = -1;
    std::uint64_t suggestion_order_ = 0;
    int bounds_id_ = -1, clauses_id_ = -1;
    std::vector<int> to_source_, to_native_;
    std::vector<FactBounds> known_bounds_;
    std::set<std::pair<int,int>> known_clauses_;
    std::deque<std::tuple<int,std::int64_t,std::int64_t>> pending_bounds_;
    std::deque<std::pair<int,int>> pending_clauses_;
};

}  // namespace orcas_cp_sat
#endif
