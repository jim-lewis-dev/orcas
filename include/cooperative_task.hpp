#ifndef COOPERATIVE_TASK_HPP
#define COOPERATIVE_TASK_HPP

#include "cooperative_trail.hpp"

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
    if (!incumbent_snapshot::atomic_write(path, value.dump() + "\n", false))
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

constexpr std::size_t max_shared_facts = 256;

static bool valid_id(const Json &id) {
    const auto &text = id.string_value();
    return id.is_string() && !text.empty() && text.size() <= 128 &&
           std::all_of(text.begin(), text.end(), [](unsigned char ch) { return ch >= 33 && ch <= 126; });
}

static Json encode_facts(const SharedSearchFacts &facts) {
    Json::array bounds, clauses;
    for (const auto &[index, lower, upper] : facts.bounds)
        bounds.push_back(Json::array{index, static_cast<double>(lower), static_cast<double>(upper)});
    for (const auto &[first, second] : facts.clauses)
        clauses.push_back(Json::array{first, second});
    Json::object packet{{"identity", facts.identity}, {"bounds", bounds}, {"clauses", clauses}};
    if (!facts.suggestions.empty()) {
        Json::array suggestions;
        for (const auto &[index, lower, upper] : facts.suggestions)
            suggestions.push_back(Json::array{index, static_cast<double>(lower), static_cast<double>(upper)});
        packet["suggestions"] = std::move(suggestions);
    }
    return packet;
}

static SharedSearchFacts decode_facts(const Json &facts, const SolveOptions &options) {
    const auto &bounds = facts["bounds"], &clauses = facts["clauses"];
    const auto &suggestions = facts["suggestions"];
    const bool has_suggestions = facts.object_items().count("suggestions");
    if (!facts.is_object() || facts.object_items().size() != (has_suggestions ? 4u : 3u) ||
        !valid_id(facts["identity"]) ||
        (has_suggestions && (!suggestions.is_array() || suggestions.array_items().size() > max_shared_facts)) ||
        (!options.share_variable_bounds && !suggestions.array_items().empty()) ||
        !bounds.is_array() || !clauses.is_array() || bounds.array_items().size() > max_shared_facts ||
        clauses.array_items().size() > max_shared_facts ||
        (!options.share_variable_bounds && !bounds.array_items().empty()) ||
        (!options.share_clauses && !clauses.array_items().empty()))
        throw std::runtime_error("Invalid shared fact batch or disabled channel");
    SharedSearchFacts result;
    result.identity = facts["identity"].string_value();
    auto decode_ranges = [](const Json &ranges, auto &output) {
        for (const auto &row : ranges.array_items()) {
            if (!row.is_array() || row.array_items().size() != 3) throw std::runtime_error("Invalid shared domain");
            const auto index = integer(row[0], "Domain index"), lo = integer(row[1], "Domain lower");
            const auto hi = integer(row[2], "Domain upper");
            if (index < 0 || index > std::numeric_limits<int>::max() || lo > hi)
                throw std::runtime_error("Invalid shared domain range");
            output.emplace_back(static_cast<int>(index), lo, hi);
        }
    };
    decode_ranges(bounds, result.bounds);
    if (has_suggestions) decode_ranges(suggestions, result.suggestions);
    for (const auto &row : clauses.array_items()) {
        if (!row.is_array() || row.array_items().size() != 2) throw std::runtime_error("Invalid shared clause");
        const auto a = integer(row[0], "First literal"), b = integer(row[1], "Second literal");
        if (a <= std::numeric_limits<int>::min() || a > std::numeric_limits<int>::max() ||
            b <= std::numeric_limits<int>::min() || b > std::numeric_limits<int>::max())
            throw std::runtime_error("Invalid shared literal");
        result.clauses.emplace_back(static_cast<int>(a), static_cast<int>(b));
    }
    return result;
}

