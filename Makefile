# Reliability Lab: the single entry point.
#
# Every action, on a laptop or in CI, is a target here. Workflows call these
# targets and nothing else, so `make pr` on a laptop reproduces the pull
# request check. Run `make help` for the list.

# Recipes run in bash and stop at the first failure: -e stops at a failed
# command, -u at an unset variable, and pipefail at a failed stage of a pipe.
# The flags are part of SHELL itself, not .SHELLFLAGS: the GNU Make that ships
# with macOS (3.81) predates .SHELLFLAGS and ignores it without a word, so a
# recipe there would carry on after a failure, and pass where CI fails.
SHELL := bash -euo pipefail
.DEFAULT_GOAL := help
.DELETE_ON_ERROR:
MAKEFLAGS += --warn-undefined-variables --no-builtin-rules --no-print-directory

# Put the tools pinned in .mise.toml first on PATH, so make works without
# activating mise in your shell. In CI, mise-action has already done the same.
export PATH := $(shell mise bin-paths 2>/dev/null | tr '\n' ':')$(PATH)

# Unless told not to, k6 reports every run to its makers, and downloads a build
# of itself with whatever extension a script imports, pinned by nobody.
export K6_NO_USAGE_REPORT := true
export K6_AUTO_EXTENSION_RESOLUTION := false

# Helm and helmfile keep all their state (repositories, registry logins,
# caches, plugins) in .cache/, which git ignores, rather than in your home
# directory. Your own Helm setup can't change what the lab installs, and the
# lab leaves nothing behind outside the repository.
CACHE := $(CURDIR)/.cache
export HELM_CONFIG_HOME := $(CACHE)/helm/config
export HELM_CACHE_HOME := $(CACHE)/helm/cache
export HELM_DATA_HOME := $(CACHE)/helm/data
# Helm 4.3.0 installs plugins into $HELM_DATA_HOME/plugins whatever
# HELM_PLUGINS says, but loads them from HELM_PLUGINS, so the two must match.
export HELM_PLUGINS := $(HELM_DATA_HOME)/plugins
export HELMFILE_CACHE_HOME := $(CACHE)/helmfile

# Names the folder in evidence/ where a run's files go. Exported, and worked
# out once, so that every target of one make command writes to the same
# folder, and so does every make command that is given the same LAB_RUN_ID.
ifndef LAB_RUN_ID
LAB_RUN_ID := $(shell date -u +%Y%m%dT%H%M%SZ)-$(shell git rev-parse --short HEAD 2>/dev/null)
endif
export LAB_RUN_ID

# Python commands run from tools/, where the uv workspace and its settings
# live. --locked fails when uv.lock is out of date instead of re-resolving.
PY := cd tools && uv run --locked

# Files that belong to the repository: tracked ones, plus new ones that aren't
# ignored. Linters look only at these, never at ignored or local-only files.
# A tracked file deleted from the working tree stays in the index until the
# deletion is staged; it has nothing left to lint, so it is skipped.
repo_files = git ls-files --cached --others --exclude-standard -- $(1) | \
	while read -r f; do if [ -e "$$f" ]; then echo "$$f"; fi; done

# Run command $(3) on the repository files matching $(2), or say there are
# none. $(1) labels the message.
on_files = files=$$($(call repo_files,$(2))); \
	if [ -z "$$files" ]; then echo "$(1): no files to check"; else $(3) $$files; fi

##@ Getting started

.PHONY: help
help: ## Show this help
	@awk 'BEGIN { FS = ":.*## " } \
		/^##@/ { printf "\n%s\n", substr($$0, 5) } \
		/^[a-z][a-z-]*:.*## / { printf "  %-17s %s\n", $$1, $$2 }' $(MAKEFILE_LIST)
	@echo

.PHONY: tools
tools: ## Install the pinned tools, the Helm plugin and the Python environment
	@command -v mise >/dev/null || { echo "Install mise first: https://mise.jdx.dev" >&2; exit 1; }
	mise install
	# The PATH above was computed before this install, so go through mise.
	cd tools && mise exec -- uv sync --locked
	mise exec -- platform/helm/diff-plugin.sh install

