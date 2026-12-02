.PHONY: test fixtures clean

# Synthetic MPEG-TS with known timestamp damage → fixtures/out/
fixtures:
	./fixtures/make_test_stream.sh

# Full suite: Python unittest, TypeScript package tests, Rust workspace (if declared).
# When a [workspace] exists, build first so tests/test_cross.py can find
# target/debug/repair-rust and encode-rust, then cargo test after unittest/npm.
test:
	@if grep -q '^\[workspace\]' Cargo.toml 2>/dev/null; then \
		cargo build --workspace; \
	else \
		echo "skipping cargo build: Cargo.toml has no [workspace] (Rust branch not merged yet)"; \
	fi
	python3 -m unittest discover -s tests -v
	npm test --prefix packages/stream-utils
	@if grep -q '^\[workspace\]' Cargo.toml 2>/dev/null; then \
		cargo test --workspace; \
	else \
		echo "skipping cargo test: Cargo.toml has no [workspace] (Rust branch not merged yet)"; \
	fi

clean:
	rm -rf fixtures/out
