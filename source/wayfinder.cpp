// source/wayfinder.cpp
// Generator: input.json -> problem_statement.json (stdout)
//
// Usage:
//   bin/wayfinder input.json > problem_statement.json
//
// Grid indexing (row-major):
//   X = W % n
//   Y = W / n
//   W = n * Y + X
//
// Notes:
// - This generator supports:
//   * excluded cells
//   * orthogonal and/or diagonal connectivity
//   * optional self moves ("stay")
//   * optional per-cell min/max stays and min/max entries
//   * optional per-cell reward caps via a consumable "reward pool"
//   * optional enforcing exactly one action per time step
// Counts use event-set bounds, without extra resource timelines.
//
// Input schema:
// {
//   "grid": { "rows": m, "cols": n },
//   "cell_weight": [ ... length m*n ... ],                // optional (default 0)
//   "excluded_cells": [ W, ... ],                         // optional
//   "connected_cells": {
//     "orthogonal": true,
//     "diagonal": false,
//     "allow_self": true
//   },                                                    // optional
//   "simulation": {
//     "simulation_duration": T,
//     "starting_cell_number": W_start,
//     "ending_cell_number": W_end,                        // optional
//     "move_cost": 0,                                     // optional (added to every action)
//     "enforce_one_move_per_timestep": true               // optional
//   },
//   "minimum_visits": [ ... length m*n ... ],             // optional
//   "maximum_visits": [ ... length m*n ... ],             // optional
//   "minimum_entries": [ ... length m*n ... ],            // optional
//   "maximum_entries": [ ... length m*n ... ],            // optional
//   "cell_constraints": [                                 // optional, overrides arrays per cell
//     {
//       "cell_number": W,
//       "min_stays": 0,
//       "max_stays": 0,
//       "min_entries": 0,
//       "max_entries": 0,
//       "min_total_utility": 0,
//       "max_total_utility": 0
//     }
//   ]
// }
//
// Visits count actions arriving at a cell, including self moves.
// Entries count non-self arrivals. Neither includes initial occupancy.
// Unknown fields are rejected so a misspelled constraint cannot be ignored.

#include <algorithm>
#include <initializer_list>
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <limits>
#include <map>
#include <set>
#include <sstream>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <vector>
#include <cmath>

#include "problem_statement.hpp"