// Facts are opportunistic. A bounded cumulative snapshot survives coalesced
// notifications and permits dropping excess facts without making proof claims.
static bool merge_facts(SharedSearchFacts &known, const SharedSearchFacts &batch) {
    if (batch.identity.empty() || (!known.identity.empty() && known.identity != batch.identity)) return false;
    known.identity = batch.identity;
    bool changed = false;
    auto merge_ranges = [&changed](auto &stored, const auto &incoming, bool rotate) {
        for (const auto &bound : incoming) {
            const auto [idx, lower, upper] = bound;
            if (lower < -max_integer || upper > max_integer || lower > upper) continue;
            auto it = std::find_if(stored.begin(), stored.end(),
                [idx](const auto &entry) { return idx == std::get<0>(entry); });
            if (it != stored.end()) {
                const auto lo = std::max(lower, std::get<1>(*it)), hi = std::min(upper, std::get<2>(*it));
                if (lo <= hi && (lo != std::get<1>(*it) || hi != std::get<2>(*it))) {
                    if (rotate) {
                        stored.erase(it);
                        stored.emplace_back(idx, lo, hi);
                    } else {
                        *it = {idx, lo, hi};
                    }
                    changed = true;
                }
            } else if (rotate || stored.size() < max_shared_facts) {
                if (stored.size() == max_shared_facts) stored.erase(stored.begin());
                stored.push_back(bound);
                changed = true;
            }
        }
    };
    merge_ranges(known.bounds, batch.bounds, false);
    merge_ranges(known.suggestions, batch.suggestions, true);
    for (const auto &clause : batch.clauses) {
        if (known.clauses.size() >= max_shared_facts) break;
        if (std::find(known.clauses.begin(), known.clauses.end(), clause) == known.clauses.end()) {
            known.clauses.push_back(clause);
            changed = true;
        }
    }
    return changed;
}

// One bounded mailbox in each direction. Native callbacks only transfer owned
// values/scalars; schedule replay, JSON and disk I/O run on this monitor thread.
class LiveBridge {
public:
    LiveBridge(const Json &root, const ProblemStatement &problem, const NeutralModel &model,
               const SolveOptions &options, const Json &request, Clock::time_point started)
        : root_(root), problem_(problem), model_(model), options_(options), started_(started),
          task_id_(request["task_id"].string_value()),
          progress_path_(path(request, "progress_file")), live_path_(path(request, "live_file")),
          exchange_path_(path(request, "exchange_file")), incumbent_path_(path(request, "incumbent_file")),
          importing_(request["strategy"] != Json("portfolio")),
          accept_candidate_(request["accept_candidate"] != Json(false)),
          accept_upper_bound_(request["accept_upper_bound"] != Json(false) && request["strategy"] != Json("cutoff")) {
        if (live_path_.empty() || progress_path_.empty())
            throw std::runtime_error("Live tasks require live and progress paths");
        if (importing_ && exchange_path_.empty())
            throw std::runtime_error("Shared tasks require an exchange path");
        std::set<std::filesystem::path> paths;
        for (const auto &item : {progress_path_, live_path_, exchange_path_, incumbent_path_}) {
            if (item.empty()) continue;
            if (!paths.insert(std::filesystem::weakly_canonical(item)).second)
                throw std::runtime_error("Live task paths must be distinct");
        }
        for (const auto &item : {progress_path_, live_path_, incumbent_path_})
            if (!item.empty() && std::filesystem::symlink_status(item).type() != std::filesystem::file_type::not_found)
                throw std::runtime_error("Live output must not already exist: " + item.string());
        publish();
        monitor_ = std::jthread([this](std::stop_token done) {
            while (!done.stop_requested()) {
                {
                    std::unique_lock lock(mutex_);
                    wake_.wait_for(lock, done, std::chrono::milliseconds(250), [] { return false; });
                }
                try { process(!done.stop_requested()); }
                catch (const std::exception &failure) {
                    std::lock_guard lock(mutex_);
                    error_ = failure.what();
                    return;
                }
            }
        });
    }

    ~LiveBridge() { stop(); }

