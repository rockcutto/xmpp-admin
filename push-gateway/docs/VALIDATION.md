# Provenance and verification — 2026-12-01

## Recovered source

The runnable server was reconstructed from earlier LibreSpan packages: core v0.1 (tests), protocol v0.2, delivery v0.3 (tests), gateway/component v0.4, worker/core/delivery v0.5, preflight v0.6, runner and unit v0.7. Diagnostic packages v1–v3 were inspected. Their diagnostic event intent is implemented directly at queue and HTTP boundaries rather than by patching a deployed server or monkeypatching dependencies.

The historical pilot authenticated a local ejabberd component and later accepted real Web Push requests; phone delivery was observed during prior device tests. Those observations do not certify this new archive. The actual live source tree was not retrieved from the VPS.

## Changes in this candidate

- Remove deployment-specific hostname/enterprise package restrictions; explicitly configure the component JID and authorized XMPP domains. Support LibreSpan release and debug package IDs.
- Accept the XEP-0004 hidden `FORM_TYPE` attribute in publish options while preserving the original secret and publisher checks.
- Add endpoint-based owner-scoped revocation to match the 0.9.5 client; keep node-based revocation and wake payload unchanged.
- Add a new-state initializer, fresh installer, dependency list, documentation and systemd hardening; leave ejabberd configuration manual.
- Add subscription caps, direct diagnostic events, URL/DNS input hardening and consistent HTTP 2xx classification. Legacy fixture-only SQLite connection leaks were removed from tests.

## Verification environment

The offline suite ran in a local Linux container under a non-root account, with Python 3.13.5, cryptography 46.0.4 and aiohttp 3.13.3. Slixmpp and pywebpush were not installed there. The mock/fixture tests do not authenticate a real component or send real Web Push requests; the target Python 3.12 and installed dependency versions must be verified on a clean test VPS. See `RELEASE-CHECKLIST.md`.

## Offline test result

- Ran 102 tests in 1.658s
- OK

Shell syntax: `sh -n install.sh` and `sh -n scripts/test.sh` passed. No live installation was performed.

## RC.2 Git installation packaging verification

- Created a temporary local Git repository, committed the complete source, tagged `v0.1.0-rc.2`, and cloned that tag with `git clone --branch ... --depth 1 --single-branch`.
- From the clean checkout: deployable manifest verification and `sha256sum --strict -c SHA256SUMS` passed; staged source verification also passed.
- Ran the server suite from the checkout as a non-root account: 102 tests passed (Python 3.13.5, 1.679 s, local offline dependencies). The runtime source and tests are unchanged from RC.1.
- Confirmed that documentation-only edits do not affect install verification, and that modified source, an extra source file and a missing manifest entry are rejected. Verified from a different working directory without root.
- Added GitHub Actions definition for a fresh privileged install on a disposable Ubuntu 24.04 runner with Python 3.12, unit validation, dependency checks and refusal of a second install without state changes. The workflow has NOT run on GitHub yet. A full real-dependency installation, actual XEP-0114 handshake and phone delivery remain release gates. No automatic upgrade or migration has been tested or implemented.
