#ifndef RESOURCE_HPP
#define RESOURCE_HPP

#include <map>
#include <string>
#include <vector>
#include <fstream>
#include <sstream>
#include <cstdlib>
#include <climits>
#include <utility>
#include <unordered_set>
#include "json11.hpp"
#include "model_json.hpp"
#include "event.hpp"

class Resource {
public:
	int id = 0;
	std::string name;
	int min = 0;
	int max = 0;
	std::string units;	// optional

	Resource() = default;
	Resource(int id, const std::string &name, int min, int max, const std::string& units = std::string())
		: id(id), name(name), min(min), max(max), units(units) {}

	json11::Json to_json() const {
		return json11::Json::object{
			{"id", id},
			{"name", name},
			{"min", min},
			{"max", max},
			{"units", units}
		};
	}

	static bool from_json(const json11::Json &j, Resource &out, std::string &err) {
		err.clear();
		if (!model_json::Validator(err).check_resource(j)) return false;
		if (!j["id"].is_number())	{
			err = "Resource::from_json(..):  resource.id missing/invalid (must be number)";
			return false;
		}
		if (!j["name"].is_string())	{
			err = "Resource::from_json(..):  resource.name missing/invalid (must be string)";
			return false;
		}
		if (!j["min"].is_number())	{
			err = "Resource::from_json(..):  resource.min missing/invalid (must be number)";
			return false;
		}
		if (!j["max"].is_number())	{
			err = "Resource::from_json(..):  resource.max missing/invalid (must be number)";
				return false;
		}

		Resource r;
		r.id = j["id"].int_value();
		r.name = j["name"].string_value();
		r.min = j["min"].int_value();
		r.max = j["max"].int_value();

		// Optional: units (must be string if present)
		const auto &ju = j["units"];
		if (!ju.is_null()) {
			if (!ju.is_string()) {
				err = "Resource::from_json(..):  resource.units invalid (must be string)";
				return false;
			}
			r.units = ju.string_value();
		} else {
			r.units.clear();
		}

		// TODO add resource id/name to debug
		if (r.min > r.max) {
			err = "Resource::from_json(..):  resource.min > resource.max";
			return false;
		}
		out = std::move(r);
		return true;
	}
};

class ResourceDictionary {
public:
	std::vector<Resource> resources;

	ResourceDictionary() = default;

	json11::Json to_json() const {
		json11::Json::array arr;
		for (const auto &r : resources)
			arr.push_back(r.to_json());
		return json11::Json::object{{"resources", arr}};
	}

	static bool from_json(const json11::Json &j, ResourceDictionary &out, std::string &err) {
		err.clear();
		if (!model_json::Validator(err).check_resources(j)) return false;
		const auto res = j["resources"];
		if (!res.is_array()) {
			err = "ResourceDictionary::from_json(..):  resources must be an array";
			return false;
		}

		ResourceDictionary dict;
		std::unordered_set<int> seen_ids;
		seen_ids.reserve(res.array_items().size());

		for (const auto &item : res.array_items()) {
			Resource r;
			std::string e2;
			if (!Resource::from_json(item, r, e2)) {
				err = "ResourceDictionary::from_json(..):  invalid resource: " + e2;
				return false;
			}
			if (!seen_ids.insert(r.id).second) {
				err = "ResourceDictionary::from_json(..):  duplicate resource id " + std::to_string(r.id);
				return false;
			}
			dict.resources.push_back(std::move(r));
		}
		out = std::move(dict);
		return true;
	}

	bool load_from_file(const std::string &path, std::string &err) {
		std::ifstream ifs(path);
		if (!ifs) {
			err = "ResourceDictionary::load_from_file(..):  cannot open " + path;
			return false;
		}
		std::ostringstream buf;
		buf << ifs.rdbuf();
		std::string text = buf.str();
		ifs.close();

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
			err = "ResourceDictionary::save_to_file(..):  cannot open " + path + " for writing";
			return false;
		}
		ofs << to_json().dump();
		if (!ofs.good()) {
			err = "ResourceDictionary::save_to_file(..):  write error on " + path;
			return false;
		}
		ofs.close();
		return true;
	}
};

