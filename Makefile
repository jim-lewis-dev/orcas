# === Compiler & Flags ===
CXX      := g++
PYTHON   ?= python3
CXXFLAGS := -std=c++20 -O2 -Wall -Wextra -pedantic -MMD -MP

# Project include dirs
CXXFLAGS += -Iinclude -Ithird_party/json11

# OR-Tools paths
ORTOOLS_DIR   := third_party/or-tools
ORTOOLS_BUILD := $(ORTOOLS_DIR)/build

# OR-Tools / deps include dirs
CXXFLAGS += -isystem $(ORTOOLS_DIR) \
            -isystem $(ORTOOLS_BUILD) \
            -isystem $(ORTOOLS_BUILD)/_deps/protobuf-src/src \
            -isystem $(ORTOOLS_BUILD)/_deps/absl-src \
            -isystem $(ORTOOLS_BUILD)/_deps/glpk-src/src \
            -isystem $(ORTOOLS_BUILD)/_deps/highs-src/highs \
            -isystem $(ORTOOLS_BUILD)/_deps/highs-build \
            -isystem $(ORTOOLS_BUILD)/_deps/cbc-src/Cbc/src \
            -isystem $(ORTOOLS_BUILD)/_deps/clp-src/Clp/src \
            -isystem $(ORTOOLS_BUILD)/_deps/clp-src/Clp/src/OsiClp \
            -isystem $(ORTOOLS_BUILD)/_deps/osi-src/Osi/src/Osi \
            -isystem $(ORTOOLS_BUILD)/_deps/coinutils-src/CoinUtils/src \
            -isystem $(ORTOOLS_BUILD)/_deps/scip-src/src \
            -isystem $(ORTOOLS_BUILD)/_deps/scip-build

# Required because cp_model.pb.h uses OR_PROTO_DLL for DLL exports.
# When we build OR-Tools ourselves like this, that macro is normally
# provided by their CMake. We just neutralize it.
CXXFLAGS += -DOR_PROTO_DLL=

# Linker flags & libs

# Where OR-Tools put its built libraries (.so, .a, etc.)
ORTOOLS_LIBDIR := $(ORTOOLS_BUILD)/lib

# Locate shared libraries from bin/ executables and build/tests/ executables,
# independently of the caller's working directory.
LDFLAGS  := -L$(ORTOOLS_LIBDIR) -Wl,-rpath,'$$ORIGIN/../$(ORTOOLS_LIBDIR):$$ORIGIN/../../$(ORTOOLS_LIBDIR)'

# Link against libortools (shared), plus the usual deps
# Adapters use the pinned native APIs for cooperative stopping.
LIBS     := -lortools -lGLPK -lhighs -lCbcSolver -lCbc -lOsiClp -lClp -lOsi -lCoinUtils -lscip -labsl_status -labsl_log_internal_check_op -labsl_log_internal_message -labsl_log_internal_nullguard -labsl_time -lprotobuf -lpthread -lz -ldl
# The reviewed CP-SAT entry point uses these upstream Abseil components directly.
LIBS += -labsl_flags_internal -labsl_hash -labsl_random_internal_entropy_pool \
        -labsl_random_internal_randen -labsl_random_internal_randen_hwaes_impl \
        -labsl_random_internal_randen_slow -labsl_random_internal_seed_material \
        -labsl_raw_hash_set -labsl_raw_logging_internal -labsl_str_format_internal \
        -labsl_strings -labsl_synchronization -labsl_throw_delegate -labsl_vlog_config_internal

# === Outputs ===
OBJDIR   := build
BINDIR   := bin
TARGET   := $(BINDIR)/orcas
WAYFINDER_TARGET   := $(BINDIR)/wayfinder
ECHO_TARGET := $(BINDIR)/echo

# === Sources & Objects ===
SRCS := \
    source/main.cpp \
    source/solver_factory.cpp \
    source/solver_cp_sat.cpp \
    source/cp_sat_live.cpp \
    source/solver_cbc.cpp \
    source/solver_highs.cpp \
    source/solver_glpk.cpp \
    source/solver_scip.cpp \
    third_party/json11/json11.cpp

WAYFINDER_SRCS := \
    source/wayfinder.cpp \
    third_party/json11/json11.cpp

