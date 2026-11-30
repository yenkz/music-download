PYTHON ?= python3
COMPOSE ?= docker compose
SERVICE ?=
TAIL ?= 100

.PHONY: help setup up refresh local down recreate status logs config test

help:
	@printf '%s\n' \
	  'make setup              Create .env and data directories' \
	  'make up                 Build and start both Docker services' \
	  'make refresh            Rebuild the bridge after UI edits (reload the browser afterward)' \
	  'make local              Start slskd in Docker and run the app locally' \
	  'make down               Stop the Docker services' \
	  'make recreate           Recreate the Docker services after editing .env' \
	  'make status             Show Docker service status' \
	  'make logs               Show recent Docker logs (SERVICE=slskd or bridge, TAIL=100)' \
	  'make config             Validate the Docker Compose configuration' \
	  'make test               Install Python dependencies as needed and run the tests'

setup:
	$(PYTHON) scripts/setup.py

up: setup
	$(COMPOSE) up -d --build

refresh:
	$(COMPOSE) up -d --build --no-deps bridge

local: setup
	$(COMPOSE) up -d slskd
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
	.venv/bin/python -m unittest discover -s tests -v

.venv/.requirements-installed: requirements.txt
	@test -x .venv/bin/python || $(PYTHON) -m venv .venv
	.venv/bin/python -m pip install -r requirements.txt
	@touch $@
