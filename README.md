# gump campaigns on aurora

- put your studies in one CSV. one command checks the inputs, runs a small smoke, then feeds the whole campaign to PBS.
- each study gets a no-osc + osc profile pair. add `--fc` if you also want nominal FC.
- no per-study launch commands, JSON setup, manual job scripts, or `nohup` needed. Python 3.6+, no pip install.

**start here**

- unzip the package on Aurora and go into `gump_campaign_launcher`.
- make a `studies.csv`. add as many rows as you need; paths are relative to the CSV unless absolute:

```csv
study,xml,inject,exclude
nominal,/path/to/nominal.xml,,
bind_plus,,BIND=1,
my_shift,/path/to/my_shift.xml,FD_MyShift=1,FD_MyShift
```

- blank `xml` means use nominal. physical nuisances stay free; put an artificial fake-data dial in `exclude` when it should not be fitted. `FD_MyShift` is a placeholder for a dial already defined in your study XML.
- launch the lot:

```bash
python3 gump.py run /path/to/studies.csv --out "/flare/neutrinoGPU/$USER/my_studies"
```

- that's it. it prepares everything, starts a detached controller, runs the smoke, and submits production if smoke passes. it prints the log and status commands. you can log out.
- **only want the small check?** use `smoke` instead of `run`. it stops after at most **two studies from the first analysis**: nominal + the first variation, two profile fits each. no FC unless you add `--fc`; then smoke adds just **three toys in one mode**.
- **want to inspect the full list first?** use `plan` instead of `run`. it submits nothing. run the same command with `run` when ready.

**already have a campaign like this?**

- point it at the prepared campaign folder instead of writing another table:

```bash
python3 gump.py run /path/to/old_campaign --out "/flare/neutrinoGPU/$USER/new_studies"
```

- it imports the ready XMLs and study definitions into a fresh campaign. supported layouts include the legacy `studies.json` campaigns, no-CV/intra-model v4, the configurable workflow, and this launcher. old results are left alone. `--fc` is still opt-in.

**a billion combinations**

- write the axes once. e.g. three independent ±1 choices:

```csv
axis,dials,values,exclude
cpi,FD_CPI,-1;1,yes
fsi,FD_FSI,-1;1,yes
reint,FD_Reint,-1;1,yes
```

- generate all eight combinations, plus nominal. replace the placeholder dial names with yours; the study XML must already define all three:

```bash
python3 gump.py sweep axes.csv --nominal GUMP=/path/to/nominal.xml --study-xml GUMP=/path/to/all_three_dials.xml --out studies.csv
python3 gump.py run studies.csv --out "/flare/neutrinoGPU/$USER/combinations"
```

- repeat `--nominal` / `--study-xml` for GUMPLE too. an axis can shift a group of dials together: separate their names with semicolons. `exclude=yes` removes those injected dials from the fit; use `no` for physical nuisances you want the fit to absorb.

**the few useful options**

- `--fc`: nominal ensembles only, default 10,000 toys each, submitted stat+syst → stat-only → syst-only ahead of profiles. `--toys N` changes the production count; repeat `--fc-mode` to select modes.
- `--binary /path/to/PROfit --runtime /path/to/setup.sh --account your_allocation`: override the shared build/runtime and allocation defaults.
- GUMP is the default analysis for a table. add an `analysis` column for GUMPLE/both, with a nominal row for each.
- already have a folder of prepared data XMLs? use `run --data-dir /path/to/data_xmls --nominal GUMP=/path/to/fit.xml --out /path/to/output`. every XML in that folder becomes a study; no rows to type.
- `python3 campaign.py dials /path/to/study.xml` lists enabled spline identifiers and labels. identifiers come from XML text/name; `Bind` resolves to `BIND` in the r25 XML.

**check / restart**

```bash
python3 gump.py status /path/to/output
python3 gump.py resume /path/to/output
```

- `status` shows smoke, failures, profile progress and FC, and updates `results.csv`. `resume` restarts the background feeder and skips active/completed work.
- the feeder counts all your jobs toward Aurora's five-job limit and retries the PBS per-user-limit rejection.
- output folder: `launch.log` for the controller, `studies.csv` for the expanded list, `commands.json` for exact PROfit calls, and `work/results/` for products.
- use a new output folder when changing definitions/settings. a failed or ambiguous submission is never silently turned into a duplicate.
- more table examples and restart details: [DETAILS.md](DETAILS.md). source fixes and actual validation limits: [PATCHES.md](PATCHES.md), [VALIDATION.md](VALIDATION.md).
