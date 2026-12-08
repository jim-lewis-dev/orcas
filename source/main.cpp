#include <algorithm>
#include <fstream>
#include <sstream>
#include <iostream>
#include <filesystem>
#include <string>
#include <vector>
#include <unordered_set>
#include <set>
#include <charconv>
#include <chrono>
#include <cmath>
#include <iomanip>
#include <limits>
#include <stdexcept>
#include <cerrno>
#include <cstring>
#include <cstdio>
#include <cstdlib>
#include <sys/stat.h>
#include <unistd.h>

#include "resource.hpp"
#include "event.hpp"
#include "solver_api.hpp"
#include "problem_statement.hpp"
#include "formulation_builder.hpp"
#include "json_pretty.hpp"
#include "schedule_validation.hpp"
#include "schedule_guidance.hpp"
#include "schedule_uniqueness.hpp"
#include "search_progress.hpp"
#include "solver_progress.hpp"
#include "incumbent_snapshot.hpp"

using json11::Json;

using Clock = std::chrono::steady_clock;

static double seconds_since(Clock::time_point start) {
	return std::chrono::duration<double>(Clock::now() - start).count();
}

static double rounded_seconds(double value) {
	return std::round(value * 1000000.0) / 1000000.0;
}

static int nonnegative_integer(const std::string &text) {
	int value = 0;
	const auto result = std::from_chars(text.data(), text.data() + text.size(), value);
	if (text.empty() || result.ec != std::errc{} || result.ptr != text.data() + text.size() || value < 0)
		throw std::invalid_argument("expected a nonnegative integer");
	return value;
}

static bool read_text(const std::filesystem::path &path, std::string &text) {
	std::ifstream stream(path, std::ios::binary);
	if (!stream) return false;
	std::ostringstream buffer;
	buffer << stream.rdbuf();
	if (stream.bad()) return false;
	text = buffer.str();
	return true;
}

// This absolute tolerance stays below one objective unit throughout the
// supported integer range. A relative tolerance could hide an integer error.
static constexpr long double objective_tolerance = 1e-6L;

// Check the integer assignment before decoding it into a public schedule.
static bool check_assignment(const NeutralModel &model, const Solution &sol,
							 long long &objective, std::string &err) {
	const auto &values = sol.var_values;
	if (values.size() != model.var_bounds.size()) {
		err = "solution has the wrong number of variable values";
		return false;
	}
	for (size_t i = 0; i < values.size(); ++i) {
		if (values[i] < model.var_bounds[i].first || values[i] > model.var_bounds[i].second) {
			err = "variable " + std::to_string(i) + " violates its bounds";
			return false;
		}
	}
	// A wide accumulator avoids overflow when large positive/negative terms cancel.
	auto sum = [&](const std::vector<LinearTerm> &terms, __int128_t &result) {
		result = 0;
		for (const auto &term : terms) {
			if (term.v.idx < 0 || static_cast<size_t>(term.v.idx) >= values.size()) {
				err = "constraint or objective refers to an unknown variable";
				return false;
			}
			result += static_cast<__int128_t>(term.coef) * values[term.v.idx];
		}
		return true;
	};
	for (size_t i = 0; i < model.constraints.size(); ++i) {
		const auto &row = model.constraints[i];
		__int128_t actual;
		if (!sum(row.terms, actual)) return false;
		const bool valid = (row.sense == '=' && actual == row.rhs) ||
			(row.sense == '<' && actual <= row.rhs) || (row.sense == '>' && actual >= row.rhs);
		if (!valid) {
			err = "solution violates model constraint " + std::to_string(i);
			return false;
		}
	}
	__int128_t total;
	if (!sum(model.objective, total)) return false;
	if (total < std::numeric_limits<long long>::min() || total > std::numeric_limits<long long>::max()) {
		err = "objective exceeds the supported integer range";
		return false;
	}
	objective = static_cast<long long>(total);
	if (!std::isfinite(sol.objective_value) ||
		std::fabs(static_cast<long double>(sol.objective_value) - objective) > objective_tolerance) {
		err = "reported objective differs from the integer assignment";
		return false;
	}
	return true;
}

// Recheck both the solver's exact integer assignment and the public schedule.
// Used for a seed incumbent as well as the final result.
static bool validate_solution(const ProblemStatement &problem, const NeutralModel &model,
                              const Solution &sol, EventTimeline &events,
                              ResourceTimeline &resources, long long &objective,
                              std::string &err) {
    long long model_objective = 0;
    if (!check_assignment(model, sol, model_objective, err)) {
        err = "Invalid solver assignment: " + err;
        return false;
    }
    if (model.E != static_cast<int>(problem.event_dictionary.events.size())) {
        err = "Model event count differs from problem";
        return false;
    }
    events = EventTimeline(model.T);
    for (int e = 0; e < model.E; ++e)
        for (size_t t = 0; t < model.maps.x_vars[e].size(); ++t) {
            const VarId v = model.maps.x_vars[e][t];
            if (v.idx >= 0 && sol.var_values[v.idx] != 0)
                events.starts[t].push_back(model.maps.evt_ids[e]);
        }
    if (!ScheduleValidator::validate(problem, events, resources, objective, err) ||
        objective != model_objective) {
        if (err.empty()) err = "schedule utility differs from solver objective";
        err = "Invalid solver schedule: " + err;
        return false;
    }
    for (size_t r = 0; r < model.maps.res_ids.size(); ++r) {
        const auto found = resources.levels.find(model.maps.res_ids[r]);
        if (found == resources.levels.end()) continue; // Synthetic gates are checked in model rows.
        for (size_t t = 0; t < found->second.size(); ++t)
            if (sol.var_values[model.maps.L_vars[r][t].idx] != found->second[t]) {
                err = "Solver resource levels differ from schedule replay";
                return false;
            }
    }
    return true;
}

// A public schedule can be validated directly, without reconstructing or
// inventing the solver's internal assignment (including auxiliary variables).
struct ScheduleCandidate {
    EventTimeline events;
    long long objective = 0;
};

