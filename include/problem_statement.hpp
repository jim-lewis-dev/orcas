#ifndef PROBLEM_STATEMENT_HPP
#define PROBLEM_STATEMENT_HPP

#include <string>
#include <map>
#include <fstream>
#include <sstream>
#include <cstdlib>
#include <climits>
#include "json11.hpp"
#include "resource.hpp"
#include "event.hpp"

class ProblemStatement {
public:
	ResourceDictionary resource_dictionary;
	EventDictionary event_dictionary;
	int simulation_duration = 0;  // seconds, >= 1
	std::map<int, int> initial_resource_levels; // resource_id -> starting level

	ProblemStatement() = default;

	json11::Json to_json() const {
		using json11::Json;
		Json::object levels_obj;
		for (const auto &kv : initial_resource_levels) {
			levels_obj[std::to_string(kv.first)] = kv.second;
		}
		return Json::object{
			{"resource_dictionary", resource_dictionary.to_json()},
			{"event_dictionary",	 event_dictionary.to_json()},
			{"simulation_duration",  simulation_duration},
			{"initial_resource_levels", levels_obj}
		};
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

		ProblemStatement ps;
		ps.resource_dictionary = std::move(rd);
		ps.event_dictionary = std::move(ed);
		ps.simulation_duration = sim_dur;
		ps.initial_resource_levels = std::move(levels);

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
