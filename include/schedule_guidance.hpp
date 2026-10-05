#ifndef SCHEDULE_GUIDANCE_HPP
#define SCHEDULE_GUIDANCE_HPP

#include <algorithm>
#include <cmath>
#include <climits>
#include <cstdint>
#include <map>
#include <set>
#include <string>
#include <utility>
#include <vector>
#include "problem_statement.hpp"
#include "solver_api.hpp"

namespace schedule_guidance {

struct Start { int event_id = 0; int time = 0; };
struct Guidance {
	std::vector<Start> starts;
	bool complete = false;
	int horizon = -1;
};

namespace detail {
inline bool error(std::string &err, const std::string &message) { err = message; return false; }
inline bool integer(const json11::Json &value, int &out, const std::string &path, std::string &err) {
	if (!value.is_number() || !std::isfinite(value.number_value()) ||
		std::floor(value.number_value()) != value.number_value() ||
		value.number_value() < INT_MIN || value.number_value() > INT_MAX)
		return error(err, path + " must be a signed 32-bit integer");
	out = static_cast<int>(value.number_value());
	return true;
}
inline bool keys(const json11::Json &value, const std::set<std::string> &allowed,
				 const std::string &path, std::string &err) {
	for (const auto &kv : value.object_items())
		if (!allowed.count(kv.first)) return error(err, path + " has unknown field '" + kv.first + "'");
	return true;
}
inline bool append(Guidance &out, std::set<std::pair<int, int>> &seen, int event, int time,
				   const std::string &path, std::string &err) {
	if (time < 0) return error(err, path + ": start time must be nonnegative");
	if (!seen.insert({event, time}).second)
		return error(err, path + ": duplicate event start for id " + std::to_string(event) + " at time " + std::to_string(time));
	out.starts.push_back({event, time});
	return true;
}
inline bool horizon_matches(const Guidance &guidance, int horizon, std::string &err) {
	if (guidance.complete && guidance.horizon != horizon)
		return error(err, "saved event timeline horizon differs from the current problem; use a sparse start list to adapt it");
	return true;
}
} // namespace detail

// Read a complete saved timeline, or a sparse list whose omissions are unknown.
// Result/model wrappers retain their existing metadata; only the schedule is used.
inline bool parse(const json11::Json &input, Guidance &out, std::string &err) {
	err.clear();
	const json11::Json *value = &input;
	if (value->is_object() && value->object_items().count("solution")) {
		value = &(*value)["solution"];
		if (!value->is_object()) return detail::error(err, "solution must be an object containing event_timeline");
	}
	if (value->is_object() && value->object_items().count("event_timeline")) value = &(*value)["event_timeline"];
	Guidance parsed;
	std::set<std::pair<int, int>> seen;
	if (value->is_object() && value->object_items().count("simulation_duration")) {
		if (!detail::keys(*value, {"simulation_duration", "starts"}, "event_timeline", err)) return false;
		if (!detail::integer((*value)["simulation_duration"], parsed.horizon, "simulation_duration", err)) return false;
		if (parsed.horizon < 1 || parsed.horizon > INT_MAX - 2)
			return detail::error(err, "simulation_duration must be in [1, INT_MAX-2]");
		const auto &slots = (*value)["starts"];
		if (!slots.is_array() || slots.array_items().size() != static_cast<size_t>(parsed.horizon) + 1)
			return detail::error(err, "event_timeline.starts must contain simulation_duration+1 time slots");
		for (size_t time = 0; time < slots.array_items().size(); ++time) {
			const auto &slot = slots[time];
			const std::string path = "event_timeline.starts[" + std::to_string(time) + "]";
			if (!slot.is_array()) return detail::error(err, path + " must be an array of event IDs");
			for (size_t i = 0; i < slot.array_items().size(); ++i) {
				int event;
				if (!detail::integer(slot[i], event, path + "[" + std::to_string(i) + "]", err) ||
					!detail::append(parsed, seen, event, static_cast<int>(time), path, err)) return false;
			}
		}
		parsed.complete = true;
	} else {
		if (value->is_object()) {
			if (!detail::keys(*value, {"starts"}, "guidance", err)) return false;
			value = &(*value)["starts"];
		}
		if (!value->is_array())
			return detail::error(err, "guidance must contain an event timeline or a list of {event_id,time} starts");
		for (size_t i = 0; i < value->array_items().size(); ++i) {
			const auto &entry = (*value)[i];
			const std::string path = "starts[" + std::to_string(i) + "]";
			if (!entry.is_object()) return detail::error(err, path + " must be an {event_id,time} object");
			if (!detail::keys(entry, {"event_id", "time"}, path, err)) return false;
			int event, time;
			if (!detail::integer(entry["event_id"], event, path + ".event_id", err) ||
				!detail::integer(entry["time"], time, path + ".time", err) ||
				!detail::append(parsed, seen, event, time, path, err)) return false;
		}
	}
	out = std::move(parsed);
	return true;
}

// Map event IDs/time coordinates to the current model, never persisted VarIds.
// A complete timeline specifies zeros as well as ones; a sparse list specifies
// only its positive starts. Pruned soft starts may be changed by the solver.
inline bool make_hints(const Guidance &guidance, const NeutralModel &model,
					   std::vector<std::pair<int, std::int64_t>> &values,
					   size_t &ignored, std::string &err) {
	err.clear();
	if (!detail::horizon_matches(guidance, model.T, err)) return false;
	if (model.maps.evt_ids.size() != model.maps.x_vars.size())
		return detail::error(err, "internal error: event start maps are inconsistent");
	std::map<int, size_t> event_indices;
	for (size_t i = 0; i < model.maps.evt_ids.size(); ++i)
		if (!event_indices.emplace(model.maps.evt_ids[i], i).second)
			return detail::error(err, "internal error: duplicate model event IDs");
	std::set<std::pair<int, int>> seen;
	std::set<int> selected;
	size_t pruned = 0;
	for (const auto &start : guidance.starts) {
		if (!seen.insert({start.event_id, start.time}).second)
			return detail::error(err, "duplicate guidance event/time coordinate");
		const auto found = event_indices.find(start.event_id);
		if (found == event_indices.end())
			return detail::error(err, "guidance refers to unknown event id " + std::to_string(start.event_id));
		if (start.time < 0 || start.time > model.T)
			return detail::error(err, "guidance start time is outside the simulation horizon");
		const auto &starts = model.maps.x_vars[found->second];
		if (static_cast<size_t>(start.time) >= starts.size())
			return detail::error(err, "event id " + std::to_string(start.event_id) + " cannot finish inside the horizon from start time " + std::to_string(start.time));
		const int index = starts[start.time].idx;
		if (index < 0) { ++pruned; continue; }
		if (static_cast<size_t>(index) >= model.var_bounds.size())
			return detail::error(err, "internal error: invalid event start variable");
		selected.insert(index);
	}
	std::vector<std::pair<int, std::int64_t>> mapped;
	if (guidance.complete) {
		for (const auto &starts : model.maps.x_vars) for (const auto &variable : starts) {
			if (variable.idx < 0) continue;
			if (static_cast<size_t>(variable.idx) >= model.var_bounds.size())
				return detail::error(err, "internal error: invalid event start variable");
			mapped.emplace_back(variable.idx, selected.count(variable.idx) ? 1 : 0);
		}
	} else for (int index : selected) mapped.emplace_back(index, 1);
	values = std::move(mapped);
	ignored = pruned;
	return true;
}

// Lock files require their listed starts only, including when imported from a
// complete timeline. No unlisted event/time decision is fixed to zero.
inline bool merge_locks(const Guidance &guidance, ProblemStatement &problem, std::string &err) {
	err.clear();
	if (!problem.is_valid(err) || !detail::horizon_matches(guidance, problem.simulation_duration, err)) return false;
	std::map<int, int> durations;
	for (const auto &event : problem.event_dictionary.events) durations[event.id] = event.duration;
	auto locks = problem.event_start_locks;
	std::set<std::pair<int, int>> seen;
	for (const auto &start : guidance.starts) {
		if (!seen.insert({start.event_id, start.time}).second)
			return detail::error(err, "duplicate lock event/time coordinate");
		const auto event = durations.find(start.event_id);
		if (event == durations.end()) return detail::error(err, "lock refers to unknown event id " + std::to_string(start.event_id));
		if (start.time < 0 || start.time > problem.simulation_duration - event->second)
			return detail::error(err, "lock start is outside the event horizon for id " + std::to_string(start.event_id));
		auto &times = locks[start.event_id];
		if (std::find(times.begin(), times.end(), start.time) == times.end()) times.push_back(start.time);
	}
	for (auto &entry : locks) std::sort(entry.second.begin(), entry.second.end());
	problem.event_start_locks = std::move(locks);
	return true;
}

} // namespace schedule_guidance
#endif
