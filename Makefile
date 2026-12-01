PYTHON ?= python3
COMPOSE ?= docker compose
SERVICE ?=
TAIL ?= 100

.PHONY: help setup up refresh local down recreate status logs config test

help:
	@printf '%s\n' \
	  'make setup              Create .env and data directories' \
	  'make up                 Build and start the stack or apply configuration changes' \
	  'make refresh            Rebuild the bridge while slskd keeps downloading' \
	  'make local              Start slskd and the download renamer in Docker, then run the app locally' \
	  'make down               Stop the Docker services' \
	  'make recreate           Force-replace all containers and interrupt active transfers' \
	  'make status             Show Docker service status' \
	  'make logs               Show recent Docker logs (SERVICE=slskd, bridge, or download-renamer, TAIL=100)' \
	  'make config             Validate the Docker Compose configuration' \
	  'make test               Install Python dependencies as needed and run the tests' \
	  '' \
	  'Updating while downloads are active' \
	  '  Use make refresh for bridge releases and bridge-only .env changes. Reload the browser afterward.' \
	  '  Use make up once for slskd image or mount changes, shared settings, or the slskd-data migration.' \
	  '  Before restarting slskd, use Pause queue in the bridge and let active and remotely queued' \
	  '  downloads finish in slskd. Apply the update, then resume the queue.' \
	  '  If you restart sooner, slskd can resume partial files, but your peer queue position may change.' \
	  '  Keep INCOMPLETE_DIR and the slskd-data volume. docker compose down -v deletes transfer history.'

setup:
	$(PYTHON) scripts/setup.py

up: setup
	$(COMPOSE) up -d --build

refresh:
	$(COMPOSE) up -d --build --no-deps bridge

local: setup
	$(COMPOSE) up -d --build slskd download-renamer
	sh scripts/run-local.sh

down:
	$(COMPOSE) down

recreate: setup
	$(COMPOSE) up -d --force-recreate

status:
	$(COMPOSE) ps

logs:
	$(COMPOSE) logs --tail=$(TAIL) $(SERVICE)

config:
	$(COMPOSE) config --quiet

test: .venv/.requirements-installed
	@bridge_test_data=$$(mktemp -d) && \
	  trap 'rm -rf "$$bridge_test_data"' EXIT && \
	  APP_DATA_DIR="$$bridge_test_data" .venv/bin/python -m unittest discover -s tests -v

.venv/.requirements-installed: requirements.txt
	@test -x .venv/bin/python || $(PYTHON) -m venv .venv
	.venv/bin/python -m pip install -r requirements.txt
	@touch $@
