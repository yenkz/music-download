PYTHON ?= python3
COMPOSE ?= docker compose
SERVICE ?=
TAIL ?= 100

.PHONY: help setup up local down recreate status logs config test

help:
	@printf '%s\n' \
	  'make setup              Create .env and data directories' \
	  'make up                 Build and start both Docker services' \
	  'make local              Start slskd in Docker and run the app locally' \
	  'make down               Stop the Docker services' \
	  'make recreate           Recreate the Docker services after editing .env' \
	  'make status             Show Docker service status' \
	  'make logs               Show recent Docker logs (SERVICE=slskd or bridge, TAIL=100)' \
	  'make config             Validate the Docker Compose configuration' \
	  'make test               Install Python dependencies as needed and run the tests'

setup:
	$(PYTHON) scripts/setup.py
 