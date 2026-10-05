#ifndef PROBLEM_STATEMENT_HPP
#define PROBLEM_STATEMENT_HPP

#include <string>
#include <map>
#include <fstream>
#include <sstream>
#include <cstdlib>
#include <climits>
#include <vector>
#include <algorithm>
#include <unordered_map>
#include <charconv>
#include <cmath>
#include "json11.hpp"
#include "resource.hpp"
#include "event.hpp"

class ProblemStatement {
public:
	ResourceDictionary resource_dictionary;
	EventDictionary event_dictionary;
	int simulation_duration = 0;  // seconds, >= 1
	std::map<int, int> initial_resource_levels; // resource_id -> starting level

	// Optional: resource_id -> final min bound at L[T+1]
	std::map<int, int> final_resource_min_levels;

	// Optional: resource_id -> final max bound at L[T+1]
	std::map<int, int> final_resource_max_levels;

	// Optional: resource_id -> exact final level at L[T+1]
	std::map<int, int> final_resource_levels;

	// Optional: event_id -> max number of starts allowed; if omitted for an event, it is unlimited
	std::map<int, int> event_maximum_occurrences;

	// Optional: event_id -> min number of starts allowed; if omitted for an event, it is zero
	std::map<int, int> event_minimum_occurrences;

	// Optional: canonical set key "{a,b,c}" -> max number of starts allowed across that set; if omitted for a set, it is unlimited
	std::map<std::string, int> event_set_maximum_occurrences;

	// Optional: canonical set key "{a,b,c}" -> min number of starts required across that set; if omitted for a set, it is zero
	std::map<std::string, int> event_set_minimum_occurrences;

	// Optional: event_id -> list of forbidden [start, end) intervals in simulation time
	std::map<int, std::vector<std::pair<int,int>>> event_time_restrictions;

	// Optional: event_id -> list of order precedence rules that must be satisfied for this event's starts
	std::map<int, std::vector<EventOrderPrecedenceRule>> event_order_precedences;

	// Required event starts. Other start decisions remain free.
	std::map<int, std::vector<int>> event_start_locks;

	// Optional: batches of event ids that must start together.
	// JSON format:
	//   "event_batch_starts": [
	//     [2,3,4],
	//     [6,7,8,9]
	//   ]
	std::vector<std::vector<int>> event_batch_starts;

	// Optional: batches of event ids that must end together.
	// JSON format:
	//   "event_batch_ends": [
	//     [2,3,4],
	//     [6,7,8,9]
	//   ]
	std::vector<std::vector<int>> event_batch_ends;

	// Optional: ordered sequences of event ids that must execute back-to-back in the given order.
	// JSON format:
	//   "event_batch_sequences": [
	//     [5,3,7,6],
	//     [1,2]
	//   ]
	std::vector<std::vector<int>> event_batch_sequences;

	ProblemStatement() = default;