# Targets that run pinned tools depend on this check. Without it, a fresh
# clone fails halfway through with "command not found": mise won't read a
# .mise.toml it hasn't been told to trust, and the PATH line above hides why.
# `make tools` fixes both cases, because `mise install` trusts the config it
# installs from.
.PHONY: require-tools
require-tools:
	@command -v mise >/dev/null || { echo "Install mise first: https://mise.jdx.dev" >&2; exit 1; }
	@missing=$$(mise ls --current --missing 2>/dev/null) || \
		{ echo "mise can't read .mise.toml yet. Run 'make tools' first." >&2; exit 1; }; \
	if [ -n "$$missing" ]; then \
		echo "Pinned tools are missing. Run 'make tools' first. Missing:" >&2; \
		echo "$$missing" | awk '{ print "  " $$1 " " $$2 }' >&2; \
		exit 1; \
	fi

# The lab also needs the helm-diff plugin, which `make tools` installs. The
# pull request check doesn't, and CI installs the tools without `make tools`,
# which is why this check is separate from require-tools.
.PHONY: require-helm-diff
require-helm-diff: | require-tools
	@platform/helm/diff-plugin.sh check

##@ Checks (each linter also runs alone, for example `make lint-go`)

.PHONY: lint lint-yaml lint-markdown lint-links lint-shell lint-executable lint-docker lint-workflows lint-editorconfig lint-go lint-python lint-kubernetes lint-images lint-load
lint: lint-yaml lint-markdown lint-links lint-shell lint-executable lint-docker lint-workflows lint-editorconfig lint-go lint-python lint-kubernetes lint-images lint-load ## Run every linter

lint-yaml:
	@$(call on_files,yamllint,'*.yml' '*.yaml',uv run --project tools --locked yamllint --strict)

lint-markdown:
	@$(call on_files,rumdl,'*.md',rumdl check)

# Relative links and heading anchors only; --offline never touches the network.
lint-links:
	@$(call on_files,lychee,'*.md',lychee --offline --include-fragments --no-progress)

lint-shell:
	@$(call on_files,shellcheck,'*.sh',shellcheck)

# A script with a #! line is run by its path, so it must be executable. One
# without it is only sourced (platform/cluster/common.sh), so it must not be.
# Git records the bit: a script committed without it fails in every clone with
# "Permission denied", and shellcheck reads only what is inside the file.
lint-executable:
	@bad=0; for f in $$($(call repo_files,'*.sh')); do \
		if head -n 1 "$$f" | grep -q '^#!'; then \
			if [ ! -x "$$f" ]; then echo "$$f has a #! line but isn't executable. Run: chmod +x $$f" >&2; bad=1; fi; \
		elif [ -x "$$f" ]; then \
			echo "$$f is executable but has no #! line. Add one, or run: chmod -x $$f" >&2; bad=1; \
		fi; \
	done; exit $$bad

lint-docker:
	@$(call on_files,hadolint,'*Dockerfile',hadolint)

lint-workflows:
	actionlint
	zizmor --offline .github/workflows

lint-editorconfig:
	@$(call on_files,editorconfig-checker,,editorconfig-checker)

lint-go:
	@unformatted=$$(cd app && gofmt -l .); \
		if [ -n "$$unformatted" ]; then echo "gofmt: run 'gofmt -w' on:"; echo "$$unformatted"; exit 1; fi
	cd app && go vet ./...
	cd app && golangci-lint run ./...

lint-python:
	$(PY) ruff check .
	$(PY) ruff format --check .
	$(PY) mypy

# Every Kubernetes manifest, against the schema of its kind. The first run
# downloads the schemas it needs into .cache/.
lint-kubernetes:
	@platform/check-manifests.sh

# Every image, those in the rendered charts included, is pinned by digest. The
# first run downloads the charts into .cache/.
lint-images:
	@platform/check-images.sh

# Every k6 script loads, that is, k6 can read its code and its options. No
# request is sent, so this needs no lab.
lint-load:
	@for f in $$($(call repo_files,'load/*.js')); do \
		k6 inspect --env MINUTES=1 --env LIMITS_MS={} "$$f" >/dev/null || exit 1; echo "$$f loads"; \
	done

# The folders that define what an experiment can name.
EXPERIMENT_NAMES := --slos ../reliability/slos --alerts ../reliability/alerts --manifests ../app/deploy/base

.PHONY: test test-go test-slos test-experiments test-python test-workflows test-dashboards test-alerts test-runbooks
test: test-go test-slos test-experiments test-python test-workflows test-dashboards test-alerts test-runbooks ## Run every test and repository check

# -count=1 turns off Go's cache of test results. Go watches only the files
# inside its module, app/, and some tests read others: the database's image
# and its exporter's queries, in platform/data. With the cache, a change
# there that breaks a test would still pass here.
test-go:
	cd app && go test -race -count=1 ./...

