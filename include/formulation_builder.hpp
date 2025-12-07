#ifndef FORMULATION_BUILDER_HPP
#define FORMULATION_BUILDER_HPP

#include <algorithm>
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
		int var_count = 0;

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

		m.maps.x_vars.resize(m.E);
		for (int e = 0; e < m.E; ++e) {
			const auto &ev = ed.events[e];
			int horizon = m.T - ev.duration + 1;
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
		// Initial resource levels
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

		// Dynamics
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

		// Envelope: min_r  <= L[r,t] <= max_r
		for (int r = 0; r < m.R; ++r) {
			const auto &res = rd.resources[r];
			for (int t = 0; t <= m.T + 1; ++t) {
				m.constraints.push_back( {{{m.maps.L_vars[r][t], 1}}, res.max, '<'});
				m.constraints.push_back( {{{m.maps.L_vars[r][t], 1}}, res.min, '>'});
			}
		}

		// No self-overlap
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

