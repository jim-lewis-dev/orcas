#ifndef EVENT_HPP
#define EVENT_HPP

#include <map>
#include <string>
#include <vector>
#include <cstdlib>
#include <climits>
#include <fstream>
#include <sstream>
#include <utility>
#include <unordered_set>
#include <unordered_map>
#include <algorithm>
#include "json11.hpp"
#include "model_json.hpp"

class Event {
public:
	int id = 0;
	std::string name;
	int duration = 0;	// time units (e.g. seconds) >=0 (where 0 == instantaneous)
	int utility = 0;
	int max_utility = -1;	// optional cap on utility, -1 = uncapped

	// resource_id -> per-second deltas
	// CONVENTION: size must be == event duration + 1
	// indices 0..duration treated as real per-step contributions
	std::map<int, std::vector<int>> resource_use;

	Event() = default;
	Event(int id, const std::string &name, int duration, int utility, int max_utility = -1)
		: id(id), name(name), duration(duration), utility(utility), max_utility(max_utility) {}

	// Strict builder: validates duration and each per-second vector length.
	// Mirrors the style of from_json (bool + err, no exceptions).
	static bool make(int id,
					 const std::string &name,
					 int duration,
					 int utility,
					 int max_utility,
					 const std::map<int, std::vector<int>> &resource_use_in,
					 Event &out,
					 std::string &err) {
		if (duration < 0) {
			err = "Event::make(..):  event.duration must be >= 0";
			return false;
		}
		//Event ev(id, name, duration, utility);
		if (max_utility != -1) {
			if (max_utility < 0) {
				err = "Event::make(..):  event.max_utility must be >= 0 (or omit)";
				return false;
			}
			if (utility <= 0) {
				err = "Event::make(..):  event.max_utility requires event.utility > 0";
				return false;
			}
		}
		Event ev(id, name, duration, utility, max_utility);
		for (const auto &kv : resource_use_in) {
			const int resource_id = kv.first;
			const auto &vec = kv.second;
			if (static_cast<int>(vec.size()) != duration + 1) {
				err = "Event::make(..):  resource_use[" + std::to_string(resource_id) + "] length "
					+ std::to_string(vec.size()) + " != duration + 1 "
					+ std::to_string(duration + 1);
				return false;
			}
			ev.resource_use.emplace(resource_id, vec);
		}
		out = std::move(ev);
		return true;
	}

	json11::Json to_json() const {
		using json11::Json;
		Json::object ru_obj;
		for (const auto &kv : resource_use) {
			const int resource_id = kv.first;
			const auto &deltas = kv.second;
			json11::Json::array arr;
			arr.reserve(deltas.size());
			for (int v : deltas) arr.push_back(v);
			ru_obj[std::to_string(resource_id)] = arr;
		}
		Json::object obj{
			{"id", id},
			{"name", name},
			{"duration", duration},
			{"utility", utility},
			{"resource_use", ru_obj}
		};
		if (max_utility >= 0) obj["max_utility"] = max_utility;
		return obj;
	}