OBJS := $(SRCS:%.cpp=$(OBJDIR)/%.o)
LIVE_SOLVER_OBJ := $(OBJDIR)/generated/cp_sat_live_solver.o
OBJS += $(LIVE_SOLVER_OBJ)
DEPS := $(OBJS:.o=.d)

WAYFINDER_OBJS := $(WAYFINDER_SRCS:%.cpp=$(OBJDIR)/%.o)
WAYFINDER_DEPS := $(WAYFINDER_OBJS:.o=.d)
ECHO_OBJS := $(OBJDIR)/source/echo.o $(OBJDIR)/third_party/json11/json11.o
ECHO_DEPS := $(ECHO_OBJS:.o=.d)

TEST_VALIDATION := $(OBJDIR)/tests/test_validation
TEST_SAVE := $(OBJDIR)/tests/test_save
TEST_SOLVERS := $(OBJDIR)/tests/test_solvers
TEST_SCIP := $(OBJDIR)/tests/test_scip
TEST_GUIDANCE := $(OBJDIR)/tests/test_guidance
TEST_JSON := $(OBJDIR)/tests/test_json
TEST_UNIQUENESS := $(OBJDIR)/tests/test_uniqueness
TEST_COOPERATIVE_LIVE := $(OBJDIR)/tests/test_cooperative_live
TEST_COOPERATIVE_FACTS := $(OBJDIR)/tests/test_cooperative_facts
TEST_CP_SAT_LIVE := $(OBJDIR)/tests/test_cp_sat_live
SOLVER_OBJS := $(filter $(OBJDIR)/source/solver_%.o,$(OBJS)) $(OBJDIR)/source/cp_sat_live.o $(LIVE_SOLVER_OBJ)

.PHONY: all test clean rebuild native-fixes

# === Default target ===
all: $(TARGET) $(WAYFINDER_TARGET) $(ECHO_TARGET)

# Cached builds can lack generated dependency files. Rebuild adapters together
# when their shared ABI or compilation flags change.
$(OBJS): include/solver_api.hpp Makefile

$(OBJDIR)/generated/cp_sat_live_solver.cpp: prepare_cp_sat_live.py $(ORTOOLS_DIR)/ortools/sat/cp_model_solver.cc
	$(PYTHON) prepare_cp_sat_live.py

$(LIVE_SOLVER_OBJ): $(OBJDIR)/generated/cp_sat_live_solver.cpp include/cp_sat_live.hpp
	$(CXX) $(CXXFLAGS) -Wno-unused-function -Wno-unused-parameter -Wno-sign-compare -Wno-pedantic -c $< -o $@

# Abseil's native containers must use the same Release layout as libortools.
$(LIVE_SOLVER_OBJ) $(OBJDIR)/source/cp_sat_live.o $(OBJDIR)/source/solver_cp_sat.o $(TEST_CP_SAT_LIVE) $(TEST_COOPERATIVE_FACTS): CXXFLAGS += -DNDEBUG