class ResourceTimeline {
public:
	//	Levels at discrete boundaries: L[0]..L[T+1], where T = simulation_duration.
	//	The extra final entry captures any end-of-horizon boundary deltas.
	//	levels[resource_id] is a vector<int> of size T+2 (indices 0..T+1).
	int simulation_duration = 0;
	std::map<int, std::vector<int>> levels;

	ResourceTimeline() = default;
	explicit ResourceTimeline(int sim_dur) : simulation_duration(sim_dur) {}

	// JSON: {
	//	  "simulation_duration": T,
	//	  "levels": { "1":[L0..L(T+1)], "2":[...], ... }
	//	}
	json11::Json to_json() const {
		using json11::Json;
		Json::object obj_levels;
		for (const auto &kv : levels) {
			const int resource_id = kv.first;
			const auto &vec = kv.second;
			json11::Json::array arr;
			arr.reserve(vec.size());
			for (int v : vec) arr.push_back(v);
			obj_levels[std::to_string(resource_id)] = arr;
		}
		return Json::object{
			{"simulation_duration", simulation_duration},
			{"levels", obj_levels}
		};
	}

	static bool from_json(const json11::Json &j, ResourceTimeline &out, std::string &err) {
		err.clear();
		if (!model_json::Validator(err).check_resource_timeline(j)) return false;
		using json11::Json;
		if (!j["simulation_duration"].is_number()) {
			err = "ResourceTimeline::from_json(..):  simulation_duration missing/invalid";
			return false;
		}
		int T = j["simulation_duration"].int_value();
		if (T < 0) {
			err = "ResourceTimeline::from_json(..):  simulation_duration must be >= 0";
			return false;
		}

		const auto jl = j["levels"];
		if (!jl.is_object()) {
			err = "ResourceTimeline::from_json(..):  levels must be an object";
			return false;
		}

		std::map<int, std::vector<int>> lv;
		for (const auto &kv : jl.object_items()) {
			const std::string &k = kv.first;
			const Json &val = kv.second;

			// parse key to int
			char *end = nullptr;
			long resource_id_long = std::strtol(k.c_str(), &end, 10);
			if (k.empty() || end != k.c_str() + k.size()) {
				err = "ResourceTimeline::from_json(..):  levels key not integer: '" + k + "'";
				return false;
			}
			if (resource_id_long < INT_MIN || resource_id_long > INT_MAX) {
				err = "ResourceTimeline::from_json(..):  levels key out of range: '" + k + "'";
				return false;
			}
			int resource_id = static_cast<int>(resource_id_long);

			if (!val.is_array()) {
				err = "ResourceTimeline::from_json(..):  levels[" + k + "] must be an array";
				return false;
			}
			const auto &arr = val.array_items();
			if (static_cast<int>(arr.size()) != T + 2) {
				err = "ResourceTimeline::from_json(..):  levels[" + k + "] length " + std::to_string(arr.size())
					+ " != simulation_duration+2 " + std::to_string(T + 2);
				return false;
			}

			std::vector<int> vec;
			vec.reserve(arr.size());
			for (const auto &x : arr) {
				if (!x.is_number()) {
					err = "ResourceTimeline::from_json(..):  levels[" + k + "] contains non-integer";
					return false;
				}
				vec.push_back(x.int_value());
			}
			lv.emplace(resource_id, std::move(vec));
		}

		ResourceTimeline rt(T);
		rt.levels = std::move(lv);
		out = std::move(rt);
		return true;
	}