	// Strict parse: returns false and sets err on any violation.
	// Requirements:
	// - id/name/duration/utility present with correct types
	// - duration >= 0
	// - resource_use is an object keyed by integer resource ids (as strings)
	// - each value is an array of integers with size == duration + 1
	static bool from_json(const json11::Json &j, Event &out, std::string &err) {
		err.clear();
		if (!model_json::Validator(err).check_event(j)) return false;
		using json11::Json;

		// Basic fields
		if (!j["id"].is_number()) {
			err = "Event::from_json(..):  event.id missing/invalid";
			return false;
		}
		if (!j["name"].is_string())	{
			err = "Event::from_json(..):  event.name missing/invalid";
			return false;
		}
		if (!j["duration"].is_number()) {
			err = "Event::from_json(..):  event.duration missing/invalid";
			return false;
		}
		if (!j["utility"].is_number()) {
			err = "Event::from_json(..):  event.utility missing/invalid";
			return false;
		}

		Event ev;
		ev.id = j["id"].int_value();
		ev.name = j["name"].string_value();
		ev.duration = j["duration"].int_value();
		ev.utility = j["utility"].int_value();
		ev.max_utility = -1;

		if (ev.duration < 0) {
			err = "Event::from_json(..):  event.duration must be >= 0";
			return false;
		}

		// max_utility (optional)
		const auto j_mu = j["max_utility"];
		if (!j_mu.is_null()) {
			if (!j_mu.is_number()) {
				err = "Event::from_json(..):  event.max_utility must be an integer";
				return false;
			}
			ev.max_utility = j_mu.int_value();
			if (ev.max_utility < 0) {
				err = "Event::from_json(..):  event.max_utility must be >= 0 (or omit)";
				return false;
			}
			if (ev.utility <= 0) {
				err = "Event::from_json(..):  event.max_utility requires event.utility > 0";
				return false;
			}
		}

		// resource_use (optional; omissions allowed)
		auto ru = j["resource_use"];
		if (ru.is_null()) {
			out = std::move(ev);
			return true;
		}
		if (!ru.is_object()) {
			err = "Event::from_json(..):  event.resource_use must be an object";
			return false;
		}

		for (const auto &kv : ru.object_items()) {
			// key must be integer (encoded as string)
			const std::string &k = kv.first;
			char *end = nullptr;
			long resource_id_long = std::strtol(k.c_str(), &end, 10);
			if (k.empty() || end != k.c_str() + k.size()) {
				err = "Event::from_json(..): resource_use key is not an integer: '" + k + "'";
				return false;
			}
			if (resource_id_long < INT_MIN || resource_id_long > INT_MAX) {
				err = "Event::from_json(..): resource id out of int range: '" + k + "'";
				return false;
			}
			int resource_id = static_cast<int>(resource_id_long);

			const Json &val = kv.second;
			if (!val.is_array()) {
				err = "Event::from_json(..): resource_use[" + k + "] must be an array";
				return false;
			}

			const auto &items = val.array_items();
			if (static_cast<int>(items.size()) != ev.duration + 1) {
				err = "Event::from_json(..): resource_use[" + k + "] length "
					+ std::to_string(items.size())
					+ " != duration + 1 ("
					+ std::to_string(ev.duration + 1)
					+ ")";
				return false;
			}

			std::vector<int> deltas;
			deltas.reserve(items.size());
			for (const auto &x : items) {
				if (!x.is_number()) {
					err = "Event::from_json(..):  resource_use[" + k + "] contains non-integer";
					return false;
				}
				deltas.push_back(x.int_value());
			}
			ev.resource_use.emplace(resource_id, std::move(deltas));
		}

		out = std::move(ev);
		return true;
	}
};

class EventDictionary {
public:
	std::vector<Event> events;

	EventDictionary() = default;

	json11::Json to_json() const {
		json11::Json::array arr;
		arr.reserve(events.size());
		for (const auto &e : events) arr.push_back(e.to_json());
		return json11::Json::object{{"events", arr}};
	}

	// strict variant: validates and reports errors
	static bool from_json(const json11::Json &j, EventDictionary &out, std::string &err) {
		err.clear();
		if (!model_json::Validator(err).check_events(j)) return false;
		const auto arr = j["events"];
		if (!arr.is_array()) {
			err = "EventDictionary::from_json(..):  events must be an array";
			return false;
		}

		EventDictionary dict;
		dict.events.reserve(arr.array_items().size());

		std::unordered_set<int> seen_ids;
		seen_ids.reserve(arr.array_items().size());

		for (const auto &item : arr.array_items()) {
			Event e;
			std::string e2;
			if (!Event::from_json(item, e, e2)) {
				err = "EventDictionary::from_json(..):  invalid event: " + e2;
				return false;
			}
			if (!seen_ids.insert(e.id).second) {
				err = "EventDictionary::from_json(..):  duplicate event id " + std::to_string(e.id);
				return false;
			}
			dict.events.push_back(std::move(e));
		}
		out = std::move(dict);
		return true;
	}


