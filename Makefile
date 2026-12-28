# === Compiler & Flags ===
CXX      := g++
PYTHON   ?= python3
CXXFLAGS := -std=c++20 -O2 -Wall -Wextra -pedantic -MMD -MP
WARNINGS_AS_ERRORS ?= 0
ifeq ($(WARNINGS_AS_ERRORS),1)
CXXFLAGS += -Werror
endif

# Project include dirs
CXXFLAGS += -Iinclude -Ithird_party/json11

# OR-Tools paths
ORTOOLS_DIR   := third_party/or-tools
ORTOOLS_BUILD := $(ORTOOLS_DIR)/build

# OR-Tools / deps include dirs
CXXFLAGS += -isystem $(ORTOOLS_DIR) \
            -isystem $(ORTOOLS_BUILD) \
            -isystem $(ORTOOLS_BUILD)/_deps/protobuf-src/src \
            -isystem $(ORTOOLS_BUILD)/_deps/protobuf-src/third_party/utf8_range \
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
# Adapters use the native APIs for cooperative stopping.
LIBS     := -lortools -lGLPK -lhighs -lCbcSolver -lCbc -lOsiClp -lClp -lOsi -lCoinUtils -lscip -labsl_status -labsl_log_internal_check_op -labsl_log_internal_message -labsl_log_internal_nullguard -labsl_time -lprotobuf -lutf8_range -lpthread -lz -ldl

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
    source/solver_cbc.cpp \
    source/solver_highs.cpp \
    source/solver_glpk.cpp \
    source/solver_scip.cpp \
    third_party/json11/json11.cpp

WAYFINDER_SRCS := \
    source/wayfinder.cpp \
    third_party/json11/json11.cpp

OBJS := $(SRCS:%.cpp=$(OBJDIR)/%.o)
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
SOLVER_OBJS := $(filter $(OBJDIR)/source/solver_%.o,$(OBJS))

.PHONY: all test clean rebuild native-fixes

# === Default target ===
all: $(TARGET) $(WAYFINDER_TARGET) $(ECHO_TARGET)

# Rebuild cached objects when the adapter interface or build flags change.
$(OBJS): include/solver_api.hpp Makefile
$(WAYFINDER_OBJS) $(ECHO_OBJS): Makefile

# A normal make/update repairs the verified native dependency before using it.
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

test: all $(TEST_VALIDATION) $(TEST_SAVE) $(TEST_SOLVERS) $(TEST_SCIP) $(TEST_GUIDANCE) $(TEST_JSON) $(TEST_UNIQUENESS)
	$(TEST_VALIDATION)
	$(TEST_SAVE)
	$(TEST_SOLVERS)
	$(TEST_SCIP)
	$(TEST_GUIDANCE)
	$(TEST_JSON)
	$(TEST_UNIQUENESS)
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
