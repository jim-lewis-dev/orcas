#ifndef FORMULATION_BUILDER_HPP
#define FORMULATION_BUILDER_HPP

#include <algorithm>
#include <unordered_map>
#include <unordered_set>
#include <cstdlib>
#include <climits>

#include "solver_api.hpp"
#include "problem_statement.hpp"

struct ModelBuilder {

	static NeutralModel build_formulation_A(
			const ProblemStatement &init,
			std::string &err)
	{
		const auto &ed = init.event_dictionary;
		const auto &rd = init.resource_dictionary;

		NeutralModel m;
		m.T = init.simulation_duration;
		m.R = static_cast<int>(rd.resources.size());
		m.E = static_cast<int>(ed.events.size());

		//--------------------------------------------------------------
		// 1. ID mappings
		//--------------------------------------------------------------
		m.maps.res_ids.reserve(m.R);
		for (const auto &r : rd.resources) m.maps.res_ids.push_back(r.id);
		m.maps.evt_ids.reserve(m.E);
		for (const auto &e : ed.events) m.maps.evt_ids.push_back(e.id);

		// Resource id -> index map (used later; avoids O(R) scans)
		std::unordered_map<int, int> res_id_to_index;
		res_id_to_index.reserve((size_t)m.R * 2 + 1);
		for (int r = 0; r < m.R; ++r) res_id_to_index[m.maps.res_ids[r]] = r;

		//--------------------------------------------------------------
		// 2. Create variables
		//--------------------------------------------------------------

		// Pre-merge time restriction intervals once (faster forbidden checks).
		std::unordered_map<int, std::vector<std::pair<int,int>>> merged_time_restrictions;
		if (!init.event_time_restrictions.empty()) {
			merged_time_restrictions.reserve(init.event_time_restrictions.size() * 2 + 1);
			for (const auto &kv : init.event_time_restrictions) {
				auto ivs = kv.second; // copy
				std::sort(ivs.begin(), ivs.end());
				std::vector<std::pair<int,int>> merged;
				merged.reserve(ivs.size());
				for (const auto &iv : ivs) {
					if (merged.empty()) {
						merged.push_back(iv);
						continue;
					}
					auto &back = merged.back();
					if (iv.first <= back.second) {
						// overlap or touch: merge
						back.second = std::max(back.second, iv.second);
					} else {
						merged.push_back(iv);
					}
				}
				merged_time_restrictions.emplace(kv.first, std::move(merged));
			}
		}

		// Helper: true if starting this event at t_start would overlap any forbidden interval.
		auto is_forbidden_start = [&](int event_id, int t_start, int duration) -> bool {
			auto it = merged_time_restrictions.find(event_id);
			if (it == merged_time_restrictions.end()) return false;

			const int start_t = t_start;
			const int end_t = t_start + duration; // half-open [start_t, end_t)

			const auto &ivs = it->second;
			// intervals are merged + sorted by a
			for (const auto &iv : ivs) {
				const int a = iv.first;
				const int b = iv.second;
				if (duration == 0 ? a > start_t : a >= end_t) break;
				// Instantaneous events occur at a point; positive-duration events occupy a run.
				if (duration == 0 ? a <= start_t && start_t < b : start_t < b && a < end_t) {
					return true;
				}
			}
			return false;
		};

		// Precompute horizons and reserve big vectors to cut realloc thrash.
		std::vector<int> horizons(m.E, 0);
		long long x_total = 0;
		int y_total = 0;
		for (int e = 0; e < m.E; ++e) {
			const auto &ev = ed.events[e];
			int horizon = 0;
			if (ev.duration > 0) {
				// Standard case: event occupies intervals [t, t+duration),
				// last valid start is t = T - duration.
				// An event longer than the horizon has no possible starts. It
				// remains a valid optional event; requiring it makes the model
				// infeasible through the ordinary occurrence constraints.
				horizon = std::max(0, m.T - ev.duration + 1);
			} else {
				// duration == 0: instantaneous event at a boundary t,
				// we allow t = 0..T (only duration zero events can start at t=T)
				horizon = m.T + 1;
			}
			horizons[e] = horizon;
			x_total += horizon;
			if (ev.max_utility >= 0) ++y_total;
		}

		const long long L_total = (long long)m.R * (long long)(m.T + 2);
		const long long var_reserve = x_total + L_total + y_total + 16;

		m.var_domain.reserve((size_t)std::max(0LL, var_reserve));
		m.var_bounds.reserve((size_t)std::max(0LL, var_reserve));

		// Constraints are huge; a conservative reserve helps without trying to perfectly predict.
		// Note: 3.2 envelope constraints are currently disabled below; reserve can be loose.
		const long long base_constraints_reserve =
			(long long)m.R +						  // initial
			(long long)m.R * (long long)(m.T + 1)	 // dynamics
			+ (long long)m.E * 4 + 256;
		m.constraints.reserve((size_t)std::max(0LL, base_constraints_reserve));

		int var_count = 0;

		// Helper: when a linear constraint would otherwise have no terms, avoid relying on
		// "empty constraint" backend behavior by adding a fixed-zero dummy variable.
		auto add_constant_guard_constraint = [&](char sense, long long rhs) {
			// z is fixed to 0 by bounds, so this becomes: 0 (sense) rhs.
			VarId z{var_count++};
			m.var_domain.push_back(Domain::Int);
			m.var_bounds.emplace_back(0, 0);
			LinearConstraint c;
			c.sense = sense;
			c.rhs = rhs;
			c.terms.push_back({z, 1});
			m.constraints.push_back(std::move(c));
		};

		// --------------------------------------------------------------
		// (3) Fixed variable elimination and (5) safe precedence-based pruning:
		//
		// We represent a fixed-to-0 start decision by VarId{-1} and do NOT create a variable
		// (so it never appears in the solver matrix). Any place that uses x[e][t] must skip v.idx < 0.
		//
		// Safe prune used here (does NOT change feasible set):
		// If a precedence rule requires an antecedent A start to exist at or before (t-cutoff),
		// and A has no time-allowed start <= (t-cutoff), then xB[t] is impossible and can be fixed to 0.
		// We implement the strongest safe version of this by forbidding an initial prefix of B starts.
		// --------------------------------------------------------------

		// Event forced-zero flag (max_occurrences == 0).
		std::vector<char> event_forced_zero(m.E, 0);
		for (int e = 0; e < m.E; ++e) {
			const auto &ev = ed.events[e];
			auto it0 = init.event_maximum_occurrences.find(ev.id);
			if (it0 != init.event_maximum_occurrences.end() && it0->second == 0) {
				event_forced_zero[e] = 1;
			}
		}

		// For each event, we may forbid an initial prefix of starts implied by precedence + time windows.
		std::vector<int> precedence_forbid_prefix_end(m.E, -1); // inclusive end index; -1 means none

		// Cache for earliest time-allowed start (w.r.t. time restrictions only, plus forced-zero).
		// Value INT_MAX means "no allowed start exists".
		std::vector<int> earliest_allowed_start(m.E, -2); // -2 = unknown, otherwise [0..], or INT_MAX
		auto ensure_earliest_allowed_start = [&](int e) -> int {
			if (earliest_allowed_start[e] != -2) return earliest_allowed_start[e];
			if (event_forced_zero[e]) {
				earliest_allowed_start[e] = INT_MAX;
				return earliest_allowed_start[e];
			}
			const int horizon = horizons[e];
			for (int t = 0; t < horizon; ++t) {
				const auto &ev = ed.events[e];
				if (!is_forbidden_start(ev.id, t, ev.duration)) {
					earliest_allowed_start[e] = t;
					return earliest_allowed_start[e];
				}
			}
			earliest_allowed_start[e] = INT_MAX;
			return earliest_allowed_start[e];
		};

		// Compute safe forbidden prefixes for dependent events from precedence rules.
		if (!init.event_order_precedences.empty()) {
			std::unordered_map<int, int> id_to_index;
			id_to_index.reserve((size_t)m.E * 2 + 1);
			for (int e = 0; e < m.E; ++e) id_to_index[m.maps.evt_ids[e]] = e;

			for (const auto &kv : init.event_order_precedences) {
				auto itB = id_to_index.find(kv.first);
				if (itB == id_to_index.end()) {
					err = "ModelBuilder::build_formulation_A(..):  precedence dependent event_id not found: " +
						  std::to_string(kv.first);
					return m;
				}
				const int eB = itB->second;
				const int hB = horizons[eB];
				if (hB <= 0) continue;

				for (const auto &rule : kv.second) {
					auto itA = id_to_index.find(rule.antecedent);
					if (itA == id_to_index.end()) {
						err = "ModelBuilder::build_formulation_A(..):  precedence antecedent event_id not found: " +
							  std::to_string(rule.antecedent);
						return m;
					}
					const int eA = itA->second;

					const int durA = ed.events[eA].duration;
					const int cutoff = (rule.delay >= 0) ? rule.delay : durA; // cutoff >= 0

					const int earliestA = ensure_earliest_allowed_start(eA);
					int forbid_end = -1;

					if (earliestA == INT_MAX) {
						// A can never start -> RHS prefix(A, *) is always 0 -> all B starts are impossible.
						forbid_end = hB - 1;
					} else {
						// Any B start at time t with (t - cutoff) < earliestA is impossible.
						// That implies t <= (cutoff + earliestA - 1) is fixed to 0.
						const long long earliest_b = static_cast<long long>(cutoff) + earliestA;
						forbid_end = static_cast<int>(std::min(earliest_b - 1, static_cast<long long>(hB - 1)));
					}

					if (forbid_end >= 0) {
						precedence_forbid_prefix_end[eB] =
							std::max(precedence_forbid_prefix_end[eB], forbid_end);
					}
				}
			}
		}

		// x[e][t]
		m.maps.x_vars.resize(m.E);
		std::vector<char> event_has_any_start(m.E, 0); // true if at least one x var is created for this event

		for (int e = 0; e < m.E; ++e) {
			const auto &ev = ed.events[e];
			const int horizon = horizons[e];

			m.maps.x_vars[e].resize(horizon);

			for (int t = 0; t < horizon; ++t) {
				// Fixed-to-0 start elimination:
				// - forced by max_occurrences == 0
				// - forbidden by time restrictions
				// - forbidden by safe precedence-implied prefix pruning
				const bool fixed_zero =
					(event_forced_zero[e] != 0) ||
					(t <= precedence_forbid_prefix_end[e]) ||
					is_forbidden_start(ev.id, t, ev.duration);

				if (fixed_zero) {
					m.maps.x_vars[e][t] = VarId{-1};
					continue;
				}

				VarId v{var_count++};
				m.maps.x_vars[e][t] = v;
				m.var_domain.push_back(Domain::Binary);
				m.var_bounds.emplace_back(0, 1);
				event_has_any_start[e] = 1;
			}
		}

		// L[r][t]
		m.maps.L_vars.resize(m.R);
		for (int r = 0; r < m.R; ++r) {
			m.maps.L_vars[r].resize(m.T + 2);
			const auto &res = rd.resources[r];
			for (int t = 0; t <= m.T + 1; ++t) {
				VarId v{var_count++};
				m.maps.L_vars[r][t] = v;
				m.var_domain.push_back(Domain::Int);
				m.var_bounds.emplace_back(res.min, res.max);
			}
		}

		//--------------------------------------------------------------
		// 3. Constraints
		//--------------------------------------------------------------
		// Locks require selected starts; pruning can already have proven one
		// impossible. Preserve that contradiction as 0 = 1 for every backend.
		if (!init.event_start_locks.empty()) {
			std::unordered_map<int, int> event_indices;
			for (int e = 0; e < m.E; ++e) event_indices[m.maps.evt_ids[e]] = e;
			for (const auto &kv : init.event_start_locks) {
				auto found = event_indices.find(kv.first);
				if (found == event_indices.end()) {
					err = "ModelBuilder: start lock refers to unknown event id " + std::to_string(kv.first);
					return m;
				}
				const auto &starts = m.maps.x_vars[found->second];
				for (int time : kv.second) {
					if (time < 0 || static_cast<size_t>(time) >= starts.size()) {
						err = "ModelBuilder: start lock is outside event horizon for event id " + std::to_string(kv.first);
						return m;
					}
					if (starts[time].idx < 0) add_constant_guard_constraint('=', 1);
					else m.constraints.push_back({{{starts[time], 1}}, 1, '='});
				}
			}
		}

		// 3.0 Initial resource levels
		for (int r = 0; r < m.R; ++r) {
			int rid = m.maps.res_ids[r];
			auto it = init.initial_resource_levels.find(rid);
			if (it == init.initial_resource_levels.end()) {
				err = "ModelBuilder::build_formulation_A(..):  missing initial level for resource id " + std::to_string(rid);
				return m;
			}
			m.constraints.push_back(
				{{{m.maps.L_vars[r][0], 1}},
				 (long long)it->second,
				 '='});
		}

		// --------------------------------------------------------------
		// 3.1 Dynamics
		// L[r][T+1] - L[r][T] = (event deltas that land at boundary T)
		// Speedup: pre-index nonzero deltas per resource, per event.
		// --------------------------------------------------------------
		struct effect_entry {
			int e = -1;
			std::vector<std::pair<int,int>> nonzero; // (k, val)
		};

		std::vector<std::vector<effect_entry>> effects_by_r;
		effects_by_r.resize(m.R);

		// Build effects_by_r by iterating each event's resource_use once.
		for (int e = 0; e < m.E; ++e) {
			const auto &ev = ed.events[e];
			for (const auto &ru : ev.resource_use) {
				const int rid = ru.first;
				auto itR = res_id_to_index.find(rid);
				if (itR == res_id_to_index.end()) continue; // ignore unknown rid
				const int r = itR->second;

				const auto &deltas = ru.second;
				effect_entry ent;
				ent.e = e;
				ent.nonzero.reserve(deltas.size());
				for (int k = 0; k < (int)deltas.size(); ++k) {
					const int val = deltas[k];
					if (val != 0) ent.nonzero.push_back({k, val});
				}
				if (!ent.nonzero.empty()) {
					effects_by_r[r].push_back(std::move(ent));
				}
			}
		}

		// L[r][t+1] - L[r][t] = sum_{(e,k)} (-deltas[k]) * x[e][t-k]
		for (int r = 0; r < m.R; ++r) {
			const auto &effects = effects_by_r[r];
			for (int t = 0; t <= m.T; ++t) {
				LinearConstraint c;
				c.sense = '=';
				c.rhs = 0;

				c.terms.push_back({m.maps.L_vars[r][t + 1], 1});
				c.terms.push_back({m.maps.L_vars[r][t], -1});

				// Add event effects at this boundary.
				// If event e started at time (t - k), apply deltas[k] to resource r at time t.
				for (const auto &eff : effects) {
					const int e = eff.e;
					const int xsz = (int)m.maps.x_vars[e].size();
					for (const auto &kv : eff.nonzero) {
						const int k = kv.first;
						const int val = kv.second;
						const int tau = t - k;
						if (tau < 0 || tau >= xsz) continue;

						VarId xv = m.maps.x_vars[e][tau];
						if (xv.idx < 0) continue; // fixed-to-0 start eliminated
						c.terms.push_back({xv, -val});
					}
				}

				m.constraints.push_back(std::move(c));
			}
		}

/*
		// 3.2 Envelope: min_r  <= L[r,t] <= max_r
		for (int r = 0; r < m.R; ++r) {
			const auto &res = rd.resources[r];
			for (int t = 0; t <= m.T + 1; ++t) {
				m.constraints.push_back({{{m.maps.L_vars[r][t], 1}}, res.max, '<'});
				m.constraints.push_back({{{m.maps.L_vars[r][t], 1}}, res.min, '>'});
			}
		}
*/

		// 3.3 No self-overlap
		for (int e = 0; e < m.E; ++e) {
			const auto &ev = ed.events[e];

			// If duration <= 1, self-overlap constraints are redundant:
			// - duration == 0: no time occupancy
			// - duration == 1: at most one start per tick is already implied (binary x)
			if (ev.duration <= 1) continue;

			// If max occurrences for this event is <= 1, self-overlap constraints are redundant.
			auto it_cap = init.event_maximum_occurrences.find(ev.id);
			if (it_cap != init.event_maximum_occurrences.end() && it_cap->second <= 1) {
				continue;
			}

			// If we created no x variables for this event, there is nothing to constrain.
			if (!event_has_any_start[e]) continue;

			for (int t = 0; t < m.T; ++t) {
				LinearConstraint c;
				c.sense = '<';
				c.rhs = 1;

				const int lo = std::max(0, t - ev.duration + 1);
				const int hi = std::min(t, (int)m.maps.x_vars[e].size() - 1);

				for (int tau = lo; tau <= hi; ++tau) {
					VarId xv = m.maps.x_vars[e][tau];
					if (xv.idx < 0) continue; // fixed-to-0 start eliminated
					c.terms.push_back({xv, 1});
				}
				if (!c.terms.empty()) {
					m.constraints.push_back(std::move(c));
				}
			}
		}

		// 3.4 + 3.5 Event occurrence constraints (with equality collapse when min == max)
		std::unordered_set<int> skip_min_occurrence_eid;
		skip_min_occurrence_eid.reserve(init.event_minimum_occurrences.size() * 2 + 1);

		// 3.4 Event maximum occurrence caps: sum_t x[e][t] <= cap
		for (int e = 0; e < m.E; ++e) {
			int eid = m.maps.evt_ids[e];
			auto it = init.event_maximum_occurrences.find(eid);
			if (it == init.event_maximum_occurrences.end()) continue;

			const int cap = it->second;

			// (6) If min == max, emit a single equality constraint.
			auto it_min = init.event_minimum_occurrences.find(eid);
			const bool do_equal = (it_min != init.event_minimum_occurrences.end() && it_min->second == cap);

			LinearConstraint c;
			c.sense = do_equal ? '=' : '<';
			c.rhs = cap;

			for (const auto &v : m.maps.x_vars[e]) {
				if (v.idx < 0) continue; // fixed-to-0 start eliminated
				c.terms.push_back({v, 1});
			}

			if (c.terms.empty()) {
				// Avoid empty constraints: interpret as constant constraint "0 (sense) cap".
				if (c.sense == '<') {
					// 0 <= cap is always true for cap >= 0; keep an explicit infeasibility only if cap < 0.
					if (cap < 0) add_constant_guard_constraint('<', cap);
				} else if (c.sense == '=') {
					// 0 == cap is infeasible unless cap == 0.
					if (cap != 0) add_constant_guard_constraint('=', cap);
				}
			} else {
				m.constraints.push_back(std::move(c));
			}

			if (do_equal) skip_min_occurrence_eid.insert(eid);
		}

		// 3.5 Event minimum occurrence floors: sum_t x[e][t] >= min
		for (int e = 0; e < m.E; ++e) {
			int eid = m.maps.evt_ids[e];
			if (skip_min_occurrence_eid.find(eid) != skip_min_occurrence_eid.end()) continue;

			auto it = init.event_minimum_occurrences.find(eid);
			if (it == init.event_minimum_occurrences.end()) continue;

			const int min_req = it->second;

			LinearConstraint c;
			c.sense = '>';
			c.rhs = min_req;

			for (const auto &v : m.maps.x_vars[e]) {
				if (v.idx < 0) continue; // fixed-to-0 start eliminated
				c.terms.push_back({v, 1});
			}

			if (c.terms.empty()) {
				// Avoid empty constraints: interpret as constant constraint "0 >= min_req".
				if (min_req > 0) add_constant_guard_constraint('>', min_req);
			} else {
				m.constraints.push_back(std::move(c));
			}
		}

		// 3.6 Event set occurrence constraints (min/max over a set of event ids)
		if (!init.event_set_maximum_occurrences.empty() || !init.event_set_minimum_occurrences.empty()) {
			std::unordered_map<int,int> evt_id_to_index;
			evt_id_to_index.reserve(m.E);
			for (int e = 0; e < m.E; ++e) { evt_id_to_index[m.maps.evt_ids[e]] = e; }

			auto is_ws = [](char c) -> bool { return c == ' ' || c == '\t' || c == '\n' || c == '\r'; };
			auto parse_set_key = [&](const std::string &k, std::vector<int> &ids) -> bool {
				ids.clear();
				if (k.size() < 2 || k.front() != '{' || k.back() != '}') return false;
				const std::string inner = k.substr(1, k.size() - 2);
				size_t i = 0;
				while (i < inner.size()) {
					while (i < inner.size() && is_ws(inner[i])) ++i;
					if (i >= inner.size()) break;
					size_t j = i;
					while (j < inner.size() && inner[j] != ',') ++j;
					std::string tok = inner.substr(i, j - i);
					size_t a = 0;
					while (a < tok.size() && is_ws(tok[a])) ++a;
					size_t b = tok.size();
					while (b > a && is_ws(tok[b - 1])) --b;
					tok = tok.substr(a, b - a);
					if (tok.empty()) return false;
					char *end = nullptr;
					long v = std::strtol(tok.c_str(), &end, 10);
					if (end != tok.c_str() + tok.size()) return false;
					if (v < INT_MIN || v > INT_MAX) return false;
					ids.push_back(static_cast<int>(v));
					i = j;
					if (i < inner.size()) {
						if (inner[i] != ',') return false;
						++i;
					}
				}
				if (ids.empty()) return false;
				std::sort(ids.begin(), ids.end());
				ids.erase(std::unique(ids.begin(), ids.end()), ids.end());
				return true;
			};

			// (6) Equality collapse for set keys where min == max
			std::unordered_set<std::string> skip_min_set_key;
			skip_min_set_key.reserve(init.event_set_minimum_occurrences.size() * 2 + 1);

			// Max caps: sum_{e in set} sum_t x[e][t] <= cap
			for (const auto &kv : init.event_set_maximum_occurrences) {
				const std::string &k = kv.first;
				const int cap = kv.second;

				// If a matching min exists with same value, emit '=' once.
				auto it_min = init.event_set_minimum_occurrences.find(k);
				const bool do_equal = (it_min != init.event_set_minimum_occurrences.end() && it_min->second == cap);

				std::vector<int> ids;
				if (!parse_set_key(k, ids)) {
					err = "ModelBuilder::build_formulation_A(..):  event_set_maximum_occurrences key not a {..} set key: '" + k + "'";
					return m;
				}

				LinearConstraint c;
				c.sense = do_equal ? '=' : '<';
				c.rhs = cap;

				for (int eid : ids) {
					auto itE = evt_id_to_index.find(eid);
					if (itE == evt_id_to_index.end()) {
						err = "ModelBuilder::build_formulation_A(..):  event_set_maximum_occurrences refers to unknown event id " + std::to_string(eid) + " in set " + k;
						return m;
					}
					const int e_i = itE->second;
					for (int t = 0; t < (int)m.maps.x_vars[e_i].size(); ++t) {
						VarId v = m.maps.x_vars[e_i][t];
						if (v.idx < 0) continue; // fixed-to-0 start eliminated
						c.terms.push_back({v, 1});
					}
				}

				if (c.terms.empty()) {
					if (c.sense == '<') {
						if (cap < 0) add_constant_guard_constraint('<', cap);
					} else if (c.sense == '=') {
						if (cap != 0) add_constant_guard_constraint('=', cap);
					}
				} else {
					m.constraints.push_back(std::move(c));
				}

				if (do_equal) skip_min_set_key.insert(k);
			}

			// Min floors: sum_{e in set} sum_t x[e][t] >= min_req
			for (const auto &kv : init.event_set_minimum_occurrences) {
				const std::string &k = kv.first;
				if (skip_min_set_key.find(k) != skip_min_set_key.end()) continue;

				const int min_req = kv.second;

				std::vector<int> ids;
				if (!parse_set_key(k, ids)) {
					err = "ModelBuilder::build_formulation_A(..):  event_set_minimum_occurrences key not a {..} set key: '" + k + "'";
					return m;
				}

				LinearConstraint c;
				c.sense = '>';
				c.rhs = min_req;

				for (int eid : ids) {
					auto itE = evt_id_to_index.find(eid);
					if (itE == evt_id_to_index.end()) {
						err = "ModelBuilder::build_formulation_A(..):  event_set_minimum_occurrences refers to unknown event id " + std::to_string(eid) + " in set " + k;
						return m;
					}
					const int e_i = itE->second;
					for (int t = 0; t < (int)m.maps.x_vars[e_i].size(); ++t) {
						VarId v = m.maps.x_vars[e_i][t];
						if (v.idx < 0) continue; // fixed-to-0 start eliminated
						c.terms.push_back({v, 1});
					}
				}

				if (c.terms.empty()) {
					if (min_req > 0) add_constant_guard_constraint('>', min_req);
				} else {
					m.constraints.push_back(std::move(c));
				}
			}
		}

		// 3.7 Final resource level constraints at L[r][T+1] (optional)
		for (const auto &kv : init.final_resource_min_levels) {
			const int rid = kv.first;
			auto itR = res_id_to_index.find(rid);
			if (itR == res_id_to_index.end()) {
				err = "ModelBuilder::build_formulation_A(..):  final_resource_min_levels refers to unknown resource id " +
					  std::to_string(rid);
				return m;
			}
			const int rr = itR->second;
			m.constraints.push_back(
				{{{m.maps.L_vars[rr][m.T + 1], 1}},
				 (long long)kv.second,
				 '>'});
		}

		for (const auto &kv : init.final_resource_max_levels) {
			const int rid = kv.first;
			auto itR = res_id_to_index.find(rid);
			if (itR == res_id_to_index.end()) {
				err = "ModelBuilder::build_formulation_A(..):  final_resource_max_levels refers to unknown resource id " +
					  std::to_string(rid);
				return m;
			}
			const int rr = itR->second;
			m.constraints.push_back(
				{{{m.maps.L_vars[rr][m.T + 1], 1}},
				 (long long)kv.second,
				 '<'});
		}

		for (const auto &kv : init.final_resource_levels) {
			const int rid = kv.first;
			auto itR = res_id_to_index.find(rid);
			if (itR == res_id_to_index.end()) {
				err = "ModelBuilder::build_formulation_A(..):  final_resource_levels refers to unknown resource id " +
					  std::to_string(rid);
				return m;
			}
			const int rr = itR->second;
			m.constraints.push_back(
				{{{m.maps.L_vars[rr][m.T + 1], 1}},
				 (long long)kv.second,
				 '='});
		}

		// --------------------------------------------------------------
		// 3.7 Event order precedences (optional)
		//
		// Same semantics as before, but avoids O(T^2) term explosions by
		// introducing prefix-sum variables S_e[i] = sum_{tau<=i} x[e][tau].
		// For times beyond horizon-1, we "saturate" at S_last (matches
		// your original constraints that stop adding terms once tau hits x.size()).
		//
		// IMPORTANT with fixed-to-0 elimination: if x[e][i] is eliminated (VarId{-1}),
		// then it contributes 0 to the prefix sum and is simply omitted from the link constraint.
		// --------------------------------------------------------------
		if (!init.event_order_precedences.empty()) {
			std::unordered_map<int, int> id_to_index;
			id_to_index.reserve((size_t)m.E * 2 + 1);
			for (int e = 0; e < m.E; ++e) id_to_index[m.maps.evt_ids[e]] = e;

			// Determine which events need prefix sums (all deps + antecedents).
			std::unordered_set<int> need_prefix;
			need_prefix.reserve(init.event_order_precedences.size() * 4 + 1);

			for (const auto &kv : init.event_order_precedences) {
				auto itB = id_to_index.find(kv.first);
				if (itB != id_to_index.end()) need_prefix.insert(itB->second);
				for (const auto &rule : kv.second) {
					auto itA = id_to_index.find(rule.antecedent);
					if (itA != id_to_index.end()) need_prefix.insert(itA->second);
				}
			}

			// Build prefix variables only for needed events.
			std::vector<std::vector<VarId>> S_vars(m.E);

			long long S_total = 0;
			for (int e : need_prefix) {
				if (!event_has_any_start[e]) continue; // if no x vars exist, prefix is constant 0
				S_total += (long long)m.maps.x_vars[e].size();
			}
			if (S_total > 0) {
				m.var_domain.reserve(m.var_domain.size() + (size_t)S_total);
				m.var_bounds.reserve(m.var_bounds.size() + (size_t)S_total);
				m.constraints.reserve(m.constraints.size() + (size_t)S_total + 128);
			}

			for (int e : need_prefix) {
				if (!event_has_any_start[e]) continue;

				const int xsz = (int)m.maps.x_vars[e].size();
				if (xsz <= 0) continue;

				S_vars[e].resize(xsz);

				for (int i = 0; i < xsz; ++i) {
					VarId s{var_count++};
					S_vars[e][i] = s;
					m.var_domain.push_back(Domain::Int);
					m.var_bounds.emplace_back(0, (long long)(i + 1));

					// S[i] - S[i-1] - x[i] == 0 (with S[-1] treated as 0)
					LinearConstraint link;
					link.sense = '=';
					link.rhs = 0;

					if (i == 0) {
						link.terms.push_back({S_vars[e][0], 1});
						VarId xi = m.maps.x_vars[e][0];
						if (xi.idx >= 0) link.terms.push_back({xi, -1});
					} else {
						link.terms.push_back({S_vars[e][i], 1});
						link.terms.push_back({S_vars[e][i - 1], -1});
						VarId xi = m.maps.x_vars[e][i];
						if (xi.idx >= 0) link.terms.push_back({xi, -1});
					}
					m.constraints.push_back(std::move(link));
				}
			}

			auto prefix_at_time = [&](int e, int t) -> std::pair<bool, VarId> {
				const int xsz = (int)m.maps.x_vars[e].size();
				if (xsz <= 0) return {false, VarId{-1}};
				if (!event_has_any_start[e]) return {false, VarId{-1}}; // constant 0
				if (S_vars[e].empty()) return {false, VarId{-1}};		// constant 0 (no prefix vars created)
				if (t < 0) return {false, VarId{-1}};					// constant 0
				if (t >= xsz) return {true, S_vars[e][xsz - 1]};
				return {true, S_vars[e][t]};
			};

			for (const auto &kv : init.event_order_precedences) {
				const int dep_id = kv.first;
				const auto &rules = kv.second;

				auto itB = id_to_index.find(dep_id);
				if (itB == id_to_index.end()) {
					err = "ModelBuilder::build_formulation_A(..):  precedence dependent event_id not found: " +
						  std::to_string(dep_id);
					return m;
				}
				const int eB = itB->second;

				// If B has no start variables, precedence constraints are irrelevant.
				if (!event_has_any_start[eB]) continue;

				const auto &xB = m.maps.x_vars[eB];
				if (xB.empty()) continue; // (horizon 0)

				for (const auto &rule : rules) {
					auto itA = id_to_index.find(rule.antecedent);
					if (itA == id_to_index.end()) {
						err = "ModelBuilder::build_formulation_A(..):  precedence antecedent event_id not found: " +
							  std::to_string(rule.antecedent);
						return m;
					}
					const int eA = itA->second;

					const int durA = ed.events[eA].duration;
					const int cutoff = (rule.delay >= 0) ? rule.delay : durA;

					if (rule.one_time_gate) {
						// One-time gate:
						// xB[t] <= sum_{tau<=t-cutoff} xA[tau]
						for (int t = 0; t < (int)xB.size(); ++t) {
							VarId xb = xB[t];
							if (xb.idx < 0) continue; // xB[t] fixed to 0 (eliminated)

							LinearConstraint c;
							c.sense = '<';
							c.rhs = 0;

							c.terms.push_back({xb, 1});

							const int limit = t - cutoff;
							auto rhs = prefix_at_time(eA, limit);
							if (rhs.first) {
								c.terms.push_back({rhs.second, -1});
							}
							// else RHS is constant 0: xb <= 0

							m.constraints.push_back(std::move(c));
						}
					} else {
						// Per-start counting:
						// sum_{tau<=t} xB[tau] <= sum_{tau<=t-cutoff} xA[tau], for t=0..T
						for (int t = 0; t <= m.T; ++t) {
							const int limit = t - cutoff;

							// LHS: prefix sum of B up to t (saturate at last)
							auto lhs = prefix_at_time(eB, t);
							if (!lhs.first) {
								// prefix(B, t) is constant 0 -> constraint is always satisfied
								continue;
							}

							LinearConstraint c;
							c.sense = '<';
							c.rhs = 0;

							c.terms.push_back({lhs.second, 1});

							// RHS: prefix sum of A up to limit (or 0 if limit < 0)
							auto rhs = prefix_at_time(eA, limit);
							if (rhs.first) {
								c.terms.push_back({rhs.second, -1});
							}
							// else RHS is constant 0

							m.constraints.push_back(std::move(c));
						}
					}
				}
			}
		}

		//--------------------------------------------------------------
		// 4. Objective: gain utility every time an event start decision x[e][t] is set to 1.
		//--------------------------------------------------------------
		m.objective.reserve((size_t)(x_total + y_total + 16));
		for (int e = 0; e < m.E; ++e) {
			const auto &ev = ed.events[e];

			if (ev.max_utility >= 0) {
				const int cap_count = (ev.utility > 0) ? (ev.max_utility / ev.utility) : 0;
				VarId y{var_count++};
				m.var_domain.push_back(Domain::Int);
				m.var_bounds.emplace_back(0, cap_count);

				// y_e <= sum_t x[e,t]   (skip eliminated x vars; they are fixed to 0)
				LinearConstraint c;
				c.sense = '<';
				c.rhs = 0;
				c.terms.reserve(m.maps.x_vars[e].size() + 1);
				c.terms.push_back({y, 1});
				for (const auto &xv : m.maps.x_vars[e]) {
					if (xv.idx < 0) continue;
					c.terms.push_back({xv, -1});
				}
				m.constraints.push_back(std::move(c));

				m.objective.push_back({y, ev.utility});
				continue;
			}

			for (int t = 0; t < (int)m.maps.x_vars[e].size(); ++t) {
				VarId xv = m.maps.x_vars[e][t];
				if (xv.idx < 0) continue; // eliminated fixed-to-0 start
				m.objective.push_back({xv, ev.utility});
			}
		}
		m.maximize = true;

		return m;
	}
};

#endif