	bool load_from_file(const std::string &path, std::string &err) {
		std::ifstream ifs(path);
		if (!ifs) {
			err = "EventDictionary::load_from_file(..):  cannot open " + path;
			return false;
		}
		std::ostringstream buf; buf << ifs.rdbuf();
		std::string text = buf.str(); ifs.close();

		auto j = json11::Json::parse(text, err);
		if (!err.empty()) {
			return false;
		}
		if (!from_json(j, *this, err)) {
			return false;
		}
		return true;
	}

	bool save_to_file(const std::string &path, std::string &err) const {
		std::ofstream ofs(path);
		if (!ofs) {
			err = "EventDictionary::save_to_file(..):  cannot open " + path + " for writing";
			return false;
		}
		ofs << to_json().dump();
		if (!ofs.good()) {
			err = "EventDictionary::save_to_file(..):  write error on " + path;
			return false;
		}
		ofs.close();
		return true;
	}
};

// Optional precedence rule for validating schedules and building formulations.
//	delay semantics:
//		- delay >= 0: measured from START of antecedent
//		- delay == -1: means "antecedent must finish first"
struct EventOrderPrecedenceRule {
	int antecedent = 0;		// event_id that must happen first
	int delay = -1;			// -1 => must finish first; otherwise >= 0
	bool one_time_gate = false;	// false => per-start counting; true => one-time gate
};

class EventTimeline {
public:
	// simulation_duration = number of discrete intervals (0..T-1).
	// starts has size T+1 for slots t=0..T.
	// starts[t] = events starting at t with t+duration <= T,
	// except duration==0 events which may start at t==T.
	int simulation_duration = 0;
	std::vector<std::vector<int>> starts;

	EventTimeline() = default;
	explicit EventTimeline(int sim_dur) : simulation_duration(sim_dur), starts(sim_dur+1) {}

	json11::Json to_json() const {
		using json11::Json;
		Json::array arr;
		arr.reserve(starts.size());
		for (const auto &slot : starts) {
			Json::array a;
			a.reserve(slot.size());
			for (int id : slot) a.push_back(id);
			arr.push_back(a);
		}
		return Json::object{
			{"simulation_duration", simulation_duration},
			{"starts", arr}
		};
	}

	// Strict parse: validates types and sizes; does NOT check against EventDictionary.
	static bool from_json(const json11::Json &j, EventTimeline &out, std::string &err) {
		err.clear();
		if (!model_json::Validator(err).check_event_timeline(j)) return false;
		using json11::Json;
		if (!j["simulation_duration"].is_number()) {
			err = "EventTimeline::from_json(..):  simulation_duration missing/invalid";
			return false;
		}
		int sim_dur = j["simulation_duration"].int_value();
		if (sim_dur < 0) {
			err = "EventTimeline::from_json(..):  simulation_duration must be >= 0";
			return false;
		}

		const auto js = j["starts"];
		if (!js.is_array()) {
			err = "EventTimeline::from_json(..):  starts must be an array";
			return false;
		}
		if (static_cast<int>(js.array_items().size()) != sim_dur + 1) {
			err = "EventTimeline::from_json(..):  starts length " + std::to_string(js.array_items().size())
				+ " != simulation_duration + 1 (" + std::to_string(sim_dur + 1) + ")";
			return false;
		}

		EventTimeline tl(sim_dur);
		for (int t = 0; t <= sim_dur; ++t) {
			const Json &slot = js.array_items()[static_cast<size_t>(t)];
			if (!slot.is_array()) {
				err = "EventTimeline::from_json(..):  starts[" + std::to_string(t) + "] must be an array";
				return false;
			}
			std::vector<int> ids;
			ids.reserve(slot.array_items().size());
			for (const auto &v : slot.array_items()) {
				if (!v.is_number()) {
					err = "EventTimeline::from_json(..):  starts[" + std::to_string(t) + "] contains non-integer";
					return false;
				}
				ids.push_back(v.int_value());
			}
			tl.starts[static_cast<size_t>(t)] = std::move(ids);
		}

		out = std::move(tl);
		return true;
	}