    void candidate(Solution candidate) {
        if (!std::isfinite(candidate.objective_value) ||
            std::trunc(candidate.objective_value) != candidate.objective_value ||
            std::abs(candidate.objective_value) > max_integer) return;
        timespec now{};
        const double instant = ::clock_gettime(CLOCK_MONOTONIC, &now) == 0 ?
            static_cast<double>(now.tv_sec) + static_cast<double>(now.tv_nsec) / 1e9 : 0;
        std::lock_guard lock(mutex_);
        if (accepted_score_ && candidate.objective_value < *accepted_score_) return;
        const bool same_score = accepted_score_ && candidate.objective_value == *accepted_score_;
        if (same_score && (candidate.presolved_id.empty() || !awaiting_native_values_ ||
                           *awaiting_native_values_ != candidate.var_values)) return;
        if (!same_score) {
            accepted_score_ = candidate.objective_value;
            accepted_at_ = instant;
        }
        if (options_.import_schedule && candidate.presolved_id.empty())
            awaiting_native_values_ = candidate.var_values;
        else
            awaiting_native_values_.reset();
        const bool exported = same_score || !received_score_ || candidate.objective_value > *received_score_;
        pending_ = Captured{std::move(candidate), accepted_at_, seconds_since(started_),
            std::chrono::duration<double>(std::chrono::system_clock::now().time_since_epoch()).count(),
            exported, same_score};
    }

    void bound(double value) {
        if (!std::isfinite(value) || std::abs(value) > max_integer) return;
        std::lock_guard lock(mutex_);
        if (bound_ && value >= *bound_) return;
        bound_ = value;
        dirty_ = true;
        ++exported_bounds_;
    }

    std::optional<SharedSearchUpdate> poll() {
        std::lock_guard lock(mutex_);
        if (!error_.empty()) throw std::runtime_error(error_);
        auto update = std::move(incoming_);
        incoming_.reset();
        return update;
    }

    void stats(const SharedSearchStats &stats) {
        std::lock_guard lock(mutex_);
        if (stats_ == stats) return;
        if (stats.last_candidate_score && !stats.last_candidate_action.empty() &&
            (stats.last_candidate_score != stats_.last_candidate_score ||
             stats.last_candidate_action != stats_.last_candidate_action)) {
            constexpr std::size_t receipt_limit = 64;
            if (candidate_receipts_.size() == receipt_limit) candidate_receipts_.erase(candidate_receipts_.begin());
            candidate_receipts_.emplace_back(Json::array{static_cast<double>(*stats.last_candidate_score),
                                                         stats.last_candidate_action});
        }
        stats_ = stats;
        dirty_ = true;
    }

    void facts(const SharedSearchFacts &facts) {
        std::lock_guard lock(mutex_);
        if (merge_facts(outgoing_facts_, facts)) dirty_ = true;
    }

    Json finish(const Json &final) {
        stop();
        process(false);
        {
            std::lock_guard lock(mutex_);
            if (!error_.empty()) throw std::runtime_error(error_);
            terminal_ = final;
            dirty_ = true;
        }
        publish();
        std::lock_guard lock(mutex_);
        return last_published_;
    }

private:
    struct Captured { Solution solution; double instant; double elapsed; double wall_time; bool exported; bool upgraded; };

    static std::filesystem::path path(const Json &request, const char *name) {
        const auto &value = request[name];
        if (value.is_null()) return {};
        if (!value.is_string() || value.string_value().empty())
            throw std::runtime_error(std::string(name) + " must be a nonempty path");
        return value.string_value();
    }

    void stop() {
        if (monitor_.joinable()) {
            monitor_.request_stop();
            wake_.notify_all();
            monitor_.join();
        }
    }

