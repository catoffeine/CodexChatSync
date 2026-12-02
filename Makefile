UV ?= uv
CHAT_SYNC = $(UV) run --isolated --locked python -m chat_sync

.PHONY: install ui check-bucket config

ui:
	$(CHAT_SYNC)

check-bucket:
	$(CHAT_SYNC) --check-cloud

config:
	$(CHAT_SYNC) --configure

install:
	$(UV) run --no-project install.py
