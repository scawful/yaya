.PHONY: build test eval eval-live install lint clean

build:
	./scripts/build_ax.sh

test:
	pytest -q tests/test_yaya.py

eval: build
	python3 evals/run_eval.py

lint:
	python3 -m py_compile yaya.py mcp_server.py tests/test_yaya.py evals/run_eval.py
	bash -n scripts/build_ax.sh scripts/install.sh

install: build
	./scripts/install.sh

clean:
	rm -f bin/yaya-ax
	rm -rf __pycache__ tests/__pycache__ .pytest_cache

eval-live: build
	python3 evals/run_eval.py --live
