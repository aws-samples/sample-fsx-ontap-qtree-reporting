.PHONY: inline test validate

inline:
	python3 scripts/sync_inline.py

test:
	python3 -m unittest discover -s tests -v

validate:
	python3 scripts/sync_inline.py --check
	python3 -m py_compile src/configurator.py src/reporter.py
	cfn-lint examples/storage.yaml reporting.yaml