	// Validate references even when the problem was built in memory rather than
	// parsed from JSON. No solver may silently discard an unknown id.
	bool is_valid(std::string &err) const {
		err.clear();
		auto fail = [&](const std::string &message) {
			err = "ProblemStatement::is_valid(..):  " + message;
			return false;
		};
		if (simulation_duration < 1 || simulation_duration > INT_MAX - 2)
			return fail("simulation_duration must be in [1, INT_MAX-2]");

		std::map<int, const Resource*> resources;
		for (const auto &r : resource_dictionary.resources) {
			if (!resources.emplace(r.id, &r).second)
				return fail("duplicate resource id " + std::to_string(r.id));
			if (r.min > r.max) return fail("resource min exceeds max for id " + std::to_string(r.id));
			auto it = initial_resource_levels.find(r.id);
			if (it == initial_resource_levels.end())
				return fail("missing initial level for resource id " + std::to_string(r.id));
			if (it->second < r.min || it->second > r.max)
				return fail("initial level out of bounds for resource id " + std::to_string(r.id));
		}
		auto resource_refs_valid = [&](const auto &levels, const std::string &field) {
			for (const auto &kv : levels) {
				if (!resources.count(kv.first))
					return fail(field + " refers to unknown resource id " + std::to_string(kv.first));
			}
			return true;
		};
		if (!resource_refs_valid(initial_resource_levels, "initial_resource_levels") ||
			!resource_refs_valid(final_resource_levels, "final_resource_levels") ||
			!resource_refs_valid(final_resource_min_levels, "final_resource_min_levels") ||
			!resource_refs_valid(final_resource_max_levels, "final_resource_max_levels")) return false;
		for (const auto &kv : final_resource_min_levels) {
			auto it = final_resource_max_levels.find(kv.first);
			if (it != final_resource_max_levels.end() && kv.second > it->second)
				return fail("final minimum exceeds final maximum for resource id " + std::to_string(kv.first));
		}
		for (const auto &kv : final_resource_levels) {
			auto lo = final_resource_min_levels.find(kv.first);
			auto hi = final_resource_max_levels.find(kv.first);
			if ((lo != final_resource_min_levels.end() && kv.second < lo->second) ||
				(hi != final_resource_max_levels.end() && kv.second > hi->second))
				return fail("exact final level violates final bounds for resource id " + std::to_string(kv.first));
		}

		std::map<int, const Event*> events;
		for (const auto &e : event_dictionary.events) {
			if (!events.emplace(e.id, &e).second)
				return fail("duplicate event id " + std::to_string(e.id));
			if (e.duration < 0 || e.duration > INT_MAX - 1)
				return fail("invalid duration for event id " + std::to_string(e.id));
			if (e.max_utility < -1 || (e.max_utility >= 0 && e.utility <= 0))
				return fail("invalid max_utility for event id " + std::to_string(e.id));
			for (const auto &ru : e.resource_use) {
				if (!resources.count(ru.first))
					return fail("event id " + std::to_string(e.id) + " refers to unknown resource id " + std::to_string(ru.first));
				if (ru.second.size() != static_cast<size_t>(e.duration) + 1)
					return fail("resource delta count must equal duration+1 for event id " + std::to_string(e.id));
				for (int delta : ru.second) {
					if (delta == INT_MIN)
						return fail("resource delta INT_MIN cannot be represented as a model coefficient for event id " + std::to_string(e.id));
				}
			}
		}
		auto event_counts_valid = [&](const auto &counts, const std::string &field) {
			for (const auto &kv : counts) {
				if (!events.count(kv.first))
					return fail(field + " refers to unknown event id " + std::to_string(kv.first));
				if (kv.second < 0) return fail(field + " must be nonnegative");
			}
			return true;
		};
		if (!event_counts_valid(event_minimum_occurrences, "event_minimum_occurrences") ||
			!event_counts_valid(event_maximum_occurrences, "event_maximum_occurrences")) return false;
		for (const auto &kv : event_minimum_occurrences) {
			auto it = event_maximum_occurrences.find(kv.first);
			if (it != event_maximum_occurrences.end() && kv.second > it->second)
				return fail("minimum occurrences exceed maximum for event id " + std::to_string(kv.first));
		}
		auto sets_valid = [&](const auto &counts, const std::string &field) {
			for (const auto &kv : counts) {
				std::vector<int> ids;
				if (!parse_event_set_ids(kv.first, ids)) return fail(field + " has invalid set key " + kv.first);
				if (kv.second < 0) return fail(field + " must be nonnegative");
				for (int id : ids) {
					if (!events.count(id)) return fail(field + " refers to unknown event id " + std::to_string(id));
				}
			}
			return true;
		};
		if (!sets_valid(event_set_minimum_occurrences, "event_set_minimum_occurrences") ||
			!sets_valid(event_set_maximum_occurrences, "event_set_maximum_occurrences")) return false;
		for (const auto &kv : event_set_minimum_occurrences) {
			auto it = event_set_maximum_occurrences.find(kv.first);
			if (it != event_set_maximum_occurrences.end() && kv.second > it->second)
				return fail("set minimum occurrences exceed maximum for " + kv.first);
		}
		for (const auto &kv : event_time_restrictions) {
			if (!events.count(kv.first)) return fail("time restriction refers to unknown event id " + std::to_string(kv.first));
			for (const auto &iv : kv.second) {
				if (iv.first < 0 || iv.second < iv.first || iv.second > simulation_duration)
					return fail("invalid forbidden interval for event id " + std::to_string(kv.first));
			}
		}
		for (const auto &kv : event_order_precedences) {
			if (!events.count(kv.first)) return fail("precedence refers to unknown dependent event id " + std::to_string(kv.first));
			for (const auto &rule : kv.second) {
				if (!events.count(rule.antecedent)) return fail("precedence refers to unknown antecedent event id " + std::to_string(rule.antecedent));
				if (rule.delay < -1) return fail("precedence delay must be >=0 or -1 for completion");
			}
		}
		for (const auto &kv : event_start_locks) {
			auto it = events.find(kv.first);
			if (it == events.end()) return fail("start lock refers to unknown event id " + std::to_string(kv.first));
			std::unordered_set<int> seen;
			for (int time : kv.second) {
				if (time < 0 || time > simulation_duration - it->second->duration)
					return fail("start lock is outside event horizon for event id " + std::to_string(kv.first));
				if (!seen.insert(time).second)
					return fail("duplicate start lock for event id " + std::to_string(kv.first) + " at time " + std::to_string(time));
			}
		}
		auto batches_valid = [&](const auto &batches, const std::string &field, bool unique) {
			for (const auto &batch : batches) {
				if (batch.empty()) continue; // Existing expansion treats empty entries as no-ops.
				if (batch.size() < 2) return fail(field + " requires at least two event ids");
				std::unordered_set<int> seen;
				for (int id : batch) {
					if (!events.count(id)) return fail(field + " refers to unknown event id " + std::to_string(id));
					if (unique && !seen.insert(id).second) return fail(field + " contains duplicate event ids");
				}
			}
			return true;
		};
		if (!batches_valid(event_batch_starts, "event_batch_starts", true) ||
			!batches_valid(event_batch_ends, "event_batch_ends", true) ||
			!batches_valid(event_batch_sequences, "event_batch_sequences", false)) return false;
		long long max_resource_id = 0;
		for (const auto &r : resource_dictionary.resources) max_resource_id = std::max(max_resource_id, static_cast<long long>(r.id));
		long long gates = 0;
		for (const auto &batch : event_batch_starts) if (!batch.empty()) ++gates;
		for (const auto &batch : event_batch_ends) if (!batch.empty()) ++gates;
		for (const auto &sequence : event_batch_sequences) if (!sequence.empty()) gates += static_cast<long long>(sequence.size() - 1);
		if (gates > INT_MAX - max_resource_id) return fail("synthetic batch resource ids would overflow int");
		return true;
	}

	static bool parse_event_set_ids(const std::string &key, std::vector<int> &ids) {
		ids.clear();
		if (key.size() < 3 || key.front() != '{' || key.back() != '}') return false;
		const std::string inner = key.substr(1, key.size() - 2);
		std::istringstream stream(inner);
		std::string token;
		while (std::getline(stream, token, ',')) {
			const auto first = token.find_first_not_of(" \t\r\n");
			const auto last = token.find_last_not_of(" \t\r\n");
			if (first == std::string::npos) return false;
			token = token.substr(first, last - first + 1);
			char *end = nullptr;
			const long value = std::strtol(token.c_str(), &end, 10);
			if (end != token.c_str() + token.size() || value < INT_MIN || value > INT_MAX) return false;
			ids.push_back(static_cast<int>(value));
		}
		if (ids.empty() || inner.back() == ',') return false;
		std::sort(ids.begin(), ids.end());
		ids.erase(std::unique(ids.begin(), ids.end()), ids.end());
		return true;
	}