	bool is_valid(const EventDictionary &ed,
				  const std::map<int, std::vector<std::pair<int,int>>> &event_time_restrictions,
				  const std::map<int, std::vector<EventOrderPrecedenceRule>> &event_order_precedences,
				  const std::map<int,int> &event_maximum_occurrences,
				  const std::map<int,int> &event_minimum_occurrences,
				  std::string &err) const
	{
		validation_ctx ctx;
		if (!validate_base(ed, ctx, err)) { return false; }
		if (!validate_time_restrictions(ctx, event_time_restrictions, err)) { return false; }
		if (!validate_max_occurrences(ctx, event_maximum_occurrences, err)) { return false; }
		if (!validate_min_occurrences(ctx, event_minimum_occurrences, err)) { return false; }
		if (!validate_precedences(ctx, event_order_precedences, err)) { return false; }
		return true;
	}

private:
	struct validation_ctx {
		std::unordered_map<int,int> dur;
	};

	bool validate_base(const EventDictionary &ed, validation_ctx &ctx, std::string &err) const {
		if (simulation_duration < 0 || simulation_duration > INT_MAX - 2 ||
			starts.size() != static_cast<size_t>(simulation_duration) + 1) {
			err = "EventTimeline::validate_base(..):  invalid horizon or starts size";
			return false;
		}
		ctx.dur.clear();
		ctx.dur.reserve(ed.events.size());
		for (const auto &e : ed.events) {
			ctx.dur.emplace(e.id, e.duration);
		}

		for (int t = 0; t <= simulation_duration; ++t) {
			for (int id : starts[static_cast<size_t>(t)]) {
				if (!ctx.dur.count(id)) {
					err = "EventTimeline::validate_base(..):  unknown event id " +
						std::to_string(id) + " at t=" + std::to_string(t);
					return false;
				}
			}
		}

		std::unordered_map<int,int> next_ok_time;
		next_ok_time.reserve(ctx.dur.size());

		for (int t = 0; t <= simulation_duration; ++t) {
			std::unordered_set<int> seen;
			seen.reserve(starts[static_cast<size_t>(t)].size());

			for (int id : starts[static_cast<size_t>(t)]) {
			if (!seen.insert(id).second) {
					err = "EventTimeline::validate_base(..):  event id " + std::to_string(id) +
						" scheduled twice at t=" + std::to_string(t);
					return false;
				}

				int d = ctx.dur[id];
				if (d < 0) {
					err = "EventTimeline::validate_base(..):  event id " +
						std::to_string(id) + " has negative duration " + std::to_string(d);
					return false;
				}

				// New rule: only zero-duration events may be scheduled at the final boundary.
				if (t == simulation_duration && d != 0) {
					err = "EventTimeline::validate_base(..):  event id " +
						std::to_string(id) + " with duration " + std::to_string(d) +
						" cannot start at final boundary t=" + std::to_string(simulation_duration);
					return false;
				}

				auto it = next_ok_time.find(id);
				int ok = (it == next_ok_time.end()) ? 0 : it->second;
				if (t < ok) {
						err = "EventTimeline::validate_base(..):  event id " +
						std::to_string(id) + " starts at t=" + std::to_string(t) +
						" before it completes at t=" + std::to_string(ok);
					return false;
				}

				if (static_cast<long long>(t) + d > simulation_duration) {
					err = "EventTimeline::validate_base(..):  event id " +
						std::to_string(id) + " at t=" + std::to_string(t) +
						" with duration " + std::to_string(d) +
						" exceeds simulation end " + std::to_string(simulation_duration);
					return false;
				}

				next_ok_time[id] = t + d;
			}
		}

		return true;
	}