# Every SLO file is complete, and the lab measures what it promises: the gateway
# has the journey's route and counts the answers under its threshold, and the
# database judges orders by the file's numbers. This comes before test-python,
# where the dashboards' tests read the same files: a mistake in one is reported
# here, and plainly.
test-slos:
	$(PY) slos check ../reliability/slos --routes ../app/deploy/base/routes.yaml \
		--gateway ../platform/gateway/traefik-values.yaml \
		--queries ../platform/data/orders-db-queries.yaml

# Every experiment names only SLOs, alerts and services that are there, and has
# limits that a failure can break. A misspelled one would be found out only with
# the lab already broken for it. Before test-python, as test-slos is: the tests
# there read these files, too. Then: are the schemas those that the code makes?
test-experiments:
	$(PY) gameday validate ../experiments $(EXPERIMENT_NAMES)
	$(PY) gameday check-schemas ../schemas $(EXPERIMENT_NAMES)

test-python:
	$(PY) pytest

# Workflows may only call make targets: that is what keeps `make pr` honest. And
# one that makes a lab runs the same stages as its rehearsal here.
test-workflows:
	$(PY) repo-checks workflows ../.github/workflows --makefile ../Makefile

# The committed dashboards must be the ones the code generates, with the limits
# in the SLO files: those are what gets edited, the JSON is what gets reviewed
# and deployed.
test-dashboards:
	$(PY) dashboards check ../reliability/dashboards --slos ../reliability/slos

# The committed alerts must be the ones the SLO files ask for, for the same
# reason. Then promtool plays outages and quiet days to them, without a cluster,
# to see that each fires and ends when it should. Its files stay in .cache/, so
# that you can read them.
test-alerts:
	$(PY) slos check-alerts ../reliability/slos ../reliability/alerts/slos.yaml --promtool-files "$(CACHE)/alerts"

# Every alert says how urgent it is and links to a runbook that is there, and
# every runbook has all its sections. The files are named one by one, so that
# this fails when one of them is gone. An alert in any other manifest fails it
# too, until its file is named here.
test-runbooks:
	$(PY) repo-checks runbooks ../reliability/alerts/slos.yaml ../reliability/alerts/requests-unanswered.yaml \
		../platform/observability/alert-path-test.yaml --repository ..

.PHONY: dashboards alerts schemas
dashboards: | require-tools ## Write the Grafana dashboards' JSON from their code in tools/dashboards and the SLO files
	$(PY) dashboards write ../reliability/dashboards --slos ../reliability/slos

alerts: | require-tools ## Write the Prometheus rules that warn when a promise is in danger, from the SLO files
	$(PY) slos write-alerts ../reliability/slos ../reliability/alerts/slos.yaml

schemas: | require-tools ## Write the schemas: of the experiment files, for an editor, and of a run's plan and its results
	$(PY) gameday write-schemas ../schemas $(EXPERIMENT_NAMES)

# Each check needs the pinned tools, whether it runs alone or as part of
# `make lint`. Make runs require-tools once per invocation, not once per check.
lint-yaml lint-markdown lint-links lint-shell lint-docker lint-workflows lint-editorconfig \
	lint-go lint-python lint-kubernetes lint-images lint-load test-go test-python test-workflows \
	test-slos test-experiments test-dashboards test-alerts test-runbooks: | require-tools

.PHONY: pr
pr: lint test ## Run exactly what the pull request check runs

##@ Lab

# up brings whatever exists to the desired state, so it is safe to run again.
# Its scripts record their steps in STEPS_FILE, emptied first, for `make
# budget` to read. The variable is set for this target alone: down's steps
# would otherwise be added to up's.
STEPS_FILE := $(CACHE)/up/steps.tsv
.PHONY: up down clean
up: export LAB_STEPS_FILE := $(STEPS_FILE)
up: | require-tools require-helm-diff ## Create the cluster, its registry and image caches, the metrics stack, the gateway, Postgres and Chaos Mesh, then build and deploy the app (LAB_GATEWAY_PORT, LAB_GRAFANA_PORT, LAB_PROMETHEUS_PORT)
	@mkdir -p "$(dir $(STEPS_FILE))" && : >"$(STEPS_FILE)"
	@platform/cluster/up.sh
	@platform/observability/up.sh
	@platform/gateway/up.sh
	@platform/data/up.sh
	@platform/chaos/up.sh
	@app/deploy/up.sh

# No require-tools here: cleanup must work even when the tools are missing,
# and the script copes with whatever is or isn't installed.
down: ## Delete the lab, but keep what the image caches stored; safe to run at any time
	@platform/cluster/down.sh