	json11::Json to_json() const {
		using json11::Json;
		Json::object levels_obj;
		for (const auto &kv : initial_resource_levels) {
			levels_obj[std::to_string(kv.first)] = kv.second;
		}
		Json::object obj{
			{"resource_dictionary", resource_dictionary.to_json()},
			{"event_dictionary", event_dictionary.to_json()},
			{"simulation_duration",  simulation_duration},
			{"initial_resource_levels", levels_obj}
		};

		if (!final_resource_min_levels.empty()) {
			Json::object frmin_obj;
			for (const auto &kv : final_resource_min_levels) {
				frmin_obj[std::to_string(kv.first)] = kv.second;
			}
			obj["final_resource_min_levels"] = frmin_obj;
		}

		if (!final_resource_max_levels.empty()) {
			Json::object frmax_obj;
			for (const auto &kv : final_resource_max_levels) {
				frmax_obj[std::to_string(kv.first)] = kv.second;
			}
			obj["final_resource_max_levels"] = frmax_obj;
		}

		if (!final_resource_levels.empty()) {
			Json::object fr_obj;
			for (const auto &kv : final_resource_levels) {
				fr_obj[std::to_string(kv.first)] = kv.second;
			}
			obj["final_resource_levels"] = fr_obj;
		}
		if (!event_minimum_occurrences.empty() || !event_set_minimum_occurrences.empty()) {
			Json::object emin_obj;
			for (const auto &kv : event_minimum_occurrences) {
				emin_obj[std::to_string(kv.first)] = kv.second;
			}
			for (const auto &kv : event_set_minimum_occurrences) {
				emin_obj[kv.first] = kv.second;
			}
			obj["event_minimum_occurrences"] = emin_obj;
		}
		if (!event_maximum_occurrences.empty() || !event_set_maximum_occurrences.empty()) {
			Json::object emo_obj;
			for (const auto &kv : event_maximum_occurrences) {
				emo_obj[std::to_string(kv.first)] = kv.second;
			}
			for (const auto &kv : event_set_maximum_occurrences) {
				emo_obj[kv.first] = kv.second;
			}
			obj["event_maximum_occurrences"] = emo_obj;
		}
		if (!event_time_restrictions.empty()) {
			Json::object etr_obj;
			for (const auto &kv : event_time_restrictions) {
				const int event_id = kv.first;
				const auto &intervals = kv.second;

				Json::array arr;
				arr.reserve(intervals.size());
				for (const auto &p : intervals) {
					// each interval as [start, end]
					arr.push_back(Json::array{ p.first, p.second });
				}
				etr_obj[std::to_string(event_id)] =
					Json::object{{"forbidden_run_intervals", arr}};
			}
			obj["event_time_restrictions"] = etr_obj;
		}

		if (!event_order_precedences.empty()) {
			Json::object eop_obj;

			for (	const auto &kv : event_order_precedences) {
					const int event_id = kv.first;
					const auto &rules = kv.second;

				Json::array parr;
				parr.reserve(rules.size());

				for (const auto &r : rules) {
					Json::object robj{
						{ "antecedent", r.antecedent }
					};
					if (r.delay >= 0) {
						robj["delay"] = r.delay;
					}
					if (r.one_time_gate) {
						robj["one_time_gate"] = true;
					}
					parr.push_back(robj);
				}

				eop_obj[std::to_string(event_id)] =
					Json::object{{"precedences", parr}};
			}

			obj["event_order_precedences"] = eop_obj;
		}

		if (!event_start_locks.empty()) {
			Json::object locks;
			for (const auto &kv : event_start_locks) {
				Json::array times;
				for (int time : kv.second) times.push_back(time);
				locks[std::to_string(kv.first)] = times;
			}
			obj["event_start_locks"] = locks;
		}

		if (!event_batch_starts.empty()) {
			Json::array batches;
			batches.reserve(event_batch_starts.size());

			for (const auto &b : event_batch_starts) {
				Json::array arr;
				arr.reserve(b.size());
				for (int eid : b) arr.push_back(eid);
				batches.push_back(arr);
			}

			obj["event_batch_starts"] = batches;
		}

		if (!event_batch_ends.empty()) {
			Json::array batches;
			batches.reserve(event_batch_ends.size());

			for (const auto &b : event_batch_ends) {
				Json::array arr;
				arr.reserve(b.size());
				for (int eid : b) arr.push_back(eid);
				batches.push_back(arr);
			}

			obj["event_batch_ends"] = batches;
		}

		if (!event_batch_sequences.empty()) {
			Json::array batches;
			batches.reserve(event_batch_sequences.size());

			for (const auto &seq : event_batch_sequences) {
				Json::array arr;
				arr.reserve(seq.size());
				for (int eid : seq) arr.push_back(eid);
				batches.push_back(arr);
			}

			obj["event_batch_sequences"] = batches;
		}

		return obj;
	}

