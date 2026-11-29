#include <cstdlib>
#include <iostream>
#include <string>
#include <functional>
#include "formulation_builder.hpp"
#include "schedule_validation.hpp"
#include "echo_json.hpp"

static int checks = 0;
static void expect(bool condition, const std::string &description) {
	++checks;
	if (!condition) {
		std::cerr << "FAIL: " << description << "\n";
		std::exit(1);
	}
}

static ProblemStatement base() {
	ProblemStatement problem;
	problem.simulation_duration = 3;
	problem.resource_dictionary.resources.emplace_back(1, "equipment", 0, 4);
	problem.initial_resource_levels[1] = 0;
	Event first(1, "first", 1, 10);
	first.resource_use[1] = {1, -1};
	problem.event_dictionary.events.push_back(first);
	problem.event_dictionary.events.emplace_back(2, "second", 1, 3);
	return problem;
}

static bool validate(const ProblemStatement &problem, const EventTimeline &events, long long *utility = nullptr) {
	ResourceTimeline resources;
	long long objective = -999;
	std::string err;
	const bool ok = ScheduleValidator::validate(problem, events, resources, objective, err);
	if (ok && utility) *utility = objective;
	return ok;
}

int main() {
	auto problem = base();
	EventTimeline events(3);
	events.starts[0] = {1};
	long long objective = 0;
	std::string err;
	ResourceTimeline resources;
	expect(ScheduleValidator::validate(problem, events, resources, objective, err), "ordinary valid schedule");
	expect(objective == 10 && resources.levels.at(1) == std::vector<int>({0,1,0,0,0}), "replayed objective and boundaries");
	auto changed = events;
	changed.starts.pop_back();
	expect(!validate(problem, changed), "reject malformed timeline shape without indexing past end");
	changed = EventTimeline(2);
	expect(!validate(problem, changed), "reject mismatched horizon");
	changed = events;
	changed.starts[0].push_back(1);
	expect(!validate(problem, changed), "reject duplicate start at one boundary");
	changed = EventTimeline(3);
	changed.starts[3] = {1};
	expect(!validate(problem, changed), "reject positive-duration start at final boundary");
	problem.event_dictionary.events[0].duration = 2;
	problem.event_dictionary.events[0].resource_use[1] = {1,0,-1};
	changed = events;
	changed.starts[1] = {1};
	expect(!validate(problem, changed), "reject self overlap");

	problem = base();
	problem.event_set_minimum_occurrences["{1,2}"] = 2;
	expect(!validate(problem, events), "reject missing set minimum");
	changed = events;
	changed.starts[1] = {2};
	expect(validate(problem, changed), "accept set minimum collectively");
	problem.event_set_maximum_occurrences["{1,2}"] = 2;
	changed.starts[2] = {2};
	expect(!validate(problem, changed), "reject excessive set count");
	problem = base();
	problem.event_maximum_occurrences[1] = 0;
	expect(!validate(problem, events), "reject individual maximum");
	problem = base();
	problem.event_minimum_occurrences[2] = 1;
	expect(!validate(problem, events), "reject individual minimum");

	problem = base();
	problem.event_batch_starts = {{1,2}};
	expect(!validate(problem, events), "batch starts require every member");
	changed = events;
	changed.starts[0].push_back(2);
	expect(validate(problem, changed), "accept synchronized starts");
	changed.starts[0] = {1};
	changed.starts[1] = {2};
	expect(!validate(problem, changed), "reject unsynchronized starts");
	problem = base();
	problem.event_dictionary.events[1].duration = 2;
	problem.event_batch_ends = {{1,2}};
	changed = EventTimeline(3);
	changed.starts[0] = {2};
	changed.starts[1] = {1};
	expect(validate(problem, changed), "accept synchronized ends for different durations");
	changed.starts[1].clear();
	changed.starts[0].push_back(1);
	expect(!validate(problem, changed), "reject unsynchronized ends");
	problem = base();
	problem.event_batch_sequences = {{1,2}};
	changed = events;
	changed.starts[1] = {2};
	expect(validate(problem, changed), "accept back-to-back sequence");
	changed.starts[1].clear();
	changed.starts[2] = {2};
	expect(!validate(problem, changed), "reject sequence gap");
	problem.event_batch_sequences.clear();
	problem.event_order_precedences[2] = {{1,-1,false}};
	changed = EventTimeline(3);
	changed.starts[0] = {2};
	expect(!validate(problem, changed), "reject missing prerequisite");
	changed.starts[0] = {1};
	changed.starts[1] = {2};
	expect(validate(problem, changed), "accept eligible prerequisite");
	changed.starts[2] = {2};
	expect(!validate(problem, changed), "counting prerequisite cannot unlock two starts");
	problem.event_order_precedences[2][0].one_time_gate = true;
	expect(validate(problem, changed), "one-time gate unlocks repeated starts");

	problem = base();
	problem.final_resource_levels[1] = 1;
	expect(!validate(problem, events), "reject final exact requirement");
	problem.final_resource_levels.clear();
	problem.final_resource_min_levels[1] = 1;
	expect(!validate(problem, events), "reject final minimum");
	problem.final_resource_min_levels.clear();
	problem.final_resource_max_levels[1] = -1;
	expect(!validate(problem, events), "reject final maximum");
	problem = base();
	problem.resource_dictionary.resources[0].max = 0;
	expect(!validate(problem, events), "reject intermediate resource violation");
	problem = base();
	problem.event_dictionary.events[0].duration = 0;
	problem.event_dictionary.events[0].resource_use[1] = {1};
	problem.final_resource_levels[1] = 1;
	changed = EventTimeline(3);
	changed.starts[3] = {1};
	expect(validate(problem, changed), "apply instantaneous final-boundary effect before final checks");
	problem.final_resource_levels[1] = 0;
	expect(!validate(problem, changed), "do not omit final-boundary effect");

	problem = base();
	problem.event_dictionary.events[0].duration = 0;
	problem.event_dictionary.events[0].resource_use.clear();
	problem.event_dictionary.events[0].max_utility = 25;
	changed = EventTimeline(3);
	changed.starts[0] = changed.starts[1] = changed.starts[2] = {1};
	expect(validate(problem, changed, &objective) && objective == 20, "capped utility rewards whole occurrences");
	problem.event_dictionary.events[1].utility = -3;
	changed.starts[0].push_back(2);
	expect(validate(problem, changed, &objective) && objective == 17, "negative utility contribution remains exact");
	problem.event_time_restrictions[1] = {{0,1},{1,2}};
	changed = EventTimeline(3);
	changed.starts[1] = {1};
	expect(!validate(problem, changed), "touching intervals agree with existing model union");
	const auto model = ModelBuilder::build_formulation_A(problem, err);
	expect(err.empty() && model.maps.x_vars[0][1].idx < 0, "model also forbids touching-boundary start");
	changed = EventTimeline(3);
	changed.starts[2] = {1};
	expect(validate(problem, changed), "instantaneous start at the excluded window's end remains legal");

	// Check both construction and independent replay against occupied integer times.
	const std::vector<std::vector<std::pair<int,int>>> windows = {
		{}, {{2,4}}, {{0,6}}, {{0,1}}, {{5,6}}, {{1,3},{3,5}}, {{4,6},{1,2},{2,5}},
		{{6,7}}, {{4,7}}, {{0,7}}, {{6,7},{4,6}}, {{7,8}}
	};
	for (int duration : {0,1,2,4}) {
		for (const auto &restrictions : windows) {
			ProblemStatement timed;
			timed.simulation_duration = 6;
			timed.event_dictionary.events.emplace_back(1, "timed", duration, 1);
			timed.event_time_restrictions[1] = restrictions;
			const bool valid = std::all_of(restrictions.begin(), restrictions.end(), [&](const auto &iv) {
				return iv.second <= (duration == 0 ? 7 : 6);
			});
			expect(timed.is_valid(err) == valid, "enforce the event-specific limit on exclusive window ends");
			ProblemStatement decoded;
			expect(ProblemStatement::from_json(timed.to_json(), decoded, err) == valid,
				"direct and JSON models agree on valid window ends");
			if (!valid) continue;
			const auto formulation = ModelBuilder::build_formulation_A(timed, err);
			expect(err.empty(), "construct timed model");
			for (int start = 0; start <= 6 - duration; ++start) {
				bool forbidden = false;
				for (int tick = start; tick < start + std::max(1, duration); ++tick) {
					for (const auto &[begin, end] : restrictions) {
						if (tick >= begin && tick < end) forbidden = true;
					}
				}
				EventTimeline schedule(6);
				schedule.starts[start] = {1};
				expect(validate(timed, schedule) == !forbidden, "replay respects point/run window membership");
				expect((formulation.maps.x_vars[0][start].idx < 0) == forbidden,
					"builder respects point/run window membership");
			}
		}
	}
	for (const auto &interval : std::vector<std::pair<int,int>>{{0,0},{1,1},{3,3},{2,1}}) {
		problem = base();
		problem.event_time_restrictions[1] = {interval};
		expect(!problem.is_valid(err), "reject empty and reversed forbidden intervals");
		expect(err.find("start < end") != std::string::npos, "invalid interval explains endpoint ordering");
	}
	{
		// Check the largest legal exclusive endpoint without allocating a timeline.
		ProblemStatement large;
		large.simulation_duration = INT_MAX - 2;
		large.event_dictionary.events.emplace_back(1, "point", 0, 1);
		large.event_time_restrictions[1] = {{INT_MAX - 2, INT_MAX - 1}};
		ProblemStatement decoded;
		expect(ProblemStatement::from_json(large.to_json(), decoded, err),
			"point event can forbid the last tick at the largest supported horizon");
		large.event_time_restrictions[1] = {{INT_MAX - 2, INT_MAX}};
		expect(!ProblemStatement::from_json(large.to_json(), decoded, err),
			"point event cannot forbid beyond the final tick even near INT_MAX");
	}

	problem = base();
	problem.event_maximum_occurrences[999] = 0;
	expect(!problem.is_valid(err), "reject unknown individual occurrence id before solve");
	problem = base();
	problem.event_dictionary.events[0].resource_use[999] = {0,0};
	expect(!problem.is_valid(err), "reject unknown event resource before solve");
	problem = base();
	problem.event_order_precedences[2] = {{999,0,false}};
	expect(!problem.is_valid(err), "reject unknown antecedent before solve");
	problem = base();
	problem.initial_resource_levels[999] = 0;
	expect(!problem.is_valid(err), "reject unknown initial resource");
	problem = base();
	problem.final_resource_levels[999] = 0;
	expect(!problem.is_valid(err), "reject unknown final resource");
	problem = base();
	problem.event_set_minimum_occurrences["{1,999}"] = 1;
	expect(!problem.is_valid(err), "reject unknown set member");
	problem = base();
	problem.event_batch_starts = {{1,999}};
	expect(!problem.is_valid(err), "reject unknown batch member");
	problem = base();
	problem.event_dictionary.events[0].resource_use[1] = {INT_MIN,0};
	expect(!problem.is_valid(err), "reject nonrepresentable negated int coefficient");
	problem = base();
	problem.event_dictionary.events[0].max_utility = 20;
	problem.event_dictionary.events[0].utility = 0;
	expect(!problem.is_valid(err), "reject capped zero utility for direct construction");
	problem = base();
	problem.resource_dictionary.resources[0].id = INT_MAX;
	problem.initial_resource_levels = {{INT_MAX,0}};
	problem.event_dictionary.events[0].resource_use.clear();
	problem.event_batch_starts = {{1,2}};
	expect(!problem.is_valid(err), "reject overflow allocating a synthetic gate id");
	problem = base();
	problem.event_maximum_occurrences[999] = 0;
	ProblemStatement parsed;
	expect(!ProblemStatement::from_json(problem.to_json(), parsed, err), "JSON loader invokes reference validation");

	problem = base();
	problem.simulation_duration = 1;
	problem.resource_dictionary.resources[0].max = INT_MAX;
	problem.event_dictionary.events.clear();
	for (int id = 1; id <= 3; ++id) {
		Event event(id, "large simultaneous effect", 0, 0);
		event.resource_use[1] = {id == 3 ? -INT_MAX : INT_MAX};
		problem.event_dictionary.events.push_back(event);
	}
	changed = EventTimeline(1);
	changed.starts[0] = {1,2,3};
	expect(ScheduleValidator::validate(problem, changed, resources, objective, err), "sum large simultaneous deltas without int overflow");
	expect(resources.levels.at(1)[1] == INT_MAX, "large delta sum reconstructs exact level");

	problem = ProblemStatement();
	problem.simulation_duration = 1;
	problem.resource_dictionary.resources = {Resource(1,"X",0,1),Resource(2,"Y",0,1)};
	problem.initial_resource_levels = {{1,0},{2,0}};
	Event a(1,"X to Y",0,1), b(2,"Y to X",0,1);
	a.resource_use = {{1,{-1}},{2,{1}}};
	b.resource_use = {{1,{1}},{2,{-1}}};
	problem.event_dictionary.events = {a,b};
	changed = EventTimeline(1);
	changed.starts[0] = {1,2};
	expect(validate(problem, changed, &objective) && objective == 2, "preserve simultaneous net conversion semantics");
	resources = ResourceTimeline(1);
	expect(!resources.is_valid(problem.resource_dictionary, err), "reject resource timeline missing required resources");

	problem = base();
	problem.event_start_locks = {{1,{0}}};
	expect(problem.is_valid(err), "accept an ordinary positive start lock");
	expect(validate(problem, events), "accept schedule containing required locked start");
	changed = EventTimeline(3);
	changed.starts[1] = {1};
	expect(!validate(problem, changed), "reject moving a locked start");
	changed = events;
	changed.starts[2] = {1};
	expect(validate(problem, changed), "locks leave unlisted starts free");
	expect(ProblemStatement::from_json(problem.to_json(), parsed, err) &&
		parsed.event_start_locks == problem.event_start_locks, "start locks survive JSON round trip");
	expect(echo::from_json(problem.to_json(), parsed, err), "Echo accepts canonical start-lock JSON");
	ProblemStatement expanded;
	problem.event_batch_starts = {{1,2}};
	expect(problem.make_batch_expansions(expanded, err) && expanded.event_start_locks == problem.event_start_locks,
		"batch expansion preserves start locks");
	problem = base();
	problem.event_start_locks = {{1,{0,0}}};
	expect(!problem.is_valid(err), "reject duplicate locks for one event and time");
	problem.event_start_locks = {{999,{0}}};
	expect(!problem.is_valid(err), "reject unknown locked event");
	problem.event_start_locks = {{1,{-1}}};
	expect(!problem.is_valid(err), "reject negative lock time");
	problem.event_start_locks = {{1,{3}}};
	expect(!problem.is_valid(err), "reject locked event extending past horizon");
	problem.event_dictionary.events[0].duration = 0;
	problem.event_dictionary.events[0].resource_use[1] = {1};
	expect(problem.is_valid(err), "allow instantaneous lock at final boundary");
	changed = EventTimeline(3);
	changed.starts[3] = {1};
	expect(validate(problem, changed), "validate instantaneous final-boundary lock");
	for (const auto &bad : std::vector<json11::Json>{0.5, 2147483648.0, -1, true, "0", nullptr}) {
		auto json = base().to_json().object_items();
		json["event_start_locks"] = json11::Json::object{{"1", json11::Json::array{bad}}};
		expect(!ProblemStatement::from_json(json, parsed, err), "reject malformed numeric lock time in core JSON loader");
		expect(!echo::from_json(json, parsed, err), "reject malformed numeric lock time in Echo JSON loader");
	}
	for (const auto &key : {"01", "1x", "2147483648"}) {
		auto json = base().to_json().object_items();
		json["event_start_locks"] = json11::Json::object{{key, json11::Json::array{0}}};
		expect(!ProblemStatement::from_json(json, parsed, err), "reject malformed event ID in lock JSON");
	}
	auto contains_contradiction = [&](const NeutralModel &locked_model) {
		for (const auto &row : locked_model.constraints) {
			if ((row.sense != '=' && row.sense != '>') || row.rhs != 1 || row.terms.size() != 1 || row.terms[0].coef != 1) continue;
			const auto &bounds = locked_model.var_bounds[row.terms[0].v.idx];
			if (bounds.first == 0 && bounds.second == 0) return true;
		}
		return false;
	};
	problem = base();
	problem.event_start_locks = {{1,{0}}};
	err.clear();
	const auto locked_model = ModelBuilder::build_formulation_A(problem, err);
	bool forces_start = false;
	for (const auto &row : locked_model.constraints)
		if (row.sense == '=' && row.rhs == 1 && row.terms.size() == 1 && row.terms[0].coef == 1 &&
			row.terms[0].v.idx == locked_model.maps.x_vars[0][0].idx) forces_start = true;
	expect(err.empty() && forces_start, "model requires the exact selected start variable");
	problem.event_maximum_occurrences[1] = 0;
	expect(problem.is_valid(err), "lock and zero occurrence cap are a contradictory valid model");
	err.clear();
	expect(contains_contradiction(ModelBuilder::build_formulation_A(problem, err)) && err.empty(),
		"zero-cap-pruned lock creates infeasible row instead of invalid model");
	problem.event_maximum_occurrences.clear();
	problem.event_time_restrictions[1] = {{0,1}};
	err.clear();
	expect(contains_contradiction(ModelBuilder::build_formulation_A(problem, err)) && err.empty(),
		"window-pruned lock creates infeasible row instead of invalid model");
	problem.event_time_restrictions.clear();
	problem.event_order_precedences[1] = {{2,-1,false}};
	err.clear();
	expect(contains_contradiction(ModelBuilder::build_formulation_A(problem, err)) && err.empty(),
		"precedence-pruned lock creates infeasible row instead of invalid model");

	// The solver and Echo must reject malformed representations identically,
	// before any JSON number can be truncated into an int or any typo ignored.
	auto reject_json = [&](const json11::Json &json, const std::string &description) {
		ProblemStatement core, echo_problem;
		std::string core_error, echo_error;
		expect(!ProblemStatement::from_json(json, core, core_error), description + " (core)");
		expect(!echo::from_json(json, echo_problem, echo_error), description + " (Echo)");
		expect(!core_error.empty() && core_error == echo_error, description + " (same diagnostic)");
	};
	for (const auto &bad : std::vector<json11::Json>{1.25, 2147483648.0, true, "3", nullptr}) {
		auto json = base().to_json().object_items();
		json["simulation_duration"] = bad;
		reject_json(json, "reject malformed integer horizon");
		json = base().to_json().object_items();
		json["initial_resource_levels"] = json11::Json::object{{"1",bad}};
		reject_json(json, "reject malformed initial level");
		json = base().to_json().object_items();
		json["event_maximum_occurrences"] = json11::Json::object{{"1",bad}};
		reject_json(json, "reject malformed occurrence count");
		json = base().to_json().object_items();
		json["event_order_precedences"] = json11::Json::object{{"2",json11::Json::object{
			{"precedences",json11::Json::array{json11::Json::object{{"antecedent",1},{"delay",bad}}}}}}};
		reject_json(json, "reject malformed precedence delay");
	}
	for (const char *field : {"final_resource_levels", "final_resource_min_levels", "final_resource_max_levels",
		"event_time_restrictions", "event_order_precedences", "event_start_locks", "event_batch_starts",
		"event_batch_ends", "event_batch_sequences", "solution"}) {
		auto json = base().to_json().object_items();
		json[field] = nullptr;
		reject_json(json, std::string("reject null optional ") + field);
	}
	for (const char *field : {"event_maximum_occurrances", "event_start_lock", "comment"}) {
		auto json = base().to_json().object_items();
		json[field] = json11::Json::object{};
		reject_json(json, std::string("reject unknown root field ") + field);
	}
	for (const char *key : {"01", "+1", "1x", "2147483648", "", " 1"}) {
		auto json = base().to_json().object_items();
		json["initial_resource_levels"] = json11::Json::object{{key,0}};
		reject_json(json, "reject noncanonical resource ID key");
	}
	for (const char *key : {"{1,}", "{1,,2}", "{01,2}", "{1,2147483648}", "{}"}) {
		auto json = base().to_json().object_items();
		json["event_maximum_occurrences"] = json11::Json::object{{key,1}};
		reject_json(json, "reject malformed event set");
	}
	{
		auto json = base().to_json().object_items();
		json["event_maximum_occurrences"] = json11::Json::object{{"{1,2}",1},{"{2, 1}",2}};
		reject_json(json, "reject duplicate normalized event sets");
		json = base().to_json().object_items();
		auto event = base().event_dictionary.events.front().to_json().object_items();
		event["resource_use"] = json11::Json::object{{"1",json11::Json::array{0.5,-1}}};
		json["event_dictionary"] = json11::Json::object{{"events",json11::Json::array{event}}};
		reject_json(json, "reject fractional nested resource delta");
		event = base().event_dictionary.events.front().to_json().object_items();
		event["resource_uses"] = json11::Json::object{};
		json["event_dictionary"] = json11::Json::object{{"events",json11::Json::array{event}}};
		reject_json(json, "reject misspelled nested event field");
		json = base().to_json().object_items();
		json["solution"] = json11::Json::object{{"note","preserve arbitrary saved metadata"}};
		expect(ProblemStatement::from_json(json, parsed, err), "permit saved solution object without interpreting its metadata");
	}
	for (const char *number : {"1.0000000000000001", "2.99999999999999999999", "1e-9999"}) {
		std::string text = base().to_json().dump();
		const auto field = text.find("\"simulation_duration\"");
		const auto start = text.find(':', field) + 1;
		const auto end = text.find_first_of(",}", start);
		text.replace(start, end - start, number);
		const auto json = json11::Json::parse(text, err);
		expect(err.empty(), "fractional JSON number remains parseable before schema validation");
		reject_json(json, "reject fraction whose double representation rounds to an integer");
	}
	{
		// Exercise every numeric schema location, including deeply nested arrays,
		// against the same nonintegral value instead of sampling only top-level fields.
		auto complete = base();
		complete.event_dictionary.events[0].max_utility = 20;
		complete.final_resource_min_levels = {{1,0}};
		complete.final_resource_max_levels = {{1,4}};
		complete.final_resource_levels = {{1,0}};
		complete.event_minimum_occurrences = {{1,0}};
		complete.event_maximum_occurrences = {{1,3}};
		complete.event_set_minimum_occurrences = {{"{1,2}",0}};
		complete.event_set_maximum_occurrences = {{"{1,2}",6}};
		complete.event_time_restrictions = {{1,{{2,3}}}};
		complete.event_order_precedences = {{2,{{1,0,true}}}};
		complete.event_start_locks = {{1,{0}}};
		complete.event_batch_starts = {{1,2}};
		complete.event_batch_ends = {{1,2}};
		complete.event_batch_sequences = {{1,2}};
		expect(ProblemStatement::from_json(complete.to_json(), parsed, err), "all-feature schema fixture is structurally valid");
		std::function<std::vector<json11::Json>(const json11::Json &)> fractions;
		fractions = [&](const json11::Json &value) {
			std::vector<json11::Json> variants;
			if (value.is_number()) variants.emplace_back(1.5);
			else if (value.is_object()) {
				for (const auto &entry : value.object_items()) {
					for (const auto &replacement : fractions(entry.second)) {
						auto changed_object = value.object_items();
						changed_object[entry.first] = replacement;
						variants.emplace_back(std::move(changed_object));
					}
				}
			} else if (value.is_array()) {
				for (size_t i = 0; i < value.array_items().size(); ++i) {
					for (const auto &replacement : fractions(value[i])) {
						auto changed_array = value.array_items();
						changed_array[i] = replacement;
						variants.emplace_back(std::move(changed_array));
					}
				}
			}
			return variants;
		};
		const auto variants = fractions(complete.to_json());
		expect(variants.size() >= 30, "all-feature fixture covers at least thirty numeric positions");
		for (const auto &json : variants) reject_json(json, "reject fraction at each numeric schema location");
	}
	{
		Event event;
		Resource resource;
		EventDictionary event_dictionary;
		ResourceDictionary resource_dictionary;
		auto event_json = base().event_dictionary.events.front().to_json().object_items();
		event_json["utility"] = 0.5;
		expect(!Event::from_json(event_json, event, err), "direct event parser rejects fractional utility");
		expect(!EventDictionary::from_json(json11::Json::object{{"events",json11::Json::array{event_json}}},
			event_dictionary, err), "direct event dictionary parser rejects fractional utility");
		auto resource_json = base().resource_dictionary.resources.front().to_json().object_items();
		resource_json["max"] = 4.5;
		expect(!Resource::from_json(resource_json, resource, err), "direct resource parser rejects fractional maximum");
		expect(!ResourceDictionary::from_json(json11::Json::object{{"resources",json11::Json::array{resource_json}}},
			resource_dictionary, err), "direct resource dictionary parser rejects fractional maximum");
		auto timeline_json = events.to_json().object_items();
		timeline_json["starts"] = json11::Json::array{json11::Json::array{1.5},json11::Json::array{},
			json11::Json::array{},json11::Json::array{}};
		expect(!EventTimeline::from_json(timeline_json, changed, err), "direct timeline parser rejects fractional event IDs");
		timeline_json = json11::Json::object{{"simulation_duration",0},
			{"levels",json11::Json::object{{"1",json11::Json::array{0,0.5}}}}};
		expect(!ResourceTimeline::from_json(timeline_json, resources, err), "direct resource timeline rejects fractional levels");
		event_json = base().event_dictionary.events.front().to_json().object_items();
		event_json["duration_seconds"] = 1;
		expect(!Event::from_json(event_json, event, err), "direct event parser rejects unknown fields");
		resource_json = base().resource_dictionary.resources.front().to_json().object_items();
		resource_json["units"] = nullptr;
		expect(!Resource::from_json(resource_json, resource, err), "direct resource parser rejects null optional units");
	}
	problem = base();
	problem.event_batch_sequences = {{1,1}};
	expect(problem.make_batch_expansions(expanded, err), "expand repeated positive-duration sequence event");
	expect(expanded.event_dictionary.events[0].resource_use.at(2) == std::vector<int>({1,-1}),
		"self-sequence gate preserves both start and end contributions");
	changed = EventTimeline(3);
	changed.starts[0] = {1};
	expect(!validate(problem, changed) && !validate(expanded, changed),
		"positive-duration self-sequence rejects a nonempty schedule before and after expansion");
	problem.event_dictionary.events[0].duration = 0;
	problem.event_dictionary.events[0].resource_use[1] = {0};
	problem.event_start_locks = {{1,{0}}};
	expect(problem.make_batch_expansions(expanded, err), "expand repeated instantaneous sequence event");
	expect(expanded.event_dictionary.events[0].resource_use.at(2) == std::vector<int>({0}),
		"instantaneous self-sequence gate cancels instead of overwriting");
	changed = EventTimeline(3);
	changed.starts[0] = {1};
	expect(validate(problem, changed) && validate(expanded, changed),
		"instantaneous self-sequence remains feasible before and after expansion");
	for (int duration : {4,5,INT_MAX-1}) {
		problem = base();
		problem.event_dictionary.events[0].duration = duration;
		problem.event_dictionary.events[0].resource_use.clear();
		err.clear();
		expect(problem.is_valid(err), "over-horizon event remains a structurally valid definition");
		const auto optional_model = ModelBuilder::build_formulation_A(problem, err);
		expect(err.empty() && optional_model.maps.x_vars[0].empty(), "over-horizon event has no start variables");
		expect(optional_model.var_bounds.size() < 20, "huge inactive duration does not allocate a huge model");
		changed = EventTimeline(3);
		expect(validate(problem, changed), "optional over-horizon event permits an empty schedule");
		problem.event_minimum_occurrences[1] = 1;
		err.clear();
		expect(contains_contradiction(ModelBuilder::build_formulation_A(problem, err)) && err.empty(),
			"required over-horizon event becomes infeasible rather than invalid");
		expect(!validate(problem, changed), "required over-horizon event rejects empty schedule");
	}
	std::cout << "Passed " << checks << " validation checks.\n";
}
