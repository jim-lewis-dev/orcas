#ifndef ECHO_WRITER_HPP
#define ECHO_WRITER_HPP

#include <map>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

#include "problem_statement.hpp"

namespace echo {
namespace writer_detail {

// Echo strings use JSON escapes, including quotes, backslashes and newlines.
inline std::string quote(const std::string &value) {
    return json11::Json(value).dump();
}

class References {
public:
    template <class Items>
    explicit References(const Items &items) {
        for (const auto &item : items) {
            names_[item.id] = item.name;
            ++counts_[item.name];
        }
    }

    std::string operator()(int id) const {
        const auto &name = names_.at(id);
        return counts_.at(name) == 1 ? quote(name) : std::to_string(id);
    }

    std::string group(const std::vector<int> &ids) const {
        std::ostringstream out;
        out << '{';
        for (size_t i = 0; i < ids.size(); ++i) {
            if (i) out << ", ";
            out << (*this)(ids[i]);
        }
        out << '}';
        return out.str();
    }

    std::string set(const std::string &key) const {
        std::vector<int> ids;
        if (!ProblemStatement::parse_event_set_ids(key, ids))
            throw std::invalid_argument("invalid occurrence set: " + key);
        return group(ids);
    }

private:
    std::map<int, std::string> names_;
    std::map<std::string, size_t> counts_;
};

template <class Key, class Reference>
inline void occurrences(std::ostringstream &out,
                        const std::map<Key, int> &minimums,
                        const std::map<Key, int> &maximums,
                        const Reference &reference) {
    for (const auto &kv : minimums) {
        const auto maximum = maximums.find(kv.first);
        out << "occurrences " << reference(kv.first);
        if (maximum != maximums.end() && maximum->second == kv.second)
            out << " exactly " << kv.second << '\n';
        else
            out << " at least " << kv.second << '\n';
    }
    for (const auto &kv : maximums) {
        const auto minimum = minimums.find(kv.first);
        if (minimum != minimums.end() && minimum->second == kv.second) continue;
        out << "occurrences " << reference(kv.first)
            << " at most " << kv.second << '\n';
    }
}

} // namespace writer_detail

// Canonical authoring text. Explicit IDs and dictionary order survive conversion;
// optional defaults and empty constraint lists need not retain their JSON spelling.
inline std::string write(const ProblemStatement &problem) {
    std::string err;
    if (!problem.is_valid(err)) throw std::invalid_argument(err);

    using writer_detail::quote;
    const writer_detail::References resources(problem.resource_dictionary.resources);
    const writer_detail::References events(problem.event_dictionary.events);
    std::ostringstream out;
    out << "simulation duration " << problem.simulation_duration << "\n";

    for (const auto &resource : problem.resource_dictionary.resources) {
        out << "\nadd resource " << quote(resource.name)
            << " id " << resource.id
            << " minimum " << resource.min
            << " maximum " << resource.max
            << " units " << quote(resource.units)
            << " initial level " << problem.initial_resource_levels.at(resource.id)
            << '\n';
    }

    for (const auto &event : problem.event_dictionary.events) {
        out << "\nadd event " << quote(event.name)
            << " id " << event.id
            << " duration " << event.duration
            << " utility " << event.utility;
        if (event.max_utility >= 0) out << " max utility " << event.max_utility;
        out << '\n';
        if (event.resource_use.empty()) continue;
        out << "using resources\n";
        for (const auto &use : event.resource_use) {
            bool emitted = false;
            for (size_t time = 0; time < use.second.size(); ++time) {
                const int delta = use.second[time];
                if (delta == 0) continue;
                out << "  " << resources(use.first) << ' ';
                if (delta > 0) out << '+';
                out << delta << " at ";
                if (time == 0) out << "start";
                else if (time == static_cast<size_t>(event.duration)) out << "end";
                else out << "time " << time;
                out << '\n';
                emitted = true;
            }
            // An all-zero profile is still a declared resource-use entry.
            if (!emitted) out << "  " << resources(use.first) << " 0 at start\n";
        }
    }

    std::ostringstream constraints;
    for (const auto &kv : problem.event_start_locks) {
        for (int time : kv.second)
            constraints << "lock " << events(kv.first) << " at " << time << '\n';
    }
    writer_detail::occurrences(constraints, problem.event_minimum_occurrences,
                              problem.event_maximum_occurrences,
                              [&](int id) { return events(id); });
    writer_detail::occurrences(constraints, problem.event_set_minimum_occurrences,
                              problem.event_set_maximum_occurrences,
                              [&](const std::string &key) { return events.set(key); });

    for (const auto &kv : problem.event_time_restrictions) {
        for (const auto &interval : kv.second) {
            constraints << "forbid " << events(kv.first)
                        << " during [" << interval.first << ", " << interval.second << ")\n";
        }
    }
    for (const auto &kv : problem.event_order_precedences) {
        for (const auto &rule : kv.second) {
            constraints << "require " << events(kv.first)
                        << " after " << events(rule.antecedent);
            if (rule.delay < 0) constraints << " finishes";
            else constraints << " starts delay " << rule.delay;
            if (rule.one_time_gate) constraints << " once";
            constraints << '\n';
        }
    }
    const auto batches = [&](const auto &groups, const std::string &kind) {
        for (const auto &group : groups) {
            if (!group.empty()) constraints << kind << ' ' << events.group(group) << '\n';
        }
    };
    batches(problem.event_batch_starts, "batch starts");
    batches(problem.event_batch_ends, "batch ends");
    batches(problem.event_batch_sequences, "sequence");

    const auto final_levels = [&](const auto &levels, const std::string &relation) {
        for (const auto &kv : levels)
            constraints << "final level " << resources(kv.first)
                        << ' ' << relation << ' ' << kv.second << '\n';
    };
    final_levels(problem.final_resource_levels, "=");
    final_levels(problem.final_resource_min_levels, "at least");
    final_levels(problem.final_resource_max_levels, "at most");

    if (!constraints.str().empty()) out << '\n' << constraints.str();
    return out.str();
}

} // namespace echo

#endif
