.PHONY: build test demo check

build:
	python3 scripts/build.py

test:
	python3 -m unittest discover -v

demo:
	python3 scripts/demo.py

check: build
	WORKSPACE_BIN=dist/workspace.pyz python3 -m unittest discover -v
	WORKSPACE_BIN=dist/workspace.pyz python3 scripts/demo.py
