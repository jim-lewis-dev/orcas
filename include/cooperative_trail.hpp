#ifndef ORCAS_COOPERATIVE_TRAIL_HPP
#define ORCAS_COOPERATIVE_TRAIL_HPP

#include "json11.hpp"
#include "solver_api.hpp"

namespace cooperative_trail {

using Wide = __int128_t;
using Bounds = std::vector<std::pair<long long, long long>>;

// Propagate sign * row <= sign * rhs. Each residual uses its own row-entry
// snapshot; repeated occurrences of a variable therefore remain sound.
inline bool propagate_row(const LinearConstraint &row, int sign, Bounds &bounds,
                          bool &changed) {
    Wide minimum = 0;
    std::vector<Wide> contributions;
    contributions.reserve(row.terms.size());
    for (const auto &term : row.terms) {
        const auto [lo, hi] = bounds.at(term.v.idx);
        const Wide a = Wide(sign) * term.coef;
        const Wide least = a * (a >= 0 ? lo : hi);
        contributions.push_back(least);
        minimum += least;
    }
    const Wide slack = Wide(sign) * row.rhs - minimum;
    if (slack < 0) return false;
    for (size_t i = 0; i < row.terms.size(); ++i) {
        const auto &term = row.terms[i];
        const Wide a = Wide(sign) * term.coef;
        if (a == 0) continue;
        const Wide origin = contributions[i] / a;
        auto &[lo, hi] = bounds.at(term.v.idx);
        if (a > 0) {
            const Wide limit = origin + slack / a;
            if (limit < lo) return false;
            if (limit < hi) {
                hi = static_cast<long long>(limit);
                changed = true;
            }
        } else {
            const Wide limit = origin - slack / (-a);
            if (limit > hi) return false;
            if (limit > lo) {
                lo = static_cast<long long>(limit);
                changed = true;
            }
        }
    }
    return true;
}

// Export a bounded prefix of verified implications of this region. This is a
// linear-propagation trail in original ORCAS coordinates, not a CP-SAT CDCL
// trail. Branch decisions already present in the incoming domain are omitted.
inline json11::Json derive(const NeutralModel &model) {
    Bounds bounds = model.var_bounds;
    for (int pass = 0; pass < 6; ++pass) {
        bool changed = false;
        for (const auto &row : model.constraints) {
            if ((row.sense == '<' || row.sense == '=') &&
                !propagate_row(row, 1, bounds, changed)) return json11::Json::array{};
            if ((row.sense == '>' || row.sense == '=') &&
                !propagate_row(row, -1, bounds, changed)) return json11::Json::array{};
        }
        if (!changed) break;
    }
    json11::Json::array tightened;
    constexpr long long exact = 9007199254740991LL;
    for (size_t i = 0; i < bounds.size() && tightened.size() < 128; ++i) {
        const auto [lo, hi] = bounds[i];
        if (bounds[i] != model.var_bounds[i] && lo >= -exact && hi <= exact)
            tightened.emplace_back(json11::Json::array{static_cast<int>(i), static_cast<double>(lo),
                                                       static_cast<double>(hi)});
    }
    return tightened;
}

} // namespace cooperative_trail
#endif
