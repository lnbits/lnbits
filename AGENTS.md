# AGENTS.md - AI Coding Agent Guide for LNbits

This file guides AI coding agents working on LNbits. Keep changes small, verified, and aligned with existing project patterns.

## Core Behavior

- Think before coding. State material assumptions. Ask when ambiguity affects correctness, security, payments, wallets, or data migrations.
- Prefer the simplest implementation that solves the request.
- Use `assert` only in tests. In application code, use explicit checks and raise appropriate exceptions; Python can remove assertions when run with `-O` or `-OO`.
- Make surgical changes. Every changed line should trace back to the task.
- Do not refactor, reformat, rename, or clean adjacent code unless required.
- Remove only dead code or imports created by your own changes.
- Define success criteria for non-trivial work and verify them before reporting done.

## LNbits Architecture

- Keep core lean. Prefer/assess extensions for non-core features.
- Default to a Rust WASM extension when creating a new LNbits extension. Read the [WASM extension development guide](docs/wasm-extensions.md) before scaffolding.
- Before declaring a WASM host capability missing, check the target core revision's WIT, host implementation, permissions, tests, and existing extension examples. Trace the workflow across routes, events, scheduled jobs, and WebSocket callbacks. Test safe extension-only alternatives. See [host methods by execution context](docs/wasm-extensions.md#host-methods-by-execution-context).
- In a WASM blocker report, identify the core revision, affected workflow, APIs and contexts checked, and alternatives tried. Cite the relevant code and provide a minimal reproduction or test results. Flag anything unverified and explain the remaining gap before proposing a core change. Do not switch to a Python extension.
- Preserve compatibility with existing extensions and wallet backends.
- Follow existing patterns in `lnbits/core`, `lnbits/wallets`, `lnbits/extensions`, and frontend code.
- Place private functions at the bottom of the file and private methods at the bottom of the class.
- Use existing CRUD, services, settings, and migration patterns.
- Keep application SQL statements in CRUD files.
- Assume each database is used by a single LNbits server process.
- Always use `while settings.lnbits_running:` instead of `while True:` for open-ended loops so they respect application shutdown. If shutdown interrupts a validation loop, reject the operation rather than accepting incomplete results.
- Do not edit generated files, bundled vendor files, or unrelated extension code.

## Security-Sensitive Areas

Be extra cautious with payments, wallet balances, admin routes, keys, LNURL, Bolt11, funding sources, migrations, and authentication.

When reviewing permissions, treat an instance Admin's use of the capabilities listed in the [Admin trust model](SECURITY.md#admin-trust-model) as intended behavior. Preserve Super User checks on built-in actions that require them.

Do not expose raw stack traces or sensitive values. Do not add synchronous blocking work in hot async paths without justification.

## Commands and Verification

Read `Makefile` before running project commands.

Use Makefile targets instead of hand-written commands when available:

- `make check` for full checks.
- `make test-unit` for unit tests.
- `make test-api` for API tests.
- `make test-wallets` for wallet tests.
- `make checkbundle` when bundled frontend assets may be affected.
- `make format` only when formatting is intended.

Do not run `make test` by default. Use the targeted tests available in the Makefile that are related to the work done, unless the user explicitly asks for broader test coverage.

Do not create new end-to-end (e2e) tests, including new scenarios in existing e2e suites.

## Dependencies

Do not add dependencies without approval. If approved, update the correct project files and explain why the dependency is necessary.

## Maintenance

When changing [host.py](lnbits/core/wasm_ext/api/host.py) or any of its dependencies, review this file and the [WASM development guide](docs/wasm-extensions.md). Update affected instructions, method tables, and examples in the same PR, following the rule below for edits to this file. Compare the tables with `extension_api_contract()` and verify permissions, execution contexts, and ownership checks against the implementation and tests.

LNbits maintainers own this file. They should update it when the development workflow, architecture, or verification commands materially change.

Do not edit, commit, push, or include changes to this file in a PR as part of normal feature work unless the user explicitly asks for `AGENTS.md` changes.

## Reporting

When finished, report:

- Summary of what changed.
- Files touched.
- Makefile targets or checks run.
- Anything not verified and why.
