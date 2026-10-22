# validation — version 2.1.0, 2026-10-22

**Local bulk/backend checks: PASS. Native corrected/bulk smoke: pending.**

- 25 local checks passed in 11.208 seconds. Summary: `TEST_REPORT.txt`. Bulk tests exercise the actual CLI preparation path plus imports, combinations, controller state and smoke-only resume. Backend tests execute frozen launchers and job scripts with fake PROfit/MPI/PBS commands.
- The test double registers injectable spline identifiers from XML text/name attributes. It rejects fabricated names with the native-style zero-exit error. The BIND regression rejects `multisigma_BIND`, accepts `BIND`, and preserves failed attempts.
- Synthetic result fixtures are file markers with ROOT headers, not native PROfit results or complete ROOT objects. Local success does not certify numerical/physics closure.
- Python 3.6 grammar was checked; an actual Python 3.6 runtime was not available.

## Native evidence

Original 2.0.0 smoke job 8954005 passed the nominal profile pair, then rejected both Bind profiles with `Unrecognized spline multisigma_BIND. Ignoring this injected shift.` FC had not started. The native log registers DetVar `BIND`, combines detector sections and applies restrict=[0,1]. The incorrect prefix was removed in 2.0.1 and remains removed in 2.1.0. The older permissive mocks did not establish that the original alias worked.

No successful corrected native rerun has been reported in this conversation. The bulk interface, GUMPLE route, separate-data handling and another account's access retain their respective native validation limits.

For the small native check, use `python3 gump.py smoke studies.csv --out /path/to/fresh/output`. It submits only the bounded smoke: nominal plus the first variation in the first analysis, up to four full profiles. No FC is included unless `--fc` is supplied; then smoke adds three toys in one selected mode. The `run` action continues into the full production campaign after its small smoke passes. Native smoke does not validate every configured study or throw mode.

Frozen files and results from existing campaigns are not edited by source-package updates.