	// Build the timeline from dictionaries, event starts, and initial levels.
	// Conventions:
	//	- L[0] = initial_levels[resource_id]
	//	- For t in [0, T-1]: L[t+1] = L[t] + c[resource_id][t],
	//	where c[resource_id][t] is the sum of per-second deltas for all events active
	//	over interval [t, t+1).
	static bool build(	const ResourceDictionary &resource_dictionary,
						const EventDictionary &event_dictionary,
						const EventTimeline &timeline,
						const std::map<int,int> &initial_levels,
						ResourceTimeline &out,
						std::string &err)
	{
		const int T = timeline.simulation_duration;
		if (T < 0 || T > INT_MAX - 2) {
			err = "ResourceTimeline::build(..):  invalid timeline.simulation_duration";
			return false;}
		if (timeline.starts.size() != static_cast<size_t>(T) + 1) {
			err = "ResourceTimeline:build(..):  timeline.starts size mismatch";
			return false;
		}

		// Map event id -> pointer to event (for duration & resource_use)
		std::map<int, const Event*> ev_by_id;
		for (const auto &e : event_dictionary.events) {
			ev_by_id.emplace(e.id, &e);
		}

		// Map resource id -> (min,max)
		struct RInfo { int minv; int maxv; };
		std::map<int, RInfo> rinfo;
		rinfo.clear();
		for (const auto &r : resource_dictionary.resources) {
			rinfo.emplace(r.id, RInfo{r.min, r.max});
		}

		// Ensure every resource has an initial level and it is within [min,max]
		for (const auto &kv : rinfo) {
			int resource_id = kv.first;
			auto it = initial_levels.find(resource_id);
			if (it == initial_levels.end()) {
				err = "ResourceTimeline::build(..):  missing initial level for resource id " + std::to_string(resource_id);
				return false;
			}
			if (it->second < kv.second.minv || it->second > kv.second.maxv) {
				err = "ResourceTimeline::build(..):  initial level for resource " + std::to_string(resource_id)
					+ " out of bounds [" + std::to_string(kv.second.minv) + ","
					+ std::to_string(kv.second.maxv) + "]: " + std::to_string(it->second);
				return false;
			}
		}

		// c[resource_id][t] (size T+1) holds the delta applied at boundary t.
		// Size is T+1 to allow a final boundary delta at t == T.
		std::map<int, std::vector<long long>> c; // sum simultaneous deltas without int overflow
		for (const auto &kv : rinfo) {
			c[kv.first] = std::vector<long long>(static_cast<size_t>(T+1), 0);
		}

		// Fill c from timeline starts (include final boundary slot t == T)
		// EventTimeline validation guarantees only duration==0 events may appear at t==T.
		for (int t = 0; t <= T; ++t) {
			for (int eid : timeline.starts[static_cast<size_t>(t)]) {
				auto eit = ev_by_id.find(eid);
				if (eit == ev_by_id.end()) {
					err = "ResourceTimeline::build(..):  unknown event id " + std::to_string(eid) + " at t=" + std::to_string(t);
					return false;
				}
				const Event &e = *eit->second;
				// duration already validated >=0 in Event::from_json
				for (const auto &ru : e.resource_use) {
					int resource_id = ru.first;
					const auto &deltas = ru.second;
					if (e.duration < 0 || deltas.size() != static_cast<size_t>(e.duration) + 1) {
						err = "ResourceTimeline::build(..):  invalid resource delta count for event id " + std::to_string(e.id);
						return false;
					}
					for (int k = 0; k <= e.duration; ++k) {
						const long long tt = static_cast<long long>(t) + k;
						if (tt > T) {
							err = "ResourceTimeline::build(..):  event id " + std::to_string(e.id) + " scheduled at t="
								+ std::to_string(t) + " exceeds simulation horizon";
							return false;
						}
						// Only track deltas for resources that exist in dictionary
						if (rinfo.find(resource_id) == rinfo.end()) {
							err = "ResourceTimeline::build(..):  event id " + std::to_string(e.id) + " references unknown resource id "
								+ std::to_string(resource_id);
							return false;
						}
						auto &sum = c[resource_id][static_cast<size_t>(tt)];
						const long long delta = deltas[static_cast<size_t>(k)];
						if ((delta > 0 && sum > LLONG_MAX - delta) ||
							(delta < 0 && sum < LLONG_MIN - delta)) {
							err = "ResourceTimeline::build(..):  boundary delta overflow for resource " + std::to_string(resource_id);
							return false;
						}
						sum += delta;
					}
				}
			}
		}

		// Build levels: L[0] = initial; L[t+1] = L[t] + c[t], for t=0..T
		ResourceTimeline rt(T);
		for (const auto &kv : rinfo) {
			int resource_id = kv.first;
			std::vector<int> L(static_cast<size_t>(T + 2), 0);
			L[0] = initial_levels.at(resource_id);
			for (int t = 0; t <= T; ++t) {
				const long long delta = c[resource_id][static_cast<size_t>(t)];
				const long long level = L[static_cast<size_t>(t)];
				if (delta < static_cast<long long>(INT_MIN) - level || delta > static_cast<long long>(INT_MAX) - level) {
					err = "ResourceTimeline::build(..):  level overflow for resource " + std::to_string(resource_id) + " at t=" + std::to_string(t);
					return false;
				}
				L[static_cast<size_t>(t + 1)] = static_cast<int>(level + delta);
			}
			rt.levels.emplace(resource_id, std::move(L));
		}

		out = std::move(rt);
		return true;
	}