clean: ## Delete the lab and what the image caches stored (the next up downloads every image)
	@platform/cluster/down.sh --caches

.PHONY: grafana-password
grafana-password: | require-tools ## Print the password of Grafana's admin user
	@platform/observability/grafana-password.sh

.PHONY: smoke
# The database's checks come first, so that a broken database is reported as
# such, before every journey fails because of it; they take a few seconds.
# The gateway's checks follow: each journey's route reaches api. Then the
# app's: each service, and each journey as a user takes it, an order placed
# and completed. Their requests are the fresh traffic that the metrics
# checks look for in Prometheus, counted from this time on. The logs'
# checks are next: they delete a worker pod, then look for its last line
# in Loki once the pod is gone, and wait for its replacement, which shows
# whether Prometheus counts a new counter from 0. The faults come last: they
# ask the most of the machine's kernel, and one that can't do it shouldn't
# hide anything else.
# Each part runs only if the one before passed.
smoke: | require-tools ## Check Postgres, the gateway's routes, the app and every user journey, what the metrics saw, the alerts' path, that a deleted pod's logs outlive it, and that a fault takes effect and goes away
	@since=$$(date +%s) && platform/data/smoke.sh && platform/gateway/smoke.sh && \
		app/deploy/smoke.sh && LAB_SMOKE_SINCE=$$since platform/observability/smoke.sh && \
		platform/observability/logs-smoke.sh && platform/chaos/smoke.sh

.PHONY: alert-test
alert-test: | require-tools ## Fire a test alert, follow it from Prometheus to the alert sink, and end it
	@platform/observability/alert-test.sh

.PHONY: sweep
sweep: | require-tools ## Remove every fault from the running lab, even when the tool that made it is gone
	@platform/chaos/sweep.sh

.PHONY: images
images: | require-tools ## Build every image of the lab's own and push it to the lab's registry
	@app/images.sh
	@tools/alert-sink/image.sh

.PHONY: budget
budget: | require-tools ## Watch the lab at rest for 5 minutes, then write down its setup time and what it uses (evidence/<run>/)
	@$(PY) budget "$(CURDIR)/evidence/$(LAB_RUN_ID)" --steps "$(STEPS_FILE)"

# No require-tools, as for down: it saves what it can, with what there is.
.PHONY: snapshot
snapshot: ## Save the lab's state, to find out later why a run failed (evidence/<run>/snapshot/)
	@platform/snapshot.sh "$(STEPS_FILE)"

# The tools are checked before anything is deleted, and so is MINUTES: the
# traffic's own tool would refuse it only with a new lab in place.
.PHONY: require-minutes
require-minutes:
	@case "$$MINUTES" in "" | 0* | *[!0-9]*) echo "error: MINUTES must be a whole number above 0, got '$$MINUTES'" >&2; exit 1 ;; esac

.PHONY: rehearse rehearse-baseline rehearse-gameday
rehearse: | require-tools require-helm-diff ## Delete the running lab, then do what the smoke workflow does: up, smoke, budget, snapshot, down
	@platform/rehearse.sh up smoke budget

rehearse-baseline: | require-tools require-helm-diff require-minutes ## Delete the running lab, then do what each of the baseline workflow's ten labs does: up, smoke, baseline (MINUTES=), snapshot, down
	@ON_BROKEN=warn platform/rehearse.sh up smoke baseline

# The plan first, for two reasons: it says how long this is going to take, and it
# refuses what the game day would, such as a misspelled EXP=, before the running
# lab is gone.
rehearse-gameday: | require-tools require-helm-diff plan ## Delete the running lab, then do what each of the gameday workflow's ten labs does: up, smoke, gameday (EXP=, VARIANT=, QUIET=), report, snapshot, down
	@platform/rehearse.sh up smoke gameday report

##@ Game day

# exec: make passes a SIGTERM on to its shell only, which would die of it and
# leave k6 sending. So the shell gives its place to the runner, which stops k6.
MINUTES ?= 30
# A broken promise fails the command, for scripts that rely on it. With
# ON_BROKEN=warn it only warns, for runs whose verdict a person reads later.
ON_BROKEN ?= fail
# The recipe takes both from the environment, as $$NAME. Written into it as
# $(NAME), a value that somebody typed on GitHub would run there as code.
export MINUTES ON_BROKEN
.PHONY: baseline
baseline: | require-tools ## Send the lab the same traffic every time, for 30 minutes or MINUTES=, and say whether it kept its promises (evidence/<run>/baseline/; ON_BROKEN=warn: a broken one only warns)
	@cd tools && exec uv run --locked load run "$(CURDIR)/load/baseline.js" "$(CURDIR)/evidence/$(LAB_RUN_ID)/baseline" --minutes "$$MINUTES" --slos "$(CURDIR)/reliability/slos" --on-broken "$$ON_BROKEN"

