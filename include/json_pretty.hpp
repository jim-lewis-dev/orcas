#ifndef JSON_PRETTY_HPP
#define JSON_PRETTY_HPP

#include<string>
#include "json11.hpp"

using json11::Json;

static std::string indent_str(int level, int spaces = 2) {
	return std::string(level * spaces, ' ');
}

static bool is_number_array(const Json &j) {
	if (!j.is_array()) return false;
	const auto &arr = j.array_items();
	for (const auto &x : arr) {
		if (!x.is_number()) return false;
	}
	return true;
}

static std::string pretty_dump(const Json &j, int level = 0, int spaces = 2) {
	// Scalars: let json11 handle escaping/format rules
	if (j.is_null() || j.is_bool() || j.is_number() || j.is_string()) {
		return j.dump();
	}

	// Arrays
	if (j.is_array()) {
		const auto &arr = j.array_items();
		if (arr.empty()) return "[]";

		// Special rule: numeric-only arrays inline
		if (is_number_array(j)) {
			std::string out = "[ ";
			for (size_t i = 0; i < arr.size(); ++i) {
				if (i) out += ", ";
				out += arr[i].dump();
			}
			out += " ]";
			return out;
		}

		std::string out = "[\n";
		for (size_t i = 0; i < arr.size(); ++i) {
			out += indent_str(level + 1, spaces);
			out += pretty_dump(arr[i], level + 1, spaces);
			if (i + 1 < arr.size()) out += ",";
			out += "\n";
		}
		out += indent_str(level, spaces);
		out += "]";
		return out;
	}

	// Objects
	if (j.is_object()) {
		const auto &obj = j.object_items();
		if (obj.empty()) return "{}";

		std::string out = "{\n";
		size_t i = 0;
		for (const auto &kv : obj) {
			out += indent_str(level + 1, spaces);
			out += Json(kv.first).dump();  // quoted + escaped key
			out += ": ";
			out += pretty_dump(kv.second, level + 1, spaces);
			if (++i < obj.size()) out += ",";
			out += "\n";
		}
		out += indent_str(level, spaces);
		out += "}";
		return out;
	}

	// Fallback: should not normally hit
	return j.dump();
}

#endif