	// Strict parse with detailed error messages; no exceptions.
	static bool from_json(const json11::Json &j, ProblemStatement &out, std::string &err) {
		using json11::Json;

		// Required: resource_dictionary
		const auto j_res = j["resource_dictionary"];
		if (!j_res.is_object()) {
			err = "ProblemStatement::from_json(..):  resource_dictionary missing/invalid";
			return false;
		}
		ResourceDictionary rd;
		{
			std::string e2;
			if (!ResourceDictionary::from_json(j_res, rd, e2)) {
				err = "ProblemStatement::from_json(..):  resource_dictionary: " + e2;
				return false;
			}
		}

		// Required: event_dictionary
		const auto j_evt = j["event_dictionary"];
		if (!j_evt.is_object()) {
			err = "ProblemStatement::from_json(..):  event_dictionary missing/invalid";
			return false;
		}
		EventDictionary ed;
		{
			std::string e2;
			if (!EventDictionary::from_json(j_evt, ed, e2)) {
				err = "ProblemStatement::from_json(..):  event_dictionary: " + e2;
				return false;
			}
		}

		// Required: simulation_duration (>= 1)
		if (!j["simulation_duration"].is_number()) {
			err = "ProblemStatement::from_json(..):  simulation_duration missing/invalid";
			return false;
		}
		int sim_dur = j["simulation_duration"].int_value();
		if (sim_dur <= 0) {
			err = "ProblemStatement::from_json(..):  simulation_duration must be >= 1";
			return false;
		}

		// Required: initial_resource_levels (object of int->int)
		const auto j_levels = j["initial_resource_levels"];
		if (!j_levels.is_object()) {
			err = "ProblemStatement::from_json(..):  initial_resource_levels missing/invalid";
			return false;
		}
		std::map<int,int> levels;
		for (const auto &kv : j_levels.object_items()) {
			const std::string &k = kv.first;
			const Json &v = kv.second;

			// parse key as int
			char *end = nullptr;
			long rk = std::strtol(k.c_str(), &end, 10);
			if (k.empty() || end != k.c_str() + k.size()) {
				err = "ProblemStatement::from_json(..):  initial_resource_levels key not integer: '" + k + "'";
				return false;
			}
			if (rk < INT_MIN || rk > INT_MAX) {
				err = "ProblemStatement::from_json(..):  initial_resource_levels key out of range: '" + k + "'";
				return false;
			}
			if (!v.is_number()) {
				err = "ProblemStatement::from_json(..):  initial_resource_levels[" + k + "] not an integer";
				return false;
			}
			levels[static_cast<int>(rk)] = v.int_value();
		}
		// Optional: final_resource_min_levels
		std::map<int,int> frmin;
		const auto j_frmin = j["final_resource_min_levels"];
		if (!j_frmin.is_null()) {
			if (!j_frmin.is_object()) {
				err = "ProblemStatement::from_json(..):  final_resource_min_levels must be an object";
				return false;
			}
			for (const auto &kv : j_frmin.object_items()) {
				const std::string &k = kv.first;
				const Json &v = kv.second;

				char *end = nullptr;
				long rid_long = std::strtol(k.c_str(), &end, 10);
				if (k.empty() || end != k.c_str() + k.size()) {
					err = "ProblemStatement::from_json(..):  final_resource_min_levels key not integer: '" + k + "'";
					return false;
				}
				if (rid_long < INT_MIN || rid_long > INT_MAX) {
					err = "ProblemStatement::from_json(..):  final_resource_min_levels key out of range: '" + k + "'";
					return false;
				}
				if (!v.is_number()) {
					err = "ProblemStatement::from_json(..):  final_resource_min_levels[" + k + "] not an integer";
					return false;
				}
				frmin[static_cast<int>(rid_long)] = v.int_value();
			}
		}

		// Optional: final_resource_max_levels
		std::map<int,int> frmax;
		const auto j_frmax = j["final_resource_max_levels"];
		if (!j_frmax.is_null()) {
			if (!j_frmax.is_object()) {
				err = "ProblemStatement::from_json(..):  final_resource_max_levels must be an object";
				return false;
			}
			for (const auto &kv : j_frmax.object_items()) {
				const std::string &k = kv.first;
				const Json &v = kv.second;

				char *end = nullptr;
				long rid_long = std::strtol(k.c_str(), &end, 10);
				if (k.empty() || end != k.c_str() + k.size()) {
					err = "ProblemStatement::from_json(..):  final_resource_max_levels key not integer: '" + k + "'";
					return false;
				}
				if (rid_long < INT_MIN || rid_long > INT_MAX) {
					err = "ProblemStatement::from_json(..):  final_resource_max_levels key out of range: '" + k + "'";
					return false;
				}
				if (!v.is_number()) {
					err = "ProblemStatement::from_json(..):  final_resource_max_levels[" + k + "] not an integer";
					return false;
				}
				frmax[static_cast<int>(rid_long)] = v.int_value();
			}
		}

		// Optional: final_resource_levels
		std::map<int,int> fr;
		const auto j_fr = j["final_resource_levels"];
		if (!j_fr.is_null()) {
			if (!j_fr.is_object()) {
				err = "ProblemStatement::from_json(..):  final_resource_levels must be an object";
				return false;
			}
			for (const auto &kv : j_fr.object_items()) {
				const std::string &k = kv.first;
				const Json &v = kv.second;

				char *end = nullptr;
				long rid_long = std::strtol(k.c_str(), &end, 10);
				if (k.empty() || end != k.c_str() + k.size()) {
					err = "ProblemStatement::from_json(..):  final_resource_levels key not integer: '" + k + "'";
					return false;
				}
				if (rid_long < INT_MIN || rid_long > INT_MAX) {
					err = "ProblemStatement::from_json(..):  final_resource_levels key out of range: '" + k + "'";
					return false;
				}
				if (!v.is_number()) {
					err = "ProblemStatement::from_json(..):  final_resource_levels[" + k + "] not an integer";
					return false;
				}
				fr[static_cast<int>(rid_long)] = v.int_value();
			}
		}

		// Consistency checks:
		// - If exact final_resource_levels[r] is provided and a min/max is also provided for r,
		//   the exact value must lie within those bounds.
		for (const auto &kv : fr) {
			const int rid = kv.first;
			const int exact = kv.second;

			auto it_min = frmin.find(rid);
			if (it_min != frmin.end() && exact < it_min->second) {
				err = "ProblemStatement::from_json(..):  final_resource_levels[" + std::to_string(rid) +
					  "] is below final_resource_min_levels[" + std::to_string(rid) + "]";
				return false;
			}

			auto it_max = frmax.find(rid);
			if (it_max != frmax.end() && exact > it_max->second) {
				err = "ProblemStatement::from_json(..):  final_resource_levels[" + std::to_string(rid) +
					  "] exceeds final_resource_max_levels[" + std::to_string(rid) + "]";
				return false;
			}
		}

		for (const auto &kv : frmin) {
			const int rid = kv.first;
			auto it_max = frmax.find(rid);
			if (it_max != frmax.end() && kv.second > it_max->second) {
				err = "ProblemStatement::from_json(..):  final_resource_min_levels[" + std::to_string(rid) +
					  "] > final_resource_max_levels[" + std::to_string(rid) + "]";
				return false;
			}
		}
		// Optional: event_minimum_occurrences (supports integer keys and set keys like "{4,5,13}")
		std::map<int,int> emin;
		std::map<std::string,int> emin_set;
		std::map<std::string,std::vector<int>> set_members;

		auto is_ws = [](char c) -> bool { return c == ' ' || c == '\t' || c == '\n' || c == '\r'; };
		auto parse_set_key = [&](const std::string &k, std::vector<int> &ids, std::string &canon) -> bool {
			ids.clear();
			canon.clear();
			if (k.size() < 2 || k.front() != '{' || k.back() != '}') return false;
			const std::string inner = k.substr(1, k.size() - 2);
			size_t i = 0;
			while (i < inner.size()) {
				while (i < inner.size() && is_ws(inner[i])) ++i;
				if (i >= inner.size()) break;
				size_t j = i;
				while (j < inner.size() && inner[j] != ',') ++j;
				std::string tok = inner.substr(i, j - i);
				size_t a = 0;
				while (a < tok.size() && is_ws(tok[a])) ++a;
				size_t b = tok.size();
				while (b > a && is_ws(tok[b - 1])) --b;
				tok = tok.substr(a, b - a);
				if (tok.empty()) return false;
				char *end = nullptr;
				long v = std::strtol(tok.c_str(), &end, 10);
				if (end != tok.c_str() + tok.size()) return false;
				if (v < INT_MIN || v > INT_MAX) return false;
				ids.push_back(static_cast<int>(v));
				i = j;
				if (i < inner.size()) {
					if (inner[i] != ',') return false;
					++i;
				}
			}
			if (ids.empty()) return false;
			std::sort(ids.begin(), ids.end());
			ids.erase(std::unique(ids.begin(), ids.end()), ids.end());
			canon.push_back('{');
			for (size_t t = 0; t < ids.size(); ++t) {
				if (t) canon.push_back(',');
				canon += std::to_string(ids[t]);
			}
			canon.push_back('}');
			return true;
		};

		const auto j_emin = j["event_minimum_occurrences"];
		if (!j_emin.is_null()) {
			if (!j_emin.is_object()) {
				err = "ProblemStatement::from_json(..):  event_minimum_occurrences must be an object";
				return false;
			}

			for (const auto &kv : j_emin.object_items()) {
				const std::string &k = kv.first;
				const Json &v = kv.second;

				char *end = nullptr;
				long eid_long = std::strtol(k.c_str(), &end, 10);
				if (!k.empty() && end == k.c_str() + k.size()) {
					if (eid_long < INT_MIN || eid_long > INT_MAX) {
						err = "ProblemStatement::from_json(..):  event_minimum_occurrences key out of range: '" + k + "'";
						return false;
					}
					if (!v.is_number()) {
						err = "ProblemStatement::from_json(..):  event_minimum_occurrences[" + k + "] not an integer";
						return false;
					}
					int min_req = v.int_value();
					if (min_req < 0) {
						err = "ProblemStatement::from_json(..):  event_minimum_occurrences[" + k + "] must be >= 0";
						return false;
					}
					emin[static_cast<int>(eid_long)] = min_req;
					continue;
				}

				std::vector<int> ids;
				std::string canon;
				if (!parse_set_key(k, ids, canon)) {
					err = "ProblemStatement::from_json(..):  event_minimum_occurrences key not integer and not a {..} set key: '" + k + "'";
					return false;
				}
				if (!v.is_number()) {
					err = "ProblemStatement::from_json(..):  event_minimum_occurrences[" + k + "] not an integer";
					return false;
				}
				int min_req = v.int_value();
				if (min_req < 0) {
					err = "ProblemStatement::from_json(..):  event_minimum_occurrences[" + k + "] must be >= 0";
					return false;
				}
				auto it = emin_set.find(canon);
				if (it == emin_set.end() || min_req > it->second) {
					emin_set[canon] = min_req;
				}
				if (!set_members.count(canon)) {
					set_members[canon] = std::move(ids);
				}
			}
		}

		// Optional: event_maximum_occurrences (supports integer keys and set keys like "{4,5,13}")
		std::map<int,int> emo;
		std::map<std::string,int> emo_set;

		const auto j_emo = j["event_maximum_occurrences"];
		if (!j_emo.is_null()) {
			if (!j_emo.is_object()) {
				err = "ProblemStatement::from_json(..):  event_maximum_occurrences must be an object";
				return false;
			}

			for (const auto &kv : j_emo.object_items()) {
				const std::string &k = kv.first;
				const Json &v = kv.second;

				char *end = nullptr;
				long eid_long = std::strtol(k.c_str(), &end, 10);
				if (!k.empty() && end == k.c_str() + k.size()) {
					if (eid_long < INT_MIN || eid_long > INT_MAX) {
						err = "ProblemStatement::from_json(..):  event_maximum_occurrences key out of range: '" + k + "'";
						return false;
					}
					if (!v.is_number()) {
						err = "ProblemStatement::from_json(..):  event_maximum_occurrences[" + k + "] not an integer";
						return false;
					}
					int cap = v.int_value();
					if (cap < 0) {
						err = "ProblemStatement::from_json(..):  event_maximum_occurrences[" + k + "] must be >= 0";
						return false;
					}
					emo[static_cast<int>(eid_long)] = cap;
					continue;
				}

				std::vector<int> ids;
				std::string canon;
				if (!parse_set_key(k, ids, canon)) {
					err = "ProblemStatement::from_json(..):  event_maximum_occurrences key not integer and not a {..} set key: '" + k + "'";
					return false;
				}
				if (!v.is_number()) {
					err = "ProblemStatement::from_json(..):  event_maximum_occurrences[" + k + "] not an integer";
					return false;
				}
				int cap = v.int_value();
				if (cap < 0) {
					err = "ProblemStatement::from_json(..):  event_maximum_occurrences[" + k + "] must be >= 0";
					return false;
				}
				auto it = emo_set.find(canon);
				if (it == emo_set.end() || cap < it->second) {
					emo_set[canon] = cap;
				}
				if (!set_members.count(canon)) {
					set_members[canon] = std::move(ids);
				}
			}
		}

		// Validate: all event ids in set keys must exist in event_dictionary
		std::unordered_map<int, bool> known_evt;
		known_evt.reserve(ed.events.size());
		for (const auto &ev : ed.events) { known_evt[ev.id] = true; }
		for (const auto &kv : set_members) {
			const std::string &canon = kv.first;
			for (int eid : kv.second) {
				if (!known_evt.count(eid)) {
					err = "ProblemStatement::from_json(..):  event_*_occurrences refers to unknown event id " + std::to_string(eid) + " in set " + canon;
					return false;
				}
			}
		}

		// Consistency: if both are present for an event id, require min <= max
		for (const auto &kv : emin) {
			const int eid = kv.first;
			const int min_req = kv.second;
			auto it = emo.find(eid);
			if (it != emo.end()) {
				const int cap = it->second;
				if (min_req > cap) {
					err = "ProblemStatement::from_json(..):  event_minimum_occurrences[" + std::to_string(eid) + "] > event_maximum_occurrences[" + std::to_string(eid) + "]";
					return false;
				}
			}
		}

		// Consistency: if both are present for a set key, require min <= max
		for (const auto &kv : emin_set) {
			const std::string &canon = kv.first;
			const int min_req = kv.second;
			auto it = emo_set.find(canon);
			if (it != emo_set.end()) {
				const int cap = it->second;
				if (min_req > cap) {
					err = "ProblemStatement::from_json(..):  event_minimum_occurrences[" + canon + "] > event_maximum_occurrences[" + canon + "]";
					return false;
				}
			}
		}

		// Optional: event_time_restrictions
		std::map<int, std::vector<std::pair<int,int>>> etr;

		const auto j_etr = j["event_time_restrictions"];
		if (!j_etr.is_null()) {
			if (!j_etr.is_object()) {
				err = "ProblemStatement::from_json(..):  event_time_restrictions must be an object";
				return false;
			}

			for (const auto &kv : j_etr.object_items()) {
				const std::string &k = kv.first;
				const Json &v = kv.second;

				char *end = nullptr;
				long eid_long = std::strtol(k.c_str(), &end, 10);
				if (k.empty() || end != k.c_str() + k.size()) {
					err = "ProblemStatement::from_json(..):  event_time_restrictions key not integer: '" + k + "'";
					return false;
				}
				if (eid_long < INT_MIN || eid_long > INT_MAX) {
					err = "ProblemStatement::from_json(..):  event_time_restrictions key out of range: '" + k + "'";
					return false;
				}
				int eid = static_cast<int>(eid_long);
				if (!known_evt.count(eid)) {
					err = "ProblemStatement::from_json(..):  event_time_restrictions refers to unknown event id " + std::to_string(eid);
					return false;
				}

				if (!v.is_object()) {
					err = "ProblemStatement::from_json(..):  event_time_restrictions[" + k + "] must be an object";
					return false;
				}

				const auto j_forbid = v["forbidden_run_intervals"];
				if (!j_forbid.is_array()) {
					err = "ProblemStatement::from_json(..):  event_time_restrictions[" + k + "].forbidden_run_intervals must be an array";
					return false;
				}

				std::vector<std::pair<int,int>> intervals;
				intervals.reserve(j_forbid.array_items().size());

				for (const auto &itv : j_forbid.array_items()) {
					if (!itv.is_array() || itv.array_items().size() != 2) {
						err = "ProblemStatement::from_json(..):  forbidden_run_intervals entries must be [start, end]";
						return false;
					}
					const auto &a = itv.array_items()[0];
					const auto &b = itv.array_items()[1];
					if (!a.is_number() || !b.is_number()) {
						err = "ProblemStatement::from_json(..):  forbidden_run_intervals entries must be integers";
						return false;
					}
					int start = a.int_value();
					int endi  = b.int_value();
					if (start < 0 || endi < 0 || endi < start) {
						err = "ProblemStatement::from_json(..):  invalid forbidden interval [" +
								std::to_string(start) + "," + std::to_string(endi) + "] for event " + k;
						return false;
					}
					if (start > sim_dur || endi > sim_dur) {
						err = "ProblemStatement::from_json(..):  forbidden interval [" +
								std::to_string(start) + "," + std::to_string(endi) + "] exceeds simulation_duration " +
							std::to_string(sim_dur) + " for event " + k;
						return false;
					}
					intervals.emplace_back(start, endi);

				}

				etr[eid] = std::move(intervals);
			}
		}

		// Optional: event_order_precedences
		std::map<int, std::vector<EventOrderPrecedenceRule>> eop;

		const auto j_eop = j["event_order_precedences"];
		if (!j_eop.is_null()) {
			if (!j_eop.is_object()) {
				err = "ProblemStatement::from_json(..):  event_order_precedences must be an object";
				return false;
			}

			for (const auto &kv : j_eop.object_items()) {
				const std::string &k = kv.first;
				const Json &v = kv.second;

				char *end = nullptr;
				long eid_long = std::strtol(k.c_str(), &end, 10);
				if (k.empty() || end != k.c_str() + k.size()) {
					err = "ProblemStatement::from_json(..):  event_order_precedences key not integer: '" + k + "'";
					return false;
				}
				if (eid_long < INT_MIN || eid_long > INT_MAX) {
					err = "ProblemStatement::from_json(..):  event_order_precedences key out of range: '" + k + "'";
					return false;
				}
				int dependent_id = static_cast<int>(eid_long);

				if (!v.is_object()) {
					err = "ProblemStatement::from_json(..):  event_order_precedences[" + k + "] must be an object";
					return false;
				}

				const auto j_rules = v["precedences"];
				if (!j_rules.is_array()) {
					err = "ProblemStatement::from_json(..):  event_order_precedences[" + k + "].precedences must be an array";
					return false;
				}

				std::vector<EventOrderPrecedenceRule> rules;
				rules.reserve(j_rules.array_items().size());

				for (const auto &rj : j_rules.array_items()) {
					if (!rj.is_object()) {
						err = "ProblemStatement::from_json(..):  precedences entries must be objects";
						return false;
					}

					const auto j_ant = rj["antecedent"];
					if (!j_ant.is_number()) {
						err = "ProblemStatement::from_json(..):  precedence missing/invalid antecedent";
						return false;
					}
					int antecedent_id = j_ant.int_value();

					int delay = -1;
					const auto j_delay = rj["delay"];
					if (!j_delay.is_null()) {
						if (!j_delay.is_number()) {
							err = "ProblemStatement::from_json(..):  precedence delay must be an integer";
							return false;
						}
						delay = j_delay.int_value();
						if (delay < 0) {
							err = "ProblemStatement::from_json(..):  precedence delay must be >= 0";
							return false;
						}
					}

					bool one_time_gate = false;
					const auto j_ot = rj["one_time_gate"];
					if (!j_ot.is_null()) {
						if (!j_ot.is_bool()) {
							err = "ProblemStatement::from_json(..):  precedence one_time_gate must be boolean";
							return false;
						}
						one_time_gate = j_ot.bool_value();
					}

					rules.push_back(EventOrderPrecedenceRule{antecedent_id, delay, one_time_gate});
				}

				eop[dependent_id] = std::move(rules);
			}
		}

		// Optional: fixed positive start decisions. Validate numeric representation
		// here, before int_value() could truncate fractions or out-of-range values.
		std::map<int, std::vector<int>> start_locks;
		if (j.object_items().count("event_start_locks")) {
			const auto &locks = j["event_start_locks"];
			if (!locks.is_object()) {
				err = "event_start_locks: expected an object of event IDs to start-time arrays";
				return false;
			}
			for (const auto &kv : locks.object_items()) {
				const std::string path = "event_start_locks[" + Json(kv.first).dump() + "]";
				int id = 0;
				const auto result = std::from_chars(kv.first.data(), kv.first.data() + kv.first.size(), id);
				if (result.ec != std::errc() || result.ptr != kv.first.data() + kv.first.size() ||
					std::to_string(id) != kv.first) {
					err = path + ": expected a canonical integer event ID";
					return false;
				}
				if (!kv.second.is_array()) {
					err = path + ": expected an array of integer start times";
					return false;
				}
				auto &times = start_locks[id];
				for (size_t i = 0; i < kv.second.array_items().size(); ++i) {
					const auto &value = kv.second[i];
					const double number = value.number_value();
					if (!value.is_number() || !std::isfinite(number) || std::floor(number) != number ||
						number < 0 || number > INT_MAX) {
						err = path + "[" + std::to_string(i) + "]: expected a nonnegative integer start time";
						return false;
					}
					times.push_back(value.int_value());
				}
			}
		}

		// Optional: event_batch_starts (array of arrays)
		std::vector<std::vector<int>> ebs;

		const auto j_ebs = j["event_batch_starts"];
		if (!j_ebs.is_null()) {
			if (!j_ebs.is_array()) {
				err = "ProblemStatement::from_json(..):  event_batch_starts must be an array of arrays";
				return false;
			}

			ebs.reserve(j_ebs.array_items().size());
			for (const auto &bj : j_ebs.array_items()) {
				if (!bj.is_array()) {
					err = "ProblemStatement::from_json(..):  event_batch_starts entries must be arrays of event ids";
					return false;
				}

				std::vector<int> batch;
				batch.reserve(bj.array_items().size());
				for (const auto &v : bj.array_items()) {
					if (!v.is_number()) {
						err = "ProblemStatement::from_json(..):  event_batch_starts batches must contain integer event ids";
						return false;
					}
					batch.push_back(v.int_value());
				}
				ebs.push_back(std::move(batch));
			}
		}

		// Optional: event_batch_ends (array of arrays)
		std::vector<std::vector<int>> ebe;

		const auto j_ebe = j["event_batch_ends"];
		if (!j_ebe.is_null()) {
			if (!j_ebe.is_array()) {
				err = "ProblemStatement::from_json(..):  event_batch_ends must be an array of arrays";
				return false;
			}

			ebe.reserve(j_ebe.array_items().size());
			for (const auto &bj : j_ebe.array_items()) {
				if (!bj.is_array()) {
					err = "ProblemStatement::from_json(..):  event_batch_ends entries must be arrays of event ids";
					return false;
				}

				std::vector<int> batch;
				batch.reserve(bj.array_items().size());
				for (const auto &v : bj.array_items()) {
					if (!v.is_number()) {
						err = "ProblemStatement::from_json(..):  event_batch_ends batches must contain integer event ids";
						return false;
					}
					batch.push_back(v.int_value());
				}
				ebe.push_back(std::move(batch));
			}
		}
		// Optional: event_batch_sequences (array of arrays)
		std::vector<std::vector<int>> ebsq;

		const auto j_ebsq = j["event_batch_sequences"];
		if (!j_ebsq.is_null()) {
			if (!j_ebsq.is_array()) {
				err = "ProblemStatement::from_json(..):  event_batch_sequences must be an array of arrays";
				return false;
			}

			ebsq.reserve(j_ebsq.array_items().size());
			for (const auto &bj : j_ebsq.array_items()) {
				if (!bj.is_array()) {
					err = "ProblemStatement::from_json(..):  event_batch_sequences entries must be arrays of event ids";
					return false;
				}

				std::vector<int> seq;
				seq.reserve(bj.array_items().size());
				for (const auto &v : bj.array_items()) {
					if (!v.is_number()) {
						err = "ProblemStatement::from_json(..):  event_batch_sequences sequences must contain integer event ids";
						return false;
					}
					seq.push_back(v.int_value());
				}
				ebsq.push_back(std::move(seq));
			}
		}

		ProblemStatement ps;
		ps.resource_dictionary = std::move(rd);
		ps.event_dictionary = std::move(ed);
		ps.simulation_duration = sim_dur;
		ps.initial_resource_levels = std::move(levels);
		ps.final_resource_levels = std::move(fr);
		ps.final_resource_min_levels = std::move(frmin);
		ps.final_resource_max_levels = std::move(frmax);
		ps.event_maximum_occurrences = std::move(emo);
		ps.event_minimum_occurrences = std::move(emin);
		ps.event_set_maximum_occurrences = std::move(emo_set);
		ps.event_set_minimum_occurrences = std::move(emin_set);
		ps.event_time_restrictions = std::move(etr);
		ps.event_order_precedences = std::move(eop);
		ps.event_start_locks = std::move(start_locks);
		ps.event_batch_starts = std::move(ebs);
		ps.event_batch_ends = std::move(ebe);
		ps.event_batch_sequences = std::move(ebsq);
		if (!ps.is_valid(err)) return false;
		out = std::move(ps);
		return true;
	}

