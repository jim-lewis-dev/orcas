#ifndef ECHO_JSON_HPP
#define ECHO_JSON_HPP

#include <charconv>
#include <cmath>
#include <initializer_list>
#include <set>
#include "problem_statement.hpp"

namespace echo {
namespace json_detail {

// Check the JSON representation before the core parser converts numeric values
// to int. Cross references and modeling semantics remain owned by ORCAS.
class Validator {
    using Json = json11::Json;
    std::string &error;

    bool fail(const std::string &path, const std::string &message) {
        error = path + ": " + message;
        return false;
    }
    static std::string key_path(const std::string &path, const std::string &key) {
        return path + "[" + Json(key).dump() + "]";
    }
    static std::string item_path(const std::string &path, size_t index) {
        return path + "[" + std::to_string(index) + "]";
    }
    static bool has(const Json &value, const std::string &field) {
        return value.object_items().count(field) != 0;
    }
    bool object(const Json &value, const std::string &path) {
        return value.is_object() || fail(path, "expected an object");
    }
    bool array(const Json &value, const std::string &path) {
        return value.is_array() || fail(path, "expected an array");
    }
    bool string(const Json &value, const std::string &path) {
        return value.is_string() || fail(path, "expected a string");
    }
    bool integer(const Json &value, const std::string &path,
                 int minimum = INT_MIN, int maximum = INT_MAX) {
        const double number = value.number_value();
        if (!value.is_number() || !std::isfinite(number) || std::floor(number) != number ||
            number < minimum || number > maximum)
            return fail(path, "expected an integer in [" + std::to_string(minimum) +
                              ", " + std::to_string(maximum) + "]");
        return true;
    }
    bool fields(const Json &value, const std::string &path,
                std::initializer_list<const char *> allowed) {
        if (!object(value, path)) return false;
        for (const auto &entry : value.object_items()) {
            bool known = false;
            for (const char *field : allowed) if (entry.first == field) known = true;
            if (!known) return fail(key_path(path, entry.first), "unknown field");
        }
        return true;
    }
    bool id_key(const std::string &key, const std::string &path) {
        int value = 0;
        const auto result = std::from_chars(key.data(), key.data() + key.size(), value);
        if (result.ec != std::errc() || result.ptr != key.data() + key.size() ||
            std::to_string(value) != key)
            return fail(path, "expected a canonical integer ID key (for example \"1\" or \"-2\")");
        return true;
    }
    bool integer_array(const Json &value, const std::string &path) {
        if (!array(value, path)) return false;
        for (size_t i = 0; i < value.array_items().size(); ++i)
            if (!integer(value[i], item_path(path, i))) return false;
        return true;
    }
    bool levels(const Json &value, const std::string &path, bool counts = false) {
        if (!object(value, path)) return false;
        std::set<std::vector<int>> seen_sets;
        for (const auto &entry : value.object_items()) {
            const std::string entry_path = key_path(path, entry.first);
            if (counts && !entry.first.empty() && entry.first.front() == '{') {
                std::vector<int> ids;
                if (!ProblemStatement::parse_event_set_ids(entry.first, ids))
                    return fail(entry_path, "expected an event ID set such as {1,2}");
                if (!seen_sets.insert(ids).second)
                    return fail(entry_path, "duplicate event set after normalizing its IDs");
            } else if (!id_key(entry.first, entry_path)) return false;
            if (!integer(entry.second, entry_path, counts ? 0 : INT_MIN)) return false;
        }
        return true;
    }
    bool resources(const Json &value) {
        const std::string path = "$.resource_dictionary";
        if (!fields(value, path, {"resources"}) ||
            !array(value["resources"], path + ".resources")) return false;
        const auto &items = value["resources"].array_items();
        for (size_t i = 0; i < items.size(); ++i) {
            const auto &resource = items[i];
            const std::string p = item_path(path + ".resources", i);
            if (!fields(resource, p, {"id", "name", "min", "max", "units"}) ||
                !integer(resource["id"], p + ".id") ||
                !string(resource["name"], p + ".name") ||
                !integer(resource["min"], p + ".min") ||
                !integer(resource["max"], p + ".max")) return false;
            if (has(resource, "units") && !string(resource["units"], p + ".units")) return false;
        }
        return true;
    }
    bool events(const Json &value) {
        const std::string path = "$.event_dictionary";
        if (!fields(value, path, {"events"}) ||
            !array(value["events"], path + ".events")) return false;
        const auto &items = value["events"].array_items();
        for (size_t i = 0; i < items.size(); ++i) {
            const auto &event = items[i];
            const std::string p = item_path(path + ".events", i);
            if (!fields(event, p, {"id", "name", "duration", "utility", "max_utility", "resource_use"}) ||
                !integer(event["id"], p + ".id") ||
                !string(event["name"], p + ".name") ||
                !integer(event["duration"], p + ".duration", 0, INT_MAX - 1) ||
                !integer(event["utility"], p + ".utility")) return false;
            if (has(event, "max_utility") && !integer(event["max_utility"], p + ".max_utility", 0)) return false;
            if (has(event, "resource_use") && !object(event["resource_use"], p + ".resource_use")) return false;
            for (const auto &entry : event["resource_use"].object_items()) {
                const std::string rp = key_path(p + ".resource_use", entry.first);
                if (!id_key(entry.first, rp) || !integer_array(entry.second, rp)) return false;
            }
        }
        return true;
    }
    bool restrictions(const Json &value) {
        const std::string path = "$.event_time_restrictions";
        if (!object(value, path)) return false;
        for (const auto &entry : value.object_items()) {
            const std::string p = key_path(path, entry.first);
            if (!id_key(entry.first, p) || !fields(entry.second, p, {"forbidden_run_intervals"})) return false;
            const auto &intervals = entry.second["forbidden_run_intervals"];
            if (!array(intervals, p + ".forbidden_run_intervals")) return false;
            for (size_t i = 0; i < intervals.array_items().size(); ++i) {
                const std::string ip = item_path(p + ".forbidden_run_intervals", i);
                if (!integer_array(intervals[i], ip)) return false;
                if (intervals[i].array_items().size() != 2) return fail(ip, "expected [start, end]");
            }
        }
        return true;
    }
    bool precedences(const Json &value) {
        const std::string path = "$.event_order_precedences";
        if (!object(value, path)) return false;
        for (const auto &entry : value.object_items()) {
            const std::string p = key_path(path, entry.first);
            if (!id_key(entry.first, p) || !fields(entry.second, p, {"precedences"})) return false;
            const auto &rules = entry.second["precedences"];
            if (!array(rules, p + ".precedences")) return false;
            for (size_t i = 0; i < rules.array_items().size(); ++i) {
                const auto &rule = rules[i];
                const std::string rp = item_path(p + ".precedences", i);
                if (!fields(rule, rp, {"antecedent", "delay", "one_time_gate"}) ||
                    !integer(rule["antecedent"], rp + ".antecedent")) return false;
                if (has(rule, "delay") && !integer(rule["delay"], rp + ".delay", 0)) return false;
                if (has(rule, "one_time_gate") && !rule["one_time_gate"].is_bool())
                    return fail(rp + ".one_time_gate", "expected a boolean");
            }
        }
        return true;
    }
public:
    explicit Validator(std::string &err) : error(err) {}

