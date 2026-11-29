#ifndef ECHO_PARSER_HPP
#define ECHO_PARSER_HPP

#include <algorithm>
#include <charconv>
#include <cctype>
#include <climits>
#include <cstdint>
#include <map>
#include <new>
#include <optional>
#include <set>
#include <stdexcept>
#include <string>
#include <type_traits>
#include <utility>
#include <vector>
#include "problem_statement.hpp"

namespace echo {
namespace parser_detail {

struct Position { size_t line = 1, column = 1; };
struct Failure : std::runtime_error { using std::runtime_error::runtime_error; };
[[noreturn]] inline void fail(Position at, const std::string &message) {
	throw Failure(std::to_string(at.line) + ":" + std::to_string(at.column) + ": " + message);
}

enum class Kind { Word, String, Integer, Symbol, End };
struct Token { Kind kind; std::string text; Position at; int value = 0; };

class Lexer {
	const std::string &text;
	size_t cursor = 0;
	Position at;
	char peek(size_t ahead = 0) const { return cursor + ahead < text.size() ? text[cursor + ahead] : '\0'; }
	void advance() {
		if (text[cursor++] == '\n') { ++at.line; at.column = 1; }
		else ++at.column;
	}
public:
	explicit Lexer(const std::string &input) : text(input) {}
	std::vector<Token> run() {
		std::vector<Token> tokens;
		while (cursor < text.size()) {
			const auto start = at;
			const size_t begin = cursor;
			const unsigned char c = static_cast<unsigned char>(peek());
			if (std::isspace(c)) { advance(); continue; }
			if (peek() == '/' && peek(1) == '/') {
				while (cursor < text.size() && peek() != '\n') advance();
				continue;
			}
			if (peek() == '/' && peek(1) == '*') {
				advance(); advance();
				while (cursor < text.size() && !(peek() == '*' && peek(1) == '/')) advance();
				if (cursor == text.size()) fail(start, "unterminated block comment");
				advance(); advance();
				continue;
			}
			if (peek() == '"') {
				advance();
				bool closed = false;
				while (cursor < text.size()) {
					if (peek() == '"') { advance(); closed = true; break; }
					if (peek() == '\\') {
						advance();
						if (cursor == text.size()) break;
					}
					advance();
				}
				if (!closed) fail(start, "unterminated quoted string");
				std::string error;
				const auto decoded = json11::Json::parse(text.substr(begin, cursor - begin), error);
				if (!error.empty() || !decoded.is_string()) fail(start, "invalid JSON string: " + error);
				tokens.push_back({Kind::String, decoded.string_value(), start});
				continue;
			}
			if (std::isdigit(c) || peek() == '+' || peek() == '-') {
				if (peek() == '+' || peek() == '-') advance();
				if (!std::isdigit(static_cast<unsigned char>(peek()))) fail(start, "expected an integer after its sign");
				while (std::isdigit(static_cast<unsigned char>(peek()))) advance();
				if (peek() == '.' || std::isalnum(static_cast<unsigned char>(peek())) || peek() == '_')
					fail(start, "expected a signed integer, without a fraction or exponent");
				const std::string number = text.substr(begin, cursor - begin);
				const char *first = number.data() + (number.front() == '+' ? 1 : 0);
				int value = 0;
				const auto parsed = std::from_chars(first, number.data() + number.size(), value);
				if (parsed.ec != std::errc{} || parsed.ptr != number.data() + number.size())
					fail(start, "integer is outside the signed 32-bit range");
				tokens.push_back({Kind::Integer, number, start, value});
				continue;
			}
			if (std::isalpha(c) || peek() == '_') {
				while (std::isalnum(static_cast<unsigned char>(peek())) || peek() == '_') advance();
				std::string word = text.substr(begin, cursor - begin);
				for (char &letter : word) letter = static_cast<char>(std::tolower(static_cast<unsigned char>(letter)));
				tokens.push_back({Kind::Word, std::move(word), start});
				continue;
			}
			if (std::string("=,;{}[]()@").find(peek()) != std::string::npos) {
				advance();
				tokens.push_back({Kind::Symbol, text.substr(begin, 1), start});
				continue;
			}
			fail(start, "unexpected character");
		}
		tokens.push_back({Kind::End, "", at});
		return tokens;
	}
};

struct Reference { Token token; };
struct ResourceDecl { Resource resource; int initial = 0; std::optional<int> id; Position at; };
struct Effect { Reference resource; int delta; int offset; bool end; Position at; };
struct EventDecl { Event event; std::optional<int> id; std::vector<Effect> effects; Position at; };
enum class Bound { Minimum, Maximum, Exact };
struct Limit { std::vector<Reference> refs; bool set; Bound bound; int value; Position at; };
struct Forbidden { Reference event; int begin, end; Position at; };
struct Precedence { Reference dependent, antecedent; int delay; bool once; Position at; };
struct Batch { std::vector<Reference> refs; std::string kind; Position at; };
struct Final { Reference resource; Bound bound; int value; Position at; };
struct StartLock { Reference event; int time; Position at; };

class Parser {
	std::vector<Token> tokens;
	size_t cursor = 0;
	std::vector<ResourceDecl> resources;
	std::vector<EventDecl> events;
	std::vector<Limit> limits;
	std::vector<Forbidden> forbidden;
	std::vector<Precedence> precedences;
	std::vector<Batch> batches;
	std::vector<Final> finals;
	std::vector<StartLock> locks;
	std::optional<int> duration;
	Position duration_at;
	const Token &peek() const { return tokens[cursor]; }
	Token take() { return tokens[cursor++]; }
	bool accept(const std::string &text) {
		if ((peek().kind == Kind::Word || peek().kind == Kind::Symbol) && peek().text == text) {
			++cursor; return true;
		}
		return false;
	}
	void expect(const std::string &text) {
		if (!accept(text)) fail(peek().at, "expected '" + text + "'");
	}
	void separators() { while (accept(",") || accept(";")) {} }
	void assignment(bool units = false) {
		if (!accept("=")) accept(units ? "are" : "is");
	}
	Token number() {
		if (peek().kind != Kind::Integer) fail(peek().at, "expected a signed integer");
		return take();
	}
	Token string() {
		if (peek().kind != Kind::String) fail(peek().at, "expected a quoted name or string");
		return take();
	}
	Reference reference() {
		if (peek().kind != Kind::String && peek().kind != Kind::Integer)
			fail(peek().at, "expected a quoted name or numeric id");
		return {take()};
	}
	void once(std::set<std::string> &fields, const std::string &name, Position at) {
		if (!fields.insert(name).second) fail(at, "duplicate field '" + name + "'");
	}
	std::vector<Reference> reference_set() {
		expect("{");
		std::vector<Reference> result;
		separators();
		while (!accept("}")) {
			result.push_back(reference());
			separators();
		}
		return result;
	}
	Bound bound() {
		if (accept("exactly")) return Bound::Exact;
		expect("at");
		if (accept("least")) return Bound::Minimum;
		if (accept("most")) return Bound::Maximum;
		fail(peek().at, "expected 'least' or 'most'");
	}
	void resource_declaration() {
		const auto name = string();
		ResourceDecl decl;
		decl.resource.name = name.text;
		decl.resource.max = INT_MAX;
		decl.at = name.at;
		std::set<std::string> fields;
		while (true) {
			separators();
			const auto at = peek().at;
			if (accept("id")) { once(fields, "id", at); assignment(); decl.id = number().value; }
			else if (accept("min") || accept("minimum")) {
				once(fields, "minimum", at); assignment(); decl.resource.min = number().value;
			} else if (accept("max") || accept("maximum")) {
				once(fields, "maximum", at); assignment(); decl.resource.max = number().value;
			} else if (accept("units")) {
				once(fields, "units", at); assignment(true); decl.resource.units = string().text;
			} else if (accept("initial")) {
				once(fields, "initial level", at); expect("level"); assignment(); decl.initial = number().value;
			} else break;
		}
		if (decl.resource.min > decl.resource.max) fail(name.at, "resource minimum exceeds maximum");
		if (decl.initial < decl.resource.min || decl.initial > decl.resource.max)
			fail(name.at, "initial resource level is outside its bounds");
		resources.push_back(std::move(decl));
	}
	void event_declaration() {
		const auto name = string();
		EventDecl decl;
		decl.event.name = name.text;
		decl.event.duration = 1;
		decl.at = name.at;
		std::set<std::string> fields;
		while (true) {
			separators();
			const auto at = peek().at;
			if (accept("id")) { once(fields, "id", at); assignment(); decl.id = number().value; }
			else if (accept("duration")) {
				once(fields, "duration", at); assignment(); const auto value = number();
				if (value.value < 0 || value.value > INT_MAX - 1) fail(value.at, "event duration must be in [0, INT_MAX-1]");
				decl.event.duration = value.value;
			} else if (accept("utility")) {
				once(fields, "utility", at); assignment(); decl.event.utility = number().value;
			} else if (accept("max")) {
				expect("utility"); once(fields, "max utility", at); assignment(); const auto value = number();
				if (value.value < 0) fail(value.at, "maximum utility must be nonnegative");
				decl.event.max_utility = value.value;
			} else if (accept("using")) {
				expect("resources"); once(fields, "using resources", at);
				separators();
				if (peek().kind != Kind::String && peek().kind != Kind::Integer)
					fail(peek().at, "using resources requires at least one resource change");
				while (peek().kind == Kind::String || peek().kind == Kind::Integer) {
					const auto ref = reference();
					const auto delta = number();
					if (!accept("at")) accept("@");
					bool end = false;
					int offset = 0;
					const auto time_at = peek().at;
					if (accept("start")) {}
					else if (accept("end")) end = true;
					else {
						if (accept("t") || accept("time")) assignment();
						offset = number().value;
					}
					decl.effects.push_back({ref, delta.value, offset, end, time_at});
					separators();
				}
			} else break;
		}
		if (decl.event.max_utility >= 0 && decl.event.utility <= 0)
			fail(name.at, "maximum utility requires positive event utility");
		events.push_back(std::move(decl));
	}
	void declarations() {
		while (true) {
			separators();
			if (peek().kind == Kind::End) break;
			const auto at = peek().at;
			if (accept("simulation")) {
				expect("duration");
				if (duration) fail(at, "simulation duration was already declared");
				assignment(); const auto value = number();
				if (value.value < 1 || value.value > INT_MAX - 2) fail(value.at, "simulation duration must be in [1, INT_MAX-2]");
				duration = value.value; duration_at = at;
			} else if (accept("add")) {
				if (accept("resource")) resource_declaration();
				else if (accept("event")) event_declaration();
				else fail(peek().at, "expected 'resource' or 'event' after 'add'");
			} else if (accept("lock")) {
				const auto ref = reference(); expect("at"); const auto time = number();
				if (time.value < 0) fail(time.at, "locked start time must be nonnegative");
				locks.push_back({ref, time.value, time.at});
			} else if (accept("occurrences")) {
				const bool set = peek().text == "{" && peek().kind == Kind::Symbol;
				auto refs = set ? reference_set() : std::vector<Reference>{reference()};
				if (refs.empty()) fail(at, "occurrence set cannot be empty");
				const auto kind = bound(); const auto value = number();
				if (value.value < 0) fail(value.at, "occurrence limit must be nonnegative");
				limits.push_back({std::move(refs), set, kind, value.value, at});
			} else if (accept("forbid")) {
				const auto ref = reference(); expect("during"); expect("[");
				const int begin = number().value; expect(","); const int end = number().value; expect(")");
				forbidden.push_back({ref, begin, end, at});
			} else if (accept("require")) {
				const auto dep = reference(); expect("after"); const auto ant = reference();
				int delay = -1;
				if (accept("starts")) {
					delay = 0;
					if (accept("delay")) {
						assignment(); const auto value = number(); delay = value.value;
						if (delay < 0) fail(value.at, "precedence delay must be nonnegative");
					}
				} else expect("finishes");
				precedences.push_back({dep, ant, delay, accept("once"), at});
			} else if (accept("batch")) {
				std::string kind;
				if (accept("starts")) kind = "starts";
				else if (accept("ends")) kind = "ends";
				else fail(peek().at, "expected 'starts' or 'ends' after 'batch'");
				batches.push_back({reference_set(), kind, at});
			} else if (accept("sequence")) batches.push_back({reference_set(), "sequence", at});
			else if (accept("final")) {
				expect("level"); const auto ref = reference();
				const auto kind = (accept("=") || accept("is")) ? Bound::Exact : bound();
				finals.push_back({ref, kind, number().value, at});
			} else fail(at, "expected an Echo declaration");
		}
		if (!duration) fail(peek().at, "simulation duration is required");
	}
	using Names = std::map<std::string, std::vector<int>>;
	using Ids = std::set<int>;
	template<class Decl> void assign_ids(std::vector<Decl> &decls, const std::string &kind, Ids &ids, Names &names) {
		for (const auto &decl : decls)
			if (decl.id && !ids.insert(*decl.id).second) fail(decl.at, "duplicate " + kind + " id " + std::to_string(*decl.id));
		int64_t next = 1;
		for (auto &decl : decls) {
			if (!decl.id) {
				while (next <= INT_MAX && ids.count(static_cast<int>(next))) ++next;
				if (next > INT_MAX) fail(decl.at, "no unused positive " + kind + " id remains");
				decl.id = static_cast<int>(next); ids.insert(*decl.id); ++next;
			}
			const std::string &name = [&]() -> const std::string & {
				if constexpr (std::is_same_v<Decl, ResourceDecl>) return decl.resource.name;
				else return decl.event.name;
			}();
			names[name].push_back(*decl.id);
		}
	}
	int resolve(const Reference &ref, const Ids &ids, const Names &names, const std::string &kind) {
		if (ref.token.kind == Kind::Integer) {
			if (!ids.count(ref.token.value)) fail(ref.token.at, "unknown " + kind + " id " + ref.token.text);
			return ref.token.value;
		}
		const auto found = names.find(ref.token.text);
		if (found == names.end()) fail(ref.token.at, "unknown " + kind + " name '" + ref.token.text + "'");
		if (found->second.size() != 1) fail(ref.token.at, "ambiguous " + kind + " name '" + ref.token.text + "'; use a numeric id");
		return found->second.front();
	}
	template<class Map, class Key> void put_limit(Map &values, const Key &key, int value, Position at) {
		if (!values.emplace(key, value).second) fail(at, "duplicate occurrence or final-level limit");
	}
	template<class Map, class Key> void put_bounds(Map &minimum, Map &maximum, const Key &key,
										Bound kind, int value, Position at) {
		if (kind != Bound::Maximum) put_limit(minimum, key, value, at);
		if (kind != Bound::Minimum) put_limit(maximum, key, value, at);
		const auto lo = minimum.find(key), hi = maximum.find(key);
		if (lo != minimum.end() && hi != maximum.end() && lo->second > hi->second)
			fail(at, "minimum occurrence limit exceeds maximum");
	}
	ProblemStatement assemble() {
		ProblemStatement model;
		model.simulation_duration = *duration;
		Ids resource_ids, event_ids;
		Names resource_names, event_names;
		assign_ids(resources, "resource", resource_ids, resource_names);
		assign_ids(events, "event", event_ids, event_names);
		for (auto &decl : resources) {
			decl.resource.id = *decl.id;
			model.initial_resource_levels[*decl.id] = decl.initial;
			model.resource_dictionary.resources.push_back(std::move(decl.resource));
		}
		for (auto &decl : events) {
			decl.event.id = *decl.id;
			// All changes at one event/resource/offset are simultaneous. Accumulate
			// before narrowing so MAX,+1,-1 has the same meaning in any order.
			std::map<int, std::map<int, __int128_t>> changes;
			std::map<std::pair<int, int>, Position> change_positions;
			for (const auto &effect : decl.effects) {
				const int id = resolve(effect.resource, resource_ids, resource_names, "resource");
				const int offset = effect.end ? decl.event.duration : effect.offset;
				if (offset < 0 || offset > decl.event.duration) fail(effect.at, "resource-change offset must be in [0, event duration]");
				changes[id][offset] += static_cast<__int128_t>(effect.delta);
				change_positions[{id, offset}] = effect.at;
			}
			for (const auto &resource : changes) {
				// Check every sparse total before allocating its dense core profile.
				for (const auto &change : resource.second) {
					const auto at = change_positions.at({resource.first, change.first});
					if (change.second < INT_MIN || change.second > INT_MAX)
						fail(at, "summed resource changes overflow the signed 32-bit range");
					if (change.second == INT_MIN)
						fail(at, "resource delta INT_MIN cannot be represented as a model coefficient");
				}
				auto &profile = decl.event.resource_use[resource.first];
				profile.assign(static_cast<size_t>(decl.event.duration) + 1, 0);
				for (const auto &change : resource.second)
					profile[change.first] = static_cast<int>(change.second);
			}
			model.event_dictionary.events.push_back(std::move(decl.event));
		}
		std::map<int, int> event_durations;
		if (!locks.empty() || !forbidden.empty()) {
			for (const auto &event : model.event_dictionary.events) event_durations[event.id] = event.duration;
		}
		for (const auto &lock : locks) {
			const int id = resolve(lock.event, event_ids, event_names, "event");
			if (lock.time > *duration - event_durations.at(id))
				fail(lock.at, "locked event must finish within the simulation duration");
			auto &starts = model.event_start_locks[id];
			if (std::find(starts.begin(), starts.end(), lock.time) != starts.end())
				fail(lock.at, "duplicate locked start for this event and time");
			starts.push_back(lock.time);
		}
		for (const auto &limit : limits) {
			std::vector<int> ids;
			for (const auto &ref : limit.refs) ids.push_back(resolve(ref, event_ids, event_names, "event"));
			if (!limit.set) put_bounds(model.event_minimum_occurrences, model.event_maximum_occurrences,
								ids.front(), limit.bound, limit.value, limit.at);
			else {
				std::sort(ids.begin(), ids.end());
				ids.erase(std::unique(ids.begin(), ids.end()), ids.end());
				std::string key = "{";
				for (size_t i = 0; i < ids.size(); ++i) key += (i ? "," : "") + std::to_string(ids[i]);
				key += "}";
				put_bounds(model.event_set_minimum_occurrences, model.event_set_maximum_occurrences,
						   key, limit.bound, limit.value, limit.at);
			}
		}
		std::string error;
		for (const auto &rule : forbidden) {
			const int id = resolve(rule.event, event_ids, event_names, "event");
			const std::pair<int,int> interval{rule.begin, rule.end};
			if (!model.validate_forbidden_interval(id, event_durations.at(id), interval, error)) fail(rule.at, error);
			model.event_time_restrictions[id].push_back(interval);
		}
		for (const auto &rule : precedences) {
			const int dep = resolve(rule.dependent, event_ids, event_names, "event");
			const int ant = resolve(rule.antecedent, event_ids, event_names, "event");
			model.event_order_precedences[dep].push_back({ant, rule.delay, rule.once});
		}
		for (const auto &batch : batches) {
			std::vector<int> ids;
			for (const auto &ref : batch.refs) ids.push_back(resolve(ref, event_ids, event_names, "event"));
			if (!ids.empty() && ids.size() < 2) fail(batch.at, "batch or sequence requires at least two events");
			if (batch.kind != "sequence") {
				std::set<int> seen;
				for (int id : ids) if (!seen.insert(id).second) fail(batch.at, "batch contains a duplicate event");
			}
			if (batch.kind == "starts") model.event_batch_starts.push_back(std::move(ids));
			else if (batch.kind == "ends") model.event_batch_ends.push_back(std::move(ids));
			else model.event_batch_sequences.push_back(std::move(ids));
		}
		for (const auto &level : finals) {
			const int id = resolve(level.resource, resource_ids, resource_names, "resource");
			if (level.bound == Bound::Exact) put_limit(model.final_resource_levels, id, level.value, level.at);
			else if (level.bound == Bound::Minimum) put_limit(model.final_resource_min_levels, id, level.value, level.at);
			else put_limit(model.final_resource_max_levels, id, level.value, level.at);
			const auto lo = model.final_resource_min_levels.find(id), hi = model.final_resource_max_levels.find(id);
			const auto exact = model.final_resource_levels.find(id);
			if ((lo != model.final_resource_min_levels.end() && hi != model.final_resource_max_levels.end() && lo->second > hi->second) ||
				(exact != model.final_resource_levels.end() &&
				 ((lo != model.final_resource_min_levels.end() && exact->second < lo->second) ||
				  (hi != model.final_resource_max_levels.end() && exact->second > hi->second))))
				fail(level.at, "conflicting final resource levels");
		}
		if (!model.is_valid(error)) fail(duration_at, error);
		return model;
	}
public:
	explicit Parser(const std::string &input) : tokens(Lexer(input).run()) {}
	ProblemStatement run() { declarations(); return assemble(); }
};
} // namespace parser_detail

inline bool parse(const std::string &text, ProblemStatement &out, std::string &err) {
	err.clear();
	try {
		ProblemStatement model = parser_detail::Parser(text).run();
		out = std::move(model);
		return true;
	} catch (const parser_detail::Failure &error) {
		err = error.what();
	} catch (const std::bad_alloc &) {
		err = "1:1: not enough memory to represent this Echo problem";
	} catch (const std::length_error &) {
		err = "1:1: resource profile is too large to represent";
	}
	return false;
}
} // namespace echo

#endif