$(TEST_COOPERATIVE_LIVE): tests/test_cooperative_live.cpp third_party/json11/json11.cpp $(wildcard include/*.hpp)
	@mkdir -p $(dir $@)
	$(CXX) $(CXXFLAGS) tests/test_cooperative_live.cpp third_party/json11/json11.cpp -o $@

$(TEST_COOPERATIVE_FACTS): tests/test_cooperative_facts.cpp include/cooperative_facts.hpp include/solver_api.hpp Makefile
	@mkdir -p $(dir $@)
	$(CXX) $(CXXFLAGS) $< $(LDFLAGS) $(LIBS) -o $@

$(TEST_CP_SAT_LIVE): tests/test_cp_sat_live.cpp $(SOLVER_OBJS) include/solver_api.hpp Makefile
	@mkdir -p $(dir $@)
	$(CXX) $(CXXFLAGS) tests/test_cp_sat_live.cpp $(SOLVER_OBJS) $(LDFLAGS) $(LIBS) -o $@

# A normal make/update repairs the pinned native dependency before using it.
# Order-only keeps verified shared-library reuse from forcing ORCAS relinks.
native-fixes:
	$(PYTHON) native_fixes.py

$(TARGET) $(TEST_SOLVERS) $(TEST_SCIP) $(TEST_UNIQUENESS): | native-fixes

# Link final binary
$(TARGET): $(OBJS) Makefile | $(BINDIR)
	$(CXX) $(OBJS) $(LDFLAGS) $(LIBS) -o $@

# Link generator binary (no OR-Tools link needed)
$(WAYFINDER_TARGET): $(WAYFINDER_OBJS) | $(BINDIR)
	$(CXX) $(WAYFINDER_OBJS) -o $@

# Echo compiles problem definitions; it does not need OR-Tools.
$(ECHO_TARGET): $(ECHO_OBJS) | $(BINDIR)
	$(CXX) $(ECHO_OBJS) -o $@

$(TEST_VALIDATION): tests/test_validation.cpp third_party/json11/json11.cpp $(wildcard include/*.hpp)
	@mkdir -p $(dir $@)
	$(CXX) $(CXXFLAGS) tests/test_validation.cpp third_party/json11/json11.cpp -o $@

$(TEST_SAVE): tests/test_save.cpp source/main.cpp third_party/json11/json11.cpp $(wildcard include/*.hpp)
	@mkdir -p $(dir $@)
	$(CXX) $(CXXFLAGS) tests/test_save.cpp third_party/json11/json11.cpp -o $@

$(TEST_SOLVERS): tests/test_solvers.cpp $(SOLVER_OBJS) include/solver_api.hpp Makefile
	@mkdir -p $(dir $@)
	$(CXX) $(CXXFLAGS) tests/test_solvers.cpp $(SOLVER_OBJS) $(LDFLAGS) $(LIBS) -o $@

$(TEST_SCIP): tests/test_scip.cpp $(SOLVER_OBJS) include/solver_api.hpp Makefile
	@mkdir -p $(dir $@)
	$(CXX) $(CXXFLAGS) tests/test_scip.cpp $(SOLVER_OBJS) $(LDFLAGS) $(LIBS) -o $@

$(TEST_GUIDANCE): tests/test_guidance.cpp third_party/json11/json11.cpp $(wildcard include/*.hpp)
	@mkdir -p $(dir $@)
	$(CXX) $(CXXFLAGS) tests/test_guidance.cpp third_party/json11/json11.cpp -o $@

$(TEST_JSON): tests/test_json.cpp third_party/json11/json11.cpp third_party/json11/json11.hpp
	@mkdir -p $(dir $@)
	$(CXX) $(CXXFLAGS) tests/test_json.cpp third_party/json11/json11.cpp -o $@

$(TEST_UNIQUENESS): tests/test_uniqueness.cpp $(SOLVER_OBJS) include/solver_api.hpp include/schedule_uniqueness.hpp Makefile
	@mkdir -p $(dir $@)
	$(CXX) $(CXXFLAGS) tests/test_uniqueness.cpp $(SOLVER_OBJS) $(LDFLAGS) $(LIBS) -o $@

test: all $(TEST_VALIDATION) $(TEST_SAVE) $(TEST_SOLVERS) $(TEST_SCIP) $(TEST_GUIDANCE) $(TEST_JSON) $(TEST_UNIQUENESS) $(TEST_COOPERATIVE_LIVE) $(TEST_CP_SAT_LIVE) $(TEST_COOPERATIVE_FACTS)
	$(TEST_VALIDATION)
	$(TEST_SAVE)
	$(TEST_SOLVERS)
	$(TEST_SCIP)
	$(TEST_GUIDANCE)
	$(TEST_JSON)
	$(TEST_UNIQUENESS)
	$(TEST_COOPERATIVE_LIVE)
	$(TEST_CP_SAT_LIVE)
	$(TEST_COOPERATIVE_FACTS)
	$(PYTHON) -m unittest discover -s tests -p 'test_*.py'

# Compile .cpp -> .o
$(OBJDIR)/%.o: %.cpp | $(OBJDIR)
	@mkdir -p $(dir $@)
	$(CXX) $(CXXFLAGS) -c $< -o $@

# Make sure build/ and bin/ exist
$(OBJDIR) $(BINDIR):
	mkdir -p $@

# Cleanup
clean:
	rm -rf $(OBJDIR) $(BINDIR)

# Full rebuild
rebuild: clean all

-include $(DEPS) $(WAYFINDER_DEPS) $(ECHO_DEPS)