    void process(bool read_exchange) {
        std::optional<Captured> candidate;
        {
            std::lock_guard lock(mutex_);
            candidate = std::move(pending_);
            pending_.reset();
        }
        if (candidate) {
            EventTimeline events;
            ResourceTimeline resources;
            long long objective = 0;
            std::string error;
            if (!validate_solution(problem_, model_, candidate->solution, events, resources, objective, error))
                throw std::runtime_error("Live cooperative candidate: " + error);
            Json::array values;
            for (const auto value : candidate->solution.var_values) {
                if (value < -max_integer || value > max_integer)
                    throw std::runtime_error("Live assignment exceeds exact JSON integer range");
                values.push_back(static_cast<double>(value));
            }
            auto result = root_.object_items();
            result["solution"] = Json::object{{"status", "feasible"},
                {"objective", static_cast<double>(objective)}, {"best_bound", Json()},
                {"backend", "cp_sat"}, {"solver_version", candidate->solution.solver_version},
                {"settings", snapshot_settings(options_, candidate->solution)},
                {"timing_seconds", Json::object{{"build", 0}, {"solve", rounded_seconds(candidate->elapsed)}, {"check", 0}}},
                {"event_timeline", events.to_json()}, {"resource_timeline", resources.to_json()}};
            Json::object saved{{"version", 1}, {"task_id", task_id_}, {"status", "feasible"},
                {"objective", static_cast<double>(objective)}, {"values", values},
                {"problem_json", Json(result).dump()}, {"message", ""}};
            if (!candidate->solution.presolved_id.empty()) {
                Json::array presolved;
                bool exact = true;
                for (const auto value : candidate->solution.presolved_values) {
                    if (value < -max_integer || value > max_integer) { exact = false; break; }
                    presolved.emplace_back(static_cast<double>(value));
                }
                if (exact) {
                    saved["presolved_values"] = presolved;
                    saved["presolved_id"] = candidate->solution.presolved_id;
                }
            }
            {
                std::lock_guard lock(mutex_);
                const bool first_publication = saved_["objective"] != saved["objective"];
                saved_ = saved;
                // Retained imports belong in BEST and incumbent snapshots,
                // but the supervisor already owns them. Do not echo them as
                // new discoveries or count them as local candidate exports.
                candidate_revision_ = candidate->exported ? revision_ + 1 : 0;
                improved_at_ = candidate->instant > 0 ? Json(candidate->instant) : Json();
                if (candidate->exported && first_publication) ++exported_candidates_;
                if (candidate->upgraded) ++upgraded_candidates_;
                dirty_ = true;
            }
            if (!incumbent_path_.empty()) {
                write(incumbent_path_, Json::object{{"format_version", 1},
                    {"requirements", snapshot_requirements(root_)},
                    {"effective_requirements", snapshot_requirements(root_)},
                    {"event_timeline", events.to_json()}, {"objective", static_cast<double>(objective)},
                    {"best_bound", Json()}, {"backend", "cp_sat"},
                    {"solver_version", candidate->solution.solver_version},
                    {"settings", snapshot_settings(options_, candidate->solution)},
                    {"timing_seconds", Json::object{{"build", 0}, {"solve", rounded_seconds(candidate->elapsed)}}},
                    {"captured_at", candidate->wall_time}});
            }
        }
        if (read_exchange && importing_) receive();
        publish();
    }

