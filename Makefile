# === Compiler & Flags ===
CXX      := g++
CXXFLAGS := -std=c++20 -O2 -Wall -Wextra -pedantic -MMD -MP

# Project include dirs
CXXFLAGS += -Iinclude -Ithird_party/json11

# OR-Tools paths
ORTOOLS_DIR   := third_party/or-tools
ORTOOLS_BUILD := $(ORTOOLS_DIR)/build

# OR-Tools / deps include dirs
CXXFLAGS += -I$(ORTOOLS_DIR) \
            -I$(ORTOOLS_BUILD) \
            -I$(ORTOOLS_BUILD)/_deps/protobuf-src/src \
            -I$(ORTOOLS_BUILD)/_deps/absl-src

# Required because cp_model.pb.h uses OR_PROTO_DLL for DLL exports.
# When we build OR-Tools ourselves like this, that macro is normally
# provided by their CMake. We just neutralize it.
CXXFLAGS += -DOR_PROTO_DLL=

# Linker flags & libs

# Where OR-Tools put its built libraries (.so, .a, etc.)
ORTOOLS_LIBDIR := $(ORTOOLS_BUILD)/lib

# Tell the linker where to look, and embed that path in the binary's rpath
LDFLAGS  := -L$(ORTOOLS_LIBDIR) -Wl,-rpath,$(ORTOOLS_LIBDIR)

# Link against libortools (shared), plus the usual deps
# CBC backend pulls Abseil symbols directly
LIBS     := -lortools -labsl_status -labsl_log_internal_check_op -labsl_time -lprotobuf -lpthread -lz -ldl

# === Outputs ===
OBJDIR   := build
BINDIR   := bin
TARGET   := $(BINDIR)/orcas
WAYFINDER_TARGET   := $(BINDIR)/wayfinder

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

# === Default target ===
all: $(TARGET) $(WAYFINDER_TARGET)

# Link final binary
$(TARGET): $(OBJS) | $(BINDIR)
	$(CXX) $(OBJS) $(LDFLAGS) $(LIBS) -o $@

# Link generator binary (no OR-Tools link needed)
$(WAYFINDER_TARGET): $(WAYFINDER_OBJS) | $(BINDIR)
	$(CXX) $(WAYFINDER_OBJS) -o $@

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

-include $(DEPS) $(WAYFINDER_DEPS)

