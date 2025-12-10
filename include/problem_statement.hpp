#ifndef PROBLEM_STATEMENT_HPP
#define PROBLEM_STATEMENT_HPP

#include <string>
#include <map>
#include <fstream>
#include <sstream>
#include <cstdlib>
#include <climits>
#include <vector>
#include "json11.hpp"
#include "resource.hpp"
#include "event.hpp"

class ProblemStatement {
public:
	ResourceDictionary resource_dictionary;
	EventDictionary event_dictionary;
	int simulation_duration = 0;  // seconds, >= 1
	std::map<int, int> initial_resource_levels; // resource_id -> starting level

	// Optional: event_id -> max number of starts allowed; if omitted for an event, it is unlimited
	std::map<int, int> event_maximum_occurrences;

	// Optional: event_id -> min number of starts allowed; if omitted for an event, it is zero
	std::map<int, int> event_minimum_occurrences;

	// Optional: event_id -> list of forbidden [start, end) intervals in simulation time
	std::map<int, std::vector<std::pair<int,int>>> event_time_restrictions;

	// Optional: event_id -> list of order precedence rules that must be satisfied for this event's starts
	std::map<int, std::vector<EventOrderPrecedenceRule>> event_order_precedences;

	ProblemStatement() = default;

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

		if (!event_minimum_occurrences.empty()) {
			Json::object emin_obj;
			for (const auto &kv : event_minimum_occurrences) {
				emin_obj[std::to_string(kv.first)] = kv.second;
			}
			obj["event_minimum_occurrences"] = emin_obj;
		}

		if (!event_maximum_occurrences.empty()) {
			Json::object emo_obj;
			for (const auto &kv : event_maximum_occurrences) {
				emo_obj[std::to_string(kv.first)] = kv.second;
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

		// Optional: event_minimum_occurrences
		std::map<int,int> emin;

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
				if (k.empty() || end != k.c_str() + k.size()) {
					err = "ProblemStatement::from_json(..):  event_minimum_occurrences key not integer: '" + k + "'";
					return false;
				}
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
			}
		}

		// Optional: event_maximum_occurrences
		std::map<int,int> emo;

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
				if (k.empty() || end != k.c_str() + k.size()) {
					err = "ProblemStatement::from_json(..):  event_maximum_occurrences key not integer: '" + k + "'";
					return false;
				}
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

		ProblemStatement ps;
		ps.resource_dictionary = std::move(rd);
		ps.event_dictionary = std::move(ed);
		ps.simulation_duration = sim_dur;
		ps.initial_resource_levels = std::move(levels);
		ps.event_maximum_occurrences = std::move(emo);
		ps.event_minimum_occurrences = std::move(emin);
		ps.event_time_restrictions = std::move(etr);
		ps.event_order_precedences = std::move(eop);

		out = std::move(ps);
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
