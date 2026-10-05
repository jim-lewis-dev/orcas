#ifndef SCHEDULE_VALIDATION_HPP
#define SCHEDULE_VALIDATION_HPP

#include <climits>
#include <map>
#include <string>
#include <vector>
#include "problem_statement.hpp"

// Replay the original problem's semantics, independently of its linear rows.
// Resource reconstruction keeps the existing sum-at-boundary convention.
struct ScheduleValidator {
	static bool validate(const ProblemStatement &problem,
						 const EventTimeline &events,
						 ResourceTimeline &resources,
						 long long &objective,
						 std::string &err) {
		err.clear();
		if (!problem.is_valid(err)) return false;
		if (events.simulation_duration != problem.simulation_duration) {
			err = "ScheduleValidator: event timeline horizon differs from problem";
			return false;
		}
		if (!events.is_valid(problem.event_dictionary, problem.event_time_restrictions,
			problem.event_order_precedences, problem.event_maximum_occurrences,
			problem.event_minimum_occurrences, err)) return false;

		std::map<int, std::vector<int>> starts, ends;
		std::map<int, int> durations;
		for (const auto &event : problem.event_dictionary.events) {
			starts[event.id];
			ends[event.id];
			durations[event.id] = event.duration;
		}
		for (int t = 0; t <= events.simulation_duration; ++t) {
			for (int id : events.starts[static_cast<size_t>(t)]) {
				starts.at(id).push_back(t);
				ends.at(id).push_back(t + durations.at(id));
			}
		}
		for (const auto &kv : problem.event_start_locks) {
			const auto &actual = starts.at(kv.first);
			for (int time : kv.second) {
				if (!std::binary_search(actual.begin(), actual.end(), time)) {
					err = "ScheduleValidator: missing locked start for event id " + std::to_string(kv.first) +
						" at time " + std::to_string(time);
					return false;
				}
			}
		}
		auto check_sets = [&](const auto &limits, bool minimum) {
			for (const auto &kv : limits) {
				std::vector<int> ids;
				if (!ProblemStatement::parse_event_set_ids(kv.first, ids)) {
					err = "ScheduleValidator: invalid event set " + kv.first;
					return false;
				}
				long long count = 0;
				for (int id : ids) count += static_cast<long long>(starts.at(id).size());
				if ((minimum && count < kv.second) || (!minimum && count > kv.second)) {
					err = "ScheduleValidator: event set " + kv.first + " has " + std::to_string(count) +
						" occurrences, violating " + (minimum ? "minimum " : "maximum ") + std::to_string(kv.second);
					return false;
				}
			}
			return true;
		};
		if (!check_sets(problem.event_set_minimum_occurrences, true) ||
			!check_sets(problem.event_set_maximum_occurrences, false)) return false;

		auto check_batches = [&](const auto &batches, const auto &times, const std::string &kind) {
			for (const auto &batch : batches) {
				if (batch.empty()) continue;
				for (size_t i = 1; i < batch.size(); ++i) {
					if (times.at(batch[0]) != times.at(batch[i])) {
						err = "ScheduleValidator: batch " + kind + " differ for event ids " +
							std::to_string(batch[0]) + " and " + std::to_string(batch[i]);
						return false;
					}
				}
			}
			return true;
		};
		if (!check_batches(problem.event_batch_starts, starts, "starts") ||
			!check_batches(problem.event_batch_ends, ends, "ends")) return false;
		for (const auto &sequence : problem.event_batch_sequences) {
			for (size_t i = 1; i < sequence.size(); ++i) {
				if (ends.at(sequence[i - 1]) != starts.at(sequence[i])) {
					err = "ScheduleValidator: sequence end/start boundaries differ for event ids " +
						std::to_string(sequence[i - 1]) + " and " + std::to_string(sequence[i]);
					return false;
				}
			}
		}

		ResourceTimeline reconstructed;
		if (!ResourceTimeline::build(problem.resource_dictionary, problem.event_dictionary,
			events, problem.initial_resource_levels, reconstructed, err) ||
			!reconstructed.is_valid(problem.resource_dictionary, err)) return false;
		auto check_final = [&](const auto &levels, char relation) {
			for (const auto &kv : levels) {
				const int actual = reconstructed.levels.at(kv.first).back();
				if ((relation == '=' && actual != kv.second) ||
					(relation == '>' && actual < kv.second) ||
					(relation == '<' && actual > kv.second)) {
					err = "ScheduleValidator: final level " + std::to_string(actual) +
						" violates requirement for resource id " + std::to_string(kv.first);
					return false;
				}
			}
			return true;
		};
		if (!check_final(problem.final_resource_levels, '=') ||
			!check_final(problem.final_resource_min_levels, '>') ||
			!check_final(problem.final_resource_max_levels, '<')) return false;

		long long total = 0;
		for (const auto &event : problem.event_dictionary.events) {
			long long count = static_cast<long long>(starts.at(event.id).size());
			if (event.max_utility >= 0) count = std::min(count, static_cast<long long>(event.max_utility / event.utility));
			const long long contribution = count * event.utility;
			if ((contribution > 0 && total > LLONG_MAX - contribution) ||
				(contribution < 0 && total < LLONG_MIN - contribution)) {
				err = "ScheduleValidator: objective overflow";
				return false;
			}
			total += contribution;
		}
		resources = std::move(reconstructed);
		objective = total;
		return true;
	}
};

#endif
