#include "cooperative_facts.hpp"
#include "ortools/sat/model.h"
#include <iostream>
#include <random>
#include <stdexcept>

namespace {
using namespace orcas_cp_sat;
namespace sat = operations_research::sat;
void require(bool condition, const char* why) {
    if (!condition) throw std::runtime_error(why);
}
void variable(FactModel& m, int lo, int hi) {
    auto* v = m.add_variables();
    v->add_domain(lo); v->add_domain(hi);
}
void row(FactModel& m, std::initializer_list<std::pair<int,int>> terms, int lo, int hi) {
    auto* r = m.add_constraints()->mutable_linear();
    for (auto [i,c] : terms) { r->add_vars(i); r->add_coeffs(c); }
    r->add_domain(lo); r->add_domain(hi);
}

void oracle() {
    std::mt19937 g(20261202);
    for (int k = 0; k < 100; ++k) {
        FactModel m;
        for (int i = 0; i < 4; ++i) variable(m,0,1);
        variable(m,-2,2);
        for (int j = 0; j < 5; ++j) {
            auto* r = m.add_constraints()->mutable_linear();
            for (int i = 0; i < 5; ++i) {
                int c = static_cast<int>(g() % 7) - 3;
                if (c) { r->add_vars(i); r->add_coeffs(c); }
            }
            int lower = static_cast<int>(g() % 8) - 5;
            r->add_domain(lower); r->add_domain(lower + static_cast<int>(g() % 7));
        }
        std::array<int,5> objective{};
        for (int i = 0; i < 5; ++i) {
            objective[i] = 2 * static_cast<int>(g() % 4) - 3;
            m.mutable_objective()->add_vars(i);
            m.mutable_objective()->add_coeffs(objective[i]);
        }
        m.mutable_objective()->set_scaling_factor(-3.0);
        m.mutable_objective()->set_offset(100.0);
        FactVerifier verify(m);
        std::vector<std::array<int,5>> feasible;
        for (int mask = 0; mask < 16; ++mask) for (int x = -2; x <= 2; ++x) {
            std::array<int,5> v{mask&1, (mask>>1)&1, (mask>>2)&1, (mask>>3)&1, x};
            bool ok = true;
            for (const auto& c : m.constraints()) {
                int sum = 0;
                const auto& r = c.linear();
                for (int j = 0; j < r.vars_size(); ++j) sum += r.coeffs(j)*v[r.vars(j)];
                if (sum < r.domain(0) || sum > r.domain(1)) ok = false;
            }
            if (ok) feasible.push_back(v);
        }
        for (int i = 0; i < 5; ++i) for (int x = -2; x <= 2; ++x) {
            const bool lb = verify.bound(i, x, true), ub = verify.bound(i, x, false);
            for (const auto& v : feasible) {
                require(!lb || v[i] >= x, "false lower bound against oracle");
                require(!ub || v[i] <= x, "false upper bound against oracle");
            }
        }
        auto cost = [&](const std::array<int,5>& v) {
            int value = 0;
            for (int i=0; i<5; ++i) value += v[i]*objective[i];
            return value;
        };
        FactVerifier conditional(m, true);
        std::set<int, std::greater<int>> incumbent_values;
        for (const auto& v : feasible) incumbent_values.insert(cost(v));
        for (int guard : incumbent_values) {
            require(conditional.limit_to_incumbent(guard), "verifier lost a witness");
            for (int i=0; i<5; ++i) for (int value=-2; value<=2; ++value) {
                const bool lb = conditional.bound(i,value,true), ub = conditional.bound(i,value,false);
                for (const auto& v : feasible) if (cost(v) <= guard) {
                    require(!lb || v[i] >= value, "conditional lower bound lost an eligible assignment");
                    require(!ub || v[i] <= value, "conditional upper bound lost an eligible assignment");
                }
            }
        }
        for (int a = -4; a < 4; ++a) for (int b = -4; b < 4; ++b) {
            if (!verify.clause(a,b)) continue;
            for (const auto& v : feasible) require(
                (v[fact_index(a)] != (a < 0)) || (v[fact_index(b)] != (b < 0)),
                "false learned clause against oracle");
        }
    }
}

void scoped_domains() {
    FactModel left, right;
    for (int i = 0; i < 3; ++i) variable(left, 0, 1);
    row(left, {{0,1}, {1,1}}, 1, 1);
    row(left, {{0,1}, {2,1}}, 1, 1);
    right = left;
    left.mutable_variables(0)->set_domain(1,0);
    right.mutable_variables(0)->set_domain(0,1);
    // The same encoding is used in two sibling regions. x0=0 implies
    // x1=x2=1 on the left, while x0=1 requires x1=x2=0 on the right.
    sat::SharedBoundsManager l(left), r(right);
    sat::SharedClausesManager rc(true);
    SolveOptions opts;
    opts.share_variable_bounds = opts.share_clauses = true;
    SharedSearchFacts left_facts;
    opts.on_shared_facts = [&](const auto& f){ left_facts = f; };
    FactExchange sender(left,left,{},nullptr,&l,nullptr,opts);
    l.ReportPotentialNewBounds("left", {1}, {1}, {1}); l.Synchronize();
    SharedSearchStats s, imported;
    sender.publish(s);
    require(left_facts.bounds.size() == 1, "sibling donor failed to publish a certified fixation");
    left_facts.clauses = {{1,2}};
    FactExchange receiver(right,right,{},nullptr,&r,&rc,opts);
    receiver.accept(left_facts,imported);
    require(imported.mismatched_facts == 0 && imported.imported_variable_bounds == 0 &&
            imported.imported_clauses == 0, "sibling deductions crossed an incompatible decision");
}

void split_certificate() {
    // Three binary choices under x=1 must differ pairwise. Row propagation
    // leaves every value initially possible; the exhaustive 0/1 split closes both branches.
    FactModel m;
    for (int i = 0; i < 4; ++i) variable(m, 0, 1);
    for (auto [a,b] : {std::pair{1,2}, {2,3}, {1,3}}) {
        row(m, {{0,-1},{a,1},{b,1}}, 0, 2);
        row(m, {{0,1},{a,1},{b,1}}, 0, 2);
    }
    FactVerifier verifier(m);
    require(verifier.bound(0,0,false), "reverse propagation failed to close the odd cycle");
    require(!verifier.bound(1,0,false), "bounded proof forced an arbitrary coloring");
}

void guarded_native_domains() {
    FactModel m;
    for (int i=0;i<3;++i) variable(m,0,1);
    auto* obj=m.mutable_objective();
    obj->add_vars(0); obj->add_coeffs(1); obj->add_vars(1); obj->add_coeffs(-2);
    obj->set_offset(100); obj->set_scaling_factor(-3);
    sat::Model native;
    auto* response = native.GetOrCreate<sat::SharedResponseManager>();
    response->InitializeObjective(m);
    sat::SharedBoundsManager bounds(m);
    SolveOptions opts;
    opts.share_variable_bounds = true;
    opts.on_shared_facts = [](const SharedSearchFacts&) {
        throw std::runtime_error("local conditional bound leaked as an exported fact");
    };
    FactExchange receiver(m,m,{},&native,&bounds,nullptr,opts,response);
    SharedSearchFacts incoming;
    incoming.identity = fact_identity(m);
    incoming.suggestions = {{0,0,0},{1,1,1},{2,0,0}};
    SharedSearchStats stats;
    receiver.accept(incoming,stats);
    require(stats.imported_conditional_bounds == 0, "accepted a guess before any local witness");
    require(response->NewSolution({1,1,1}, "local") != nullptr, "missing native incumbent");
    receiver.publish(stats);
    require(stats.imported_conditional_bounds == 1 && stats.imported_variable_bounds == 1 &&
            stats.conditional_probes == 3 && stats.conditional_proofs == 1,
            "failed to infer x1=1 or removed the incumbent");
    require(response->NewSolution({0,1,1}, "improved") != nullptr,"missing improved witness");
    receiver.publish(stats);
    require(stats.imported_conditional_bounds == 2 && stats.imported_variable_bounds == 2 &&
            stats.conditional_probes == 5 && stats.conditional_proofs == 2 && stats.suggestions_already_known == 1,
            "failed to use improved inner objective for x0=0");
    bounds.Synchronize();
    receiver.publish(stats);
    std::vector<operations_research::Domain> observed(3,operations_research::Domain(0,1));
    bounds.UpdateDomains(&observed);
    require(observed[0] == operations_research::Domain(0) &&
            observed[1] == operations_research::Domain(1) &&
            observed[2] == operations_research::Domain(0,1),"guarded bounds changed an unconstrained variable");
}

void native_exchange() {
    FactModel source;
    for (int i = 0; i < 4; ++i) variable(source,0,1);
    row(source, {{0,1}, {1,1}}, 0, 1);
    row(source, {{2,3}, {3,1}}, 0, 2);
    variable(source,0,5);
    row(source, {{4,1}}, 0, 0);
    source.mutable_objective()->add_vars(0);
    source.mutable_objective()->add_coeffs(1);
    // A source worker claims x2 cannot be one (valid). It also proposes the
    // optimum-preserving assignment x0=0, which the verifier must reject.
    sat::SharedBoundsManager b1(source), b2(source);
    sat::SharedClausesManager c1(true), c2(true);
    SolveOptions opts;
    opts.share_variable_bounds = opts.share_clauses = true;
    SharedSearchFacts received;
    opts.on_shared_facts = [&](const auto& f) { received = f; };
    FactExchange sender(source, source, {}, nullptr, &b1, &c1, opts);
    const int writer = c1.RegisterNewId(false);
    c1.AddBinaryClause(writer, ~0, ~1);
    c1.AddBinaryClause(writer, 0, 1);
    b1.ReportPotentialNewBounds("local", {2,0}, {0,0}, {0,0});
    b1.Synchronize();
    SharedSearchStats sent, used;
    sender.publish(sent);
    require(received.bounds.size() == 1 && std::get<0>(received.bounds[0]) == 2, "bound filtering");
    require(received.clauses.size() == 1, "clause filtering");
    FactExchange receiver(source, source, {}, nullptr, &b2, &c2, opts);
    const int reader_b = b2.RegisterNewId(), reader_c = c2.RegisterNewId(false);
    receiver.accept(received, used);
    b2.Synchronize();
    std::vector<int> vars;
    std::vector<std::int64_t> lo, hi;
    b2.GetChangedBounds(reader_b, &vars, &lo, &hi);
    std::vector<std::pair<int,int>> clauses;
    c2.GetUnseenBinaryClauses(reader_c, &clauses);
    require(vars.size() == 1 && vars[0] == 2 && hi[0] == 0, "receiver native domain did not tighten");
    require(clauses.size() == 1, "receiver native clause not available");
    require(used.imported_variable_bounds == 1 && used.imported_clauses == 1, "effective import counts");
    receiver.accept(received, used);
    require(used.imported_variable_bounds == 1 && used.imported_clauses == 1, "double-counted import");
    auto altered = received;
    altered.bounds = {{0,0,0}};
    altered.clauses = {{0,1}, {~4,1}};
    receiver.accept(altered, used);
    require(used.imported_variable_bounds == 1 && used.imported_clauses == 1, "unverified import");
    altered.identity += "wrong";
    receiver.accept(altered, used);
    require(used.mismatched_facts == 1, "model mismatch ignored");
}
}

int main() {
    oracle();
    split_certificate();
    scoped_domains();
    native_exchange();
    guarded_native_domains();
    std::cout << "Cooperative domain and clause proof checks passed\n";
}