// Feasible embedded schedules are retained immediately. A short completion
// attempt is useful only when the embedded schedule itself is not feasible.
// Provisional hint equalities never enter the main optimization model.
static bool solve_with_guidance(const ProblemStatement &problem, NeutralModel &model,
                                const SolveOptions &options, ISolverBackend &backend,
                                Solution &solution, std::string &err,
                                const ScheduleCandidate *saved_candidate = nullptr,
                                bool *used_saved_candidate = nullptr) {
    const auto started = Clock::now();
    solution = Solution{};
    if (used_saved_candidate) *used_saved_candidate = false;
    err.clear();
    Solution incumbent;
    if (saved_candidate) {
        if (options.on_incumbent) options.on_incumbent(static_cast<double>(saved_candidate->objective));
        if (!model.objective.empty())
            model.constraints.push_back({model.objective, saved_candidate->objective,
                                         model.maximize ? '>' : '<'});
    } else if (!model.solution_hint.empty() && !options.stop_token.stop_requested()) {
        NeutralModel seed_model = model;
        for (const auto &[variable, value] : model.solution_hint)
            seed_model.constraints.push_back({{{variable, 1}}, value, '='});
        seed_model.solution_hint.clear();
        SolveOptions seed_options = options;
        // Provisional equalities can change the optimum. Only the validated
        // candidate from this restricted search belongs in primary progress.
        seed_options.on_incumbent = {};
        seed_options.on_best_bound = {};
        seed_options.on_exact_upper = {};
        seed_options.on_solution = {};
        seed_options.time_limit_seconds = options.time_limit_seconds > 0
            ? std::min(1.0, options.time_limit_seconds * 0.1) : 1.0;
        Solution trial;
        std::string seed_error;
        const bool completed = backend.Solve(seed_model, seed_options, trial, seed_error);
        if (completed && trial.has_solution()) {
            EventTimeline events;
            ResourceTimeline resources;
            long long objective = 0;
            if (!validate_solution(problem, seed_model, trial, events, resources, objective, err)) {
                solution.status = SolveStatus::Error;
                return false;
            }
            incumbent = std::move(trial);
            // A proof/bound under provisional hint equalities is not a global proof/bound.
            incumbent.status = SolveStatus::Feasible;
            incumbent.best_bound.reset();
            if (!model.objective.empty())
                model.constraints.push_back({model.objective, objective, model.maximize ? '>' : '<'});
            model.solution_hint.clear();
            for (size_t i = 0; i < incumbent.var_values.size(); ++i)
                model.solution_hint.push_back({VarId{static_cast<int>(i)}, incumbent.var_values[i]});
            if (options.on_solution) options.on_solution(incumbent);
            if (options.on_incumbent) options.on_incumbent(static_cast<double>(objective));
            std::cout << "Hint completion: validated incumbent, objective " << objective << "\n";
        } else {
            std::cout << "Hint completion: no incumbent; continuing with free hint decisions\n";
        }
    }

    auto retain_saved = [&] {
        // Keep only metadata from the current solve. The old result's proof,
        // bound, settings and internal state have never been imported.
        solution.status = SolveStatus::Feasible;
        solution.objective_value = static_cast<double>(saved_candidate->objective);
        solution.var_values.clear();
        if (used_saved_candidate) *used_saved_candidate = true;
        err.clear();
    };

    SolveOptions remaining = options;
    if (options.time_limit_seconds > 0)
        remaining.time_limit_seconds = options.time_limit_seconds - seconds_since(started);
    if (options.stop_token.stop_requested() ||
        (options.time_limit_seconds > 0 && remaining.time_limit_seconds <= 0)) {
        if (saved_candidate) {
            retain_saved();
            return true;
        }
        if (incumbent.has_solution()) {
            solution = std::move(incumbent);
            return true;
        }
        solution.status = SolveStatus::Unknown;
        err = "Stopped before the main solve; no validated incumbent";
        return true;
    }
    const bool solved = backend.Solve(model, remaining, solution, err);
    if (!solved) return false;
    if (!solution.has_solution() && (saved_candidate || incumbent.has_solution())) {
        if (solution.status == SolveStatus::Unknown) {
            if (saved_candidate) {
                retain_saved();
                std::cout << "Main solve inconclusive; retaining the validated embedded solution\n";
            } else {
                incumbent.best_bound = solution.best_bound;
                solution = std::move(incumbent);
                err.clear();
                std::cout << "Main solve inconclusive; retaining the validated hint incumbent\n";
            }
        } else {
            err = "Backend result contradicts the validated incumbent: " +
                std::string(solve_status_name(solution.status)) + (err.empty() ? "" : ": " + err);
            solution.status = SolveStatus::Error;
            return false;
        }
    }
    return true;
}

// Called after replay, with a score in the exact JSON integer range. Check
// the final response and any independently observed global bound before
// combining them; a good bound must not conceal a contradictory one.
static bool finalize_solution_bound(Solution &solution, long long objective, bool maximize,
                                    std::optional<double> observed, std::string &err) {
    const double score = static_cast<double>(objective);
    const bool optimal = solution.status == SolveStatus::Optimal;
    auto excludes_score = [&](double bound) { return maximize ? bound < score : bound > score; };
    if (solution.best_bound) {
        const double bound = *solution.best_bound;
        if (!optimal && bound == (maximize ? INFINITY : -INFINITY)) {
            // Some adapters use an infinite dual when no useful bound exists.
            solution.best_bound.reset();
        } else if (!std::isfinite(bound)) {
            err = "Backend reported a non-finite final objective bound";
            return false;
        } else {
            if (excludes_score(bound) &&
                (!optimal || std::fabs(static_cast<long double>(bound) - objective) > objective_tolerance)) {
                err = "Backend objective bound contradicts the validated schedule";
                return false;
            }
            const double next_score = static_cast<double>(maximize ? objective + 1 : objective - 1);
            if (optimal && (maximize ? bound >= next_score : bound <= next_score)) {
                err = "Backend reported optimal with a final bound that admits a better integer score";
                return false;
            }
        }
    }
    if (observed) {
        if (!std::isfinite(*observed) || excludes_score(*observed)) {
            err = "Observed global bound contradicts the validated schedule";
            return false;
        }
        if (!solution.best_bound ||
            (maximize ? *observed < *solution.best_bound : *observed > *solution.best_bound)) {
            solution.best_bound = observed;
        }
    }
    if (optimal) solution.best_bound = score;
    return true;
}

