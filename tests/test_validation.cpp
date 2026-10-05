#include <cstdlib>
#include <iostream>
#include <string>
#include "formulation_builder.hpp"
#include "schedule_validation.hpp"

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
	expect(validate(problem, changed), "retain existing instantaneous endpoint behavior");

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
	std::cout << "Passed " << checks << " validation checks.\n";
}
