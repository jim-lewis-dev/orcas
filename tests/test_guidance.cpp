// Exercise schedule import/mapping without a solver or OR-Tools libraries.
#include <iostream>
#include <stdexcept>
#include "schedule_guidance.hpp"
#include "formulation_builder.hpp"

using json11::Json;
using schedule_guidance::Guidance;

static void require(bool condition, const std::string &message) {
	if (!condition) throw std::runtime_error(message);
}

static Json json(const std::string &text) {
	std::string err;
	const auto parsed = Json::parse(text, err);
	require(err.empty(), err);
	return parsed;
}

int main() {
	try {
		std::string err;
		Guidance sparse;
		require(schedule_guidance::parse(json(R"([{"event_id":9,"time":4},{"event_id":7,"time":1}])"), sparse, err), err);
		require(!sparse.complete && sparse.starts.size() == 2, "sparse starts lost their partial meaning");
		Guidance wrapped;
		require(schedule_guidance::parse(json(R"({"starts":[{"event_id":9,"time":4}]})"), wrapped, err), err);
		require(wrapped.starts.size() == 1, "sparse object wrapper failed");
		const auto timeline = json(R"({"simulation_duration":4,"starts":[[],[7],[],[],[9]]})");
		for (const auto &source : std::vector<Json>{timeline, Json::object{{"event_timeline", timeline}, {"objective", 99}},
								  Json::object{{"solution", Json::object{{"event_timeline", timeline}}}}}) {
			Guidance complete;
			require(schedule_guidance::parse(source, complete, err), err);
			require(complete.complete && complete.horizon == 4 && complete.starts.size() == 2,
					"saved schedule wrapper was not recognized");
		}
		for (const std::string &text : {
			R"([{"event_id":7,"time":1.5}])", R"([{"event_id":true,"time":1}])",
			R"([{"event_id":2147483648,"time":1}])", R"([{"event_id":7,"time":-1}])",
			R"([{"event_id":7}])", R"([{"event_id":7,"time":1,"value":0}])",
			R"([{"event_id":7,"time":1},{"event_id":7,"time":1}])",
			R"({"simulation_duration":4,"starts":[[],[],[],[]]})",
			R"({"simulation_duration":1,"starts":[[7,7],[]]})"}) {
			Guidance unchanged = sparse;
			require(!schedule_guidance::parse(json(text), unchanged, err), "invalid guidance accepted: " + text);
			require(!err.empty(), "invalid guidance had no diagnostic");
			require(unchanged.starts.size() == sparse.starts.size(), "failed import changed output");
		}

		ProblemStatement problem;
		problem.simulation_duration = 4;
		problem.event_dictionary.events.emplace_back(7, "two ticks", 2, 2);
		problem.event_dictionary.events.emplace_back(9, "instant", 0, 1);
		problem.event_time_restrictions[7] = {{0, 1}};
		require(problem.is_valid(err), err);
		auto model = ModelBuilder::build_formulation_A(problem, err);
		require(err.empty(), err);
		std::vector<std::pair<int, std::int64_t>> hints;
		size_t ignored = 0;
		require(schedule_guidance::make_hints(sparse, model, hints, ignored, err), err);
		require(hints.size() == 2 && ignored == 0, "sparse guidance invented omitted zeros");
		for (const auto &hint : hints) require(hint.second == 1, "sparse start was not a positive hint");
		Guidance complete;
		require(schedule_guidance::parse(timeline, complete, err), err);
		require(schedule_guidance::make_hints(complete, model, hints, ignored, err), err);
		size_t ones = 0, zeros = 0;
		for (const auto &hint : hints) (hint.second ? ones : zeros)++;
		require(ones == 2 && zeros == 5, "complete schedule did not map all current start decisions");
		Guidance pruned;
		require(schedule_guidance::parse(json(R"([{"event_id":7,"time":0}])"), pruned, err), err);
		require(schedule_guidance::make_hints(pruned, model, hints, ignored, err), err);
		require(hints.empty() && ignored == 1, "pruned soft hint was not explicitly counted");
		for (const auto &bad : {Guidance{{{88, 0}}, false, -1}, Guidance{{{7, 4}}, false, -1},
							 Guidance{{{9, 5}}, false, -1}, Guidance{{}, true, 5}})
			require(!schedule_guidance::make_hints(bad, model, hints, ignored, err), "incompatible coordinates accepted");

		// Complete lock imports lock their listed starts, not all omitted choices.
		require(schedule_guidance::merge_locks(complete, problem, err), err);
		require(problem.event_start_locks.at(7) == std::vector<int>{1} &&
				problem.event_start_locks.at(9) == std::vector<int>{4}, "lock import constrained omissions");
		require(schedule_guidance::merge_locks(complete, problem, err), err);
		require(problem.event_start_locks.at(7).size() == 1, "same existing lock was duplicated");
		const auto before = problem.event_start_locks;
		require(!schedule_guidance::merge_locks(Guidance{{{9, 0}, {88, 0}}, false, -1}, problem, err),
				"unknown lock event accepted");
		require(problem.event_start_locks == before, "invalid lock import partially changed the problem");
		require(schedule_guidance::merge_locks(pruned, problem, err), err);
		model = ModelBuilder::build_formulation_A(problem, err);
		require(err.empty(), err);
		bool contradiction = false;
		for (const auto &row : model.constraints) {
			if (row.sense != '=' || row.rhs != 1 || row.terms.size() != 1) continue;
			const auto &term = row.terms.front();
			if (model.var_bounds[term.v.idx] == std::pair<long long, long long>{0, 0}) contradiction = true;
		}
		require(contradiction, "pruned hard lock disappeared instead of proving infeasibility");
		std::cout << "Guidance import and mapping checks passed\n";
		return 0;
	} catch (const std::exception &error) {
		std::cerr << "Guidance regression failed: " << error.what() << '\n';
		return 1;
	}
}