// Uniqueness is an optional, independent analysis. The validated primary
// result is saved before this runs; analysis errors cannot erase that result.
static Json::object report_uniqueness(const ProblemStatement &problem, const NeutralModel &model,
                              const Solution &optimum, long long objective,
                              const EventTimeline &original, const SolveOptions &options,
                              int time_limit, ISolverBackend &backend,
                              SolverJobControl *job = nullptr, const std::set<int> *public_starts = nullptr) {
    const auto started = Clock::now();
    auto report = [&](const char *status, const char *explanation = "",
                      const EventTimeline *alternative = nullptr) {
        const double elapsed = std::string(status) == "not_checked" ? 0.0 : seconds_since(started);
        std::cout << "Uniqueness: " << status;
        if (*explanation) std::cout << " (" << explanation << ")";
        std::cout << "\nUniqueness seconds: " << elapsed << "\n";
        Json::object result{{"status", status}, {"elapsed_seconds", rounded_seconds(elapsed)}};
        if (alternative) result["alternative_event_timeline"] = alternative->to_json();
        return result;
    };
    if (!public_starts && optimum.status != SolveStatus::Optimal) {
        return report("not_checked", "the primary optimum is not proved");
    }
    if ((job && job->stop_requested()) || options.stop_token.stop_requested()) {
        return report("undetermined", "stop requested before uniqueness proof");
    }
    std::string error;
    NeutralModel check;
    const bool built = public_starts
        ? schedule_uniqueness::exclude_public_starts(model, [&](int var) { return public_starts->count(var); },
                                                   objective, check, error)
        : schedule_uniqueness::build_unique_check(model, optimum, objective, check, error);
    if (!built) {
        std::cerr << "Uniqueness analysis error: " << error << "\n";
        return report("error");
    }
    bool has_decisions = false;
    for (const auto &row : model.maps.x_vars)
        for (const auto &variable : row) has_decisions |= variable.idx >= 0;
    if (!has_decisions) {
        return report("unique", "only the empty event schedule is possible");
    }
    SolveOptions analysis_options = options;
    analysis_options.on_incumbent = {};
    analysis_options.on_best_bound = {};
    analysis_options.on_exact_upper = {};
    analysis_options.on_solution = {};
    analysis_options.time_limit_seconds = time_limit > 0 ? time_limit - seconds_since(started) : 0;
    if (time_limit > 0 && analysis_options.time_limit_seconds <= 0) {
        return report("undetermined", "analysis budget exhausted");
    }
    if (job) {
        const auto remaining = job->remaining_seconds();
        if (job->stop_requested()) return report("undetermined", "job budget exhausted or stop requested");
        if (remaining)
            analysis_options.time_limit_seconds = analysis_options.time_limit_seconds > 0
                ? std::min(analysis_options.time_limit_seconds, *remaining) : *remaining;
    }
    if (analysis_options.stop_token.stop_requested())
        return report("undetermined", "stop requested before uniqueness proof");
    Solution alternative;
    const bool solved = backend.Solve(check, analysis_options, alternative, error);
    auto outcome = schedule_uniqueness::classify_unique_check(check, solved, alternative, error);
    EventTimeline events;
    ResourceTimeline resources;
    long long alternate_objective = 0;
    if (outcome == schedule_uniqueness::Outcome::Multiple &&
        (!validate_solution(problem, model, alternative, events, resources, alternate_objective, error) ||
         alternate_objective != objective)) {
        if (error.empty()) error = "alternative score differs from the proven optimum";
        outcome = schedule_uniqueness::Outcome::Error;
    }
    const bool failed = outcome == schedule_uniqueness::Outcome::Error;
    if (!error.empty())
        std::cerr << (failed ? "Uniqueness analysis error: " : "Uniqueness analysis: ") << error << "\n";
    auto result = report(schedule_uniqueness::outcome_name(outcome), "",
                         outcome == schedule_uniqueness::Outcome::Multiple ? &events : nullptr);
    if (outcome != schedule_uniqueness::Outcome::Multiple) return result;
    std::set<std::pair<int, int>> before, after;
    for (size_t t = 0; t < original.starts.size(); ++t)
        for (int id : original.starts[t]) before.emplace(static_cast<int>(t), id);
    for (size_t t = 0; t < events.starts.size(); ++t)
        for (int id : events.starts[t]) after.emplace(static_cast<int>(t), id);
    std::cout << "=== One equally valuable alternative (changed starts) ===\n";
    for (const auto &[time, id] : before)
        if (!after.count({time, id})) std::cout << "  remove t=" << time << ": start event " << id << "\n";
    for (const auto &[time, id] : after)
        if (!before.count({time, id})) std::cout << "  add    t=" << time << ": start event " << id << "\n";
    return result;
}

// Install a complete result only after validation; never truncate the input first.
static bool save_result(const std::filesystem::path &path, const std::string &original,
						const std::string &replacement, std::string &err) {
	std::string current;
	if (!read_text(path, current) || current != original) {
		err = "input changed during the solve; result was not saved";
		return false;
	}
	struct stat info{};
	if (::stat(path.c_str(), &info) != 0) {
		err = "cannot inspect input permissions";
		return false;
	}
	std::string pattern = (path.parent_path() / ("." + path.filename().string() + ".tmp.XXXXXX")).string();
	std::vector<char> name(pattern.begin(), pattern.end());
	name.push_back('\0');
	const int fd = ::mkstemp(name.data());
	if (fd < 0) {
		err = "cannot create temporary output: " + std::string(std::strerror(errno));
		return false;
	}
	bool ok = ::fchmod(fd, info.st_mode & 0777) == 0;
	size_t offset = 0;
	while (ok && offset < replacement.size()) {
		const auto written = ::write(fd, replacement.data() + offset, replacement.size() - offset);
		if (written < 0 && errno == EINTR) continue;
		if (written <= 0) { ok = false; break; }
		offset += static_cast<size_t>(written);
	}
	if (ok && ::fsync(fd) != 0) ok = false;
	if (::close(fd) != 0) ok = false;
	if (ok && (!read_text(path, current) || current != original)) {
		err = "input changed during the solve; result was not saved";
		ok = false;
	}
	if (ok && ::rename(name.data(), path.c_str()) != 0) ok = false;
	if (!ok) {
		if (err.empty()) err = "could not save the complete result; original input retained";
		::unlink(name.data());
	}
	return ok;
}

static Json::object snapshot_requirements(const Json &root) {
    auto result = root.object_items();
    result.erase("solution");
    return result;
}

static Json::object snapshot_settings(const SolveOptions &options, const Solution &solution) {
    return {{"threads", solution.applied_threads ? Json(*solution.applied_threads) : Json()},
            {"random_seed", solution.applied_seed ? Json(*solution.applied_seed) : Json()},
            {"time_limit_seconds", options.time_limit_seconds > 0 ? Json(options.time_limit_seconds) : Json()},
            {"relative_gap", 0.0}, {"absolute_gap", 0.0}};
}

