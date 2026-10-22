# source versions and patches

This is a new small launcher built from the recovered campaign workflows, not a copy of a live Aurora checkout. The source archives and their SHA-256 hashes are recorded in `SOURCE_AUDIT.json`.

| Recovered source | What it establishes |
| --- | --- |
| `gump_r24_3_setup.py`, Oct 13 | `QSUB_LIMIT_RETRY_PATCH_V1`: retry PBS's per-user-limit rejection while preserving job records; fresh caches for new input XMLs. |
| `gump24_precompiled_setup.py`, Oct 14, latest saved version | Nominal 10,000-toy FC first in stat+syst, stat-only, syst-only order; paired profiles; one MPI rank per task; XML and executable hashes; no nested MPI. |
| `gump24_build_shared_profit.py`, Oct 14, latest saved version | Pinned develop a85cd854 + smooth-systs 4d9dbde shared build; explicit Vdt headers/library, current GCC/Clang wrapper, MPI disabled inside PROfit; runtime exports ROOT/Spack library paths. |
| `gump_study_workflow_v1.zip`, Oct 16 | Configurable analyses and studies; grouped profile execution; immutable XML/input checks; final adopted χ² parsing; output checks and resume. That package did not launch new FC ensembles. |
| `nocv_intramodel_v4.zip`, Oct 16 | Distinct nominal/data XML paths; preserve the nominal fit model for weighted fake data; omit `--use-fake-data` when supplying `--data`; preload and verify a separate data cache; check restricted injection ranges; artificial LQCD dial excluded while physical nuisance injections remain free. Its special-case Bind prefix was subsequently shown to be wrong and removed in 2.0.1. |
| `horn_workbench_aurora.zip`, Oct 19 | Two-stage preparation/profile launcher, queue accounting, separate horn-weight data XMLs and input-error checks. Context records successful preparation but profiles job 8946458 failed; its eventual diagnosis was not recovered. It is not treated as a validated profile baseline. |

- The older generic matrix launcher also established that PROfit's `-o` is a **relative output qualifier**. Putting a directory there could leave a zero-exit command without the expected products. Each new attempt now runs in its own directory and uses a simple qualifier.
- The October 19 weight-building step required modern Python after Python 3.6 could not install uproot 5.6. The campaign-only launcher here needs no uproot/numpy/pandas and stays compatible with Python 3.6 syntax/APIs. Weight generation remains a separate step.
- Every profile/process/toy invocation runs through the established one-rank MPI command with 102 bound logical CPUs; there is no Python process holding an MPI rank and launching nested MPI.
- FC flags stay after the `fc` subcommand. Stat-only and syst-only throw flags are mutually exclusive. Shifted studies get paired profiles; only each analysis's nominal Asimov gets new FC ensembles. The same profile pair serves all throw modes.
- Queue accounting includes jobs outside this campaign. Both the pre-count and the PBS rejection retry are retained. This launcher polls every 30 seconds, rather than the historical patch's 120-second rejection delay.
- It records a claim before qsub, validates the returned job ID, and never automatically resubmits an ambiguous claim. Resume checks PBS state and skips successful profiles.
- Process caches are keyed by the frozen fit XML; separate data caches are keyed by study; smoke caches/results are isolated from production. Partial/failed attempts are retained for diagnosis.
- Profile completion requires a final adopted χ², a nonempty expected ROOT file with a ROOT header, and a clean process exit/input-error scan. FC additionally requires the exact requested number of finite nonnegative χ² toy rows in the expected CSV. Output hashes are checked when reusing completion receipts.
- The launcher does not compile or patch PROfit. The original shared runtime carries the ROOT/Vdt/library setup fixes; an alternate binary/runtime can be selected in the recipe. Current permissions, shared-library availability and native `--data` behavior still need the real Aurora smoke on the chosen installation.

## 2.0.1 — native Bind failure, October 22

- Aurora smoke job 8954005 completed the nominal profile pair, then rejected both shifted profiles with `Unrecognized spline multisigma_BIND. Ignoring this injected shift.` FC had not started.
- The native log registers DetVar variation `BIND`, combines it across detector sections, and applies restrict=[0,1]. The launcher now follows PROconfig's identifier rule: XML element text, falling back to the `name` attribute. It never adds a `multisigma_` prefix to a name.
- The test double now registers spline identifiers from XML rather than accepting any injected name. A regression test requires the old fabricated name to fail and the registered BIND identifier to run. These remain launcher tests, not a substitute for the native rerun.
- Prepare a fresh campaign with the corrected source launcher. The failed campaign's frozen launcher, receipts and outputs remain unchanged.

## 2.1.0 — bulk campaigns and bounded smoke

- Added `gump.py run TABLE --out OUTPUT`: prepare the complete campaign, detach a controller, run the small smoke, then submit all requested studies through the existing five-job feeder. `plan` submits nothing; `smoke` stops after the check.
- One CSV/TSV holds all studies. Added imports of prepared legacy/configurable/no-CV campaign catalogs and a data-XML directory route. Original campaign files are not modified.
- `sweep` expands grouped dial axes into every Cartesian combination for each supplied analysis, with a nominal reference per analysis. Injection ranges and definitions are checked before writing. No branch names, new weights or new splines are guessed.
- The default smoke is bounded to nominal plus one variation in the first analysis. Optional FC smoke is three toys in one mode, rather than all selected production ensembles.
- The detached controller and frozen bulk script are included in the campaign. Resume preserves whether the original request was smoke-only or full production; it cannot implicitly promote smoke into production.
- Removed the personal smoke-check section/helper from the public package. Rewrote README around one table and one command; lower-level commands remain available for advanced recipes.
- This release does not modify, cancel or reorder any existing Aurora job. Its new native execution remains pending the small smoke.