# exec, so that a stop signal ends the Prometheus it runs, too.
RUN ?=
.PHONY: open-baseline
open-baseline: | require-tools ## Open what Prometheus measured during a baseline run or an experiment, in a Prometheus of its own (RUN=evidence/<run> or evidence/<run>/<experiment>)
	@if [ -z "$(RUN)" ]; then echo "Say which run: make open-baseline RUN=evidence/<run>, or RUN=evidence/<run>/<experiment>" >&2; exit 1; fi
	@cd tools && exec uv run --locked load open "$(abspath $(RUN))"

RUNS ?=
.PHONY: judge-baselines
judge-baselines: | require-tools ## Judge kept baseline runs again, by the SLO files as they are now, in one table (RUNS="evidence/<run> evidence/<run>")
	@if [ -z "$(RUNS)" ]; then echo 'Say which runs: make judge-baselines RUNS="evidence/<run> evidence/<run>"' >&2; exit 1; fi
	@cd tools && exec uv run --locked load judge $(abspath $(RUNS)) --slos "$(CURDIR)/reliability/slos"

# Which experiment, which of its variants, and how many clean minutes to wait
# before the fault. Taken from the environment, as MINUTES is.
EXP ?=
VARIANT ?=
QUIET ?=
export EXP VARIANT QUIET
.PHONY: show
# It reads files only, so this needs no lab.
show: | require-tools ## Print everything that an experiment would do, second by second, without doing it (EXP=e03, VARIANT=, QUIET=)
	@if [ -z "$$EXP" ]; then echo "Say which experiment: make show EXP=e03" >&2; exit 1; fi
	@$(PY) gameday show ../experiments "$$EXP" --variant "$$VARIANT" --quiet "$$QUIET" $(EXPERIMENT_NAMES)

# Files only, too. In a workflow, it also hands the groups to GitHub, to make a job for each.
.PHONY: plan
plan: | require-tools ## Print what a game day would run, in which groups, and about how long it takes, without doing it (evidence/<run>/plan.json; EXP=, VARIANT=, QUIET=)
	@$(PY) gameday plan ../experiments "$$EXP" --variant "$$VARIANT" --quiet "$$QUIET" $(EXPERIMENT_NAMES) --evidence "$(CURDIR)/evidence/$(LAB_RUN_ID)"

# exec, as for baseline: the runner gets the stop signal, and puts the lab back.
.PHONY: gameday
gameday: | require-tools ## Break the running lab as the experiments say, one after the other, put it back, and judge it (evidence/<run>/; EXP=e03 for one, VARIANT=, QUIET=2 for a quick try that proves nothing)
	@cd tools && exec uv run --locked gameday run ../experiments "$$EXP" --variant "$$VARIANT" --quiet "$$QUIET" $(EXPERIMENT_NAMES) --repository "$(CURDIR)" --evidence "$(CURDIR)/evidence/$(LAB_RUN_ID)"

# Without RUN, the folder that `make gameday` writes to under the same LAB_RUN_ID, so a
# workflow has to name its run only once. Never "the newest one": which one that was would
# be a guess. Taken from the environment, as MINUTES is.
.PHONY: report
report: | require-tools ## Make a page of a game day that a stranger can read, and a draft of a postmortem for each failure, without the lab (RUN=evidence/<run>)
	@run="$${RUN:-evidence/$$LAB_RUN_ID}"; \
	if [ ! -d "$$run" ]; then echo "There is no $$run. Say which run: make report RUN=evidence/<run>" >&2; exit 1; fi; \
	uv run --project tools --locked report "$$run" --slos reliability/slos --experiments experiments --template docs/postmortems/template.md

status: ## Write the run summary; exit non-zero on red or yellow
nightly: ## Run every nightly stage in order, like the nightly workflow

##@ Site and history

publish: ## Add the run to history and build the site
issues: ## Open, update or close failure issues (a dry run outside CI)
history: ## Seed history/ from the published data branch
site: ## Build the site from history
serve: ## Serve the built site on localhost

# Targets that are planned but not built yet fail loudly, so nothing can
# quietly depend on them.
NOT_BUILT_YET := status nightly publish issues history site serve
.PHONY: $(NOT_BUILT_YET)
$(NOT_BUILT_YET):
	@echo "make $@: not implemented yet" >&2
	@exit 1