// This mode only parses requirements and replays an event timeline. It neither
// constructs a NeutralModel nor starts a solver, and works while its producer is
// SIGSTOPed. The source and candidate are never modified.
static int export_incumbent(const std::filesystem::path &original_path,
                            const std::filesystem::path &candidate_path,
                            const std::filesystem::path &output_path) {
    const auto started = Clock::now();
    auto fail = [](const std::string &message) {
        std::cerr << "Incumbent export failed: " << message << "\n";
        return 1;
    };
    std::string source_bytes, candidate_bytes, error;
    if (!read_text(original_path, source_bytes) || !read_text(candidate_path, candidate_bytes))
        return fail("cannot read original requirements or incumbent candidate");
    const auto original = Json::parse(source_bytes, error);
    if (!error.empty() || !original.is_object()) return fail("invalid original JSON: " + error);
    const auto candidate = Json::parse(candidate_bytes, error);
    if (!error.empty() || !candidate.is_object()) return fail("invalid candidate JSON: " + error);
    if (candidate["format_version"] != Json(1) || candidate["backend"] != Json("cp_sat") ||
        candidate["requirements"] != Json(snapshot_requirements(original)))
        return fail("candidate format or original requirements do not match");
    auto exact_integer = [](const Json &value, double minimum) {
        const auto number = value.number_value();
        return value.is_number() && std::isfinite(number) && std::trunc(number) == number &&
               number >= minimum && number <= 9007199254740991.0;
    };
    if (!exact_integer(candidate["objective"], -9007199254740991.0))
        return fail("candidate objective must be an exact JSON integer");
    const auto &settings = candidate["settings"];
    if (!settings.is_object() || settings["relative_gap"] != Json(0) || settings["absolute_gap"] != Json(0) ||
        !(settings["threads"].is_null() || exact_integer(settings["threads"], 1)) ||
        !(settings["random_seed"].is_null() || exact_integer(settings["random_seed"], 0)) ||
        !(settings["time_limit_seconds"].is_null() ||
          (settings["time_limit_seconds"].is_number() && std::isfinite(settings["time_limit_seconds"].number_value()) &&
           settings["time_limit_seconds"].number_value() >= 0)) ||
        candidate["solver_version"].string_value().empty())
        return fail("invalid candidate solver metadata");
    for (const auto *key : {"build", "solve"}) {
        const auto value = candidate["timing_seconds"][key];
        if (!value.is_number() || !std::isfinite(value.number_value()) || value.number_value() < 0)
            return fail("invalid candidate timing metadata");
    }
    auto effective = snapshot_requirements(original);
    if (!candidate["effective_requirements"].is_null()) {
        if (!candidate["effective_requirements"].is_object()) return fail("invalid effective requirements");
        auto supplied = candidate["effective_requirements"].object_items();
        auto before = effective, after = supplied;
        before.erase("event_start_locks");
        after.erase("event_start_locks");
        if (before != after) return fail("candidate changes original requirements");
        effective = std::move(supplied);
    }
    ProblemStatement problem, original_problem;
    EventTimeline events;
    ResourceTimeline resources;
    long long objective = 0;
    if (!ProblemStatement::from_json(original, original_problem, error) ||
        !ProblemStatement::from_json(Json(effective), problem, error) ||
        !EventTimeline::from_json(candidate["event_timeline"], events, error) ||
        !ScheduleValidator::validate(problem, events, resources, objective, error))
        return fail("candidate schedule is invalid: " + error);
    for (const auto &[id, starts] : original_problem.event_start_locks) {
        const auto found = problem.event_start_locks.find(id);
        if (found == problem.event_start_locks.end()) return fail("candidate removes required starts");
        for (int start : starts)
            if (std::find(found->second.begin(), found->second.end(), start) == found->second.end())
                return fail("candidate removes required starts");
    }
    if (static_cast<long double>(objective) != candidate["objective"].number_value())
        return fail("candidate objective differs from schedule replay");
    const auto bound = candidate["best_bound"];
    if (!bound.is_null() && (!bound.is_number() || !std::isfinite(bound.number_value()) ||
                            bound.number_value() < static_cast<double>(objective)))
        return fail("candidate bound contradicts schedule replay");
    auto result = effective;
    result["solution"] = Json::object{
        {"status", "feasible"}, {"objective", static_cast<double>(objective)},
        {"best_bound", bound}, {"backend", "cp_sat"},
        {"solver_version", candidate["solver_version"]}, {"settings", settings},
        {"timing_seconds", Json::object{{"build", candidate["timing_seconds"]["build"]},
                                      {"solve", candidate["timing_seconds"]["solve"]},
                                      {"check", rounded_seconds(seconds_since(started))}}},
        {"event_timeline", events.to_json()}, {"resource_timeline", resources.to_json()}};
    if (!incumbent_snapshot::atomic_write(output_path, pretty_dump(Json(result), 0, 2) + "\n", true))
        return fail("cannot atomically create fresh output file");
    std::cout << "Exported validated incumbent, objective " << objective << "\n";
    return 0;
}

static void print_usage(const char *prog) {
	std::cerr
		<< "Usage: " << prog << " PROBLEM_DIR|PROBLEM_JSON [options]\n"
		<< "\n"
		<< "Options:\n"
		<< "  --backend cp_sat|cbc|highs|glpk|scip     Select solver backend (default: cp_sat)\n"
		<< "  --threads N                              Override solver threads (0 = default, not supported by CBC or GLPK)\n"
		<< "  --time-limit S                           Total job budget, including uniqueness (0 = unlimited, default)\n"
		<< "  An embedded solution.event_timeline is used automatically as a starting schedule.\n"
		<< "  Omit solution to solve from scratch.\n"
		<< "  --lock FILE                              Require listed starts; save these model constraints\n"
		<< "  --uniqueness                             Check uniqueness within the remaining job budget\n"
		<< "  --uniqueness-time-limit S                 Also cap uniqueness at S seconds within the job budget\n"
		<< "  --seed N                                 CP-SAT random seed (default: 1)\n"
		<< "  --stop-file FILE                         Cooperatively stop any backend when this marker exists\n"
		<< "  --progress-file FILE                     CP-SAT progress snapshot (requires --stop-file)\n"
		<< "  --incumbent-file FILE                    Retain live CP-SAT answers (requires progress/stop files)\n"
		<< "  --export-incumbent ORIGINAL CANDIDATE OUTPUT  Validate and export a retained answer without solving\n"
		<< "  --log-search                             Enable CP-SAT search progress logging\n"
		<< "  --log-subsolver                          Enable CP-SAT subsolver statistics\n"
		<< "  --log-stdout                             Route solver logs to stdout\n"
		<< "  --log                                    Enable verbose solver logging to stdout (where supported)\n"
		<< "  -h, --help                               Show this help\n";
}

static bool parse_backend(const std::string &s, SolverBackend &out) {
	if (s == "cp_sat" || s == "CP_SAT") {
		out = SolverBackend::CP_SAT;
		return true;
	}
	if (s == "cbc" || s == "CBC") {
		out = SolverBackend::CBC;
		return true;
	}
	if (s == "highs" || s == "HIGHS") {
		out = SolverBackend::HIGHS;
		return true;
	}
	if (s == "glpk" || s == "GLPK") {
		out = SolverBackend::GLPK;
		return true;
	}
	if (s == "scip" || s == "SCIP") {
		out = SolverBackend::SCIP;
		return true;
	}
	return false;
}

