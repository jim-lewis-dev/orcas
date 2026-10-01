#include <fstream>
#include <sstream>
#include <iostream>
#include <filesystem>
#include <string>
#include <vector>

#include "resource.hpp"
#include "event.hpp"
#include "solver_api.hpp"
#include "problem_statement.hpp"
#include "formulation_builder.hpp"
#include "json_pretty.hpp"

using json11::Json;

static void print_usage(const char *prog) {
	std::cerr
		<< "Usage: " << prog << " PROBLEM_DIR|PROBLEM_JSON [options]\n"
		<< "\n"
		<< "Options:\n"
		<< "  --backend cp_sat|cbc|highs|glpk|scip     Select solver backend (default: cp_sat)\n"
		<< "  --threads N                              Override solver threads (0 = default, not supported by CBC or GLPK)\n"
		<< "  --time-limit S                           Time limit in seconds (0 = unlimited)\n"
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
	std::cout<<"ORCAS -- Killer Scheduling"<<std::endl;
	if (argc < 2) {
		print_usage(argv[0]);
		return 2;
	}

	SolveOptions opts; // defaults to CP_SAT
	std::filesystem::path input_path;
	bool input_set = false;

	// Minimal flag parser:
	// first non-flag token is PROBLEM_DIR
	for (int i = 1; i < argc; ++i) {
		std::string a = argv[i];

		if (a == "-h" || a == "--help") {
			print_usage(argv[0]);
			return 0;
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
				opts.threads = std::stoi(v);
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
				opts.threads = std::stoi(argv[++i]);
			} catch (...) {
				std::cerr << "Error: invalid --threads value\n";
				return 2;
			}
			continue;
		}

		if (a.rfind("--time-limit=", 0) == 0) {
			std::string v = a.substr(std::string("--time-limit=").size());
			try {
				opts.time_limit_seconds = std::stoi(v);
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
				opts.time_limit_seconds = std::stoi(argv[++i]);
			} catch (...) {
				std::cerr << "Error: invalid --time-limit value\n";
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
	// Load full problem spec from problem_statement.json
	std::string err;
	ProblemStatement init;

	std::cout<<"Loading Problem Statement...";
	if (!init.load_from_file(problem_statement_path.string(), err)) {
		std::cerr << "Failed to load problem statement: " << problem_statement_path << "\n" << err << "\n";
		return 1;
	}
	std::cout<<"Done."<<std::endl;

	// Dictionaries now live inside ProblemStatement
	const ResourceDictionary &rd = init.resource_dictionary;
	const EventDictionary	&ed = init.event_dictionary;

	// Build formulation using a batch-expanded copy (init stays clean for JSON I/O)
	err.clear();
	ProblemStatement expanded;
	if (!init.make_batch_expansions(expanded, err)) {
		std::cerr << "ProblemStatement batch-start expansion error:\n" << err << "\n";
		return 1;
	}

	std::cout<<"Building Neutral Model...";
	err.clear();
	NeutralModel model = ModelBuilder::build_formulation_A(expanded, err);
	if (!err.empty()) {
		std::cerr << "Formulation build error:\n" << err << "\n";
		return 1;
	}
	std::cout<<"Done."<<std::endl;

	auto backend_to_string = [](SolverBackend b) {
		switch (b) {
			case SolverBackend::CP_SAT: return "cp_sat";
			case SolverBackend::CBC:	return "cbc";
			case SolverBackend::HIGHS:	return "highs";
			case SolverBackend::GLPK:	return "glpk";
			case SolverBackend::SCIP:	return "scip";
		}
		return "unknown";
	};

	// Build formulation Information
	std::cout	<< "Backend:\t" << backend_to_string(opts.backend) << "\n"
				<< "Threads:\t" << opts.threads << "\n"
				<< "TimeLimit:\t" << opts.time_limit_seconds << "\n"
				<< "MipGap:\t\t" << opts.mip_gap << "\n"
				<< "Seed:\t\t" << opts.random_seed << "\n";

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

	// Solve (backend API)
	Solution sol;
	auto backend = make_solver(opts.backend);
	if (!backend) {
		std::cerr << "Solver factory error: unsupported backend\n";
		return 1;
	}
	if (!backend->Solve(model, opts, sol, err)) {
		std::cerr << "Solver error: " << err << "\n";
		return 1;
	}

	// Basic status
	std::cout << "Feasible:\t" << (sol.feasible ? "true" : "false") << "\n";
	std::cout << "Optimal:\t"  << (sol.optimal  ? "true" : "false") << "\n";
	std::cout << "Objective:\t" << sol.objective_value << "\n\n";

	if ((int)ed.events.size() != model.E) {
		std::cerr << "Internal mismatch: model.E != event_dictionary size\n";
		return 1;
	}
/*
	// === Decode schedule (event starts) from x_vars ===
	std::cout << "=== Schedule (event starts) ===\n";
	for (int e_i = 0; e_i < (int)model.maps.x_vars.size(); ++e_i) {
		const auto &evt = ed.events[e_i];
		for (int t = 0; t < (int)model.maps.x_vars[e_i].size(); ++t) {
			VarId v = model.maps.x_vars[e_i][t];
			if (v.idx < 0) continue;
			if (v.idx < (int)sol.var_values.size() && sol.var_values[v.idx] != 0) {
				std::cout << "  t=" << t << ": start event " << evt.id << " (" << evt.name << ")\n";
			}
		}
	}
*/

#include <algorithm>  // std::sort
#include <vector>

// === Decode schedule (event starts) from x_vars ===
std::cout << "=== Schedule (event starts, sorted by start time) ===\n";

struct start_rec {
    int t;
    int e_i;
};

std::vector<start_rec> starts;
starts.reserve(ed.events.size()); // optional; harmless

for (int e_i = 0; e_i < (int)model.maps.x_vars.size(); ++e_i) {
    for (int t = 0; t < (int)model.maps.x_vars[e_i].size(); ++t) {
        VarId v = model.maps.x_vars[e_i][t];
        if (v.idx < 0) continue;
        if (v.idx < (int)sol.var_values.size() && sol.var_values[v.idx] != 0) {
            starts.push_back({t, e_i});
        }
    }
}

std::sort(starts.begin(), starts.end(),
          [](const start_rec& a, const start_rec& b) {
              if (a.t != b.t) return a.t < b.t;
              return a.e_i < b.e_i; // deterministic tie-break
          });

for (const auto& s : starts) {
    const auto& evt = ed.events[s.e_i];
    std::cout << "  t=" << s.t << ": start event " << evt.id
              << " (" << evt.name << ")\n";
}

	// === Reconstruct EventTimeline from solver ===
	EventTimeline et(model.T);	// T is the sim horizon in NeutralModel
	for (int ei = 0; ei < model.E; ++ei) {
		int event_id = model.maps.evt_ids[ei];
		for (int t = 0; t < (int)model.maps.x_vars[ei].size(); ++t) {
			VarId vid = model.maps.x_vars[ei][t];
			if (vid.idx < 0) continue;
			if (vid.idx < (int)sol.var_values.size() && sol.var_values[vid.idx] != 0) {
				et.starts[t].push_back(event_id);
			}
		}
	}

	// Validate EventTimeline against EventDictionary (+ optional restrictions/precedences)
	{
		std::string verr;
		bool ok = et.is_valid(
								ed,
								init.event_time_restrictions,
								init.event_order_precedences,
								init.event_maximum_occurrences,
								init.event_minimum_occurrences,
								verr
		);

		if (!ok) {
			std::cerr << "!! Solver produced INVALID event timeline: " << verr << "\n";
		} else {
			std::cout << "EventTimeline from solver is VALID.\n";
		}
	}

	// === Build & validate ResourceTimeline from that schedule ===
	ResourceTimeline rt;
	{
		std::string verr;
		if (!ResourceTimeline::build(rd, ed, et, init.initial_resource_levels, rt, verr)) {
			std::cerr << "!! ResourceTimeline::build failed: " << verr << "\n";
			return 1;
		}
		if (!rt.is_valid(rd, verr)) {
			std::cerr << "!! ResourceTimeline invalid: " << verr << "\n";
			// continue to save for inspection
		} else {
			std::cout << "ResourceTimeline from solver schedule is VALID.\n";
		}
	}

	// Embed solution into problem_statement.json:
	{
		// Re-read original problem_statement.json
		std::ifstream ifs(problem_statement_path.string());
		if (!ifs) {
			std::cerr << "Failed to reopen " << problem_statement_path << " for read\n";
			return 1;
		}
		std::ostringstream buf;
		buf << ifs.rdbuf();
		std::string text = buf.str();
		ifs.close();

		std::string perr;
		Json root = Json::parse(text, perr);
		if (!perr.empty() || !root.is_object()) {
			std::cerr << "Failed to parse " << problem_statement_path << " as JSON: " << perr << "\n";
			return 1;
		}

		Json::object root_obj = root.object_items();

		Json solution_obj = Json::object{
			{ "objective", sol.objective_value },
			{ "event_timeline", et.to_json() },
			{ "resource_timeline", rt.to_json() }
		};

		root_obj["solution"] = solution_obj;

		Json out_json(root_obj);

		std::ofstream ofs(problem_statement_path.string());
		if (!ofs) {
			std::cerr << "Failed to open " << problem_statement_path << " for writing\n";
			return 1;
		}

		ofs << pretty_dump(out_json, 0, 2) << "\n";

		if (!ofs.good()) {
			std::cerr << "Write error on " << problem_statement_path << "\n";
			return 1;
		}
		ofs.close();
	}

	std::cout << "\nUpdated: " << problem_statement_path << " with solution\n";

	return 0;
}
