# Third-party software

ORCAS source is provided under the [MIT License](LICENSE). Third-party software
keeps its own copyright notices and license terms.

## Bundled source

`third_party/json11/json11.cpp` and `third_party/json11/json11.hpp` contain
json11-derived code, copyright (c) 2013 Dropbox, Inc., under the MIT License.
Both files retain the complete upstream notice. ORCAS has modified the parser
and numeric handling; this copy is not an unmodified upstream release.

## Dependencies installed separately

The installer downloads native and Python dependencies. They are not vendored
in this repository or included in the source export. The native source revision
is pinned in `install.py`; its dependency versions are recorded in
[OR-Tools v9.14 Dependencies.txt](https://github.com/google/or-tools/blob/v9.14/Dependencies.txt).
Python requirements are recorded in `requirements.txt` and
`requirements-remote.txt`; Agent Messenger declares its transport dependency.

| Component | Used for | License or upstream notice |
|---|---|---|
| [OR-Tools](https://github.com/google/or-tools) | Solver interfaces and CP-SAT | [Apache-2.0](https://github.com/google/or-tools/blob/v9.14/LICENSE) |
| [CBC](https://github.com/coin-or/Cbc) | Mixed-integer solving | [License in the selected source release](https://github.com/coin-or/Cbc/blob/releases/2.10.12/LICENSE) |
| [HiGHS](https://github.com/ERGO-Code/HiGHS) | Mixed-integer solving | [MIT](https://github.com/ERGO-Code/HiGHS/blob/master/LICENSE.txt) |
| [GLPK](https://www.gnu.org/software/glpk/) | Mixed-integer solving | GNU GPL; see the distribution's `COPYING` and source notices |
| [SCIP](https://github.com/scipopt/scip) | Mixed-integer solving | [Apache-2.0](https://github.com/scipopt/scip/blob/master/LICENSE) |
| [Matplotlib](https://matplotlib.org/) | Sonar plots | Matplotlib license agreement, included in the installed package |
| [Agent Messenger](https://github.com/jim-lewis-dev/agent_messenger) | Remote requests and replies | MIT; included in the installed package |
| [NATS Transport](https://github.com/jim-lewis-dev/nats_transport) | NATS connection | MIT; included in the installed package |
| [nats-py](https://github.com/nats-io/nats.py) | NATS protocol client | Apache-2.0; included in the installed package |

These components have further dependencies, with notices in their downloaded
source trees or installed packages. The table is a guide to the direct runtime
components, not a complete inventory of every transitive dependency.

The default native build enables GLPK, which is GPL-licensed. The ORCAS MIT
license does not make that compiled dependency bundle MIT-only. Distributing
compiled executables or dependency libraries requires following the applicable
dependency licenses as well as retaining the ORCAS and json11 notices.