	// Create a copy of this ProblemStatement with event_batch_starts / event_batch_ends
	// expanded into synthetic zero-capacity resources and injected gate resource_use.
	// The original object remains unchanged so to_json stays clean.
	bool make_batch_expansions(ProblemStatement &out, std::string &err) const {
		out = *this;

		if (!event_batch_starts.empty()) {
			if (!apply_event_batch_starts(out, event_batch_starts, err)) { return false; }
		}
		if (!event_batch_ends.empty()) {
			if (!apply_event_batch_ends(out, event_batch_ends, err)) { return false; }
		}
		if (!event_batch_sequences.empty()) {
			if (!apply_event_batch_sequences(out, event_batch_sequences, err)) { return false; }
		}
		return true;
	}

	static bool apply_one_event_batch_starts(ProblemStatement &ps,
											 const std::vector<int> &batch_in,
											 std::string &err)
	{
		if (batch_in.size() < 2) {
			err = "ProblemStatement::from_json(..):  event_batch_starts batch must contain at least 2 event ids";
			return false;
		}

		std::vector<int> batch = batch_in;
		std::sort(batch.begin(), batch.end());
		auto u = std::unique(batch.begin(), batch.end());
		if (u != batch.end()) {
			err = "ProblemStatement::from_json(..):  event_batch_starts batch contains duplicate event ids";
			return false;
		}

		std::unordered_map<int, Event*> by_id;
		by_id.reserve(ps.event_dictionary.events.size());
		for (auto &e : ps.event_dictionary.events) {
			by_id.emplace(e.id, &e);
		}

		for (int eid : batch) {
			if (!by_id.count(eid)) {
				err = "ProblemStatement::from_json(..):  event_batch_starts refers to unknown event id " +
					  std::to_string(eid);
				return false;
			}
		}

		int max_rid = 0;
		for (const auto &r : ps.resource_dictionary.resources) {
			if (r.id > max_rid) max_rid = r.id;
		}
		const int fake_id = max_rid + 1;

		Resource fr;
		fr.id = fake_id;

		std::string nm = "event_batch_starts{";
		for (size_t i = 0; i < batch.size(); ++i) {
			if (i) nm += ",";
			nm += std::to_string(batch[i]);
		}
		nm += "}";
		fr.name = nm;

		fr.min = 0;
		fr.max = 0;

		ps.resource_dictionary.resources.push_back(fr);
		ps.initial_resource_levels[fake_id] = 0;

		const int n = static_cast<int>(batch.size());
		const int anchor_id = batch[0];

		for (int eid : batch) {
			Event &ev = *by_id[eid];

			std::vector<int> gate(ev.duration + 1, 0);
			gate[0] = (eid == anchor_id) ? (n - 1) : -1;

			ev.resource_use[fake_id] = std::move(gate);
		}

		return true;
	}

