#ifndef FORMULATION_BUILDER_HPP
#define FORMULATION_BUILDER_HPP

#include <algorithm>
#include <unordered_map>
#include <unordered_set>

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
				if (a >= end_t) break;		  // past any possible overlap
				if (start_t < b && a < end_t) { // overlap test for half-open intervals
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
				horizon = m.T - ev.duration + 1;
			} else {
				// duration == 0: instantaneous event at a boundary t,
				// we allow t = 0..T (only duration zero events can start at t=T)
				horizon = m.T + 1;
			}
			if (horizon < 0) {
				err = "ModelBuilder::build_formulation_A(..):  event duration > simulation duration";
				return m;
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
		const long long base_constraints_reserve =
			(long long)m.R +						 // initial
			(long long)m.R * (long long)(m.T + 1) +   // dynamics
			(long long)m.R * (long long)(m.T + 2) * 2 // envelope
			+ (long long)m.E * 4 + 256;
		m.constraints.reserve((size_t)std::max(0LL, base_constraints_reserve));

		int var_count = 0;

		// x[e][t]
		m.maps.x_vars.resize(m.E);
		for (int e = 0; e < m.E; ++e) {
			const auto &ev = ed.events[e];
			const int horizon = horizons[e];

			m.maps.x_vars[e].resize(horizon);

			// Batch forbidden starts: collect forbidden vars, then one constraint sum <= 0.
			std::vector<VarId> forbidden_vars;
			forbidden_vars.reserve(16);

			for (int t = 0; t < horizon; ++t) {
				VarId v{var_count++};
				m.maps.x_vars[e][t] = v;
				m.var_domain.push_back(Domain::Binary);

				if (is_forbidden_start(ev.id, t, ev.duration)) {
					m.var_bounds.emplace_back(0, 0); // keep (harmless if backend honors it)
					forbidden_vars.push_back(v);
				} else {
					m.var_bounds.emplace_back(0, 1);
				}
			}

			// Backend-proof enforcement for all forbidden starts at once:
			// sum_{t in forbidden} x[e][t] <= 0  ==> every forbidden x[e][t] == 0 (binary)
			if (!forbidden_vars.empty()) {
				LinearConstraint z;
				z.sense = '<';
				z.rhs = 0;
				z.terms.reserve(forbidden_vars.size());
				for (const auto &v : forbidden_vars) z.terms.push_back({v, 1});
				m.constraints.push_back(std::move(z));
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
						c.terms.push_back({m.maps.x_vars[e][tau], -val});
					}
				}

				m.constraints.push_back(std::move(c));
			}
		}

		// 3.2 Envelope: min_r  <= L[r,t] <= max_r
		for (int r = 0; r < m.R; ++r) {
			const auto &res = rd.resources[r];
			for (int t = 0; t <= m.T + 1; ++t) {
				m.constraints.push_back({{{m.maps.L_vars[r][t], 1}}, res.max, '<'});
				m.constraints.push_back({{{m.maps.L_vars[r][t], 1}}, res.min, '>'});
			}
		}

		// 3.3 No self-overlap
		for (int e = 0; e < m.E; ++e) {
			const auto &ev = ed.events[e];
			// If max occurrences for this event is <= 1, self-overlap constraints are redundant.
			auto it_cap = init.event_maximum_occurrences.find(ev.id);
			if (it_cap != init.event_maximum_occurrences.end() && it_cap->second <= 1) {
				continue;
			}
			for (int t = 0; t < m.T; ++t) {
				LinearConstraint c;
				c.sense = '<';
				c.rhs = 1;

				const int lo = std::max(0, t - ev.duration + 1);
				const int hi = std::min(t, (int)m.maps.x_vars[e].size() - 1);
				for (int tau = lo; tau <= hi; ++tau) {
					c.terms.push_back({m.maps.x_vars[e][tau], 1});
				}
				if (!c.terms.empty()) {
					m.constraints.push_back(std::move(c));
				}
			}
		}

		// 3.4 Event maximum occurrence caps: sum_t x[e][t] <= cap
		for (int e = 0; e < m.E; ++e) {
			int eid = m.maps.evt_ids[e];
			auto it = init.event_maximum_occurrences.find(eid);
			if (it == init.event_maximum_occurrences.end()) continue;
			int cap = it->second;
			LinearConstraint c;
			c.sense = '<';
			c.rhs = cap;
			c.terms.reserve(m.maps.x_vars[e].size());
			for (const auto &v : m.maps.x_vars[e]) {
				c.terms.push_back({v, 1});
			}
			m.constraints.push_back(std::move(c));
		}

		// 3.5 Event minimum occurrence floors: sum_t x[e][t] >= min
		for (int e = 0; e < m.E; ++e) {
			int eid = m.maps.evt_ids[e];
			auto it = init.event_minimum_occurrences.find(eid);
			if (it == init.event_minimum_occurrences.end()) continue;
			int min_req = it->second;
			LinearConstraint c;
			c.sense = '>';
			c.rhs = min_req;
			c.terms.reserve(m.maps.x_vars[e].size());
			for (const auto &v : m.maps.x_vars[e]) {
				c.terms.push_back({v, 1});
			}
			m.constraints.push_back(std::move(c));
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

			// Max caps: sum_{e in set} sum_t x[e][t] <= cap
			for (const auto &kv : init.event_set_maximum_occurrences) {
				const std::string &k = kv.first;
				const int cap = kv.second;
				std::vector<int> ids;
				if (!parse_set_key(k, ids)) {
					err = "ModelBuilder::build_formulation_A(..):  event_set_maximum_occurrences key not a {..} set key: '" + k + "'";
					return m;
				}
				LinearConstraint c;
				c.sense = '<';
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
						if (v.idx < 0) continue;
						c.terms.push_back({v, 1});
					}
				}
				m.constraints.push_back(std::move(c));
			}

			// Min floors: sum_{e in set} sum_t x[e][t] >= min_req
			for (const auto &kv : init.event_set_minimum_occurrences) {
				const std::string &k = kv.first;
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
						if (v.idx < 0) continue;
						c.terms.push_back({v, 1});
					}
				}
				if (c.terms.empty() && min_req > 0) {
					err = "ModelBuilder::build_formulation_A(..):  event_set_minimum_occurrences min_req > 0 but set has no allowed starts: " + k;
					return m;
				}
				m.constraints.push_back(std::move(c));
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
		// Semantics per dependent event B:
		//  Rule: antecedent A
		//	  - If delay is omitted: B starts require A to have finished (cutoff = duration(A)).
		//	  - If delay is present: B starts require A to have started at least delay ticks earlier.
		//  one_time_gate:
		//	  - false (default): per-start counting using prefix-sum constraints
		//		  sum_{tau<=t} xB[tau] <= sum_{tau<=t-cutoff} xA[tau]
		//	  - true: one-time gate
		//		  xB[t] <= sum_{tau<=t-cutoff} xA[tau]

		// Same semantics as before, but avoids O(T^2) term explosions by
		// introducing prefix-sum variables S_e[i] = sum_{tau<=i} x[e][tau].
		// For times beyond horizon-1, we "saturate" at S_last (matches
		// your original constraints that stop adding terms once tau hits x.size()).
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
			for (int e : need_prefix) S_total += (long long)m.maps.x_vars[e].size();
			if (S_total > 0) {
				m.var_domain.reserve(m.var_domain.size() + (size_t)S_total);
				m.var_bounds.reserve(m.var_bounds.size() + (size_t)S_total);
				m.constraints.reserve(m.constraints.size() + (size_t)S_total + 128);
			}

			for (int e : need_prefix) {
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
						link.terms.push_back({m.maps.x_vars[e][0], -1});
					} else {
						link.terms.push_back({S_vars[e][i], 1});
						link.terms.push_back({S_vars[e][i - 1], -1});
						link.terms.push_back({m.maps.x_vars[e][i], -1});
					}
					m.constraints.push_back(std::move(link));
				}
			}

			auto prefix_at_time = [&](int e, int t) -> std::pair<bool, VarId> {
				const int xsz = (int)m.maps.x_vars[e].size();
				if (xsz <= 0) return {false, VarId{-1}};
				if (t < 0) return {false, VarId{-1}}; // means constant 0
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
				const auto &xB = m.maps.x_vars[eB];
				if (xB.empty()) continue; // matches old behavior: no x => no precedence constraints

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
						// One-time gate: each start of B at t requires at least one A start
						// at or before (t - cutoff).
						// xB[t] <= sum_{tau<=t-cutoff} xA[tau]
						for (int t = 0; t < (int)xB.size(); ++t) {
							LinearConstraint c;
							c.sense = '<';
							c.rhs = 0;

							c.terms.push_back({xB[t], 1});

							const int limit = t - cutoff;
							auto rhs = prefix_at_time(eA, limit);
							if (rhs.first) {
								c.terms.push_back({rhs.second, -1});
							}
							// else rhs is 0 constant: xB[t] <= 0

							m.constraints.push_back(std::move(c));
						}
					} else {
						// Per-start counting: prefix sums.
						// For each time t, total B starts up to t cannot exceed
						// total A starts up to (t - cutoff).
						// sum_{tau<=t} xB[tau] <= sum_{tau<=t-cutoff} xA[tau], for t=0..T
						for (int t = 0; t <= m.T; ++t) {
							const int limit = t - cutoff;

							// LHS: prefix sum of B up to t (saturate at last)
							auto lhs = prefix_at_time(eB, t);
							if (!lhs.first) continue; // should not happen since xB non-empty

							LinearConstraint c;
							c.sense = '<';
							c.rhs = 0;

							c.terms.push_back({lhs.second, 1});

							// RHS: prefix sum of A up to limit (or 0 if limit < 0)
							auto rhs = prefix_at_time(eA, limit);
							if (rhs.first) {
								c.terms.push_back({rhs.second, -1});
							}
							// else rhs is 0 constant: lhs <= 0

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

				// y_e <= sum_t x[e,t]
				LinearConstraint c;
				c.sense = '<';
				c.rhs = 0;
				c.terms.reserve(m.maps.x_vars[e].size() + 1);
				c.terms.push_back({y, 1});
				for (const auto &xv : m.maps.x_vars[e]) {
					c.terms.push_back({xv, -1});
				}
				m.constraints.push_back(std::move(c));

				m.objective.push_back({y, ev.utility});
				continue;
			}

			for (int t = 0; t < (int)m.maps.x_vars[e].size(); ++t)
				m.objective.push_back({m.maps.x_vars[e][t], ev.utility});
		}
		m.maximize = true;

		return m;
	}
};

#endif