int main(int argc, char** argv) {
    const auto job_started = Clock::now();
    SolverInterrupt interrupt;
    if (!interrupt.installed()) {
        std::cerr << "Status: error\nCannot install Ctrl-C handler\n";
        return 1;
    }
	std::cout<<"ORCAS -- Killer Scheduling"<<std::endl;
	if (argc < 2) {
		print_usage(argv[0]);
		return 2;
	}
    if (std::string(argv[1]) == "--export-incumbent") {
        if (argc != 5) {
            std::cerr << "Error: --export-incumbent requires ORIGINAL CANDIDATE OUTPUT\n";
            return 2;
        }
        try { return export_incumbent(argv[2], argv[3], argv[4]); }
        catch (const std::exception &error) {
            std::cerr << "Incumbent export failed: " << error.what() << "\n";
            return 1;
        }
    }

	SolveOptions opts; // defaults to CP_SAT
	std::filesystem::path input_path, lock_path, progress_path, stop_path, incumbent_path;
	bool input_set = false;
    bool uniqueness_requested = false;
    bool portfolio_progress = false, portfolio_uniqueness = false;
    int uniqueness_time_limit = 0;

	// Minimal flag parser:
	// first non-flag token is PROBLEM_DIR
	for (int i = 1; i < argc; ++i) {
		std::string a = argv[i];

		if (a == "-h" || a == "--help") {
			print_usage(argv[0]);
			return 0;
		}

        if (a == "--hint" || a.rfind("--hint=", 0) == 0) {
            std::cerr << "Error: --hint has been removed; put the starting schedule in "
                         "solution.event_timeline in the problem JSON.\n";
            return 2;
        }
        const std::string flag = a.substr(0, a.find('='));
        if (flag == "--lock" || flag == "--progress-file" || flag == "--stop-file" || flag == "--incumbent-file") {
            auto &path = flag == "--lock" ? lock_path : flag == "--progress-file" ? progress_path :
                         flag == "--stop-file" ? stop_path : incumbent_path;
            if (!path.empty()) {
                std::cerr << "Error: " << flag << " may be given only once\n";
                return 2;
            }
            if (a == flag && i + 1 >= argc) {
                std::cerr << "Error: " << flag << " requires a file\n";
                return 2;
            }
            path = a == flag ? argv[++i] : a.substr(flag.size() + 1);
            if (path.empty()) {
                std::cerr << "Error: " << flag << " requires a file\n";
                return 2;
            }
            continue;
        }

		if (a.rfind("--backend=", 0) == 0) {
			std::string v = a.substr(std::string("--backend=").size());
			if (!parse_backend(v, opts.backend)) {
				std::cerr << "Error: unknown backend: " << v << "\n";
				print_usage(argv[0]);
				return 2;
			}
			continue;
		}

		if (a == "--backend") {
			if (i + 1 >= argc) {
				std::cerr << "Error: --backend requires a value\n";
				print_usage(argv[0]);
				return 2;
			}
			std::string v = argv[++i];
			if (!parse_backend(v, opts.backend)) {
				std::cerr << "Error: unknown backend: " << v << "\n";
				print_usage(argv[0]);
				return 2;
			}
			continue;
		}

		if (a.rfind("--threads=", 0) == 0) {
			std::string v = a.substr(std::string("--threads=").size());
			try {
				opts.threads = nonnegative_integer(v);
			} catch (...) {
				std::cerr << "Error: invalid --threads value\n";
				return 2;
			}
			continue;
		}

		if (a == "--threads") {
			if (i + 1 >= argc) {
				std::cerr << "Error: --threads requires a value\n";
				return 2;
			}
			try {
				opts.threads = nonnegative_integer(argv[++i]);
			} catch (...) {
				std::cerr << "Error: invalid --threads value\n";
				return 2;
			}
			continue;
		}

		if (a.rfind("--time-limit=", 0) == 0) {
			std::string v = a.substr(std::string("--time-limit=").size());
			try {
				opts.time_limit_seconds = nonnegative_integer(v);
			} catch (...) {
				std::cerr << "Error: invalid --time-limit value\n";
				return 2;
			}
			continue;
		}

		if (a == "--time-limit") {
			if (i + 1 >= argc) {
				std::cerr << "Error: --time-limit requires a value\n";
				return 2;
			}
			try {
				opts.time_limit_seconds = nonnegative_integer(argv[++i]);
			} catch (...) {
				std::cerr << "Error: invalid --time-limit value\n";
				return 2;
			}
			continue;
		}

        if (a == "--portfolio-progress") {
            portfolio_progress = true;
            continue;
        }
        if (a == "--portfolio-uniqueness") {
            portfolio_uniqueness = true;
            continue;
        }
        if (a == "--uniqueness") {
            if (uniqueness_requested) {
                std::cerr << "Error: specify --uniqueness or --uniqueness-time-limit only once\n";
                return 2;
            }
            uniqueness_requested = true;
            continue;
        }
        if (a == "--uniqueness-time-limit" || a.rfind("--uniqueness-time-limit=", 0) == 0) {
            const std::string flag = "--uniqueness-time-limit";
            if (uniqueness_requested) {
                std::cerr << "Error: specify --uniqueness or --uniqueness-time-limit only once\n";
                return 2;
            }
            if (a == flag && i + 1 >= argc) {
                std::cerr << "Error: " << flag << " requires a positive integer number of seconds\n";
                return 2;
            }
            try {
                uniqueness_time_limit = nonnegative_integer(a == flag ? argv[++i] : a.substr(flag.size() + 1));
                if (uniqueness_time_limit == 0) throw std::invalid_argument("zero budget");
            } catch (...) {
                std::cerr << "Error: " << flag << " requires a positive integer number of seconds\n";
                return 2;
            }
            uniqueness_requested = true;
            continue;
        }

		if (a == "--seed" || a.rfind("--seed=", 0) == 0) {
			if (a == "--seed" && i + 1 >= argc) {
				std::cerr << "Error: --seed requires a value\n";
				return 2;
			}
			try {
				opts.random_seed = nonnegative_integer(a == "--seed" ? argv[++i] : a.substr(7));
			} catch (...) {
				std::cerr << "Error: invalid --seed value\n";
				return 2;
			}
			continue;
		}

		if (a == "--log-search") {
			opts.log_search_progress = true;
			continue;
		}
		if (a == "--log-subsolver") {
			opts.log_subsolver_statistics = true;
			continue;
		}
		if (a == "--log-stdout") {
			opts.log_to_stdout = true;
			continue;
		}
		if (a == "--log") {
			// Best-effort "max verbose" logging: CP-SAT gets full logs,
			// MPSolver backends will honor log_to_stdout via EnableOutput().
			opts.log_to_stdout = true;
			opts.log_search_progress = true;
			opts.log_subsolver_statistics = true;
			continue;
		}

		// Non-flag: treat as PROBLEM_DIR (first one wins)
		if (!a.empty() && a[0] != '-') {
			if (!input_set) {
				input_path = std::filesystem::path(a);
				input_set = true;
				continue;
			} else {
				std::cerr << "Error: unexpected extra argument: " << a << "\n";
				print_usage(argv[0]);
				return 2;
			}
		}

		std::cerr << "Error: unknown option: " << a << "\n";
		print_usage(argv[0]);
		return 2;
	}

    if (!progress_path.empty() && (stop_path.empty() || opts.backend != SolverBackend::CP_SAT)) {
        std::cerr << "Error: --progress-file requires --stop-file and CP-SAT\n";
        return 2;
    }
    if (!incumbent_path.empty() && progress_path.empty()) {
        std::cerr << "Error: --incumbent-file requires --progress-file and --stop-file\n";
        return 2;
    }

	// Only search/subsolver logs are CP-SAT-specific; other backends may still honor log_to_stdout.
	if (opts.backend != SolverBackend::CP_SAT) {
		if (opts.log_search_progress || opts.log_subsolver_statistics) {
			std::cerr
				<< "Note: --log-search/--log-subsolver are CP-SAT-only; "
				<< "other backends may ignore them.\n";
		}
	}

	if (!input_set) {
		print_usage(argv[0]);
		return 2;
	}

	if (!std::filesystem::exists(input_path)) {
		std::cerr << "Error: path does not exist: " << input_path << "\n";
		return 2;
	}
	std::filesystem::path problem_dir;
	std::filesystem::path problem_statement_path;

	if (std::filesystem::is_directory(input_path)) {
		problem_dir = input_path;
		problem_statement_path = problem_dir / "problem_statement.json";
	} else if (std::filesystem::is_regular_file(input_path)) {
		problem_statement_path = input_path;
		problem_dir = input_path.parent_path();
	} else {
		std::cerr << "Error: path is not a directory or regular file: " << input_path << "\n";
		return 2;
	}
	std::string err, original;
	std::error_code path_error;
	problem_statement_path = std::filesystem::canonical(problem_statement_path, path_error);
	if (path_error || !read_text(problem_statement_path, original)) {
		std::cerr << "Status: error\nCannot read problem statement\n";
		return 1;
	}
    std::set<std::filesystem::path> channel_paths{problem_statement_path};
    for (const auto &path : {progress_path, stop_path, incumbent_path}) {
        if (path.empty()) continue;
        if (!channel_paths.insert(std::filesystem::weakly_canonical(path)).second) {
            std::cerr << "Error: problem, progress, stop and incumbent paths must be distinct\n";
            return 2;
        }
    }
    SolverJobControl job(opts.time_limit_seconds, job_started, stop_path, interrupt.flag());
    opts.stop_token = job.stop_token();
	const Json root = Json::parse(original, err);
	ProblemStatement init;
	if (!err.empty() || !ProblemStatement::from_json(root, init, err)) {
		std::cerr << "Status: invalid_model\n" << err << "\n";
		return 1;
	}
    auto load_guidance = [&](const std::filesystem::path &path,
                             schedule_guidance::Guidance &guidance) {
        std::string contents;
        if (!read_text(path, contents)) {
            err = "Cannot read schedule guidance: " + path.string();
            return false;
        }
        const auto data = Json::parse(contents, err);
        return err.empty() && schedule_guidance::parse(data, guidance, err);
    };
    if (!lock_path.empty()) {
        schedule_guidance::Guidance locks;
        if (!load_guidance(lock_path, locks) || !schedule_guidance::merge_locks(locks, init, err)) {
            std::cerr << "Status: invalid_model\nInvalid locks: " << err << "\nNo solution saved.\n";
            return 1;
        }
    }
	const auto build_start = Clock::now();
	ProblemStatement expanded;
	if (!init.make_batch_expansions(expanded, err)) {
		std::cerr << "Status: invalid_model\n" << err << "\n";
		return 1;
	}
	NeutralModel model = ModelBuilder::build_formulation_A(expanded, err);
	if (!err.empty()) {
		std::cerr << "Status: invalid_model\n" << err << "\n";
		return 1;
	}
    std::optional<SearchProgress> progress;
    if (!progress_path.empty()) {
        try {
            progress.emplace(progress_path, stop_path, model.maximize);
        } catch (const std::exception &failure) {
            std::cerr << "Status: error\n" << failure.what() << "\n";
            return 1;
        }
        opts.on_incumbent = [&](double value) { progress->incumbent(value); };
        opts.on_best_bound = [&](double value) { progress->bound(value); };
        if (portfolio_progress && model.maximize) opts.on_exact_upper = [&](int64_t value) { progress->exact_upper(value); };
    }
    std::optional<ScheduleCandidate> saved_candidate;
    if (root.object_items().count("solution")) {
        const auto &saved = root["solution"];
        const auto &timeline = saved["event_timeline"];
        schedule_guidance::Guidance hints;
        std::vector<std::pair<int, std::int64_t>> values;
        size_t ignored = 0;
        std::string hint_error;
        bool compatible = false;
        EventTimeline saved_events;
        if (!saved.object_items().count("event_timeline")) {
            hint_error = "no event_timeline";
        } else if (EventTimeline::from_json(timeline, saved_events, hint_error) &&
                   schedule_guidance::parse(timeline, hints, hint_error)) {
            compatible = schedule_guidance::make_hints(hints, model, values, ignored, hint_error);
        }
        if (!compatible) {
            std::cout << "Embedded solution ignored: " << hint_error << "\n";
        } else {
            // Mandatory starts take precedence over conflicting soft guidance.
            std::unordered_set<int> locked_indices;
            for (size_t e = 0; e < model.maps.evt_ids.size(); ++e) {
                const auto found = init.event_start_locks.find(model.maps.evt_ids[e]);
                if (found == init.event_start_locks.end()) continue;
                for (int t : found->second) locked_indices.insert(model.maps.x_vars[e][t].idx);
            }
            size_t overridden = 0;
            for (const auto &[index, value] : values) {
                if (value == 0 && locked_indices.count(index)) ++overridden;
                else model.solution_hint.push_back({VarId{index}, value});
            }
            std::cout << "Hints: " << model.solution_hint.size() << " decisions";
            if (ignored) std::cout << ", " << ignored << " impossible starts ignored";
            if (overridden) std::cout << ", " << overridden << " superseded by locks";
            std::cout << "\n";

            ScheduleCandidate candidate;
            candidate.events = std::move(saved_events);
            ResourceTimeline resources;
            if (ScheduleValidator::validate(init, candidate.events, resources, candidate.objective, hint_error)) {
                std::cout << "Embedded solution: validated candidate, objective " << candidate.objective << "\n";
                saved_candidate = std::move(candidate);
            } else {
                std::cout << "Embedded solution: schedule is not feasible; using starts as guidance ("
                          << hint_error << ")\n";
            }
        }
    }
	const double build_seconds = seconds_since(build_start);

	auto backend_to_string = [](SolverBackend b) {
		switch (b) {
			case SolverBackend::CP_SAT: return "cp_sat";
			case SolverBackend::CBC: return "cbc";
			case SolverBackend::HIGHS: return "highs";
			case SolverBackend::GLPK: return "glpk";
			case SolverBackend::SCIP: return "scip";
		}
		return "unknown";
	};

	std::cout << "Backend:\t" << backend_to_string(opts.backend) << "\n";

	const std::size_t n = model.var_domain.size();
	std::vector<char> used(n, 0);

	for (const auto &c : model.constraints)
		for (const auto &t : c.terms)
			if (t.v.idx >= 0 && (std::size_t)t.v.idx < n)
				used[t.v.idx] = 1;

	for (const auto &t : model.objective)
		if (t.v.idx >= 0 && (std::size_t)t.v.idx < n)
			used[t.v.idx] = 1;

	std::size_t bin_used = 0, int_used = 0;
	for (std::size_t i = 0; i < n; ++i) {
		if (!used[i]) continue;
		if (model.var_domain[i] == Domain::Binary) {
			++bin_used;
		} else {
			++int_used;
		}
	}

	std::cout << "Used vars:\t" << (bin_used + int_used) << " (binary=" << bin_used << ", int="	<< int_used << ")\n";
	std::cout << "Constraints:\t" << model.constraints.size() << "\n";

	Solution sol;
	auto backend = make_solver(opts.backend);
	if (!backend) {
		std::cerr << "Status: error\nUnsupported backend\n";
		return 1;
	}
    // A supervisor has already proved the score on the same model. Replay the
    // witness here and solve only the existing fixed-score exclusion question.
    if (portfolio_uniqueness) {
        if (!saved_candidate || opts.backend != SolverBackend::CP_SAT ||
            root["solution"]["objective"] != Json(static_cast<double>(saved_candidate->objective))) {
            std::cerr << "Status: error\nInvalid portfolio uniqueness witness\n";
            return 1;
        }
        std::set<int> selected;
        for (const auto &[var, value] : model.solution_hint)
            if (value == 1) selected.insert(var.idx);
        Solution witness;
        witness.status = SolveStatus::Feasible;
        // This private check answers only the fixed-score question. Only the
        // supervisor holds the independent proof that this score is optimal.
        const auto report = report_uniqueness(init, model, witness, saved_candidate->objective,
            saved_candidate->events, opts, 0, *backend, &job, &selected);
        const Json evidence = Json::object{{"objective", static_cast<double>(saved_candidate->objective)},
                                           {"uniqueness", report}};
        if (incumbent_snapshot::atomic_write("uniqueness.json", evidence.dump() + "\n", true)) return 0;
        std::cerr << "Status: error\nCould not publish the portfolio uniqueness evidence\n";
        return 1;
    }

	const auto solve_start = Clock::now();
    struct LiveCandidate {
        Solution solution;
        std::optional<EventTimeline> events;
        double solve_seconds = 0;
        double captured_at = 0;
    };
    std::optional<incumbent_snapshot::Publisher<LiveCandidate>> incumbents;
    if (!incumbent_path.empty()) {
        auto render = [&](LiveCandidate &candidate, std::string &error) -> Json {
            EventTimeline events;
            ResourceTimeline resources;
            long long objective = 0;
            if (candidate.events) {
                events = std::move(*candidate.events);
                if (!ScheduleValidator::validate(init, events, resources, objective, error)) return {};
                if (static_cast<long double>(objective) != candidate.solution.objective_value) {
                    error = "saved candidate score differs from replay";
                    return {};
                }
            } else if (!validate_solution(init, model, candidate.solution, events, resources, objective, error)) {
                return {};
            }
            candidate.solution.status = SolveStatus::Feasible;
            if (!finalize_solution_bound(candidate.solution, objective, model.maximize,
                                         progress->best_bound(), error)) return {};
            auto requirements = snapshot_requirements(root);
            // Retain any explicit --lock constraints in the exported model too.
            auto effective = requirements;
            if (!lock_path.empty()) effective["event_start_locks"] = init.to_json()["event_start_locks"];
            return Json::object{
                {"format_version", 1}, {"requirements", requirements}, {"effective_requirements", effective},
                {"event_timeline", events.to_json()}, {"objective", static_cast<double>(objective)},
                {"best_bound", candidate.solution.best_bound ? Json(*candidate.solution.best_bound) : Json()},
                {"backend", "cp_sat"}, {"solver_version", candidate.solution.solver_version},
                {"settings", snapshot_settings(opts, candidate.solution)},
                {"timing_seconds", Json::object{{"build", rounded_seconds(build_seconds)},
                                              {"solve", rounded_seconds(candidate.solve_seconds)}}},
                {"captured_at", candidate.captured_at}};
        };
        try {
            incumbents.emplace(incumbent_path, model.maximize, render,
                               [&](double value) { progress->incumbent(value); });
        } catch (const std::exception &failure) {
            std::cerr << "Status: error\n" << failure.what() << "\n";
            return 1;
        }
        // Only the disk publisher may expose a score when answer capture is on.
        opts.on_incumbent = {};
        opts.on_solution = [&](Solution candidate) {
            const double score = candidate.objective_value;
            incumbents->submit(score, LiveCandidate{std::move(candidate), {}, seconds_since(solve_start),
                std::chrono::duration<double>(std::chrono::system_clock::now().time_since_epoch()).count()});
        };
        if (saved_candidate) {
            Solution metadata;
            metadata.status = SolveStatus::Feasible;
            metadata.objective_value = static_cast<double>(saved_candidate->objective);
            metadata.solver_version = cp_sat_solver_version();
            if (opts.threads > 0) metadata.applied_threads = opts.threads;
            metadata.applied_seed = opts.random_seed.value_or(1);
            incumbents->submit(metadata.objective_value, LiveCandidate{std::move(metadata), saved_candidate->events,
                0, std::chrono::duration<double>(std::chrono::system_clock::now().time_since_epoch()).count()});
            // Make even a zero-score seed retrievable before expensive presolve.
            incumbents->flush();
        }
    }
    bool used_saved_candidate = false;
    SolveOptions primary_options = opts;
    if (const auto remaining = job.remaining_seconds()) primary_options.time_limit_seconds = *remaining;
	const bool solved = solve_with_guidance(init, model, primary_options, *backend, sol, err,
                                           saved_candidate ? &*saved_candidate : nullptr,
                                           &used_saved_candidate);
	const double solve_seconds = seconds_since(solve_start);
    if (incumbents) incumbents->flush();
	if (!solved || !sol.has_solution()) {
		std::cerr << "Status: " << solve_status_name(sol.status) << "\n";
		if (!err.empty()) std::cerr << err << "\n";
		std::cerr << "No solution saved; input retained.\n";
		return 1;
	}

	const auto check_start = Clock::now();
    long long schedule_objective = 0;
    EventTimeline et;
    ResourceTimeline rt;
    bool checked = false;
    if (used_saved_candidate) {
        et = saved_candidate->events;
        checked = ScheduleValidator::validate(init, et, rt, schedule_objective, err);
        if (checked && schedule_objective != saved_candidate->objective) {
            err = "retained schedule utility changed during validation";
            checked = false;
        }
    } else {
        checked = validate_solution(init, model, sol, et, rt, schedule_objective, err);
    }
    if (!checked) {
        std::cerr << "Status: error\n" << err << "\nNo solution saved.\n";
        return 1;
    }
	// json11 stores numbers as doubles; do not silently round an integer objective.
	constexpr long long max_exact_json_integer = 9007199254740991LL;
	if (schedule_objective > max_exact_json_integer || schedule_objective < -max_exact_json_integer) {
		std::cerr << "Status: error\nObjective exceeds exact JSON integer range; no solution saved.\n";
		return 1;
	}
    if (!finalize_solution_bound(sol, schedule_objective, model.maximize,
                                 progress ? progress->best_bound() : std::nullopt, err)) {
        std::cerr << "Status: error\n" << err << "\nNo solution saved.\n";
        return 1;
    }
    if (progress) {
        if (incumbents) {
            incumbents->submit(static_cast<double>(schedule_objective), LiveCandidate{sol, et, solve_seconds,
                std::chrono::duration<double>(std::chrono::system_clock::now().time_since_epoch()).count()});
            incumbents->flush();
        } else progress->incumbent(static_cast<double>(schedule_objective));
        if (sol.best_bound) progress->bound(*sol.best_bound);
    }
	const double check_seconds = seconds_since(check_start);
	auto optional_int = [](const std::optional<int> &value) -> Json {
		return value ? Json(*value) : Json(nullptr);
	};
	Json::object settings{
		{"threads", optional_int(sol.applied_threads)},
		{"random_seed", optional_int(sol.applied_seed)},
		{"time_limit_seconds", opts.time_limit_seconds > 0 ? Json(opts.time_limit_seconds) : Json(nullptr)},
		{"relative_gap", 0.0}
	};
	// CP-SAT also has an absolute-gap stop. HiGHS' native API exposes one too.
	if (opts.backend == SolverBackend::CP_SAT || opts.backend == SolverBackend::HIGHS)
		settings["absolute_gap"] = 0.0;
	Json::object root_obj = root.object_items();
    if (!lock_path.empty() && !init.event_start_locks.empty()) {
        root_obj["event_start_locks"] = init.to_json()["event_start_locks"];
    }
	root_obj["solution"] = Json::object{
		{"status", solve_status_name(sol.status)},
		{"objective", static_cast<double>(schedule_objective)},
		{"best_bound", sol.best_bound ? Json(*sol.best_bound) : Json(nullptr)},
		{"backend", backend_to_string(opts.backend)},
		{"solver_version", sol.solver_version},
		{"settings", settings},
		{"timing_seconds", Json::object{
			{"build", rounded_seconds(build_seconds)},
			{"solve", rounded_seconds(solve_seconds)},
			{"check", rounded_seconds(check_seconds)}}},
		{"event_timeline", et.to_json()},
		{"resource_timeline", rt.to_json()}
	};
	const std::string primary_result = pretty_dump(Json(root_obj), 0, 2) + "\n";
	if (!save_result(problem_statement_path, original, primary_result, err)) {
		std::cerr << "Status: error\n" << err << "\n";
		return 1;
	}

	std::cout << "Status:\t\t" << solve_status_name(sol.status) << "\n"
		<< "Objective:\t" << schedule_objective << "\n";
	if (sol.best_bound) std::cout << "Best bound:\t" << *sol.best_bound << "\n";
	std::cout << std::fixed << std::setprecision(6)
		<< "Build seconds:\t" << build_seconds << "\n"
		<< "Solve seconds:\t" << solve_seconds << "\n"
		<< "Check seconds:\t" << check_seconds << "\n"
		<< "=== Validated event starts ===\n";
	for (size_t t = 0; t < et.starts.size(); ++t)
		for (int id : et.starts[t])
			std::cout << "  t=" << t << ": start event " << id << "\n";
	std::cout << "\nUpdated: " << problem_statement_path << " with validated solution\n";
    if (uniqueness_requested) {
        const auto analysis_started = Clock::now();
        Json::object analysis;
        try {
            analysis = report_uniqueness(init, model, sol, schedule_objective, et, opts,
                                         uniqueness_time_limit, *backend, &job);
        } catch (const std::exception &exception) {
            const double elapsed = seconds_since(analysis_started);
            analysis = {{"status", "error"}, {"elapsed_seconds", rounded_seconds(elapsed)}};
            std::cout << "Uniqueness: error\nUniqueness seconds: " << elapsed << "\n";
            std::cerr << "Uniqueness analysis error: " << exception.what() << "\n";
        }
        auto saved_solution = root_obj.at("solution").object_items();
        saved_solution["uniqueness"] = std::move(analysis);
        root_obj["solution"] = std::move(saved_solution);
        err.clear();
        if (!save_result(problem_statement_path, primary_result,
                         pretty_dump(Json(root_obj), 0, 2) + "\n", err)) {
            std::cerr << "Error: uniqueness report was not saved: " << err << "\n"
                      << "The primary result was saved before uniqueness analysis.\n";
            return 1;
        }
        std::cout << "Updated: " << problem_statement_path << " with uniqueness report\n";
    }
	return 0;
}