    void receive() {
        std::error_code file_error;
        const auto modified = std::filesystem::last_write_time(exchange_path_, file_error);
        if (file_error || (last_modified_ && modified == *last_modified_)) return;
        last_modified_ = modified;
        try {
            const auto message = load_json(exchange_path_);
            const std::set<std::string> allowed{"version", "revision", "objective", "upper_bound", "values",
                "presolved_id", "presolved_values", "facts"};
            for (const auto &[name, ignored] : message.object_items()) {
                (void)ignored;
                if (!allowed.count(name)) throw std::runtime_error("Unknown exchange field");
            }
            if (message["version"] != Json(1)) throw std::runtime_error("Invalid exchange version");
            const auto revision = integer(message["revision"], "Exchange revision");
            if (revision < 1) throw std::runtime_error("Exchange revision must be positive");
            if (static_cast<std::uint64_t>(revision) <= received_revision_) return;
            received_revision_ = static_cast<std::uint64_t>(revision);
            SharedSearchUpdate update;
            update.revision = received_revision_;
            if (!message["upper_bound"].is_null()) {
                if (!accept_upper_bound_) throw std::runtime_error("Proof-bound channel is disabled");
                const auto &value = message["upper_bound"];
                if (!value.is_number() || !std::isfinite(value.number_value()) || std::abs(value.number_value()) > max_integer)
                    throw std::runtime_error("Invalid exchange upper bound");
                update.upper_bound = value.number_value();
            }
            if (!message["objective"].is_null() || !message["values"].is_null()) {
                if (!accept_candidate_) throw std::runtime_error("Candidate channel is disabled");
                update.objective = integer(message["objective"], "Exchange objective");
                if (!message["values"].is_array() || message["values"].array_items().size() != model_.var_bounds.size())
                    throw std::runtime_error("Exchange assignment has wrong size");
                for (const auto &value : message["values"].array_items())
                    update.values.push_back(integer(value, "Exchange value"));
                Solution candidate;
                candidate.status = SolveStatus::Feasible;
                candidate.objective_value = static_cast<double>(*update.objective);
                candidate.var_values = update.values;
                EventTimeline events;
                ResourceTimeline resources;
                long long objective;
                std::string error;
                if (!validate_solution(problem_, model_, candidate, events, resources, objective, error))
                    throw std::runtime_error("Invalid shared candidate: " + error);
                if (update.upper_bound && *update.upper_bound < objective)
                    throw std::runtime_error("Shared bound contradicts candidate");
            }
            if (!message["presolved_values"].is_null() || !message["presolved_id"].is_null()) {
                if (!update.objective || !message["presolved_values"].is_array() || !valid_id(message["presolved_id"]))
                    throw std::runtime_error("Incomplete presolved candidate");
                update.presolved_id = message["presolved_id"].string_value();
                for (const auto &value : message["presolved_values"].array_items())
                    update.presolved_values.push_back(integer(value, "Presolved value"));
            }
            if (!message["facts"].is_null()) update.facts = decode_facts(message["facts"], options_);
            if (!update.objective && !update.upper_bound && update.facts.bounds.empty() && update.facts.clauses.empty() && update.facts.suggestions.empty())
                throw std::runtime_error("Exchange contains no useful discovery");
            std::lock_guard lock(mutex_);
            if (update.upper_bound && saved_.is_object() && *update.upper_bound < saved_["objective"].number_value())
                throw std::runtime_error("Shared bound contradicts local candidate");
            if (incoming_) {
                // A newer bound-only update must not evict an unconsumed schedule.
                if (incoming_->objective && (!update.objective || *incoming_->objective > *update.objective)) {
                    update.objective = incoming_->objective;
                    update.values = std::move(incoming_->values);
                    update.presolved_id = std::move(incoming_->presolved_id);
                    update.presolved_values = std::move(incoming_->presolved_values);
                }
                if (update.facts.identity.empty()) {
                    update.facts = std::move(incoming_->facts);
                } else if (incoming_->facts.identity == update.facts.identity) {
                    merge_facts(incoming_->facts, update.facts);
                    update.facts = std::move(incoming_->facts);
                }
                if (incoming_->upper_bound && (!update.upper_bound || *incoming_->upper_bound < *update.upper_bound))
                    update.upper_bound = incoming_->upper_bound;
            }
            if (update.objective && (!received_score_ || *update.objective > *received_score_))
                received_score_ = static_cast<double>(*update.objective);
            incoming_ = std::move(update);
            ++received_envelopes_;
            dirty_ = true;
        } catch (const std::exception &error) {
            std::lock_guard lock(mutex_);
            ++rejected_envelopes_;
            last_rejection_ = error.what();
            dirty_ = true;
        }
    }

