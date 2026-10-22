"""Offline integration tests. PROfit, MPI and PBS here are explicit test doubles.

These exercise launcher behavior; they do not validate PROfit or any physics.
"""
from pathlib import Path
import ast
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import campaign as gc

FAKE_PROFIT = r'''#!PYTHON
from pathlib import Path
import csv, json, os, sys
args=sys.argv[1:]
if '--help' in args:
    print('--use-fake-data --syst-only --inject-systs --exclude-systs --data --pval --stat-only-throws --syst-only-throws --poisson-throw')
    raise SystemExit(0)
if 'PALS_RANKID' not in os.environ:
    raise RuntimeError('PROfit must run inside the test MPI wrapper')
with open(os.environ['FAKE_CALLS'],'a') as f:
    f.write(json.dumps(dict(argv=args,cwd=str(Path.cwd())))+'\n')
def value(flag): return args[args.index(flag)+1]
tag=value('-t')
if 'process' in args:
    for suffix in ['prop.bin','syst.bin']: Path(tag+'_'+suffix).write_bytes(b'fake process cache')
    raise SystemExit(0)
out=value('-o')
assert '/' not in out
assert Path(tag+'_prop.bin').is_file() and Path(tag+'_syst.bin').is_file()
kind=os.environ.get('FAKE_FAILURE','')
if kind=='unknown_dial': print('Unrecognized spline: missing');raise SystemExit(0)
if kind=='compile': print('Error in <TTreeFormula::Compile>: bad branch');raise SystemExit(0)
if '--inject-systs' in args:
    import xml.etree.ElementTree as ET, re
    text=re.sub(r'<\?xml[^>]*\?>','',Path(value('-x')).read_text())
    tree=ET.fromstring('<root>'+text+'</root>')
    known={(n.text or '').strip() or n.get('name') for n in tree.iter('systematic')}
    i=args.index('--inject-systs')+1
    while i<len(args) and args[i] not in ('--exclude-systs','--syst-only','profile','fc','--inject','--poisson-throw'):
        if args[i] not in known:
            print('Error: Unrecognized spline '+args[i]+'. Ignoring this injected shift.')
            raise SystemExit(0)
        i+=2
if '--data' in args:
    assert '--use-fake-data' not in args
    if kind!='ignored_data': print('Loading Data from precalc binary input')
if 'plot' in args:
    assert '--data' in args
    Path(tag+'_data.bin').write_bytes(b'fake separate data')
    raise SystemExit(0)
if 'profile' in args:
    if '--data' in args: assert Path(tag+'_data.bin').is_file()
    if kind!='missing_root':
        Path(tag+'_'+out+'_PROfile.root').write_bytes(b'bad!' if kind=='bad_root' else b'root'+b'FAKE_ROOT_FIXTURE')
    if kind!='missing_chi2':
        print('print_global_fit_results || Global Best Fit chi^2: 999')
        print('print_global_fit_results || Global Best Fit chi^2: '+str(10 if '--syst-only' in args else 9))
    raise SystemExit(0)
assert 'fc' in args and '--pval' in args
assert ('--stat-only-throws' in args)+('--syst-only-throws' in args)<=1
assert 'nominal' in tag
count=int(value('-u'))
print('FC test double: '+str(count)+' toy rows')
Path(tag+'_'+out+'_FC.root').write_bytes(b'root'+b'FAKE_ROOT_FIXTURE')
with Path(tag+'_'+out+'_FC.csv').open('w',newline='') as f:
    w=csv.writer(f);w.writerow(['chi2_syst','chi2_osc'])
    for i in range(count-(1 if kind=='short_toys' else 0)):
        w.writerow([10,'nan' if kind=='nonfinite_toy' and i==0 else -1 if kind=='failed_toy' and i==0 else 9])
'''

FAKE_MPI = r'''#!PYTHON
import os, sys
args=sys.argv[1:]
assert args[:6]==['-n','1','--ppn','1','--cpu-bind','list:1-51,53-103']
assert 'PALS_RANKID' not in os.environ, 'Nested MPI!'
os.environ['PALS_RANKID']='0'
os.execv(args[6],args[6:])
'''


class CampaignTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.bin = self.base / 'bin'
        self.bin.mkdir()
        self.calls = self.base / 'calls.jsonl'
        for name, text in [('PROfit', FAKE_PROFIT), ('mpiexec', FAKE_MPI)]:
            p = self.bin / name
            p.write_text(text.replace('PYTHON', sys.executable))
            p.chmod(0o755)
        self.runtime = self.base / 'runtime.sh'
        self.runtime.write_text('export PATH=' + gc.shell([self.bin]) + ':"$PATH"\nexport FAKE_CALLS=' + gc.shell([self.calls]) + '\n')
        self.input = self.base / 'events.root'
        self.input.write_bytes(b'root fake input')
        self.nominal = self.base / 'nominal.xml'
        self.nominal.write_text('''<?xml version="1.0"?>
<mode name="nu"/><detector name="A" pot="1"/>
<channel name="numu1p"><bins min="0" max="1"/><subchannel name="cvcc"/></channel>
<variation_list>
<systematic type="spline" plotname="Fake Dial">multisigma_fd</systematic>
<systematic type="spline" name="BIND" plotname="Bind" restrict="0, 1"/>
</variation_list>
<MCFile filename="events.root" treename="SelectedEvents"><branch additional_weight="(x > 0) && (x != 3)"/></MCFile>
''')
        self.data = self.base / 'data.xml'
        self.data.write_text(self.nominal.read_text().replace('name="cvcc"', 'name="data"'))
        self.c = self.base / 'run'
        self.cfg = gc.defaults()
        self.cfg.update(work=str(self.c), binary=str(self.bin / 'PROfit'), runtime=str(self.runtime), python=sys.executable,
                        analyses={'GUMP': dict(nominal_xml=str(self.nominal)), 'GUMPLE': dict(nominal_xml=str(self.nominal))})
        self.cfg['studies'] += [dict(name='injected', inject={'Fake Dial': 1}, exclude=['Fake Dial']),
                                dict(name='bind_plus', inject={'Bind': 1}), dict(name='data_shift', data_xml=str(self.data))]
        self.cfg['fc'].update(enabled=True, toys=7)
        self.config = self.base / 'recipe.json'
        self.env = patch.dict(os.environ, PATH=str(self.bin) + os.pathsep + os.environ['PATH'], FAKE_CALLS=str(self.calls))
        self.env.start()
        self.output = contextlib.redirect_stdout(io.StringIO())
        self.output.__enter__()

    def tearDown(self):
        self.output.__exit__(None, None, None)
        self.env.stop()
        self.temp.cleanup()

    def build(self):
        gc.save(self.config, self.cfg)
        gc.prepare(self.config)
        return gc.checked(self.c)

    def run_pbs(self, path):
        # The generated shell really sources the runtime and invokes the frozen CLI.
        subprocess.check_call(['bash', str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)

    def all_calls(self):
        return [json.loads(x) for x in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def test_end_to_end_generated_jobs_smoke_and_production(self):
        cfg, plan = self.build()
        self.run_pbs(plan['smoke_job'])
        self.assertTrue(gc.smoke_success(self.c))
        self.assertEqual(gc.read(self.c / 'smoke/SUCCESS.json')['profiles'], 4)
        for task in plan['tasks']:
            self.run_pbs(task['pbs'])
        self.assertTrue(all(gc.task_done(self.c, t) for t in plan['tasks']))
        gc.status(self.c)
        with (self.c / 'results.csv').open() as f:
            rows = list(__import__('csv').DictReader(f))
        self.assertEqual(len(rows), 8)
        self.assertTrue(all(float(r['delta_chi2']) == 1 for r in rows))
        calls = self.all_calls()
        for call in calls:
            args = call['argv']
            if '-o' in args:
                self.assertNotIn('/', args[args.index('-o') + 1])
            if '--data' in args:
                self.assertNotIn('--use-fake-data', args)
        # Same XML shares one process cache per smoke/production root.
        self.assertEqual(sum('process' in x['argv'] for x in calls), 2)
        # Failed scientific API spelling gets resolved before submission.
        binding = [x['argv'] for x in calls if '--inject-systs' in x['argv'] and 'BIND' in x['argv']]
        self.assertTrue(binding)
        self.assertTrue(all('--exclude-systs' not in x for x in binding))
        toy_counts = [int(x['argv'][x['argv'].index('-u') + 1]) for x in calls if 'fc' in x['argv']]
        self.assertEqual(sorted(toy_counts), [3] + [7] * 6)
        before = len(calls)
        self.run_pbs(plan['smoke_job'])
        for task in plan['tasks']:
            self.run_pbs(task['pbs'])
        self.assertEqual(len(self.all_calls()), before)

    def test_fc_disabled_and_single_analysis(self):
        self.cfg['analyses'] = {'CUSTOM': dict(nominal_xml=str(self.nominal))}
        self.cfg['fc']['enabled'] = False
        cfg, plan = self.build()
        self.assertTrue(all(t['kind'] == 'profiles' for t in plan['tasks']))
        self.run_pbs(plan['smoke_job'])
        self.assertFalse(any('fc' in x['argv'] for x in self.all_calls()))
        self.assertEqual(gc.read(self.c / 'smoke/SUCCESS.json')['fc_toys_per_mode'], 0)

    def test_submission_throttle_retry_order_and_idempotence(self):
        cfg, plan = self.build()
        self.run_pbs(plan['smoke_job'])
        attempts, sleeps = [], []
        original = gc.subprocess.run
        first = [True]
        def fake_run(cmd, **kwargs):
            if cmd[0] != 'qsub':
                return original(cmd, **kwargs)
            attempts.append(Path(cmd[-1]).stem)
            if first[0]:
                first[0] = False
                return subprocess.CompletedProcess(cmd, 1, '', 'qsub: per-user limit reached')
            return subprocess.CompletedProcess(cmd, 0, str(1000 + len(attempts)) + '.server\n', '')
        counts = [set(str(x) for x in range(5))] + [set()] * 100
        with patch.object(gc, 'active_jobs', side_effect=counts), patch.object(gc.subprocess, 'run', side_effect=fake_run), patch.object(gc.time, 'sleep', side_effect=lambda seconds: sleeps.append(seconds)):
            gc.submit(self.c)
            gc.submit(self.c)
        self.assertEqual(len(sleeps), 2)  # pre-count full; qsub rejection after a race
        self.assertEqual(attempts[:7], ['fc__GUMP__stat_syst', 'fc__GUMP__stat_syst', 'fc__GUMPLE__stat_syst', 'fc__GUMP__stat_only', 'fc__GUMPLE__stat_only', 'fc__GUMP__syst_only', 'fc__GUMPLE__syst_only'])
        self.assertEqual(len(attempts), len(plan['tasks']) + 1)
        records = gc.read(self.c / 'submissions.json')
        self.assertTrue(all(r['id'] != 'SUBMITTING' for r in records.values()))

    def test_resume_skips_active_and_complete_but_requeues_finished_failure(self):
        cfg, plan = self.build()
        self.run_pbs(plan['smoke_job'])
        gc.run_task(self.c, plan['tasks'][-1]['key'])
        records = {t['key']: dict(id=str(2000 + i) + '.server', time=0) for i, t in enumerate(plan['tasks'])}
        gc.save(self.c / 'submissions.json', records)
        sent = []
        def fake_run(cmd, **kwargs):
            if cmd[0] == 'qstat':
                state = 'F' if cmd[-1] == '2000.server' else 'R'
                return subprocess.CompletedProcess(cmd, 0, 'job_state = ' + state, '')
            if cmd[0] == 'qsub':
                sent.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, '9000.server\n', '')
            raise AssertionError(cmd)
        with patch.object(gc.subprocess, 'run', side_effect=fake_run), patch.object(gc, 'active_jobs', return_value=set()):
            gc.submit(self.c, resume=True)
        self.assertEqual(len(sent), 1)
        self.assertEqual(gc.read(self.c / 'submissions.json')['_history'][0]['record']['id'], '2000.server')

    def test_ambiguous_qsub_keeps_claim_and_stops(self):
        cfg, plan = self.build()
        self.run_pbs(plan['smoke_job'])
        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, 'not a reliable job id', '')
        with patch.object(gc, 'active_jobs', return_value=set()), patch.object(gc.subprocess, 'run', side_effect=fake_run):
            with self.assertRaisesRegex(RuntimeError, 'Ambiguous'):
                gc.submit(self.c)
        key = plan['tasks'][0]['key']
        self.assertEqual(gc.read(self.c / 'submissions.json')[key]['id'], 'SUBMITTING')
        with patch.object(gc.subprocess, 'run', side_effect=AssertionError('must not submit')):
            with self.assertRaisesRegex(RuntimeError, 'Ambiguous'):
                gc.submit(self.c, resume=True)

    def test_smoke_submission_wait_and_resume(self):
        cfg, plan = self.build()
        original = gc.subprocess.run
        submitted = []
        def fake_run(cmd, **kwargs):
            if cmd[0] == 'qsub':
                submitted.append(cmd)
                self.run_pbs(cmd[-1])
                return subprocess.CompletedProcess(cmd, 0, '3000.server\n', '')
            return original(cmd, **kwargs)
        with patch.object(gc, 'active_jobs', return_value=set()), patch.object(gc.subprocess, 'run', side_effect=fake_run):
            gc.smoke(self.c, wait=True)
            gc.smoke(self.c, wait=True)
        self.assertEqual(len(submitted), 1)

    def test_failures_never_write_success_and_attempts_are_fresh(self):
        cfg, plan = self.build()
        row = plan['rows'][0]
        for kind in ('missing_root', 'bad_root', 'missing_chi2', 'unknown_dial', 'compile'):
            with patch.dict(os.environ, FAKE_FAILURE=kind):
                with self.assertRaises((RuntimeError, subprocess.CalledProcessError)):
                    gc.run_fit(cfg, plan, row, 'noosc', self.c / 'work')
            folder = self.c / 'work/results' / row['key'] / 'noosc'
            self.assertFalse((folder / 'SUCCESS.json').exists())
            self.assertTrue((folder / 'FAILED.json').exists())
        result = gc.run_fit(cfg, plan, row, 'noosc', self.c / 'work')
        self.assertEqual(result['chi2'], 10)
        self.assertEqual(len(list(folder.glob('attempt_*'))), 6)
        self.assertFalse((folder / 'FAILED.json').exists())

    def test_exact_finite_fc_toy_count_required(self):
        cfg, plan = self.build()
        row = plan['rows'][0]
        for kind in ('short_toys', 'nonfinite_toy', 'failed_toy'):
            with patch.dict(os.environ, FAKE_FAILURE=kind):
                with self.assertRaises(RuntimeError):
                    gc.run_fit(cfg, plan, row, 'stat_syst', self.c / 'work', 7)
        gc.run_fit(cfg, plan, row, 'stat_syst', self.c / 'work', 7)
        with self.assertRaises(ValueError):
            gc.fit_command(cfg, plan, plan['rows'][2], 'syst_only', 5)

    def test_ignored_separate_data_rejected(self):
        cfg, plan = self.build()
        row = next(r for r in plan['rows'] if r['data_xml'])
        with patch.dict(os.environ, FAKE_FAILURE='ignored_data'):
            with self.assertRaisesRegex(RuntimeError, 'read --data'):
                gc.run_fit(cfg, plan, row, 'osc', self.c / 'work')

    def test_frozen_dependencies_and_input_glob_membership(self):
        cfg, plan = self.build()
        (self.c / 'runtime.sh').write_text('changed runtime')
        with self.assertRaisesRegex(RuntimeError, 'Frozen dependency'):
            gc.checked(self.c)
        (self.c / 'runtime.sh').write_text(self.runtime.read_text())
        gc.checked(self.c)
        self.input.write_bytes(b'root changed input')
        with self.assertRaisesRegex(RuntimeError, 'Input changed'):
            gc.checked(self.c)

    def test_added_glob_member_rejected(self):
        self.nominal.write_text(self.nominal.read_text().replace('events.root', 'events*.root'))
        cfg, plan = self.build()
        (self.base / 'events2.root').write_bytes(b'root additional input')
        with self.assertRaisesRegex(RuntimeError, 'Input file list'):
            gc.checked(self.c)

    def test_invalid_settings_rejected_before_campaign_creation(self):
        cfg = json.loads(json.dumps(self.cfg))
        trials = []
        bad = json.loads(json.dumps(cfg)); bad['studies'][1]['inject'] = {'typo': 1}; trials.append(bad)
        bad = json.loads(json.dumps(cfg)); bad['studies'][2]['inject'] = {'Bind': -1}; trials.append(bad)
        bad = json.loads(json.dumps(cfg)); bad['studies'][1]['inject']['Fake Dial'] = float('nan'); trials.append(bad)
        bad = json.loads(json.dumps(cfg)); bad['studies'][1]['injet'] = {}; trials.append(bad)
        bad = json.loads(json.dumps(cfg)); bad['scheduler']['max_user_jobs'] = 6; trials.append(bad)
        bad = json.loads(json.dumps(cfg)); bad['studies'][0]['inject'] = {'Bind': 1}; trials.append(bad)
        bad = json.loads(json.dumps(cfg)); bad['studies'][1]['data_xml'] = str(self.data); trials.append(bad)
        bad = json.loads(json.dumps(cfg)); bad['studies'].append(bad['studies'][1]); trials.append(bad)
        for bad in trials:
            self.config.write_text(json.dumps(bad))
            with self.assertRaises(ValueError):
                gc.prepare(self.config)
            self.assertFalse(self.c.exists())
        for name in ('../bad', 'bad\n', 'bad__name'):
            with self.assertRaises(ValueError):
                gc.safe(name)

    def test_mismatched_data_layout_and_mc_style_data_rejected(self):
        for before, after in [('pot="1"', 'pot="2"'), ('name="data"', 'name="mc"')]:
            original = self.data.read_text()
            self.data.write_text(original.replace(before, after))
            gc.save(self.config, self.cfg)
            with self.assertRaises(ValueError):
                gc.prepare(self.config)
            self.assertFalse(self.c.exists())
            self.data.write_text(original)

    def test_output_mutation_and_runtime_failure_detected(self):
        cfg, plan = self.build()
        row = plan['rows'][0]
        r = gc.run_fit(cfg, plan, row, 'osc', self.c / 'work')
        root = next(Path(p) for p in r['files'] if p.endswith('.root'))
        root.write_bytes(b'root changed result')
        with self.assertRaisesRegex(RuntimeError, 'Completed result changed'):
            gc.run_fit(cfg, plan, row, 'osc', self.c / 'work')
        runtime = self.base / 'broken.sh'
        runtime.write_text('false\n')
        with self.assertRaises(subprocess.CalledProcessError):
            gc.capture(gc.runtime_command(runtime, [sys.executable, '-c', 'print("must not execute")']))

    def test_venv_path_kept_and_python36_syntax(self):
        alias = self.bin / 'venv-python'
        alias.symlink_to(sys.executable)
        self.cfg['python'] = str(alias)
        cfg, plan = self.build()
        self.assertEqual(cfg['python'], str(alias))
        ast.parse(Path(gc.__file__).read_text(), feature_version=(3, 6))

    def test_cli_init_and_add(self):
        p = self.base / 'cli_recipe.json'
        cli = [sys.executable, gc.__file__]
        subprocess.check_call(cli + ['init', str(p), '--nominal', 'MINE=' + str(self.nominal), '--work', str(self.c), '--binary', str(self.bin / 'PROfit'), '--runtime', str(self.runtime)], stdout=subprocess.DEVNULL)
        subprocess.check_call(cli + ['add', str(p), '--name', 'binding', '--inject', 'Bind=1'], stdout=subprocess.DEVNULL)
        self.assertFalse(gc.read(p)['fc']['enabled'])
        subprocess.check_call(cli + ['prepare', str(p)], stdout=subprocess.DEVNULL)
        plan = gc.read(self.c / 'plan.json')
        self.assertEqual(len(plan['rows']), 2)
        self.assertEqual(plan['rows'][1]['inject'], {'BIND': 1})

    def test_detvar_identifier_matches_native_xml_registration(self):
        cfg, plan = self.build()
        row = next(r for r in plan['rows'] if r['study'] == 'bind_plus')
        self.assertEqual(row['inject'], {'BIND': 1})
        self.assertEqual(gc.canonical_dial(gc.dial_table(gc.parse_xml(self.nominal)), 'BIND', 1), 'BIND')
        with self.assertRaises(ValueError):
            gc.canonical_dial(gc.dial_table(gc.parse_xml(self.nominal)), 'multisigma_BIND', 1)
        # The native-style test double must reject the old fabricated name even
        # though it exits zero, as the real Aurora log demonstrated.
        bad = dict(row, inject={'multisigma_BIND': 1})
        with self.assertRaisesRegex(RuntimeError, 'Unrecognized spline'):
            gc.run_fit(cfg, plan, bad, 'noosc', self.c / 'work')
        gc.run_pair(cfg, plan, row, self.c / 'work')

    def test_no_production_before_smoke(self):
        self.build()
        with self.assertRaisesRegex(RuntimeError, 'Smoke has not passed'):
            gc.submit(self.c)

    def test_physics_and_poisson_controls_share_dataset_seed(self):
        self.cfg['studies'] += [dict(name='signal', physics={'dmsq': 1, 'sinsq2thmm': .01}),
                                dict(name='poisson', poisson=True, seed=110)]
        cfg, plan = self.build()
        for name in ('signal', 'poisson'):
            row = next(r for r in plan['rows'] if r['study'] == name)
            first, second = [gc.fit_command(cfg, plan, row, mode) for mode in ('noosc', 'osc')]
            self.assertEqual(first[first.index('--seed') + 1], second[second.index('--seed') + 1])
            if name == 'signal':
                self.assertIn('--inject', first)
                self.assertIn('sinsq2thmm', first)
            else:
                self.assertIn('--poisson-throw', first)
                self.assertEqual(first[first.index('--seed') + 1], '110')
            gc.run_pair(cfg, plan, row, self.c / 'work')
        self.assertEqual(len(gc.smoke_rows(plan)), 2)


if __name__ == '__main__':
    unittest.main()