namespace {

static void die(const std::string& msg) {
    std::cerr << "ERROR: " << msg << "\n";
    std::exit(1);
}

static std::string slurp_file_or_die(const std::string& path) {
    std::ifstream ifs(path);
    if (!ifs) die("failed to open file: " + path);
    std::ostringstream oss;
    oss << ifs.rdbuf();
    return oss.str();
}

static int cell_x_from_w(int w, int n) { return w % n; }
static int cell_y_from_w(int w, int n) { return w / n; }
static int cell_w_from_xy(int x, int y, int n) { return n * y + x; }

static bool has_key(const json11::Json& obj, const std::string& k) {
    if (!obj.is_object()) return false;
    const auto o = obj.object_items();          // copy, no dangling
    return o.find(k) != o.end();
}

static json11::Json get_obj_field_or_die(const json11::Json& obj, const std::string& k) {
    if (!obj.is_object()) die("expected object when reading field '" + k + "'");
    const auto o = obj.object_items();          // copy, stable
    auto it = o.find(k);
    if (it == o.end()) die("missing required field: " + k);
    return it->second;                          // return by value
}

static void check_fields(const json11::Json& obj,
                         std::initializer_list<const char*> allowed,
                         const std::string& where) {
    if (!obj.is_object()) die(where + " must be an object");
    for (const auto& field : obj.object_items()) {
        if (std::none_of(allowed.begin(), allowed.end(), [&](const char* name) {
                return field.first == name;
            })) {
            die("unknown " + where + " field: " + field.first);
        }
    }
}

static int require_int_field(const json11::Json& obj, const std::string& k) {
    const auto& v = get_obj_field_or_die(obj, k);
    if (!v.is_integer()) die("field '" + k + "' must be an integer");
    const double d = v.number_value();
    if (!std::isfinite(d) || d < static_cast<double>(std::numeric_limits<int>::min()) ||
        d > static_cast<double>(std::numeric_limits<int>::max())) {
        die("field '" + k + "' out of int range");
    }
    return static_cast<int>(d);
}

static int optional_int_field(const json11::Json& obj, const std::string& k, int default_value) {
    if (!obj.is_object()) return default_value;
    const auto o = obj.object_items();
    auto it = o.find(k);
    if (it == o.end()) return default_value;
    if (!it->second.is_integer()) die("field '" + k + "' must be an integer");
    const double d = it->second.number_value();
    if (!std::isfinite(d) || d < static_cast<double>(std::numeric_limits<int>::min()) ||
        d > static_cast<double>(std::numeric_limits<int>::max())) {
        die("field '" + k + "' out of int range");
    }
    return static_cast<int>(d);
}

static bool optional_bool_field(const json11::Json& obj, const std::string& k, bool default_value) {
    if (!obj.is_object()) return default_value;
    const auto o = obj.object_items();
    auto it = o.find(k);
    if (it == o.end()) return default_value;
    if (!it->second.is_bool()) die("field '" + k + "' must be a bool");
    return it->second.bool_value();
}

static std::vector<int> require_int_array_field(const json11::Json& obj, const std::string& k) {
    const auto& v = get_obj_field_or_die(obj, k);
    if (!v.is_array()) die("field '" + k + "' must be an array");
    std::vector<int> out;
    out.reserve(v.array_items().size());
    for (const auto& x : v.array_items()) {
        if (!x.is_integer()) die("field '" + k + "' must be an int array");
        const double d = x.number_value();
        if (!std::isfinite(d) || d < static_cast<double>(std::numeric_limits<int>::min()) ||
            d > static_cast<double>(std::numeric_limits<int>::max())) {
            die("field '" + k + "' element out of int range");
        }
        out.push_back(static_cast<int>(d));
    }
    return out;
}

static std::vector<int> optional_int_array_field(const json11::Json& obj, const std::string& k) {
    if (!obj.is_object()) return {};
    const auto o = obj.object_items();
    auto it = o.find(k);
    if (it == o.end()) return {};
    if (!it->second.is_array()) die("field '" + k + "' must be an array");
    std::vector<int> out;
    out.reserve(it->second.array_items().size());
    for (const auto& x : it->second.array_items()) {
        if (!x.is_integer()) die("field '" + k + "' must be an int array");
        const double d = x.number_value();
        if (!std::isfinite(d) || d < static_cast<double>(std::numeric_limits<int>::min()) ||
            d > static_cast<double>(std::numeric_limits<int>::max())) {
            die("field '" + k + "' element out of int range");
        }
        out.push_back(static_cast<int>(d));
    }
    return out;
}

struct connected_cells_params {
    bool orthogonal = true;
    bool diagonal = false;
    bool allow_self = true;
};

struct simulation_params {
    int simulation_duration = 0;
    int starting_cell_number = 0;
    int ending_cell_number = -1; // optional
    int move_cost = 0; // added to every action
    bool enforce_one_move_per_timestep = false;
};

struct cell_constraint {
    bool has_min_stays = false;
    int min_stays = 0;
    bool has_max_stays = false;
    int max_stays = 0;

    bool has_min_entries = false;
    int min_entries = 0;
    bool has_max_entries = false;
    int max_entries = 0;

    bool has_min_total_utility = false;
    int min_total_utility = 0;
    bool has_max_total_utility = false;
    int max_total_utility = 0;
};

struct input_params {
    int m = 0;
    int n = 0;
    int cell_count = 0;

    std::vector<int> cell_weight; // length m*n
    std::vector<int> excluded_cells;

    connected_cells_params conn;
    simulation_params sim;

    // per-cell constraints (index by W)
    std::vector<cell_constraint> constraints;

