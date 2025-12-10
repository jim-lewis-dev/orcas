#ifndef FORMULATION_BUILDER_HPP
#define FORMULATION_BUILDER_HPP

#include <algorithm>
#include <unordered_map>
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

		//--------------------------------------------------------------
		// 2. Create variables
		//--------------------------------------------------------------

		// Helper: true if starting this event at t_start would overlap any forbidden interval.
		auto is_forbidden_start = [&](int event_id, int t_start, int duration) -> bool {
			auto it = init.event_time_restrictions.find(event_id);
			if (it == init.event_time_restrictions.end()) return false;

			int start_t = t_start;
			int end_t = t_start + duration;

			for (const auto &iv : it->second) {
				int a = iv.first;
				int b = iv.second;
				// overlap test for half-open intervals
				if (start_t < b && a < end_t) {
					return true;
				}
			}
			return false;
		};

		int var_count = 0;
		m.maps.x_vars.resize(m.E);
		for (int e = 0; e < m.E; ++e) {
			const auto &ev = ed.events[e];

			//int horizon = m.T - ev.duration + 1;
			// add support for zero duration event horizons
			int horizon = 0;
			// TODO maybe clean-up, this if/else looks the same in both cases
			if (ev.duration > 0) {
				// Standard case: event occupies intervals [t, t+duration),
				// last valid start is t = T - duration.
				horizon = m.T - ev.duration + 1;
			} else {
				// duration == 0: instantaneous event at a boundary t,
				// we allow t = 0..T (only duration zero events can start at t=T)
				horizon = m.T+1;
			}

			if (horizon < 0) {
				err = "ModelBuilder::build_formulation_A(..):  event duration > simulation duration";
				return m;
			}

			m.maps.x_vars[e].resize(horizon);
			for (int t = 0; t < horizon; ++t) {
				VarId v{var_count++};
				m.maps.x_vars[e][t] = v;
				m.var_domain.push_back(Domain::Binary);

				if (is_forbidden_start(ev.id, t, ev.duration)) {
					m.var_bounds.emplace_back(0, 0); // keep this; harmless if backend honors it

					// Backend-proof enforcement: x[e][t] == 0
					LinearConstraint z;
					z.sense = '=';
					z.rhs = 0;
					z.terms.push_back({v, 1});
					m.constraints.push_back(std::move(z));
				} else {
					m.var_bounds.emplace_back(0, 1);
				}
			}

		}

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

		// 3.1 Dynamics
		// L[r][T+1] - L[r][T] = (event deltas that land at boundary T)
		for (int r = 0; r < m.R; ++r) {
			for (int t = 0; t <= m.T; ++t) {
				LinearConstraint c;
				c.sense = '=';
				c.terms.push_back({m.maps.L_vars[r][t + 1], 1});
				c.terms.push_back({m.maps.L_vars[r][t],	-1});

				// Add event effects at this boundary.
				// If event e started at time (t - k), apply deltas[k] to resource r at time t.
				for (int e = 0; e < m.E; ++e) {
					const auto &ev = ed.events[e];
					auto it = ev.resource_use.find(m.maps.res_ids[r]);
					if (it == ev.resource_use.end()) continue;
					const auto &deltas = it->second;

					// We now support D+1 entries in deltas and treat all
					// of them as standard per-step contributions.
					for (int k = 0; k < (int)deltas.size(); ++k) {
						int tau = t - k;
						if (tau < 0 || tau >= (int)m.maps.x_vars[e].size())
							continue;
						int val = deltas[k];
						if (val == 0) continue; // skip no-ops
						c.terms.push_back({m.maps.x_vars[e][tau], -val});
					}
				}
				c.rhs = 0;
				m.constraints.push_back(std::move(c));
			}
		}

		// 3.2 Envelope: min_r  <= L[r,t] <= max_r
		for (int r = 0; r < m.R; ++r) {
			const auto &res = rd.resources[r];
			for (int t = 0; t <= m.T + 1; ++t) {
				m.constraints.push_back( {{{m.maps.L_vars[r][t], 1}}, res.max, '<'});
				m.constraints.push_back( {{{m.maps.L_vars[r][t], 1}}, res.min, '>'});
			}
		}

		// 3.3 No self-overlap
		for (int e = 0; e < m.E; ++e) {
			const auto &ev = ed.events[e];
			for (int t = 0; t < m.T; ++t) {
				LinearConstraint c;
				c.sense = '<';
				c.rhs = 1;
				for (int tau = std::max(0, t - ev.duration + 1); tau <= std::min(t, (int)m.maps.x_vars[e].size() - 1); ++tau) {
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
			for (const auto &v : m.maps.x_vars[e]) {
				c.terms.push_back({v, 1});
			}
			m.constraints.push_back(std::move(c));
		}

		// --------------------------------------------------------------
		// 3.6 Event order precedences (optional)
		//
		// Semantics per dependent event B:
		//	Rule: antecedent A
		//		- If delay is omitted: B starts require A to have finished (cutoff = duration(A)).
		//		- If delay is present: B starts require A to have started at least delay ticks earlier.
		//
		//	one_time_gate:
		//		- false (default): per-start counting using prefix-sum constraints
		//			sum_{tau<=t} xB[tau] <= sum_{tau<=t-cutoff} xA[tau]
		//		- true: one-time gate
		//			xB[t] <= sum_{tau<=t-cutoff} xA[tau]
		// --------------------------------------------------------------
		if (!init.event_order_precedences.empty()) {
			std::unordered_map<int, int> id_to_index;
			id_to_index.reserve(ed.events.size());

			for (int e = 0; e < m.E; ++e) {
				id_to_index[m.maps.evt_ids[e]] = e;
			}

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

				for (const auto &rule : rules) {
					auto itA = id_to_index.find(rule.antecedent);
					if (itA == id_to_index.end()) {
						err = "ModelBuilder::build_formulation_A(..):  precedence antecedent event_id not found: " +
							  std::to_string(rule.antecedent);
						return m;
					}
					const int eA = itA->second;
					const auto &xA = m.maps.x_vars[eA];

					const int durA = ed.events[eA].duration;
					const int cutoff = (rule.delay >= 0) ? rule.delay : durA;

					if (rule.one_time_gate) {
						// One-time gate: each start of B at t requires at least one A start
						// at or before (t - cutoff).
						for (int t = 0; t < (int)xB.size(); ++t) {
							LinearConstraint c;
							c.sense = '<';
							c.rhs = 0;

							c.terms.push_back({xB[t], 1});

							const int limit = t - cutoff;
							for (int tau = 0; tau <= limit && tau < (int)xA.size(); ++tau) {
								c.terms.push_back({xA[tau], -1});
							}

							m.constraints.push_back(std::move(c));
						}
					} else {
						// Per-start counting: prefix sums.
						// For each time t, total B starts up to t cannot exceed
						// total A starts up to (t - cutoff).
						for (int t = 0; t <= m.T; ++t) {
							LinearConstraint c;
							c.sense = '<';
							c.rhs = 0;

							for (int tau = 0; tau <= t && tau < (int)xB.size(); ++tau) {
								c.terms.push_back({xB[tau], 1});
							}

							const int limit = t - cutoff;
							for (int tau = 0; tau <= limit && tau < (int)xA.size(); ++tau) {
								c.terms.push_back({xA[tau], -1});
							}

							if (!c.terms.empty()) {
								m.constraints.push_back(std::move(c));
							}
						}
					}
				}
			}
		}

		//--------------------------------------------------------------
		// 4. Objective: gain utility every time an event start decision x[e][t] is set to 1.
		//--------------------------------------------------------------
		m.objective.reserve(100);
		for (int e = 0; e < m.E; ++e) {
			const auto &ev = ed.events[e];
			for (int t = 0; t < (int)m.maps.x_vars[e].size(); ++t) {
				m.objective.push_back({m.maps.x_vars[e][t], ev.utility});
			}
		}
		m.maximize = true;

		return m;
	}
};

#endif