    void publish() {
        Json live, progress;
        {
            std::lock_guard lock(mutex_);
            if (!dirty_) return;
            auto value = saved_.is_object() ? saved_.object_items() : Json::object{
                {"version", 1}, {"task_id", task_id_}, {"status", "unknown"},
                {"objective", Json()}, {"values", Json()}, {"problem_json", Json()}, {"message", ""}};
            if (terminal_.is_object()) {
                value = terminal_.object_items();
                if (saved_["presolved_id"].is_string() && saved_["objective"] == value["objective"] &&
                    saved_["values"] == value["values"]) {
                    value["presolved_values"] = saved_["presolved_values"];
                    value["presolved_id"] = saved_["presolved_id"];
                }
                if (value["objective"].is_null() && saved_.is_object() && value["status"] != Json("infeasible")) {
                    for (const auto *name : {"objective", "values", "problem_json", "presolved_values", "presolved_id"}) value[name] = saved_[name];
                    value["status"] = "feasible";
                }
            }
            if (bound_ && (!value["upper_bound"].is_number() || *bound_ < value["upper_bound"].number_value()))
                value["upper_bound"] = *bound_;
            if (!value.count("upper_bound")) value["upper_bound"] = Json();
            value["revision"] = static_cast<double>(++revision_);
            value["candidate_revision"] = static_cast<double>(candidate_revision_);
            value["improvement_monotonic"] = improved_at_;
            if (!outgoing_facts_.bounds.empty() || !outgoing_facts_.clauses.empty() || !outgoing_facts_.suggestions.empty())
                value["facts"] = encode_facts(outgoing_facts_);
            value["sharing"] = Json::object{
                {"received", static_cast<double>(stats_.received_updates)},
                {"imported_variable_bounds", static_cast<double>(stats_.imported_variable_bounds)},
                {"imported_clauses", static_cast<double>(stats_.imported_clauses)},
                {"fact_candidates", static_cast<double>(stats_.fact_candidates)},
                {"fact_certified", static_cast<double>(stats_.fact_certified)},
                {"fact_suggestions", static_cast<double>(stats_.fact_suggestions)},
                {"imported_conditional_bounds", static_cast<double>(stats_.imported_conditional_bounds)},
                {"conditional_probes", static_cast<double>(stats_.conditional_probes)},
                {"conditional_proofs", static_cast<double>(stats_.conditional_proofs)},
                {"suggestions_already_known", static_cast<double>(stats_.suggestions_already_known)},
                {"mismatched_facts", static_cast<double>(stats_.mismatched_facts)},
                {"pool_selections", static_cast<double>(stats_.pool_selections)},
                {"last_candidate_score", stats_.last_candidate_score ? Json(static_cast<double>(*stats_.last_candidate_score)) : Json()},
                {"last_candidate_action", stats_.last_candidate_action},
                {"candidate_receipts", candidate_receipts_},
                {"imported_solutions", static_cast<double>(stats_.imported_solutions)},
                {"imported_bounds", static_cast<double>(stats_.imported_bounds)},
                {"imported_cutoffs", static_cast<double>(stats_.imported_cutoffs)},
                {"rejected", static_cast<double>(stats_.rejected_updates)},
                {"stale", static_cast<double>(stats_.stale_updates)},
                {"received_envelopes", static_cast<double>(received_envelopes_)},
                {"rejected_envelopes", static_cast<double>(rejected_envelopes_)},
                {"exported_candidates", static_cast<double>(exported_candidates_)},
                {"upgraded_candidates", static_cast<double>(upgraded_candidates_)},
                {"exported_bounds", static_cast<double>(exported_bounds_)},
                {"last_rejection", last_rejection_}};
            progress = Json::object{{"objective", value["objective"]},
                {"best_bound", value["upper_bound"]}, {"last_improvement_monotonic", improved_at_}};
            live = value;
            last_published_ = live;
            dirty_ = false;
        }
        // Publish the complete answer first: exposed scores always have a copy.
        write(live_path_, live);
        write(progress_path_, progress);
    }