	bool validate_time_restrictions(const validation_ctx &ctx,
									const std::map<int, std::vector<std::pair<int,int>>> &event_time_restrictions,
									std::string &err) const
	{
		if (event_time_restrictions.empty()) {
			return true;
		}

		// Match the model's existing union of overlapping/touching windows.
		// In particular, an instantaneous event at a touching boundary is
		// evaluated against that union, not against each original window.
		std::map<int, std::vector<std::pair<int,int>>> merged_restrictions;
		for (const auto &kv : event_time_restrictions) {
			auto intervals = kv.second;
			std::sort(intervals.begin(), intervals.end());
			auto &merged = merged_restrictions[kv.first];
			for (const auto &iv : intervals) {
				if (merged.empty() || iv.first > merged.back().second) merged.push_back(iv);
				else merged.back().second = std::max(merged.back().second, iv.second);
			}
		}

		for (int t = 0; t <= simulation_duration; ++t) {
			for (int id : starts[static_cast<size_t>(t)]) {
				auto rit = merged_restrictions.find(id);
				if (rit == merged_restrictions.end()) continue;

				int d = ctx.dur.at(id);
				int start_t = t;
				int end_t = t + d;

				for (const auto &iv : rit->second) {
					int a = iv.first;
					int b = iv.second;
					// overlap test for half-open intervals
					if (start_t < b && a < end_t) {
						err = "EventTimeline::validate_time_restrictions(..):  event id " +
							  std::to_string(id) + " starts at t=" +
							  std::to_string(t) +
							  " overlaps forbidden interval [" +
							  std::to_string(a) + "," + std::to_string(b) + "]";
						return false;
					}
				}
			}
		}
		return true;
	}

	bool validate_max_occurrences(const validation_ctx &ctx, const std::map<int,int> &event_maximum_occurrences, std::string &err) const {
		if (event_maximum_occurrences.empty()) {
			return true;
		}

		std::unordered_map<int,int> count;
		count.reserve(event_maximum_occurrences.size());

		for (int t = 0; t <= simulation_duration; ++t) {
			for (int id : starts[static_cast<size_t>(t)]) {
				count[id] += 1;
			}
		}

		for (const auto &kv : event_maximum_occurrences) {
			int eid = kv.first;
			int cap = kv.second;

			if (!ctx.dur.count(eid)) {
				err = "EventTimeline::validate_max_occurrences(..):  event_maximum_occurrences refers to unknown event id " +
					  std::to_string(eid);
				return false;
			}

			if (cap < 0) {
				err = "EventTimeline::validate_max_occurrences(..):  event_maximum_occurrences cap must be >= 0 for event id " +
					  std::to_string(eid);
				return false;
			}

			int used = 0;
			auto it = count.find(eid);
			if (it != count.end()) used = it->second;

			if (used > cap) {
				err = "EventTimeline::validate_max_occurrences(..):  event id " +
					  std::to_string(eid) + " exceeds max occurrences: used " +
					  std::to_string(used) + " > cap " + std::to_string(cap);
				return false;
			}
		}

		return true;
	}

