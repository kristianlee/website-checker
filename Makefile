# Default configuration (override via `make run BASE_URL=https://yoursite`)
BASE_URL ?= https://www.guildhallfeoffment.org/
MAX_PAGES ?= 526
EXPECTED_EMAIL_DOMAIN ?= guildhallfeoffment.suffolk.sch.uk
LOG_LEVEL ?= INFO
OUTPUT ?= report.json
HUMAN_OUTPUT ?= report.txt
SPELLING_EXCEPTIONS ?= spelling_exceptions.txt
IGNORE_URL_FILE ?= ignore_urls.txt

.PHONY: venv install run clean system-deps

venv: .venv

.venv:
	uv venv .venv

install: system-deps .venv requirements.txt
	uv pip install --python .venv/bin/python -r requirements.txt

run: install
	uv run --python .venv/bin/python -- python website_checker.py $(BASE_URL) \
		--max-pages $(MAX_PAGES) \
		--expected-email-domain $(EXPECTED_EMAIL_DOMAIN) \
		--log-level $(LOG_LEVEL) \
		--output $(OUTPUT) \
		--human-output $(HUMAN_OUTPUT) \
		--spelling-exceptions $(SPELLING_EXCEPTIONS) \
		--ignore-url-file $(IGNORE_URL_FILE)

clean:
	rm -rf .venv

system-deps:
	@command -v brew >/dev/null 2>&1 && brew install enchant || { \
		echo "Please install the enchant runtime manually (brew install enchant)."; \
		exit 1; \
	}
