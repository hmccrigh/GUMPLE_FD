# bulk input and execution details

- the main interface is `gump.py`. the lower-level `campaign.py init/add/prepare` commands remain available for existing recipes, but are not required for ordinary campaigns.
- `run` prepares/freeze-checks inputs, starts a detached controller, runs the small smoke, then feeds production jobs to PBS. `smoke` performs only the small check. `plan` prepares jobs and the expanded list without submitting anything.
- the default smoke covers nominal + the first variation in the first analysis: up to four full profiles. if nominal FC is enabled, smoke tests three toys in one selected mode, preferring stat+syst. this is a bounded execution check, not validation of every dataset, analysis, throw mode or weight definition.

**study table**

CSV and TSV are accepted. unused columns can be omitted. paths resolve relative to the table; command-line paths resolve relative to the current directory.

| Column | Meaning |
| --- | --- |
| `study` | Unique name within an analysis. `nominal` defines the reference. |
| `analysis` | GUMP by default; use GUMPLE or your own name. |
| `xml` | Fit XML; blank means that analysis's nominal XML. Nominal rows need this unless supplied with `--nominal`. |
| `inject` | Spline shifts, e.g. `BIND=1` or `Dial A=1;Dial B=-1`. |
| `exclude` | Explicit fit exclusions, separated by semicolons. Physical nuisances are not automatically excluded. |
| `data_xml` | Already-prepared data-format XML, fitted with the selected fit XML. |
| `physics` | Physics injection, e.g. `dmsq=1;sinsq2thmm=0.01`. |
| `poisson` | `yes` to Poisson-fluctuate MC fake data. |
| `seed` | Optional dataset seed, shared by both members of its profile pair. |
| `enabled` | Optional `no` to skip a row. |

- one nominal row is required per analysis, or provide `--nominal ANALYSIS=/path/to/nominal.xml`. an artificial-dial study should reference an XML that already defines that dial; this tool does not create event weights or new splines.
- nominal uses its nominal XML without injections or exclusions. unknown settings, missing inputs, unregistered spline names and shifts outside XML `restrict` bounds fail before jobs are submitted.
- detector-variation `name` attributes are preserved. there is no automatic `multisigma_` prefix.
- `data_xml` must have exactly one `data` subchannel per channel and matching detector exposures, channels and binning. it is not combined with MC injections/throws. the launcher omits `--use-fake-data`, preloads an isolated data cache, and requires evidence of data loading in the profile log.
- `--data-dir` assigns every `*.xml` in a directory to one analysis. its nominal fit XML is skipped if it is also in that folder. prepared data-format XMLs are required; a folder of ordinary fit XMLs does not imply a fake-data definition.

**sweeps**

- `sweep` reads `axis,dials,values,exclude` and writes a complete study table. semicolons separate dials shifted together and possible shift values. all independent axis combinations are generated.
- `--nominal ANALYSIS=XML` defines each reference. `--study-xml ANALYSIS=XML` optionally selects a different fit XML with all artificial dials defined; otherwise the nominal XML is used.
- each dial belongs to only one axis. values and generated definitions are validated against the XML before writing. the output table is never overwritten automatically.
- adding another analysis repeats the same combinations with that analysis's XMLs. two analyses with three binary axes give 18 datasets including nominal, or 36 profile fits.

**imported campaigns**

- point `run/plan/smoke` at a prepared folder with `studies.csv`, `studies.tsv`, `studies.json`, `manifest.json`, `plan.json` or a current-format config. explicit study tables take priority.
- imports use prepared XMLs, recorded injections/exclusions, physics controls and available seeds. the old single-FD-dial runner's exclusion rule is preserved; native multi-dial injections keep their explicit exclusions.
- the original directory is read-only to this workflow. a new output path is required. no old cache, result or submission receipt is reused as a new result.
- source binary/runtime settings are retained when recorded, and can be overridden. FC is disabled unless `--fc` is explicitly supplied.
- if an old campaign has no nominal row, supply the nominal XML with `--nominal`. unsupported/incomplete metadata fails instead of guessing a fake-data recipe.

**execution / restarting**

- `--out` is the campaign directory. a neighboring `NAME.recipe.json` records the generated backend recipe. the campaign has frozen copies of the backend, bulk driver, runtime and XMLs, plus job scripts and input fingerprints.
- the controller logs to `launch.log`, records state in `flow.json`, and runs in its own session with stdin disconnected. no shell-level `nohup` is required. a `flow.lock` prevents concurrent feeders for the same campaign.
- use `status OUTPUT` for progress and `resume OUTPUT` for a stopped feeder or a finished failed job. active PBS jobs and verified successful fits are skipped. the failed attempts remain available for inspection.
- rerunning the same `run TABLE --out OUTPUT` command uses that frozen campaign if definitions/options match. changed definitions/options require a new output directory.
- default resources remain one node per paired profile job or nominal FC analysis/mode, 102 logical CPUs, two-hour profile/smoke allocations, and twelve-hour FC allocations. the generated `.recipe.json` can be edited before preparing a new campaign through the lower-level backend if advanced resource changes are needed.
- FC submission order is stat+syst, stat-only, syst-only, before profile pairs. PBS decides actual execution order. the feeder waits while all user jobs count toward the five-job limit; running jobs are never reordered or cancelled.
- an ambiguous qsub leaves a `SUBMITTING` claim. inspect `qstat` and `submissions.json` before reconciling that entry; automatic retry could duplicate a job.
- a profile pair with significantly negative noosc-minus-osc chi2 needs inspection of its minima, not repeated submission of the same completed fits. change settings/seed in a new campaign if a refit is needed.
- `-o` values are relative qualifiers, and each attempt has its own directory. expected ROOT products/header and final adopted chi2 are required. FC requires exactly the requested number of finite nonnegative chi2 rows. these checks do not certify physics closure or complete ROOT object structure.
- full-content input hashes are optional in lower-level recipes (`hash_inputs: true`). input sizes/mtimes and glob membership are always checked. `python3 OUTPUT/launcher.py audit OUTPUT --deep` checks the frozen recipe and inputs.
