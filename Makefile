# Stack-chan MCP bridge. Quick start: make setup
SHELL := /bin/bash
CONTAINER ?= stackchan-bridge
export BRIDGE_CONTAINER := $(CONTAINER)
COMPOSE := docker compose
PLACEHOLDER := your-xiaozhi-mcp-endpoint-goes-here
SMOKE ?= tools/smoke.txt

.PHONY: help check env build up setup run logs test test-web test-youtube stop restart warp-rotate

help:
	@echo "make setup    check tools, check .env, build and start the bridge"
	@echo "make run      same as setup"
	@echo "make logs     follow bridge logs"
	@echo "make test     call tools from every module inside the running bridge"
	@echo "make test-web  opt-in: one DuckDuckGo web search (kept out of make test so it never trips their bot check)"
	@echo "make warp-rotate  force a fresh WARP account now (auto-rotate also does this when YouTube blocks the current one)"
	@echo "make test-youtube  opt-in: live YouTube caption reads (kept out of make test so it never trips YouTube's caption limit)"
	@echo "make stop     stop the bridge"
	@echo "make restart  restart the bridge"

check:
	@command -v docker >/dev/null || { echo "ERROR: docker not found. Install Docker Desktop or Docker Engine." >&2; exit 1; }
	@docker compose version >/dev/null 2>&1 || { echo "ERROR: 'docker compose' not available. Install the Docker Compose v2 plugin." >&2; exit 1; }
	@docker info >/dev/null 2>&1 || { echo "ERROR: Docker daemon not running. Start Docker and retry." >&2; exit 1; }

env:
	@if [ ! -f .env ]; then cp .env.example .env; echo "ERROR: created .env from .env.example. Edit .env, set MCP_ENDPOINT to your Xiaozhi MCP endpoint (wss://...), then run make setup again." >&2; exit 1; fi
	@grep -q '^MCP_ENDPOINT=wss\?://' .env || { echo "ERROR: .env has no MCP_ENDPOINT=wss://... line. Set it and retry." >&2; exit 1; }
	@! grep -q '$(PLACEHOLDER)' .env || { echo "ERROR: .env still has the example MCP_ENDPOINT. Replace it with your own endpoint." >&2; exit 1; }

build: check env
	$(COMPOSE) build stackchan-bridge

up: check env
	$(COMPOSE) up -d --build --no-deps stackchan-bridge warp

# Force a fresh WARP account now (bypasses the 10 min / 6-per-day auto-rotate cap). Uses the in-container rotate path
# (a trigger file on the shared control volume) so the bridge never needs the docker socket. If the warp container is
# down, fall back to wiping the account volume and starting it again.
warp-rotate: check env
	@if docker exec $${WARP_CONTAINER:-stackchan-warp} true >/dev/null 2>&1; then \
	  docker exec $(CONTAINER) python -c "import warp_ctl, sys; sys.exit(0 if warp_ctl.force_and_wait() else 1)"; \
	else \
	  $(COMPOSE) stop warp; \
	  docker rm -f $${WARP_CONTAINER:-stackchan-warp} >/dev/null; \
	  docker volume rm stackchan-warp >/dev/null; \
	  $(COMPOSE) up -d --build --no-deps warp; \
	fi
	@docker exec $(CONTAINER) python -c "import stackchan_http as sh; print('WARP cooldown cleared' if sh.clear_cooldown('youtube-captions-warp') else 'no WARP cooldown was set')"
	@echo "New WARP account registered. Captions work again; the home-IP cooldown is untouched."

setup run: up
	@echo "Bridge started as $(CONTAINER). Check with: make logs  /  make test"

logs:
	docker logs -f --tail 100 $(CONTAINER)

test:
	@docker exec -i $(CONTAINER) python - < tools/test_bridge.py || exit 1
	@fail=0; while IFS='|' read -r srv tool args; do [ -z "$$srv" ] || [ "$${srv:0:1}" = "#" ] && continue; if [ "$$srv" = "!restart" ]; then c=$${tool:-$(CONTAINER)}; if docker restart $$c >/dev/null; then echo "PASS restart $$c (saved state must survive it)"; else echo "FAIL restart $$c"; fail=1; fi; continue; fi; out=$$(docker exec -i $(CONTAINER) python - "$$srv" "$$tool" "$$args" < tools/sc_t.py 2>&1); last=$$(tail -1 <<<"$$out"); if grep -q 'err=False' <<<"$$last"; then echo "PASS $$srv/$$tool $$last"; else echo "FAIL $$srv/$$tool $$last"; fail=1; fi; done < $(SMOKE); exit $$fail


test-web:
	@$(MAKE) --no-print-directory test SMOKE=tools/smoke-web.txt

test-youtube:
	@$(MAKE) --no-print-directory test SMOKE=tools/smoke-youtube.txt

stop:
	$(COMPOSE) stop stackchan-bridge

restart:
	$(COMPOSE) restart stackchan-bridge
