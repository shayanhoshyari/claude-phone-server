UV := $(shell command -v uv 2>/dev/null)

.PHONY: lint publish _check_uv

lint: _check_uv
	$(UV) tool run ruff check scripts

publish: _check_uv
	$(UV) run --script scripts/publish.py

_check_uv:
ifndef UV
	$(error uv not found. Install it from https://docs.astral.sh/uv/getting-started/installation/)
endif