	bool validate_min_occurrences(const validation_ctx &ctx, const std::map<int,int> &event_minimum_occurrences, std::string &err) const {
		if (event_minimum_occurrences.empty()) {
			return true;
		}

		std::unordered_map<int,int> count;
		count.reserve(event_minimum_occurrences.size());

		for (int t = 0; t <= simulation_duration; ++t) {
			for (int id : starts[static_cast<size_t>(t)]) {
				count[id] += 1;
			}
		}

		for (const auto &kv : event_minimum_occurrences) {
			int eid = kv.first;
			int min_req = kv.second;

			if (!ctx.dur.count(eid)) {
				err = "EventTimeline::validate_min_occurrences(..):  event_minimum_occurrences refers to unknown event id " +
					  std::to_string(eid);
				return false;
			}

			if (min_req < 0) {
				err = "EventTimeline::validate_min_occurrences(..):  event_minimum_occurrences min must be >= 0 for event id " +
					  std::to_string(eid);
				return false;
			}

			int used = 0;
			auto it = count.find(eid);
			if (it != count.end()) used = it->second;

			if (used < min_req) {
				err = "EventTimeline::validate_min_occurrences(..):  event id " +
					  std::to_string(eid) + " below min occurrences: used " +
					  std::to_string(used) + " < min " + std::to_string(min_req);
				return false;
			}
		}

		return true;

	  }
	bool validate_precedences(const validation_ctx &ctx,
							  const std::map<int, std::vector<EventOrderPrecedenceRule>> &event_order_precedences,
							  std::string &err) const
	{
		if (event_order_precedences.empty()) {
			return true;
		}

		// Build start times per event id
		std::unordered_map<int, std::vector<int>> starts_by_event;
		starts_by_event.reserve(ctx.dur.size());

		for (int t = 0; t <= simulation_duration; ++t) {
			for (int id : starts[static_cast<size_t>(t)]) {
				starts_by_event[id].push_back(t);
			}
		}

		// Prefix cache per event for fast counting checks
		std::unordered_map<int, std::vector<int>> prefix_by_event;
		prefix_by_event.reserve(ctx.dur.size());

		auto get_prefix = [&](int event_id) -> const std::vector<int>& {
			auto it = prefix_by_event.find(event_id);
			if (it != prefix_by_event.end()) {
				return it->second;
			}

			std::vector<int> pref(simulation_duration + 1, 0);
			auto sit = starts_by_event.find(event_id);
			if (sit != starts_by_event.end()) {
				for (int t : sit->second) {
					pref[static_cast<size_t>(t)] += 1;
				}
			}

			for (int t = 1; t <= simulation_duration; ++t) {
				pref[static_cast<size_t>(t)] += pref[static_cast<size_t>(t - 1)];
			}

			auto ins = prefix_by_event.emplace(event_id, std::move(pref));
			return ins.first->second;
		};

		for (const auto &kv : event_order_precedences) {
			const int dep_id = kv.first;
			const auto &rules = kv.second;

			if (!ctx.dur.count(dep_id)) {
				err = "EventTimeline::validate_precedences(..):  precedence dependent event id " +
					  std::to_string(dep_id) + " not found in EventDictionary";
				return false;
			}

			const auto &prefB = get_prefix(dep_id);

			for (const auto &rule : rules) {
				const int ant_id = rule.antecedent;

				if (!ctx.dur.count(ant_id)) {
					err = "EventTimeline::validate_precedences(..):  precedence antecedent event id " +
						  std::to_string(ant_id) + " not found in EventDictionary";
					return false;
				}

				const int durA = ctx.dur.at(ant_id);
				const int cutoff = (rule.delay >= 0) ? rule.delay : durA;

				const auto &prefA = get_prefix(ant_id);

				if (rule.one_time_gate) {
					auto sb_it = starts_by_event.find(dep_id);
					if (sb_it != starts_by_event.end()) {
						for (int tB : sb_it->second) {
							const int limit = tB - cutoff;
							const int a_count = (limit >= 0) ? prefA[static_cast<size_t>(limit)] : 0;
							if (a_count == 0) {
								err = "EventTimeline::validate_precedences(..):  precedence one_time_gate violated: event " +
									  std::to_string(dep_id) + " starts at t=" + std::to_string(tB) +
									  " but antecedent " + std::to_string(ant_id) +
									  " has no start <= t-" + std::to_string(cutoff);
								return false;
							}
						}
					}
				} else {
					for (int t = 0; t <= simulation_duration; ++t) {
						const int b_count = prefB[static_cast<size_t>(t)];
						const int limit = t - cutoff;
						const int a_count = (limit >= 0) ? prefA[static_cast<size_t>(limit)] : 0;

						if (b_count > a_count) {
							err = "EventTimeline::validate_precedences(..):  precedence counting violated: event " +
								  std::to_string(dep_id) + " has " + std::to_string(b_count) +
								  " starts by t=" + std::to_string(t) +
								  " but antecedent " + std::to_string(ant_id) +
								  " has only " + std::to_string(a_count) +
								  " starts by t-" + std::to_string(cutoff);
							return false;
						}
					}
				}
			}
		}

		return true;
	}
};

#endif
