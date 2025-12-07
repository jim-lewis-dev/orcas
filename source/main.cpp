#include <fstream>
#include <sstream>
#include <iostream>
#include <filesystem>
#include "resource.hpp"
#include "event.hpp"
#include "solver_api.hpp"
#include "problem_statement.hpp"
#include "formulation_builder.hpp"
#include "json_pretty.hpp"

namespace fs = std::filesystem;
using json11::Json;

int main(int argc, char** argv) {
	// Usage: ./orcas PROBLEM_DIR
	if (argc != 2) {
		std::cerr << "Usage: " << argv[0] << " PROBLEM_DIR\n";
		return 2;
	}
	fs::path dir = fs::path(argv[1]);
	if (!fs::exists(dir) || !fs::is_directory(dir)) {
		std::cerr << "Error: not a directory: " << dir << "\n";
		return 2;
	}

	const fs::path problem_statement_path = dir / "problem_statement.json";

	// Load full problem spec from problem_statement.json
	std::string err;
	ProblemStatement init;

	if (!init.load_from_file(problem_statement_path.string(), err)) {
		std::cerr << "Failed to load problem statement: " << problem_statement_path << "\n"
				  << err << "\n";
		return 1;
	}

	// Dictionaries now live inside ProblemStatement
	const ResourceDictionary &rd = init.resource_dictionary;
	const EventDictionary	 &ed = init.event_dictionary;

	// Build formulation
	err.clear();
	NeutralModel model = ModelBuilder::build_formulation_A(init, err);
	if (!err.empty()) {
		std::cerr << "Formulation build error:\n" << err << "\n";
		return 1;
	}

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

	std::cout << "Used vars: " << (bin_used + int_used)
			  << " (binary=" << bin_used
			  << ", int="	<< int_used << ")\n";
	std::cout << "Constraints: " << model.constraints.size() << "\n";

	// Solve (existing backend API)
	SolveOptions opts;
	opts.backend = SolverBackend::CP_SAT;	// keep defaults/tweaks
	// opts.threads = 14;					// uncomment if you want to force thread count
	// opts.time_limit_seconds = 0;		  // keep as-is if you already handle this inside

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
	std::cout << "Feasible:\t" << (sol.feasible ? 1 : 0) << "\n";
	std::cout << "Optimal:\t"  << (sol.optimal  ? 1 : 0) << "\n";
	std::cout << "Objective:\t" << sol.objective_value << "\n\n";

	if ((int)ed.events.size() != model.E) {
		std::cerr << "Internal mismatch: model.E != event_dictionary size\n";
		return 1;
	}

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

	// === Reconstruct EventTimeline from solver ===
	EventTimeline et(model.T);  // T is the sim horizon in NeutralModel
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

	// Validate EventTimeline against EventDictionary (+ optional time restrictions)
	{
		std::string verr;
		bool ok = false;

		if (!init.event_time_restrictions.empty()) {
			ok = et.is_valid(ed, init.event_time_restrictions, verr);
		} else {
			ok = et.is_valid(ed, verr);
		}

		if (!ok) {
			std::cerr << "!! Solver produced INVALID event timeline: " << verr << "\n";
			// continue anyway to dump artifacts for debugging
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
	//	"solution": {
	//		"objective": <double>,
	//		"event_timeline": { simulation_duration, starts },
	//		"resource_timeline": { simulation_duration, levels }
	//	}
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
			std::cerr << "Failed to parse " << problem_statement_path
					  << " as JSON: " << perr << "\n";
			return 1;
		}

		Json::object root_obj = root.object_items();

		Json solution_obj = Json::object{
			{ "objective", sol.objective_value },
			{ "event_timeline",  et.to_json() },
			{ "resource_timeline", rt.to_json() }
		};

		root_obj["solution"] = solution_obj;

		Json out_json(root_obj);

		std::ofstream ofs(problem_statement_path.string());
		if (!ofs) {
			std::cerr << "Failed to open " << problem_statement_path
					  << " for writing\n";
			return 1;
		}
	
		// use pretty print for development
		//ofs << out_json.dump();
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