	static bool apply_event_batch_starts(ProblemStatement &ps,
										 const std::vector<std::vector<int>> &batches,
										 std::string &err)
	{
		for (const auto &b : batches) {
			if (b.empty()) continue;
			if (!apply_one_event_batch_starts(ps, b, err)) { return false; }
		}
		return true;
	}

	static bool apply_one_event_batch_ends(	ProblemStatement &ps,
											const std::vector<int> &batch_in,
											std::string &err)
	{
		if (batch_in.size() < 2) {
			err = "ProblemStatement::from_json(..):  event_batch_ends batch must contain at least 2 event ids";
			return false;
		}

		std::vector<int> batch = batch_in;
		std::sort(batch.begin(), batch.end());
		auto u = std::unique(batch.begin(), batch.end());
		if (u != batch.end()) {
			err = "ProblemStatement::from_json(..):  event_batch_ends batch contains duplicate event ids";
			return false;
		}

		std::unordered_map<int, Event*> by_id;
		by_id.reserve(ps.event_dictionary.events.size());
		for (auto &e : ps.event_dictionary.events) {
			by_id.emplace(e.id, &e);
		}

		for (int eid : batch) {
			if (!by_id.count(eid)) {
				err = "ProblemStatement::from_json(..):  event_batch_ends refers to unknown event id " +
					  std::to_string(eid);
				return false;
			}
		}

		int max_rid = 0;
		for (const auto &r : ps.resource_dictionary.resources) {
			if (r.id > max_rid) max_rid = r.id;
		}
		const int fake_id = max_rid + 1;

		Resource fr;
		fr.id = fake_id;

		std::string nm = "event_batch_ends{";
		for (size_t i = 0; i < batch.size(); ++i) {
			if (i) nm += ",";
			nm += std::to_string(batch[i]);
		}
		nm += "}";
		fr.name = nm;

		fr.min = 0;
		fr.max = 0;

		ps.resource_dictionary.resources.push_back(fr);
		ps.initial_resource_levels[fake_id] = 0;

		const int n = static_cast<int>(batch.size());
		const int anchor_id = batch[0];

		for (int eid : batch) {
			Event &ev = *by_id[eid];

			std::vector<int> gate(ev.duration + 1, 0);
			gate[ev.duration] = (eid == anchor_id) ? (n - 1) : -1;

			ev.resource_use[fake_id] = std::move(gate);
		}

		return true;
	}