	// Validate against ResourceDictionary min/max across all boundaries t=0..T.
	// Returns false and sets err with "resource <id> violates <min/max> at t=<t>".
	bool is_valid(const ResourceDictionary &resource_dictionary, std::string &err) const {
		if (simulation_duration < 0 || simulation_duration > INT_MAX - 2) {
			err = "ResourceTimeline::is_valid(..):  invalid simulation_duration";
			return false;
		}
		// Build rinfo once
		struct RInfo { int minv; int maxv; };
		std::map<int, RInfo> rinfo;
		for (const auto &r : resource_dictionary.resources) rinfo.emplace(r.id, RInfo{r.min, r.max});
		for (const auto &kv : rinfo) {
			if (!levels.count(kv.first)) {
				err = "ResourceTimeline::is_valid(..):  missing resource id " + std::to_string(kv.first);
				return false;
			}
		}

		// For every resource we track, check bounds for t=0..T
		for (const auto &kv : levels) {
			int resource_id = kv.first;
			const auto it = rinfo.find(resource_id);
			if (it == rinfo.end()) {
				err = "ResourceTimeline::is_valid(..):  timeline contains unknown resource id " + std::to_string(resource_id);
				return false;
			}
			const auto &L = kv.second;
			if (static_cast<int>(L.size()) != simulation_duration + 2) {
				err = "ResourceTimeline::is_valid(..):  timeline levels size mismatch for resource " + std::to_string(resource_id);
				return false;
			}
			const int lo = it->second.minv;
			const int hi = it->second.maxv;
			for (int t = 0; t <= simulation_duration + 1; ++t) {
				int v = L[static_cast<size_t>(t)];
				if (v < lo) {
					err = "ResourceTimeline::is_valid(..):  resource " + std::to_string(resource_id) + " below min at t=" + std::to_string(t);
					return false;
				}
				if (v > hi) {
					err = "ResourceTimeline::is_valid(..):  resource " + std::to_string(resource_id) + " above max at t=" + std::to_string(t);
					return false;
				}
			}
		}
		return true;
	}

	bool load_from_file(const std::string &path, std::string &err) {
		std::ifstream ifs(path);
		if (!ifs) {
			err = "ResourceTimeline::load_from_path(..):  cannot open " + path;
			return false;
		}
		std::ostringstream buf; buf << ifs.rdbuf();
		std::string text = buf.str();
		ifs.close();
		auto j = json11::Json::parse(text, err);
		if (!err.empty()) return false;
		return from_json(j, *this, err);
	}

	bool save_to_file(const std::string &path, std::string &err) const {
		std::ofstream ofs(path);
		if (!ofs) {
			err = "ResourceDictionary::save_to_file(..):  cannot open " + path + " for writing";
			return false;
		}
		ofs << to_json().dump();
		if (!ofs.good()) {
			err = "ResourceDictionary::save_to_file(..):  write error on " + path;
			return false;
		}
		ofs.close();
		return true;
	}
};

/* resource.hpp - future changes TODO

change min -> min_level
change max -> max_level
all error messages should id the resource that caused the error
should resource levels be doubles or floats instead of ints?  how much will that slow things down?

*/

#endif
