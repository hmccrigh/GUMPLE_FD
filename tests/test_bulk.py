"""Bulk-interface tests reuse explicit fake PROfit/MPI/PBS fixtures."""
from pathlib import Path
import argparse
import csv
import io
import json
import unittest
from unittest.mock import patch
import test_campaign as fixtures
import gump


class BulkTests(unittest.TestCase):
    setUp = fixtures.CampaignTests.setUp
    tearDown = fixtures.CampaignTests.tearDown

    def test_bulk_table_many_studies_and_small_smoke(self):
        path = self.base / 'studies.csv'
        with path.open('w', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(['study', 'xml', 'inject', 'exclude'])
            writer.writerow(['nominal', str(self.nominal), '', ''])
            for i in range(30):
                writer.writerow(['variation_%d' % i, '', 'Fake Dial=%g' % (i / 10), ''])
        a = self.args(path)
        gump.subprocess.check_call([gump.sys.executable, str(Path(gump.__file__)), 'plan', str(path), '--out', str(self.c),
                                   '--binary', str(self.bin / 'PROfit'), '--runtime', str(self.runtime)], stdout=gump.subprocess.DEVNULL)
        c = self.c
        plan = gump.core.read(c / 'plan.json')
        self.assertEqual(len(plan['rows']), 31)
        self.assertEqual(len(plan['tasks']), 31)
        self.assertEqual(len(gump.core.smoke_rows(plan)), 2)
        self.assertFalse(any(t['kind'] == 'fc' for t in plan['tasks']))
        self.assertTrue((c / 'gump.py').is_file())
        self.assertIn(str(c / 'gump.py'), plan['hashes'])
        self.assertEqual(gump.build(a), c)
        self.assertEqual(len(list((c / 'jobs').glob('*.pbs'))), 32)
        a.fc = True
        with self.assertRaisesRegex(ValueError, 'different settings'):
            gump.build(a)

    def args(self, source=None, **changes):
        values = dict(source=source, data_dir=None, analysis='GUMP', nominal=[], out=self.c,
                      fc=False, toys=None, fc_mode=None, binary=str(self.bin / 'PROfit'),
                      runtime=str(self.runtime), account=None)
        values.update(changes)
        return argparse.Namespace(**values)

    def test_bulk_sweep_expands_all_combinations(self):
        axes = self.base / 'axes.csv'
        axes.write_text('axis,dials,values,exclude\nfd,Fake Dial,-1;1,yes\nbinding,Bind,0;1,no\n')
        out = self.base / 'sweep.csv'
        a = argparse.Namespace(axes=axes, out=out, nominal=['GUMP=' + str(self.nominal), 'GUMPLE=' + str(self.nominal)], study_xml=[])
        gump.sweep(a)
        cfg = gump.read_studies(out)
        self.assertEqual(len(cfg['studies']), 10)  # 2 analyses x (4 combinations + nominal)
        gump.core.validate_config(cfg)
        rows, _, _, _ = gump.core.expand_rows(cfg, out.parent, self.c)
        variations = [r for r in rows if r['study'] != 'nominal']
        self.assertEqual(len(variations), 8)
        self.assertEqual({(r['inject']['multisigma_fd'], r['inject']['BIND']) for r in variations}, {(-1., 0.), (-1., 1.), (1., 0.), (1., 1.)})
        self.assertTrue(all(r['exclude'] == ['multisigma_fd'] for r in variations))
        with self.assertRaises(ValueError):
            gump.sweep(a)

    def test_bulk_imports_legacy_campaign_without_modifying_it(self):
        old = self.base / 'legacy'
        old.mkdir()
        source = old / 'studies.json'
        original = json.dumps([dict(study='nominal', xml=str(self.nominal), dial=''),
                               dict(study='fake_shift', xml=str(self.nominal), dial='multisigma_fd', injection=1)])
        source.write_text(original)
        (old / 'campaign.json').write_text(json.dumps(dict(seed=407, binary=str(self.bin / 'PROfit'), runtime=str(self.runtime))))
        cfg = gump.import_campaign(old)
        self.assertEqual(cfg['seed'], 407)
        self.assertEqual(cfg['studies'][1]['inject'], {'multisigma_fd': 1})
        self.assertEqual(cfg['studies'][1]['exclude'], ['multisigma_fd'])
        self.assertEqual(source.read_text(), original)
        self.assertEqual(gump.build(self.args(old)), self.c)

    def test_bulk_data_folder_and_disabled_rows(self):
        folder = self.base / 'data_xmls'
        folder.mkdir()
        body = self.data.read_text().replace('events.root', str(self.input))
        (folder / 'weighted_a.xml').write_text(body)
        (folder / 'weighted_b.xml').write_text(body)
        cfg = gump.data_directory(folder, 'GUMP', ['GUMP=' + str(self.nominal)])
        gump.core.validate_config(cfg)
        rows, _, _, _ = gump.core.expand_rows(cfg, folder, self.c)
        self.assertEqual(len(rows), 3)
        self.assertEqual(sum(bool(r['data_xml']) for r in rows), 2)
        sheet = self.base / 'studies.csv'
        sheet.write_text('study,xml,inject,enabled\nnominal,' + str(self.nominal) + ',,yes\nbad,,unregistered=1,no\n')
        cfg = gump.read_studies(sheet)
        self.assertEqual(len(cfg['studies']), 1)

    def test_bulk_flow_stops_at_smoke_failure_and_detaches_controller(self):
        sheet = self.base / 'studies.csv'
        sheet.write_text('study,xml,inject\nnominal,' + str(self.nominal) + ',\nbind_plus,,Bind=1\n')
        c = gump.build(self.args(sheet))
        with patch.object(gump.core, 'smoke', side_effect=RuntimeError('native input error')), patch.object(gump.core, 'submit') as submit:
            with self.assertRaisesRegex(RuntimeError, 'native input error'):
                gump.flow(c, production=True)
            submit.assert_not_called()
        self.assertEqual(gump.core.read(c / 'flow.json')['state'], 'failed')
        with patch.object(gump.core, 'smoke') as smoke, patch.object(gump.core, 'submit') as submit:
            gump.flow(c, production=False)
            submit.assert_not_called()
            smoke.assert_called_once_with(c, wait=True, resume=False)
        with patch.object(gump.subprocess, 'Popen') as popen:
            popen.return_value.pid = 123
            gump.launch(c, production=True)
            kwargs = popen.call_args[1]
            self.assertTrue(kwargs['start_new_session'])
            self.assertEqual(kwargs['stdin'], gump.subprocess.DEVNULL)
            self.assertIn(str(c / 'gump.py'), popen.call_args[0][0])
            self.assertIn('--production', popen.call_args[0][0])
            gump.launch(c, production=False)
        with patch.object(gump, 'launch') as launch:
            gump.resume(c)
            launch.assert_called_once_with(c, False, resume=True)

    def test_bulk_imports_nocv_intramodel_v4_layout(self):
        old = self.base / 'v4'
        (old / 'xml').mkdir(parents=True)
        fit = self.nominal.read_text().replace('events.root', str(self.input))
        data = self.data.read_text().replace('events.root', str(self.input))
        (old / 'xml/GUMP_nominal.xml').write_text(fit)
        (old / 'xml/GUMP_lqcd.xml').write_text(fit)
        (old / 'xml/GUMP_nocv_data.xml').write_text(data)
        rows = [dict(key='GUMP__nominal', analysis='GUMP', study='nominal', kind='control'),
                dict(key='GUMP__poisson', analysis='GUMP', study='poisson', kind='poisson', seed=110),
                dict(key='GUMP__signal', analysis='GUMP', study='signal', kind='osc', physics=[['dmsq',1],['sinsq2thmm',.01]]),
                dict(key='GUMP__nocv', analysis='GUMP', study='nocv', kind='data', data_label='nocv_data'),
                dict(key='GUMP__lqcd', analysis='GUMP', study='lqcd', kind='intra', fit_label='lqcd', injections=[['multisigma_fd',1]], exclusions=['multisigma_fd'])]
        gump.core.save(old / 'manifest.json', dict(rows=rows, seed=408, binary=str(self.bin / 'PROfit'), runtime=str(self.runtime)))
        cfg = gump.import_campaign(old)
        self.assertEqual(cfg['studies'][1]['seed'], 110)
        self.assertTrue(cfg['studies'][1]['poisson'])
        self.assertEqual(cfg['studies'][2]['physics']['sinsq2thmm'], .01)
        self.assertTrue(cfg['studies'][3]['data_xml'].endswith('GUMP_nocv_data.xml'))
        self.assertEqual(cfg['studies'][4]['exclude'], ['multisigma_fd'])
        self.assertEqual(gump.build(self.args(old)), self.c)


if __name__ == '__main__':
    unittest.main()
