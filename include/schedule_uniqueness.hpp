#ifndef SCHEDULE_UNIQUENESS_HPP
#define SCHEDULE_UNIQUENESS_HPP

#include <cstdint>
#include <limits>
#include <set>
#include <string>
#include <vector>

#include "solver_api.hpp"

namespace schedule_uniqueness {

enum class Outcome { Unique, Multiple, Undetermined, Error };

inline const char *outcome_name(Outcome outcome) {
    switch (outcome) {
        case Outcome::Unique: return "unique";
        case Outcome::Multiple: return "multiple";
        case Outcome::Undetermined: return "undetermined";
        case Outcome::Error: return "error";
    }
    return "error";
}

namespace detail {

inline bool fail(std::string &err, const std::string &message) {
    err = message;
    return false;
}

inline bool expression(const std::vector<LinearTerm> &terms,
                       const std::vector<std::int64_t> &values,
                       __int128_t &total, std::string &err) {
    total = 0;
    for (const auto &term : terms) {
        if (term.v.idx < 0 || static_cast<size_t>(term.v.idx) >= values.size())
            return fail(err, "uniqueness check: invalid expression variable reference");
        const __int128_t product = static_cast<__int128_t>(term.coef) * values[term.v.idx];
        __int128_t sum;
        if (__builtin_add_overflow(total, product, &sum))
            return fail(err, "uniqueness check: integer expression overflow");
        total = sum;
    }
    return true;
}

// Check actual integer assignments, rather than a rounded floating objective.
inline bool assignment(const NeutralModel &model,
                       const std::vector<std::int64_t> &values,
                       std::int64_t &objective, std::string &err) {
    if (model.var_domain.size() != model.var_bounds.size() ||
        values.size() != model.var_domain.size())
        return fail(err, "uniqueness check: variable arrays or solution size are inconsistent");
    for (size_t index = 0; index < values.size(); ++index) {
        const auto [lower, upper] = model.var_bounds[index];
        const auto domain = model.var_domain[index];
        if (lower > upper || (domain != Domain::Binary && domain != Domain::Int) ||
            values[index] < lower || values[index] > upper ||
            (domain == Domain::Binary && (values[index] < 0 || values[index] > 1)))
            return fail(err, "uniqueness check: solution value is outside its variable domain");
    }
    for (const auto &constraint : model.constraints) {
        __int128_t sum;
        if (!expression(constraint.terms, values, sum, err)) return false;
        bool satisfied;
        switch (constraint.sense) {
            case '=': satisfied = sum == constraint.rhs; break;
            case '<': satisfied = sum <= constraint.rhs; break;
            case '>': satisfied = sum >= constraint.rhs; break;
            default: return fail(err, "uniqueness check: invalid constraint sense");
        }
        if (!satisfied) return fail(err, "uniqueness check: solution violates a model constraint");
    }
    __int128_t sum;
    if (!expression(model.objective, values, sum, err)) return false;
    if (sum < std::numeric_limits<std::int64_t>::min() ||
        sum > std::numeric_limits<std::int64_t>::max())
        return fail(err, "uniqueness check: objective is outside the signed 64-bit range");
    objective = static_cast<std::int64_t>(sum);
    return true;
}

inline bool public_variables(const NeutralModel &model, std::set<int> &variables,
                             std::string &err) {
    if (model.T < 0 || model.E < 0 ||
        model.maps.evt_ids.size() != model.maps.x_vars.size() ||
        model.maps.x_vars.size() != static_cast<size_t>(model.E))
        return fail(err, "uniqueness check: inconsistent public event-start maps");
    std::set<int> event_ids;
    for (size_t event = 0; event < model.maps.evt_ids.size(); ++event) {
        if (!event_ids.insert(model.maps.evt_ids[event]).second)
            return fail(err, "uniqueness check: duplicate public event ID");
        const auto &starts = model.maps.x_vars[event];
        if (starts.size() > static_cast<size_t>(model.T) + 1)
            return fail(err, "uniqueness check: event-start map extends beyond its horizon");
        for (const auto &variable : starts) {
            if (variable.idx == -1) continue; // A pruned, constant-zero start.
            if (variable.idx < 0 || static_cast<size_t>(variable.idx) >= model.var_domain.size() ||
                model.var_domain[variable.idx] != Domain::Binary)
                return fail(err, "uniqueness check: invalid public event-start variable");
            variables.insert(variable.idx);
        }
    }
    return true;
}

} // namespace detail

// The caller has validated the public schedule and its integer score.
template <typename IsSelected>
inline bool exclude_public_starts(const NeutralModel &base, IsSelected selected,
                                  std::int64_t objective, NeutralModel &check, std::string &err) {
    std::set<int> variables;
    if (!detail::public_variables(base, variables, err)) return false;

    NeutralModel candidate = base;
    candidate.solution_hint.clear(); // The primary assignment is now excluded.
    candidate.constraints.push_back({base.objective, objective, '='});
    LinearConstraint different{{}, 1, '>'};
    different.terms.reserve(variables.size());
    for (int variable : variables) {
        if (selected(variable)) {
            different.terms.push_back({{variable}, -1});
            --different.rhs;
        } else {
            different.terms.push_back({{variable}, 1});
        }
    }
    // With no public variables, the empty schedule is the only schedule.
    // The resulting 0 >= 1 row also expresses this to a solver.
    candidate.constraints.push_back(std::move(different));
    check = std::move(candidate);
    return true;
}

// Keep the proven integer objective and exclude only the public start decisions.
// Resource levels, reward-credit variables and other auxiliaries may differ
// without constituting a second schedule. Failed builds leave `check` unchanged.
inline bool build_unique_check(const NeutralModel &base, const Solution &optimum,
                               std::int64_t objective, NeutralModel &check,
                               std::string &err) {
    err.clear();
    if (optimum.status != SolveStatus::Optimal)
        return detail::fail(err, "uniqueness check requires a proven optimal primary solution");
    std::int64_t actual;
    if (!detail::assignment(base, optimum.var_values, actual, err)) return false;
    if (actual != objective)
        return detail::fail(err, "uniqueness check: primary integer objective does not match its schedule score");
    return exclude_public_starts(base, [&](int variable) { return optimum.var_values[variable] == 1; },
                                 objective, check, err);
}

// A witness needs no optimality proof from the second solve: the equality
// already fixes its value. An unfinished search cannot establish uniqueness.
inline Outcome classify_unique_check(const NeutralModel &check, bool backend_ok,
                                     const Solution &alternative, std::string &err) {
    if (!backend_ok) {
        if (err.empty()) err = "uniqueness check: backend failed";
        return Outcome::Error;
    }
    switch (alternative.status) {
        case SolveStatus::Infeasible:
            err.clear();
            return Outcome::Unique;
        case SolveStatus::Unknown: return Outcome::Undetermined;
        case SolveStatus::Optimal:
        case SolveStatus::Feasible: {
            std::int64_t objective;
            if (!detail::assignment(check, alternative.var_values, objective, err)) return Outcome::Error;
            err.clear();
            return Outcome::Multiple;
        }
        case SolveStatus::Unbounded:
            err = "uniqueness check: solver reported unbounded with a fixed objective";
            return Outcome::Error;
        case SolveStatus::InvalidModel:
        case SolveStatus::Error:
            if (err.empty()) err = "uniqueness check: solver rejected or failed the check model";
            return Outcome::Error;
    }
    err = "uniqueness check: unsupported solver status";
    return Outcome::Error;
}

} // namespace schedule_uniqueness

#endif