    bool check(const Json &value) {
        if (!fields(value, "$", {
                "resource_dictionary", "event_dictionary", "simulation_duration", "initial_resource_levels",
                "final_resource_min_levels", "final_resource_max_levels", "final_resource_levels",
                "event_minimum_occurrences", "event_maximum_occurrences", "event_time_restrictions",
                "event_order_precedences", "event_start_locks", "event_batch_starts", "event_batch_ends", "event_batch_sequences",
                "solution"}) ||
            !integer(value["simulation_duration"], "$.simulation_duration", 1, INT_MAX - 2) ||
            !resources(value["resource_dictionary"]) || !events(value["event_dictionary"]) ||
            !levels(value["initial_resource_levels"], "$.initial_resource_levels")) return false;
        for (const char *field : {"final_resource_min_levels", "final_resource_max_levels", "final_resource_levels"})
            if (has(value, field) && !levels(value[field], std::string("$.") + field)) return false;
        for (const char *field : {"event_minimum_occurrences", "event_maximum_occurrences"})
            if (has(value, field) && !levels(value[field], std::string("$.") + field, true)) return false;
        if (has(value, "event_time_restrictions") && !restrictions(value["event_time_restrictions"])) return false;
        if (has(value, "event_order_precedences") && !precedences(value["event_order_precedences"])) return false;
        if (has(value, "event_start_locks")) {
            const auto &locks = value["event_start_locks"];
            if (!object(locks, "$.event_start_locks")) return false;
            for (const auto &entry : locks.object_items()) {
                const std::string path = key_path("$.event_start_locks", entry.first);
                if (!id_key(entry.first, path) || !integer_array(entry.second, path)) return false;
            }
        }
        for (const char *field : {"event_batch_starts", "event_batch_ends", "event_batch_sequences"}) {
            if (!has(value, field)) continue;
            const std::string path = std::string("$.") + field;
            if (!array(value[field], path)) return false;
            for (size_t i = 0; i < value[field].array_items().size(); ++i)
                if (!integer_array(value[field][i], item_path(path, i))) return false;
        }
        return true;
    }
};
} // namespace json_detail

inline bool from_json(const json11::Json &value, ProblemStatement &out, std::string &err) {
    err.clear();
    if (!json_detail::Validator(err).check(value)) return false;
    if (!ProblemStatement::from_json(value, out, err)) {
        err = "$: " + err;
        return false;
    }
    return true;
}
} // namespace echo

#endif
