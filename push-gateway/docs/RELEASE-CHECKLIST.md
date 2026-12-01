# Release gate — proposed v0.1.0-rc.2

Do not label the archive production-ready until all required checks are complete.

## Source and packaging

- [x] Reconstruct gateway source from original v0.1–v0.7 packages, without copying private state or host-specific deployment values.
- [x] Adapt client-facing registration/revocation protocol and run offline regression suite.
- [x] Provide fresh installer, configuration example, service unit, bilingual documentation.
- [ ] Compare reconstructed modules with the deployed server's source-only hashes/diffs; review any behavioral drift. Do not export secrets or the registration database.
- [ ] Confirm server-source licensing; approve the proposed GPL-3.0-only text or select a different license. Rename the approved file to `LICENSE` before distribution (license/documentation are outside the deployable manifest).
- [x] Add source manifest verification, tagged Git install instructions, LF normalization and fresh-install CI definition.
- [ ] Publish the approved source and signed/verified tag; require a green CI installation run from the tag.
- [ ] Resolve and lock dependencies on the supported platform, review licenses and vulnerability advisories, independently review code and installation script.

## New test server (not the current pilot)

- [ ] Install on a clean supported Linux VPS with Python 3.12 and ejabberd 26.09. Record exact package versions. Verify manifest, all tests, state permissions, unit syntax and no unsolicited changes to ejabberd/firewall.
- [ ] Configure the local listener, confirm XEP-0114 authentication and XEP-0357 discovery. Verify the listener is not exposed publicly.
- [ ] Register release and debug clients; check XMPP enable, stable re-registration, node and endpoint revocation, unauthorized account/publisher rejection.
- [ ] Confirm real encrypted FCM Web Push acceptance and phone notification while screen is off; repeat after long idle, network change, reboot and transient outage. Verify XMPP synchronization and no message body in the push payload.
- [ ] Test one compatible external UnifiedPush distributor and a second XMPP domain separately before advertising those paths as tested.
- [ ] Verify endpoint allowlist, redirect refusal, private-address/DNS handling, stale jobs, retry limits, provider 404/410 and 429 responses using controlled test fixtures.
- [ ] Revoke or replace a subscription with queued jobs; check that a revoked subscription cannot start a new delivery after the worker observes revocation. Test queue recovery and duplicate wake events after process failure.
- [ ] Review logs for metadata leaks; test backup/restore and a failed install without losing existing state. Decide retention and operational abuse controls.
- [ ] Record real results in `docs/VALIDATION.md`; publish only the verified source/tag and matching checksums. Mark the first release as pre-release until the gates are met.
