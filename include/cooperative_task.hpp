#ifndef COOPERATIVE_TASK_HPP
#define COOPERATIVE_TASK_HPP

// Private transport between the coordinator and the existing native adapters.
// Included by main.cpp after its ordinary parsing and validation helpers.
namespace cooperative_task {

constexpr long long max_integer = 9007199254740991LL;

static long long integer(const Json &value, const std::string &name) {
    const double number = value.number_value();
    if (!value.is_number() || !std::isfinite(number) || std::trunc(number) != number ||
        number < -static_cast<double>(max_integer) || number > static_cast<double>(max_integer))
        throw std::runtime_error(name + " must be an exact JSON integer");
    return static_cast<long long>(number);
}

static Json load_json(const std::filesystem::path &path) {
    std::string bytes, error;
    if (!read_text(path, bytes)) throw std::runtime_error("Cannot read " + path.string());
    const Json root = Json::parse(bytes, error);
    if (!error.empty() || !root.is_object())
        throw std::runtime_error("Invalid JSON object in " + path.string() + ": " + error);
    return root;
}

static void write(const std::filesystem::path &path, const Json &value) {
    if (!incumbent_snapshot::atomic_write(path, pretty_dump(value, 0, 2) + "\n", false))
        throw std::runtime_error("Cannot atomically write " + path.string());
}

static NeutralModel build(const Json &root, ProblemStatement &problem) {
    std::string error;
    ProblemStatement expanded;
    if (!ProblemStatement::from_json(root, problem, error) ||
        !problem.make_batch_expansions(expanded, error))
        throw std::runtime_error(error);
    auto model = ModelBuilder::build_formulation_A(expanded, error);
    if (!error.empty()) throw std::runtime_error(error);
    if (!model.maximize) throw std::runtime_error("Cooperative tasks require a maximization model");
    model.solution_hint.clear();
    return model;
}

static Json domain_bound(const NeutralModel &model) {
    __int128_t upper = 0;
    for (const auto &term : model.objective) {
        const auto [lower, higher] = model.var_bounds.at(term.v.idx);
        upper += static_cast<__int128_t>(term.coef) * (term.coef >= 0 ? higher : lower);
    }
    if (upper < -max_integer || upper > max_integer) return Json();
    return Json(static_cast<double>(static_cast<long long>(upper)));
}

static int plan(const std::filesystem::path &input, const std::filesystem::path &output) {
    try {
        if (std::filesystem::weakly_canonical(input) == std::filesystem::weakly_canonical(output))
            throw std::runtime_error("Input and plan paths must differ");
        const auto root = load_json(input);
        ProblemStatement problem;
        const auto model = build(root, problem);
        Json::array variables, split_variables;
        for (size_t i = 0; i < model.var_bounds.size(); ++i) {
            const auto [lower, upper] = model.var_bounds[i];
            if (lower < -max_integer || upper > max_integer)
                throw std::runtime_error("Variable domain exceeds exact JSON integer range");
            variables.push_back(Json::array{Json(static_cast<double>(i)),
                Json(static_cast<double>(lower)), Json(static_cast<double>(upper))});
        }
        std::set<int> seen;
        for (const auto &event : model.maps.x_vars)
            for (const auto variable : event) {
                if (variable.idx < 0 || !seen.insert(variable.idx).second) continue;
                const auto [lower, upper] = model.var_bounds.at(variable.idx);
                if (model.var_domain.at(variable.idx) == Domain::Binary && lower < upper)
                    split_variables.push_back(variable.idx);
            }
        Json incumbent;
        Json::array incumbent_start_values;
        std::string seed_message;
        if (root.object_items().count("solution")) {
            EventTimeline events;
            ResourceTimeline resources;
            long long objective = 0;
            std::string error;
            const auto &saved = root["solution"];
            if (!saved.is_object() || !EventTimeline::from_json(saved["event_timeline"], events, error) ||
                !ScheduleValidator::validate(problem, events, resources, objective, error)) {
                seed_message = "Embedded schedule is not a feasible incumbent";
                if (!error.empty()) seed_message += ": " + error;
            } else if (objective < -max_integer || objective > max_integer) {
                seed_message = "Embedded schedule objective exceeds exact JSON integer range";
            } else {
                auto solution = saved.object_items();
                solution["status"] = "feasible";
                solution["objective"] = static_cast<double>(objective);
                solution["best_bound"] = Json();
                solution["event_timeline"] = events.to_json();
                solution["resource_timeline"] = resources.to_json();
                solution.erase("uniqueness");
                auto result = root.object_items();
                result["solution"] = solution;
                incumbent = Json::object{{"version", 1}, {"task_id", "seed"}, {"status", "feasible"},
                    {"objective", static_cast<double>(objective)}, {"upper_bound", Json()},
                    {"values", Json()}, {"problem_json", Json(result).dump()}, {"message", ""}};
                schedule_guidance::Guidance guidance;
                std::vector<std::pair<int, std::int64_t>> mapped;
                size_t ignored = 0;
                if (!schedule_guidance::parse(events.to_json(), guidance, error) ||
                    !schedule_guidance::make_hints(guidance, model, mapped, ignored, error) || ignored)
                    throw std::runtime_error("Cannot map validated incumbent starts: " + error);
                for (const auto &[index, value] : mapped)
                    incumbent_start_values.push_back(Json::array{Json(index), Json(static_cast<double>(value))});
            }
        }
        write(output, Json::object{{"version", 1}, {"maximize", true}, {"variables", variables},
            {"split_variables", split_variables}, {"upper_bound", domain_bound(model)},
            {"incumbent", incumbent}, {"incumbent_start_values", incumbent_start_values},
            {"seed_message", seed_message}});
        return 0;
    } catch (const std::exception &error) {
        std::cerr << "Cooperative plan: " << error.what() << "\n";
        return 1;
    }
}

static int check(const std::filesystem::path &input, const std::filesystem::path &candidate_path,
                 const std::filesystem::path &output) {
    Json::object envelope{{"version", 1}, {"task_id", "check"}, {"status", "error"},
        {"objective", Json()}, {"upper_bound", Json()}, {"values", Json()},
        {"problem_json", Json()}, {"message", ""}};
    try {
        const auto destination = std::filesystem::weakly_canonical(output);
        if (destination == std::filesystem::weakly_canonical(input) ||
            destination == std::filesystem::weakly_canonical(candidate_path))
            throw std::runtime_error("Input, candidate and output paths must differ");
        const auto root = load_json(input);
        const auto candidate = load_json(candidate_path);
        if (snapshot_requirements(root) != snapshot_requirements(candidate))
            throw std::runtime_error("Candidate requirements differ from the original problem");
        const auto &saved = candidate["solution"];
        if (!saved.is_object()) throw std::runtime_error("Candidate has no saved solution");
        ProblemStatement problem;
        EventTimeline events;
        ResourceTimeline resources;
        long long objective = 0;
        std::string error;
        if (!ProblemStatement::from_json(root, problem, error) ||
            !EventTimeline::from_json(saved["event_timeline"], events, error) ||
            !ScheduleValidator::validate(problem, events, resources, objective, error))
            throw std::runtime_error("Invalid candidate schedule: " + error);
        if (integer(saved["objective"], "Candidate objective") != objective)
            throw std::runtime_error("Candidate objective differs from schedule replay");
        auto solution = saved.object_items();
        solution["status"] = "feasible";
        solution["best_bound"] = Json();
        solution["resource_timeline"] = resources.to_json();
        solution.erase("uniqueness");
        auto result = root.object_items();
        result["solution"] = solution;
        envelope["status"] = "feasible";
        envelope["objective"] = static_cast<double>(objective);
        envelope["problem_json"] = Json(result).dump();
        write(output, envelope);
        return 0;
    } catch (const std::exception &error) {
        envelope["message"] = error.what();
        try {
            if (std::filesystem::weakly_canonical(output) != std::filesystem::weakly_canonical(input) &&
                std::filesystem::weakly_canonical(output) != std::filesystem::weakly_canonical(candidate_path))
                write(output, envelope);
        } catch (const std::exception &) {}
        std::cerr << "Cooperative check: " << error.what() << "\n";
        return 1;
    }
}

static int task(const std::filesystem::path &input, const std::filesystem::path &task_path,
                const std::filesystem::path &output, SolverInterrupt &interrupt) {
    const auto started = Clock::now();
    Json::object envelope{{"version", 1}, {"task_id", ""}, {"status", "error"},
        {"objective", Json()}, {"upper_bound", Json()}, {"values", Json()},
        {"problem_json", Json()}, {"message", ""}};
    try {
        const auto output_path = std::filesystem::weakly_canonical(output);
        if (output_path == std::filesystem::weakly_canonical(input) ||
            output_path == std::filesystem::weakly_canonical(task_path))
            throw std::runtime_error("Input, task and output paths must differ");
        const Json request = load_json(task_path);
        if (request["task_id"].is_string()) envelope["task_id"] = request["task_id"];
        const std::set<std::string> fields{"version", "task_id", "bounds", "cutoff", "settings", "hint_values", "stop_file"};
        for (const auto &[key, ignored] : request.object_items()) {
            (void)ignored;
            if (!fields.count(key)) throw std::runtime_error("Unknown task field: " + key);
        }
        if (request["version"] != Json(1) || request["task_id"].string_value().empty() ||
            !request["bounds"].is_array() || !request["settings"].is_object())
            throw std::runtime_error("Invalid cooperative task header");
        const Json root = load_json(input);
        ProblemStatement problem;
        NeutralModel model = build(root, problem);
        std::set<int> changed;
        for (const auto &row : request["bounds"].array_items()) {
            if (!row.is_array() || row.array_items().size() != 3)
                throw std::runtime_error("Task bounds must be [index, lower, upper]");
            const auto index = integer(row[0], "Variable index");
            const auto lower = integer(row[1], "Lower bound");
            const auto upper = integer(row[2], "Upper bound");
            if (index < 0 || static_cast<size_t>(index) >= model.var_bounds.size() ||
                !changed.insert(static_cast<int>(index)).second)
                throw std::runtime_error("Invalid or repeated task variable index");
            auto &bounds = model.var_bounds.at(static_cast<size_t>(index));
            if (lower < bounds.first || upper > bounds.second || lower > upper)
                throw std::runtime_error("Task bounds must tighten the original variable domain");
            bounds = {lower, upper};
        }
        if (!request["cutoff"].is_null()) {
            const auto cutoff = integer(request["cutoff"], "Cutoff");
            const __int128_t next = static_cast<__int128_t>(cutoff) + 1;
            if (next > std::numeric_limits<long long>::max())
                throw std::runtime_error("Cutoff exceeds the supported integer range");
            model.constraints.push_back({model.objective, static_cast<long long>(next), '>'});
        }
        SolveOptions options;
        const auto &settings = request["settings"];
        const std::set<std::string> setting_fields{"backend", "threads", "seed", "time_limit"};
        for (const auto &[key, ignored] : settings.object_items()) {
            (void)ignored;
            if (!setting_fields.count(key)) throw std::runtime_error("Unknown task setting: " + key);
        }
        const std::string backend = settings["backend"].is_null() ? "cp_sat" : settings["backend"].string_value();
        if (!parse_backend(backend, options.backend)) throw std::runtime_error("Invalid task backend");
        for (const auto *key : {"threads", "seed"}) {
            if (settings[key].is_null()) continue;
            const auto number = integer(settings[key], key);
            if (number < 0 || number > std::numeric_limits<int>::max())
                throw std::runtime_error(std::string(key) + " is outside the supported range");
            if (std::string(key) == "threads") options.threads = static_cast<int>(number);
            else options.random_seed = static_cast<int>(number);
        }
        if (options.random_seed && options.backend != SolverBackend::CP_SAT)
            throw std::runtime_error("Explicit seeds are supported only by CP-SAT");
        if (options.threads > 0 && (options.backend == SolverBackend::CBC || options.backend == SolverBackend::GLPK))
            throw std::runtime_error("This backend does not support explicit thread counts");
        if (!settings["time_limit"].is_null()) {
            const auto limit = settings["time_limit"];
            if (!limit.is_number() || !std::isfinite(limit.number_value()) || limit.number_value() < 0)
                throw std::runtime_error("Task time limit must be finite and nonnegative");
            options.time_limit_seconds = limit.number_value();
        }
        if (!request["hint_values"].is_null()) {
            const auto &hint = request["hint_values"];
            if (!hint.is_array() || hint.array_items().size() != model.var_bounds.size())
                throw std::runtime_error("Hint must contain one integer per model variable");
            for (size_t i = 0; i < model.var_bounds.size(); ++i) {
                const auto value = integer(hint[i], "Hint value");
                const auto [lower, upper] = model.var_bounds[i];
                // A global incumbent can lie outside this task's partition.
                // Keep its compatible values as guidance, never as constraints.
                if (value >= lower && value <= upper && backend_supports_solution_hint(options.backend))
                    model.solution_hint.emplace_back(VarId{static_cast<int>(i)}, value);
            }
        }
        std::filesystem::path stop_file;
        if (!request["stop_file"].is_null()) {
            if (!request["stop_file"].is_string() || request["stop_file"].string_value().empty())
                throw std::runtime_error("Stop file must be a nonempty path");
            stop_file = request["stop_file"].string_value();
        }
        SolverJobControl control(options.time_limit_seconds, started, stop_file, interrupt.flag());
        options.stop_token = control.stop_token();
        if (const auto remaining = control.remaining_seconds()) options.time_limit_seconds = *remaining;
        const auto bound = domain_bound(model);
        std::optional<double> upper = bound.is_number() ? std::optional<double>(bound.number_value()) : std::nullopt;
        std::mutex bound_mutex;
        options.on_best_bound = [&](double value) {
            if (!std::isfinite(value)) return;
            std::lock_guard lock(bound_mutex);
            if (!upper || value < *upper) upper = value;
        };
        Solution solution;
        std::string error;
        const double build_seconds = seconds_since(started);
        const auto solving = Clock::now();
        bool solved = true;
        if (!control.stop_requested()) {
            auto solver = make_solver(options.backend);
            if (!solver) throw std::runtime_error("Cannot create task solver");
            solved = solver->Solve(model, options, solution, error);
        } else error = "Stopped before search started";
        const double solve_seconds = seconds_since(solving);
        const auto checking = Clock::now();
        if (!solved || solution.status == SolveStatus::InvalidModel || solution.status == SolveStatus::Error ||
            solution.status == SolveStatus::Unbounded)
            throw std::runtime_error(error.empty() ? "Task solver failed" : error);
        envelope["status"] = solve_status_name(solution.status);
        if (solution.best_bound && std::isfinite(*solution.best_bound) &&
            (!upper || *solution.best_bound < *upper)) upper = *solution.best_bound;
        if (solution.has_solution()) {
            EventTimeline events;
            ResourceTimeline resources;
            long long objective = 0;
            if (!validate_solution(problem, model, solution, events, resources, objective, error))
                throw std::runtime_error(error);
            if (objective < -max_integer || objective > max_integer)
                throw std::runtime_error("Task objective exceeds exact JSON integer range");
            if (!finalize_solution_bound(solution, objective, true, upper, error))
                throw std::runtime_error(error);
            upper = solution.best_bound;
            envelope["objective"] = static_cast<double>(objective);
            Json::array values;
            for (const auto value : solution.var_values) {
                if (value < -max_integer || value > max_integer)
                    throw std::runtime_error("Task assignment exceeds exact JSON integer range");
                values.push_back(static_cast<double>(value));
            }
            envelope["values"] = values;
            auto public_result = root.object_items();
            public_result["solution"] = Json::object{{"status", "feasible"},
                {"objective", static_cast<double>(objective)}, {"best_bound", Json()},
                {"backend", backend}, {"solver_version", solution.solver_version},
                {"settings", snapshot_settings(options, solution)},
                {"timing_seconds", Json::object{{"build", rounded_seconds(build_seconds)},
                    {"solve", rounded_seconds(solve_seconds)}, {"check", rounded_seconds(seconds_since(checking))}}},
                {"event_timeline", events.to_json()}, {"resource_timeline", resources.to_json()}};
            envelope["problem_json"] = Json(public_result).dump();
        }
        envelope["upper_bound"] = upper ? Json(*upper) : Json();
        envelope["message"] = error;
        write(output, envelope);
        return 0;
    } catch (const std::exception &error) {
        envelope["status"] = "error";
        envelope["objective"] = Json();
        envelope["upper_bound"] = Json();
        envelope["values"] = Json();
        envelope["problem_json"] = Json();
        envelope["message"] = error.what();
        try {
            if (std::filesystem::weakly_canonical(output) != std::filesystem::weakly_canonical(input) &&
                std::filesystem::weakly_canonical(output) != std::filesystem::weakly_canonical(task_path))
                write(output, envelope);
        } catch (const std::exception &) {}
        std::cerr << "Cooperative task: " << error.what() << "\n";
        return 1;
    }
}

} // namespace cooperative_task
#endif
