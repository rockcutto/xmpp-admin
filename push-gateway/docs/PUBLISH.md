# Gateway source in XMPP Admin

This release candidate is bundled in `push-gateway/` of the modular XMPP Admin repository. Use the root setup wizard or the independent gateway installer. The deployable manifest and original RC.2 code remain unchanged; the original validation describes the standalone package. A monorepo tag must describe the entire stack, not silently reuse the standalone gateway tag.

The root MIT license covers XMPP Admin and the new orchestration, not an automatic relicensing of the gateway. `LICENSE.proposed-GPL-3.0-only` records the proposed gateway license; the owner must confirm the final license before a stable public release.

Before tagging, verify the manifest, run both suites and perform a live deployment test. Never publish generated keys, configuration, database or backups.
