--analysis GUSPIMPLE or --analysis GUMPLE, with --xml PATH to run either xml

to do a quick test rather than all FDs: 	
--studies test runs nominal and Asymmetric MEC, each with and without oscillations

to run full campaign:
--studies full runs the existing study catalogue and audits the weights against the selected XML

FC stats runs:
--fc-toys 1000 or --fc-toys 10000 per mode, for both syst-only and stat+syst

note about the defaults:
- nominal and internal-dial studies (ex, intra model) share the nominal cache
- external_weights.xml is the mega xml for the external applied weights, shared by the rest of the studies
- each profile uses -200 on its own node, with one MPI rank per node
- default profile time is 20min
- for first time on a new xml, i would recommend --profile-walltime dynamic, which builds the external cache on one node while the other builds the nomial cache and runs both nominals fits, and then requests 1.5 x nominal osc fit time + 2 minutes for the rest of the profiles
- override default walltimes with --process-walltime, --profile-walltime, or --fc-walltime
- it makes the studies from the xml, but the defaults can be overridden with a csv of inputs (see example below)

12/5 run times:
guspimple FC 1000 toys: ~17 min each, so 2hr 50 min -ish for 10,000
gumple 10,000 toys: ~38 min
guspimple profile: ~10 min


recommended set up format example:
module load frameworks
py=/flare/neutrinoGPU/hmccrigh/horn_workbench_python_modern/bin/python
launcher="$HOME/run_guspimple_v11_fd.py"
base=/flare/neutrinoGPU/hmccrigh_shared/spimple_time_testing
xml=/flare/neutrinoGPU/SBN_PROfit/sbn-joint-merge/v11/combined_gumple_spine_v11_correlated.xml


example test run with 1,000 toys:
test_out="$base/guspimple_v11_test_$(date +%Y%m%d_%H%M%S)"

"$py" "$launcher" prepare --analysis GUSPIMPLE --xml "$xml" \
  --studies test --fc-toys 1000 --out "$test_out" &&
"$py" -u "$launcher" start --out "$test_out" --account 17979



example full campaign with 10,000 toys:
full_out="$base/guspimple_v11_full_$(date +%Y%m%d_%H%M%S)"

"$py" "$launcher" prepare --analysis GUSPIMPLE --xml "$xml" \
  --studies full --fc-toys 10000 --out "$full_out" &&
"$py" -u "$launcher" start --out "$full_out" --account 17979

then plot:
bash "$HOME/plot_stuff.sh" --campaign "$run" --share --out "$out"

to override with new csv of studies:
"$py" "$HOME/run_guspimple_v11_fd.py" prepare \
  --analysis GUSPIMPLE --xml "$xml" \
  --studies-csv "$HOME/default_studies.csv" \
  --fc-toys 10000 --out "$out"

"$py" -u "$HOME/run_guspimple_v11_fd.py" start --out "$out" --account 17979
