# Copyright (c) 2026 The MemScheduler authors
#
# The single entry point.
# Run from the repository root in WSL. Every target except setup, help and
# clean needs the project environment:  source tools/env.sh

SHELL       := bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := help
MAKEFLAGS   += --no-builtin-rules --warn-undefined-variables

BUILD    := build
FILELIST := rtl/filelist.f
VERILATOR_LINT := verilator --lint-only -Wall -Wpedantic rtl/lint_waivers.vlt -F $(FILELIST) +define+MSCH_ASSERTIONS
CHECKER  := verif/assertions/msch_axi_checker.sv
# Parallel test processes (pytest-xdist): JOBS=1 runs them one by one.
JOBS     ?= 8
REPORTS  := $(BUILD)/reports
# Every run leaves JUnit results in build/reports/.
PYTEST   := pytest -q -n $(JOBS) --junitxml=$(REPORTS)/pytest.xml
# make waves: the pytest arguments that select the tests to re-run.
TEST     ?=
# make synth: arguments for tools/synth.py, such as --missing or configuration names.
ARGS     ?=

# Parameter sets linted per module: NAME=VALUE pairs joined by commas. They
# cover the extremes, depths that are not powers of two and both checker sides.
FIFO_LINT_SETS    := WIDTH=1,DEPTH=1 WIDTH=1,DEPTH=2 WIDTH=8,DEPTH=3 WIDTH=8,DEPTH=4 \
                     WIDTH=145,DEPTH=16 WIDTH=4,DEPTH=4080
CHECKER_LINT_SETS := DUT_IS_MANAGER=0 DUT_IS_MANAGER=1 \
                     MAX_OUTSTANDING=1,ID_WIDTH=12,DATA_WIDTH=512,ADDR_WIDTH=64
# The top: the defaults; an odd manager count with cut-through reads and
# outstanding limits that are not powers of two, without telemetry; every
# maximum; every minimum.
TOP_LINT_SETS     := NUM_MANAGERS=4 \
                     NUM_MANAGERS=3,R_BUF_DEPTH=0,MAX_RD_OUTSTANDING=5,MAX_WR_OUTSTANDING=3,TELEMETRY_EN=0 \
                     NUM_MANAGERS=16,ADDR_WIDTH=64,DATA_WIDTH=512,S_ID_WIDTH=8,AR_QUEUE_DEPTH=16,AW_QUEUE_DEPTH=16,W_FIFO_DEPTH=256,R_BUF_DEPTH=256,MAX_RD_OUTSTANDING=255,MAX_WR_OUTSTANDING=255,COUNTER_WIDTH=64 \
                     NUM_MANAGERS=2,ADDR_WIDTH=32,DATA_WIDTH=32,S_ID_WIDTH=1,AR_QUEUE_DEPTH=2,AW_QUEUE_DEPTH=2,W_FIFO_DEPTH=2,R_BUF_DEPTH=2,MAX_RD_OUTSTANDING=1,MAX_WR_OUTSTANDING=1,COUNTER_WIDTH=32