    // derived
    std::vector<char> excluded; // length cell_count
};

static void apply_min_max_from_arrays(
    input_params& p,
    const std::vector<int>& min_stays,
    const std::vector<int>& max_stays,
    const std::vector<int>& min_entries,
    const std::vector<int>& max_entries) {

    if (!min_stays.empty() && static_cast<int>(min_stays.size()) != p.cell_count) {
        die("minimum_visits must have length rows*cols");
    }
    if (!max_stays.empty() && static_cast<int>(max_stays.size()) != p.cell_count) {
        die("maximum_visits must have length rows*cols");
    }
    if (!min_entries.empty() && static_cast<int>(min_entries.size()) != p.cell_count) {
        die("minimum_entries must have length m*n");
    }
    if (!max_entries.empty() && static_cast<int>(max_entries.size()) != p.cell_count) {
        die("maximum_entries must have length m*n");
    }

    for (int w = 0; w < p.cell_count; ++w) {
        if (!min_stays.empty()) {
            p.constraints[static_cast<std::size_t>(w)].has_min_stays = true;
            p.constraints[static_cast<std::size_t>(w)].min_stays = min_stays[static_cast<std::size_t>(w)];
        }
        if (!max_stays.empty()) {
            p.constraints[static_cast<std::size_t>(w)].has_max_stays = true;
            p.constraints[static_cast<std::size_t>(w)].max_stays = max_stays[static_cast<std::size_t>(w)];
        }
        if (!min_entries.empty()) {
            p.constraints[static_cast<std::size_t>(w)].has_min_entries = true;
            p.constraints[static_cast<std::size_t>(w)].min_entries = min_entries[static_cast<std::size_t>(w)];
        }
        if (!max_entries.empty()) {
            p.constraints[static_cast<std::size_t>(w)].has_max_entries = true;
            p.constraints[static_cast<std::size_t>(w)].max_entries = max_entries[static_cast<std::size_t>(w)];
        }
    }
}

static input_params parse_input_or_die(const std::string& input_text) {
    std::string err;
    const auto j = json11::Json::parse(input_text, err);
    if (!err.empty()) die("JSON parse error: " + err);
    check_fields(j, {"grid", "simulation", "cell_weight", "excluded_cells",
                     "connected_cells", "minimum_visits", "maximum_visits",
                     "minimum_entries", "maximum_entries", "cell_constraints"}, "input");

    input_params p;
    const auto g = get_obj_field_or_die(j, "grid");
    check_fields(g, {"rows", "cols"}, "grid");
    p.m = require_int_field(g, "rows");
    p.n = require_int_field(g, "cols");

    if (p.m <= 0 || p.n <= 0) die("grid rows/cols must be positive");
    if (p.m > 100000 || p.n > 100000) die("grid rows/cols unreasonably large");

    // safe multiply check
    {
        const long long cc = 1LL * p.m * p.n;
        if (cc <= 0 || cc > static_cast<long long>(std::numeric_limits<int>::max())) {
            die("m*n overflows int");
        }
        p.cell_count = static_cast<int>(cc);
    }

    p.constraints.assign(static_cast<std::size_t>(p.cell_count), cell_constraint{});

    // Cell utilities default to zero.
    if (has_key(j, "cell_weight")) {
        p.cell_weight = require_int_array_field(j, "cell_weight");
        if (static_cast<int>(p.cell_weight.size()) != p.cell_count) {
            die("cell_weight must have length m*n");
        }
    } else {
        p.cell_weight.assign(static_cast<std::size_t>(p.cell_count), 0);
    }

    // excluded_cells: optional
    p.excluded_cells = optional_int_array_field(j, "excluded_cells");

    // connected_cells: optional
    if (has_key(j, "connected_cells")) {
        const auto cc = get_obj_field_or_die(j, "connected_cells");
        check_fields(cc, {"orthogonal", "diagonal", "allow_self"}, "connected_cells");
        p.conn.orthogonal = optional_bool_field(cc, "orthogonal", true);
        p.conn.diagonal = optional_bool_field(cc, "diagonal", false);
        p.conn.allow_self = optional_bool_field(cc, "allow_self", true);
    }

    const auto s = get_obj_field_or_die(j, "simulation");
    check_fields(s, {"simulation_duration", "starting_cell_number", "ending_cell_number",
                     "move_cost", "enforce_one_move_per_timestep"}, "simulation");
    p.sim.simulation_duration = require_int_field(s, "simulation_duration");
    p.sim.starting_cell_number = optional_int_field(s, "starting_cell_number", 0);
    p.sim.ending_cell_number = optional_int_field(s, "ending_cell_number", -1);
    p.sim.move_cost = optional_int_field(s, "move_cost", 0);
    p.sim.enforce_one_move_per_timestep = optional_bool_field(s, "enforce_one_move_per_timestep", false);

    if (p.sim.simulation_duration <= 0 || p.sim.simulation_duration > INT_MAX - 2)
        die("simulation_duration must be in [1, INT_MAX-2]");

    // arrays: minimum/maximum stays (visits) and entries
    const std::vector<int> min_stays = optional_int_array_field(j, "minimum_visits");
    const std::vector<int> max_stays = optional_int_array_field(j, "maximum_visits");

    const std::vector<int> min_entries = optional_int_array_field(j, "minimum_entries");
    const std::vector<int> max_entries = optional_int_array_field(j, "maximum_entries");

    for (const char* field : {"minimum_visits", "maximum_visits", "minimum_entries", "maximum_entries"}) {
        if (has_key(j, field) && j[field].array_items().size() != static_cast<size_t>(p.cell_count))
            die(std::string(field) + " must have length rows*cols");
    }

    apply_min_max_from_arrays(p, min_stays, max_stays, min_entries, max_entries);

    // cell_constraints: overrides arrays per-cell
    if (has_key(j, "cell_constraints")) {
        const auto cc = get_obj_field_or_die(j, "cell_constraints");
        if (!cc.is_array()) die("cell_constraints must be an array");
        std::set<int> constrained_cells;
        for (const auto& item : cc.array_items()) {
            check_fields(item, {"cell_number", "min_stays", "max_stays", "min_entries",
                                "max_entries", "min_total_utility", "max_total_utility"},
                         "cell_constraints");
            const int w = require_int_field(item, "cell_number");
            if (w < 0 || w >= p.cell_count) die("cell_constraints cell_number out of range");
            if (!constrained_cells.insert(w).second)
                die("duplicate cell_constraints entry for cell " + std::to_string(w));

            cell_constraint& c = p.constraints[static_cast<std::size_t>(w)];

            if (has_key(item, "min_stays")) { c.has_min_stays = true; c.min_stays = require_int_field(item, "min_stays"); }
            if (has_key(item, "max_stays")) { c.has_max_stays = true; c.max_stays = require_int_field(item, "max_stays"); }
            if (has_key(item, "min_entries")) { c.has_min_entries = true; c.min_entries = require_int_field(item, "min_entries"); }
            if (has_key(item, "max_entries")) { c.has_max_entries = true; c.max_entries = require_int_field(item, "max_entries"); }
            if (has_key(item, "min_total_utility")) { c.has_min_total_utility = true; c.min_total_utility = require_int_field(item, "min_total_utility"); }
            if (has_key(item, "max_total_utility")) { c.has_max_total_utility = true; c.max_total_utility = require_int_field(item, "max_total_utility"); }
        }
    }

    // Build excluded mask and validate.
    p.excluded.assign(static_cast<std::size_t>(p.cell_count), 0);
    for (int w : p.excluded_cells) {
        if (w < 0 || w >= p.cell_count) die("excluded_cells contains out-of-range index: " + std::to_string(w));
        p.excluded[static_cast<std::size_t>(w)] = 1;
    }

    if (p.sim.starting_cell_number < 0 || p.sim.starting_cell_number >= p.cell_count) {
        die("starting_cell_number out of range");
    }
    if (p.excluded[static_cast<std::size_t>(p.sim.starting_cell_number)] != 0) {
        die("starting_cell_number is in excluded_cells");
    }

    if (p.sim.ending_cell_number != -1) {
        if (p.sim.ending_cell_number < 0 || p.sim.ending_cell_number >= p.cell_count) {
            die("ending_cell_number out of range");
        }
        if (p.excluded[static_cast<std::size_t>(p.sim.ending_cell_number)] != 0) {
            die("ending_cell_number is in excluded_cells");
        }
    }

    // Validate constraints for excluded cells and basic sanity.
    for (int w = 0; w < p.cell_count; ++w) {
        const cell_constraint& c = p.constraints[static_cast<std::size_t>(w)];
        if (p.excluded[static_cast<std::size_t>(w)] != 0) {
            if (c.has_min_stays || c.has_max_stays || c.has_min_entries || c.has_max_entries ||
                c.has_min_total_utility || c.has_max_total_utility) {
                die("constraints specified for excluded cell " + std::to_string(w));
            }
            continue;
        }

        if (c.has_min_stays && c.min_stays < 0) die("min_stays must be >= 0");
        if (c.has_max_stays && c.max_stays < 0) die("max_stays must be >= 0");
        if (c.has_min_stays && c.has_max_stays && c.min_stays > c.max_stays) {
            die("min_stays > max_stays for cell " + std::to_string(w));
        }

        if (c.has_min_entries && c.min_entries < 0) die("min_entries must be >= 0");
        if (c.has_max_entries && c.max_entries < 0) die("max_entries must be >= 0");
        if (c.has_min_entries && c.has_max_entries && c.min_entries > c.max_entries) {
            die("min_entries > max_entries for cell " + std::to_string(w));
        }

        if (c.has_min_total_utility && c.min_total_utility < 0) {
            die("min_total_utility must be >= 0 for now");
        }
        if (c.has_max_total_utility && c.max_total_utility < 0) {
            die("max_total_utility must be >= 0 for now");
        }
        if (c.has_min_total_utility && c.has_max_total_utility && c.min_total_utility > c.max_total_utility) {
            die("min_total_utility > max_total_utility for cell " + std::to_string(w));
        }
    }

    // quick sanity: inverse mapping
    {
        const int w0 = p.sim.starting_cell_number;
        const int x = cell_x_from_w(w0, p.n);
        const int y = cell_y_from_w(w0, p.n);
        const int w2 = cell_w_from_xy(x, y, p.n);
        if (w2 != w0) die("index mapping helpers inconsistent");
    }

    return p;
}

static ProblemStatement build_problem_statement(const input_params& p) {
    ProblemStatement ps;
    ps.simulation_duration = p.sim.simulation_duration;

    // --- Resources ---
    // Occupancy: one per non-excluded cell, id = W
    ps.resource_dictionary.resources.reserve(static_cast<std::size_t>(p.cell_count));
    for (int w = 0; w < p.cell_count; ++w) {
        if (p.excluded[static_cast<std::size_t>(w)] != 0) continue;
        const int x = cell_x_from_w(w, p.n);
        const int y = cell_y_from_w(w, p.n);
        //const std::string name = "cell_occ_" + std::to_str...g(w) + " (" + std::to_string(x) + "," + std::to_string(y) + ")";
		const std::string name = "Cell " + std::to_string(w) + " : (" + std::to_string(x) + ", " + std::to_string(y) + ")";

        ps.resource_dictionary.resources.emplace_back(w, name, 0, 1, "occupants");
    }

    // We'll allocate any extra resources with ids >= cell_count.
    int next_resource_id = p.cell_count;

    // Per-cell reward pool resources (only for cells with utility caps).
    struct pool_info {
        int rid = -1;
        int cap_count = 0;
        int min_count = 0;
    };
    std::unordered_map<int, pool_info> reward_pool; // W -> pool

    for (int w = 0; w < p.cell_count; ++w) {
        if (p.excluded[static_cast<std::size_t>(w)] != 0) continue;
        const cell_constraint& c = p.constraints[static_cast<std::size_t>(w)];

        if (c.has_min_total_utility || c.has_max_total_utility) {
            const int wgt = p.cell_weight[static_cast<std::size_t>(w)];
            if (wgt <= 0) {
                die("min/max_total_utility currently requires cell_weight > 0 (cell " + std::to_string(w) + ")");
            }

            int cap_count = p.sim.simulation_duration;
            if (c.has_max_total_utility) {
                cap_count = c.max_total_utility / wgt; // rounds down
                if (cap_count < 0) cap_count = 0;
                if (cap_count > p.sim.simulation_duration) cap_count = p.sim.simulation_duration;
            }

            int min_count = 0;
            if (c.has_min_total_utility) {
                // ceil(min_total_utility / wgt)
                const int mt = c.min_total_utility;
                min_count = mt / wgt + (mt % wgt != 0);
            }

            if (min_count > cap_count) {
                die("min_total_utility too large for max_total_utility cap at cell " + std::to_string(w));
            }

            if (cap_count > 0) {
                pool_info pi;
                pi.rid = next_resource_id++;
                pi.cap_count = cap_count;
                pi.min_count = min_count;
                reward_pool[w] = pi;

                ps.resource_dictionary.resources.emplace_back(
                    pi.rid,
                    "cell_reward_pool_" + std::to_string(w),
                    0,
                    cap_count,
                    "reward_tokens");
                ps.initial_resource_levels[pi.rid] = cap_count;

                // Require consuming at least min_count tokens: final_pool <= cap_count - min_count
                if (min_count > 0) {
                    ps.final_resource_max_levels[pi.rid] = cap_count - min_count;
                }
            } else {
                // cap_count == 0 means: suppress this cell's weight entirely (no rewarded stays possible).
                // (We still record it so event generation can suppress reward.)
                if (min_count > 0) {
                    die("min_total_utility requires a positive reward cap_count at cell " + std::to_string(w));
                }
                pool_info pi;
                pi.rid = -1;
                pi.cap_count = 0;
                pi.min_count = 0;
                reward_pool[w] = pi;
            }
        }
    }

    // Initial levels: 1 at start cell, 0 elsewhere (for occupancy resources only)
    for (const auto& r : ps.resource_dictionary.resources) {
        if (r.id < p.cell_count) {
            ps.initial_resource_levels[r.id] = (r.id == p.sim.starting_cell_number) ? 1 : 0;
        }
    }

    // Optional end cell constraint
    if (p.sim.ending_cell_number != -1) {
        ps.final_resource_levels[p.sim.ending_cell_number] = 1;
    }

    // --- Events ---
    int next_event_id = 0;
    std::vector<int> all_event_ids;
    std::map<int, std::vector<int>> stays_event_ids;
    std::map<int, std::vector<int>> entries_event_ids;

    auto can_use_cell = [&](int w) -> bool {
        return (w >= 0 && w < p.cell_count && p.excluded[static_cast<std::size_t>(w)] == 0);
    };

    auto rewarded_utility = [&](int weight) -> int {
        const long long sum = static_cast<long long>(p.sim.move_cost) + weight;
        if (sum < INT_MIN || sum > INT_MAX)
            die("move_cost + cell_weight is outside the signed integer range");
        return static_cast<int>(sum);
    };

    auto add_event_or_die = [&](
        int source_cell,
        int destination_cell,
        const std::string& name,
        int duration,
        int utility,
        const std::map<int, std::vector<int>>& ru) {

        Event ev;
        std::string eerr;
        if (!Event::make(next_event_id, name, duration, utility, -1, ru, ev, eerr)) {
            die("failed to build event id " + std::to_string(next_event_id) + ": " + eerr);
        }
        ps.event_dictionary.events.push_back(std::move(ev));
        all_event_ids.push_back(next_event_id);
        stays_event_ids[destination_cell].push_back(next_event_id);
        if (source_cell != destination_cell) {
            entries_event_ids[destination_cell].push_back(next_event_id);
        }
        ++next_event_id;
    };

    // neighbor deltas
    const int dx4[4] = { 1, -1, 0, 0 };
    const int dy4[4] = { 0, 0, 1, -1 };

    const int ddx4[4] = { 1, 1, -1, -1 };
    const int ddy4[4] = { 1, -1, 1, -1 };

    for (int w0 = 0; w0 < p.cell_count; ++w0) {
        if (!can_use_cell(w0)) continue;
        const int x0 = cell_x_from_w(w0, p.n);
        const int y0 = cell_y_from_w(w0, p.n);

        std::vector<int> dests;
        dests.reserve(9);

        if (p.conn.orthogonal) {
            for (int k = 0; k < 4; ++k) {
                const int x = x0 + dx4[k];
                const int y = y0 + dy4[k];
                if (x < 0 || x >= p.n) continue;
                if (y < 0 || y >= p.m) continue;
                const int w1 = cell_w_from_xy(x, y, p.n);
                if (!can_use_cell(w1)) continue;
                dests.push_back(w1);
            }
        }

        if (p.conn.diagonal) {
            for (int k = 0; k < 4; ++k) {
                const int x = x0 + ddx4[k];
                const int y = y0 + ddy4[k];
                if (x < 0 || x >= p.n) continue;
                if (y < 0 || y >= p.m) continue;
                const int w1 = cell_w_from_xy(x, y, p.n);
                if (!can_use_cell(w1)) continue;
                dests.push_back(w1);
            }
        }

        if (p.conn.allow_self) {
            dests.push_back(w0);
        }

        // unique dests
        std::sort(dests.begin(), dests.end());
        dests.erase(std::unique(dests.begin(), dests.end()), dests.end());

        for (int w1 : dests) {
            // Base resource use: occupancy transfer.
            // duration = 1 => vectors size 2
            std::map<int, std::vector<int>> base_ru;
            if (w0 == w1) {
                // stay: remove then re-add within the same resource
                base_ru[w0] = std::vector<int>{ -1, 1 };
            } else {
                base_ru[w0] = std::vector<int>{ -1, 0 };
                base_ru[w1] = std::vector<int>{  0, 1 };
            }

            const int wgt = p.cell_weight[static_cast<std::size_t>(w1)];

            auto pit = reward_pool.find(w1);
            const bool has_pool = (pit != reward_pool.end());

            const int x1 = cell_x_from_w(w1, p.n);
            const int y1 = cell_y_from_w(w1, p.n);
            const std::string name =
                "Move (" + std::to_string(x0) + ", " + std::to_string(y0) +
                ") -> (" + std::to_string(x1) + ", " + std::to_string(y1) + ")";

            if (!has_pool) {
                // Uncapped: always get the (possibly zero/negative) cell weight.
                const int utility = rewarded_utility(wgt);
                add_event_or_die(w0, w1, name, 1, utility, base_ru);
            } else if (pit->second.cap_count <= 0 || wgt == 0) {
                // Capped (cap_count==0) means: never award this cell's weight.
                // Also, wgt==0 makes reward/no-reward identical.
                const int utility = p.sim.move_cost;
                add_event_or_die(w0, w1, name, 1, utility, base_ru);
            } else {
                // Two variants:
                //  1) rewarded: consumes 1 token from pool, gives +wgt
                //  2) unrewarded: no pool, gives +0 for the cell weight
                {
                    auto ru = base_ru;
                    ru[pit->second.rid] = std::vector<int>{ -1, 0 };
                    const int utility = rewarded_utility(wgt);
                    add_event_or_die(w0, w1, name + " (reward)", 1, utility, ru);
                }
                {
                    const int utility = p.sim.move_cost;
                    add_event_or_die(w0, w1, name + " (no_reward)", 1, utility, base_ru);
                }
            }
        }
    }

    // These counters only increase. Bounds on their final totals therefore
    // replace the old counter resources and all their intermediate levels.
    auto add_count_bounds = [&](const std::vector<int>& ids, int minimum,
                                int maximum, const std::string& label) {
        if (ids.empty()) {
            if (minimum > 0) die(label + " requires actions but has no eligible events");
            return;
        }
        // IDs were appended in increasing order, once per generated event.
        std::string key = "{";
        for (std::size_t i = 0; i < ids.size(); ++i) {
            if (i) key += ',';
            key += std::to_string(ids[i]);
        }
        key += '}';

        // Different requirements can describe the same set (e.g. one cell).
        // Intersect their bounds; assignment would silently drop a requirement.
        auto& lower = ps.event_set_minimum_occurrences[key];
        lower = std::max(lower, minimum);
        auto [upper, inserted] = ps.event_set_maximum_occurrences.emplace(key, maximum);
        if (!inserted) upper->second = std::min(upper->second, maximum);
        if (lower > upper->second) die("conflicting action counts: " + label);
    };

    // One occupancy token permits at most one duration-1 action per timestep.
    // Exactly T actions thus requires one at every timestep, including self moves.
    if (p.sim.enforce_one_move_per_timestep) {
        add_count_bounds(all_event_ids, p.sim.simulation_duration,
                         p.sim.simulation_duration, "one move per timestep");
    }
    for (int w = 0; w < p.cell_count; ++w) {
        if (!can_use_cell(w)) continue;
        const auto& c = p.constraints[static_cast<std::size_t>(w)];
        if (c.has_min_stays || c.has_max_stays) {
            add_count_bounds(stays_event_ids[w], c.has_min_stays ? c.min_stays : 0,
                             c.has_max_stays ? c.max_stays : p.sim.simulation_duration,
                             "stays in cell " + std::to_string(w));
        }
        if (c.has_min_entries || c.has_max_entries) {
            add_count_bounds(entries_event_ids[w], c.has_min_entries ? c.min_entries : 0,
                             c.has_max_entries ? c.max_entries : p.sim.simulation_duration,
                             "entries into cell " + std::to_string(w));
        }
    }

    return ps;
}

static void usage_and_exit(const char* argv0) {
    std::cerr << "usage: " << argv0 << " input.json > problem_statement.json\n";
    std::exit(1);
}

} // namespace

int main(int argc, char** argv) {
    if (argc != 2) usage_and_exit(argv[0]);

    const std::string input_text = slurp_file_or_die(argv[1]);
    const input_params p = parse_input_or_die(input_text);

    const ProblemStatement ps = build_problem_statement(p);
    std::string error;
    if (!ps.is_valid(error)) die("generated problem is invalid: " + error);
    std::cout << ps.to_json().dump() << "\n";
    return 0;
}
