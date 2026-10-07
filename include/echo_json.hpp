#ifndef ECHO_JSON_HPP
#define ECHO_JSON_HPP

#include "problem_statement.hpp"

namespace echo {
// Echo and the solver accept exactly the same model schema and semantics.
inline bool from_json(const json11::Json &value, ProblemStatement &out, std::string &err) {
    return ProblemStatement::from_json(value, out, err);
}
} // namespace echo

#endif