	static bool apply_event_batch_ends(	ProblemStatement &ps,
										const std::vector<std::vector<int>> &batches,
										std::string &err)
	{
		for (const auto &b : batches) {
			if (b.empty()) continue;
			if (!apply_one_event_batch_ends(ps, b, err)) { return false; }
		}
		return true;
	}

	static bool apply_one_event_batch_sequence(	ProblemStatement &ps,
												const std::vector<int> &seq,
												std::string &err)
	{
		if (seq.size() < 2) {
			err = "ProblemStatement::from_json(..):  event_batch_sequences sequence must contain at least 2 event ids";
			return false;
		}

		std::unordered_map<int, Event*> by_id;
		by_id.reserve(ps.event_dictionary.events.size());
		for (auto &e : ps.event_dictionary.events) {
			by_id.emplace(e.id, &e);
		}

		for (int eid : seq) {
			if (!by_id.count(eid)) {
				err = "ProblemStatement::from_json(..):  event_batch_sequences refers to unknown event id " +
					  std::to_string(eid);
				return false;
			}
		}

		// For each adjacent pair, create one synthetic zero-capacity resource and gate end(e_i) -> start(e_{i+1})
		for (std::size_t i = 0; i + 1 < seq.size(); ++i) {
			int first_id  = seq[i];
			int second_id = seq[i + 1];

			Event &ev_first  = *by_id[first_id];
			Event &ev_second = *by_id[second_id];

			int max_rid = 0;
			for (const auto &r : ps.resource_dictionary.resources) {
				if (r.id > max_rid) max_rid = r.id;
			}
			const int fake_id = max_rid + 1;

			Resource fr;
			fr.id  = fake_id;
			fr.min = 0;
			fr.max = 0;

			std::string nm = "event_batch_seq{";
			nm += std::to_string(first_id);
			nm += "->";
			nm += std::to_string(second_id);
			nm += "}";
			fr.name = nm;

			ps.resource_dictionary.resources.push_back(fr);
			ps.initial_resource_levels[fake_id] = 0;

			// -1 at end of first event
			std::vector<int> gate_first(ev_first.duration + 1, 0);
			gate_first[ev_first.duration] = -1;
			ev_first.resource_use[fake_id] = std::move(gate_first);

			// +1 at start of second event
			std::vector<int> gate_second(ev_second.duration + 1, 0);
			gate_second[0] = 1;
			ev_second.resource_use[fake_id] = std::move(gate_second);
		}

		return true;
	}

	static bool apply_event_batch_sequences(ProblemStatement &ps,
											const std::vector<std::vector<int>> &seqs,
											std::string &err)
	{
		for (const auto &seq : seqs) {
			if (seq.empty()) continue;
			if (!apply_one_event_batch_sequence(ps, seq, err)) { return false; }
		}
		return true;
	}

	bool load_from_file(const std::string &path, std::string &err) {
		std::ifstream ifs(path);
		if (!ifs) {
			err = "ProblemStatement::load_from_file(..):  cannot open " + path;
			return false;
		}
		std::ostringstream buf; buf << ifs.rdbuf();
		std::string text = buf.str(); ifs.close();

		auto j = json11::Json::parse(text, err);
		if (!err.empty()) {
			return false;
		}

		return from_json(j, *this, err);
	}

	bool save_to_file(const std::string &path, std::string &err) const {
		std::ofstream ofs(path);
		if (!ofs) {
			err = "ProblemStatement::save_to_file(..):  cannot open " + path + " for writing";
			return false;
		}
		ofs << to_json().dump();
		if (!ofs.good()) {
			err = "ProblemStatement::save_to_file(..):  write error on " + path;
			return false;
		}
		ofs.close();
		return true;
	}
};

#endif