    const Json &root_;
    const ProblemStatement &problem_;
    const NeutralModel &model_;
    const SolveOptions &options_;
    Clock::time_point started_;
    std::string task_id_;
    std::filesystem::path progress_path_, live_path_, exchange_path_, incumbent_path_;
    bool importing_, accept_candidate_, accept_upper_bound_;
    std::mutex mutex_;
    std::condition_variable_any wake_;
    std::optional<Captured> pending_;
    std::optional<SharedSearchUpdate> incoming_;
    SharedSearchStats stats_;
    Json::array candidate_receipts_;
    SharedSearchFacts outgoing_facts_;
    std::optional<std::vector<std::int64_t>> awaiting_native_values_;
    double accepted_at_ = 0;
    std::optional<double> accepted_score_, received_score_, bound_;
    std::optional<std::filesystem::file_time_type> last_modified_;
    Json saved_, terminal_, improved_at_, last_published_;
    std::uint64_t revision_ = 0, received_revision_ = 0, candidate_revision_ = 0;
    std::uint64_t received_envelopes_ = 0, rejected_envelopes_ = 0;
    std::uint64_t exported_candidates_ = 0, upgraded_candidates_ = 0, exported_bounds_ = 0;
    bool dirty_ = true;
    std::string error_, last_rejection_;
    // Join before any state referenced by callbacks or the monitor is destroyed.
    std::jthread monitor_;
};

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
        const std::set<std::string> fields{"version", "task_id", "bounds", "cutoff", "settings", "hint_values", "stop_file",
            "strategy", "progress_file", "incumbent_file", "exchange_file", "live_file",
            "presolve_seed", "share_variable_bounds", "share_clauses", "export_trail", "accept_candidate", "accept_upper_bound"};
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
        const auto strategy = request["strategy"].string_value();
        for (const auto *name : {"share_variable_bounds", "share_clauses", "export_trail", "accept_candidate", "accept_upper_bound"})
            if (request.object_items().count(name) && !request[name].is_bool())
                throw std::runtime_error(std::string(name) + " must be a boolean");
        if (request["export_trail"].bool_value()) {
            if (strategy != "region") throw std::runtime_error("Only region tasks can export a trail");
            envelope["trail_bounds"] = cooperative_trail::derive(model);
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
        const bool live_task = strategy == "shared" || strategy == "portfolio" || strategy == "cutoff" || strategy == "region";
        if (request.object_items().count("presolve_seed")) {
            const auto seed = integer(request["presolve_seed"], "Common presolve seed");
            if (!live_task || seed < 0 || seed > std::numeric_limits<int>::max())
                throw std::runtime_error("Common presolve seed requires a live CP-SAT task and a nonnegative seed");
            options.common_presolve_seed = static_cast<int>(seed);
        }
        options.import_schedule = strategy != "cutoff" && strategy != "portfolio" &&
                                  request["accept_candidate"] != Json(false);
        options.share_variable_bounds = request["share_variable_bounds"].bool_value();
        options.share_clauses = request["share_clauses"].bool_value();
        if ((options.share_variable_bounds || options.share_clauses) && strategy != "shared" && strategy != "region")
            throw std::runtime_error("Fact exchange requires a shared or region task");
        if (!request["strategy"].is_null() && !live_task && strategy != "partition" && strategy != "neighborhood")
            throw std::runtime_error("Invalid task strategy");
        if (live_task && (options.backend != SolverBackend::CP_SAT ||
            (strategy != "region" && (!changed.empty() || !request["cutoff"].is_null()))))
            throw std::runtime_error("Live sharing requires an unrestricted CP-SAT model");
        if (live_task && strategy != "region" && model.solution_hint.empty() && root["solution"].is_object()) {
            EventTimeline seed;
            ResourceTimeline levels;
            long long objective;
            std::string hint_error;
            if (EventTimeline::from_json(root["solution"]["event_timeline"], seed, hint_error) &&
                ScheduleValidator::validate(problem, seed, levels, objective, hint_error)) {
                schedule_guidance::Guidance guidance;
                std::vector<std::pair<int, std::int64_t>> mapped;
                size_t ignored = 0;
                if (schedule_guidance::parse(seed.to_json(), guidance, hint_error) &&
                    schedule_guidance::make_hints(guidance, model, mapped, ignored, hint_error))
                    for (const auto &[index, value] : mapped) model.solution_hint.emplace_back(VarId{index}, value);
            }
        }
        std::optional<LiveBridge> live;
        if (live_task) {
            for (const auto *name : {"progress_file", "incumbent_file", "exchange_file", "live_file"}) {
                if (request[name].is_null()) continue;
                const auto path = std::filesystem::weakly_canonical(request[name].string_value());
                if (path == output_path || path == std::filesystem::weakly_canonical(input) ||
                    path == std::filesystem::weakly_canonical(task_path) ||
                    (!stop_file.empty() && path == std::filesystem::weakly_canonical(stop_file)))
                    throw std::runtime_error("Live files must differ from task input and output");
            }
            live.emplace(root, problem, model, options, request, started);
            options.on_solution = [&](Solution candidate) { live->candidate(std::move(candidate)); };
            options.on_best_bound = [&](double value) {
                if (!std::isfinite(value)) return;
                {
                    std::lock_guard lock(bound_mutex);
                    if (!upper || value < *upper) upper = value;
                }
                live->bound(value);
            };
            // Portfolio is the controlled comparison: the same native entry
            // point and polling overhead, with its inbox intentionally unread.
            options.poll_shared = [&] { return live->poll(); };
            if (options.share_variable_bounds || options.share_clauses)
                options.on_shared_facts = [&](const SharedSearchFacts &facts) { live->facts(facts); };
            options.on_shared_stats = [&](const SharedSearchStats &stats) { live->stats(stats); };
        }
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
        if (live) {
            if (solution.has_solution()) live->candidate(solution);
            envelope = live->finish(envelope).object_items();
        }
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