# $(call lint_sets,<top module>,<extra options and sources>,<parameter sets>)
define lint_sets
	@for set in $(3); do \
	    echo "lint: $(1) $${set//,/ } $(filter +define+%,$(2))"; \
	    $(VERILATOR_LINT) $(2) --top-module $(1) -G$${set//,/ -G}; \
	done
endef

.PHONY: help setup env-check regs regs-check lint formal test-unit test-top check test regress synth ppa-report perf perf-report coverage-report coverage ci waves clean

help: ## List the targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-20s %s\n", $$1, $$2}'

setup: ## Build the contained environment: toolchain and .venv (idempotent)
	bash tools/setup.sh

env-check:
	@[ -n "$${MSCH_TOOLCHAIN:-}" ] || { echo "make: run 'source tools/env.sh' first" >&2; exit 1; }

regs: env-check ## Regenerate the register block, C header and Python model from regs/memscheduler.rdl
	python3 tools/regs.py

regs-check: env-check ## Fail if any file generated from regs/memscheduler.rdl is out of date
	python3 tools/regs.py --check

lint: env-check regs-check ## Verilator -Wall on every module and parameter set; ruff on Python
	@rm -f $(REPORTS)/lint.pass
	$(call lint_sets,msch_fifo,,$(FIFO_LINT_SETS))
	$(call lint_sets,msch_axi_checker,$(CHECKER),$(CHECKER_LINT_SETS))
	$(call lint_sets,msch_axi_checker,+define+MSCH_FORMAL $(CHECKER),DUT_IS_MANAGER=1)
	$(call lint_sets,memscheduler,,$(TOP_LINT_SETS))
	ruff check .
	ruff format --check .
	@mkdir -p $(REPORTS) && touch $(REPORTS)/lint.pass

formal: env-check ## Every formal proof (SBY), in build/formal/
	bash tools/formal.sh

test-unit: env-check ## Unit tests: cocotb on Verilator, models in build/sim/ (MSCH_SEED=n to vary)
	$(PYTEST) -m "not full" verif/tests/unit

test-top: env-check ## Top-level tests of the Quick tier: CFG-DEF, one random seed
	$(PYTEST) -m "not full" verif/tests/top

check: lint ## Quick tier: lint, then unit and top-level tests together
	$(PYTEST) -m "not full" verif/tests

test: lint formal ## Full tier: every test, configuration and seed, and every proof
	$(PYTEST) -m "not signoff" verif/tests

# Overnight, one step after another, so that the machine is not overloaded.
regress: lint ## Sign-off tier: every proof with the deep ones, every test and 504 more random seed-runs, coverage
	FORMAL_DEEP=1 bash tools/formal.sh
	$(PYTEST) verif/tests
	$(MAKE) coverage
	$(MAKE) coverage-report

synth: env-check ## ECP5 and generic synthesis of every configuration; summary in build/syn/
	python3 tools/synth.py $(ARGS)

perf: env-check ## Performance workloads P1-P8, every variant and seed; results in build/perf/
	python3 tools/run_perf.py $(ARGS)

ppa-report: env-check ## PPA results of the stored synthesis runs: reports/ppa/results.md
	python3 tools/ppa_report.py

perf-report: env-check ## Performance results and plots from build/perf/: reports/perf/results.md
	python3 tools/perf_report.py

coverage-report: env-check ## Functional coverage of the latest runs, per configuration
	python3 tools/coverage.py

# Separate models with coverage instrumentation, and results apart from
# pytest.xml.
coverage: env-check ## Line and toggle coverage of the RTL from the top-level Full tier, one seed per random test
	MSCH_COVERAGE=1 pytest -q -n $(JOBS) --junitxml=$(REPORTS)/coverage-tests.xml -m "not sweep" verif/tests/top
	python3 tools/rtlcov.py

# Sequential sub-makes, so that make -j cannot read results before they exist.
ci: env-check ## Everything a merge requires: test (lint, formal, Full tier), synth, coverage-report
	$(MAKE) test
	$(MAKE) synth
	$(MAKE) coverage-report

# One process, so that the waves are easy to find; separate models with
# VCD tracing. Results stay apart from pytest.xml.
waves: env-check ## Re-run tests with VCD waveforms: make waves TEST="verif/tests/top/test_smoke.py"
	@[ -n "$(TEST)" ] || { echo 'make: name the tests, e.g. make waves TEST="verif/tests/top/test_smoke.py -k CFG-DEF"' >&2; exit 1; }
	WAVES=1 pytest -q -n 0 --junitxml=$(REPORTS)/waves-tests.xml $(TEST)
	@echo "waves (newest first):"; find $(BUILD)/sim -path '*_waves/runs/*' -name '*.vcd' -mmin -120 -printf '%T@ %p\n' | sort -rn | cut -d' ' -f2- | head -20

clean: ## Remove build outputs
	rm -rf $(BUILD)
