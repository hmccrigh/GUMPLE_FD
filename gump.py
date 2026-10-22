#!/usr/bin/env python3
"""Bulk GUMP campaigns: one study table, one command. Python 3.6+, no pip."""
from __future__ import print_function
import argparse
import copy
import csv
import importlib.util
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ENGINE = HERE / ('campaign.py' if (HERE / 'campaign.py').is_file() else 'launcher.py')
_spec = importlib.util.spec_from_file_location('gump_engine', str(ENGINE))
core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(core)
FIELDS = ['study', 'analysis', 'xml', 'inject', 'exclude', 'data_xml', 'physics', 'poisson', 'seed']


def boolean(value):
    if isinstance(value, bool):
        return value
    value = str(value or '').strip().lower()
    if value in ('', '0', 'no', 'false'):
        return False
    if value in ('1', 'yes', 'true'):
        return True
    raise ValueError('Use yes/no or true/false, got ' + value)


def items(text):
    return [x.strip() for x in str(text or '').split(';') if x.strip()]


def pairs(value):
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, list):
        result = {}
        for name, shift in value:
            if name in result:
                raise ValueError('Repeated injected parameter: ' + name)
            result[name] = float(shift)
        return result
    return core.assignments(items(value), numeric=True)


def table(path):
    path = Path(path).resolve()
    with path.open(newline='', encoding='utf-8-sig') as stream:
        reader = csv.DictReader(stream, delimiter='\t' if path.suffix.lower() == '.tsv' else ',')
        if not reader.fieldnames:
            raise ValueError('Empty table: ' + str(path))
        reader.fieldnames = [n.strip() for n in reader.fieldnames]
        if len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError('Repeated column names in ' + str(path))
        rows = []
        for line, row in enumerate(reader, 2):
            if None in row:
                raise ValueError('%s:%d: too many columns; quote values containing commas' % (path, line))
            row = {k: (v or '').strip() for k, v in row.items()}
            if any(row.values()):
                rows.append((line, row))
    return rows


def configure_nominals(cfg, values, base):
    for name, xml in core.assignments(values).items():
        name = core.safe(name)
        xml = core.absolute(xml, base)
        old = cfg['analyses'].get(name)
        if old and core.absolute(old['nominal_xml'], base) != xml:
            raise ValueError('Conflicting nominal XMLs for ' + name)
        cfg['analyses'][name] = dict(nominal_xml=xml)


def read_studies(path, analysis='GUMP', nominals=()):
    path = Path(path).resolve()
    cfg = core.defaults()
    cfg['studies'] = []
    configure_nominals(cfg, nominals, Path.cwd())
    for line, row in table(path):
        unknown = set(row) - set(FIELDS + ['name', 'enabled'])
        if unknown:
            raise ValueError('Unknown study columns: ' + ', '.join(sorted(unknown)))
        if 'enabled' in row and row['enabled'] and not boolean(row['enabled']):
            continue
        name = row.get('study') or row.get('name')
        if not name:
            raise ValueError('%s:%d: missing study name' % (path, line))
        a = core.safe(row.get('analysis') or analysis)
        study = dict(name=core.safe(name), analyses=[a])
        for field in ('xml', 'data_xml'):
            if row.get(field):
                study[field] = core.absolute(row[field], path.parent)
        for field in ('inject', 'physics'):
            if row.get(field):
                study[field] = pairs(row[field])
        if row.get('exclude'):
            study['exclude'] = items(row['exclude'])
        if row.get('poisson'):
            study['poisson'] = boolean(row['poisson'])
        if row.get('seed'):
            study['seed'] = int(row['seed'])
        if name == 'nominal':
            xml = study.pop('xml', None)
            if not xml and a not in cfg['analyses']:
                raise ValueError('The nominal row needs an xml path for ' + a)
            if xml:
                configure_nominals(cfg, [a + '=' + xml], path.parent)
        cfg['studies'].append(study)
    ensure_nominals(cfg)
    return cfg


def ensure_nominals(cfg):
    missing = []
    for analysis in cfg['analyses']:
        if not any(r['name'] == 'nominal' and analysis in r.get('analyses', list(cfg['analyses'])) for r in cfg['studies']):
            missing.append(dict(name='nominal', analyses=[analysis]))
    cfg['studies'] = missing + cfg['studies']
    if not cfg['analyses']:
        raise ValueError('Supply a nominal row in the table, or --nominal ANALYSIS=/path/to/nominal.xml')


def import_campaign(source, analysis='GUMP', nominals=()):
    source = Path(source).resolve()
    if source.is_dir():
        # A table is the explicit definition for an unprepared folder of XMLs.
        for name in ('studies.csv', 'studies.tsv'):
            if (source / name).is_file():
                return read_studies(source / name, analysis, nominals)
        candidates = [source / n for n in ('studies.json', 'manifest.json', 'plan.json', 'config.json') if (source / n).is_file()]
        if not candidates:
            raise ValueError('Folder needs studies.csv or a prepared campaign manifest. For data XMLs use --data-dir.')
        path = candidates[0]
    else:
        path = source
    if path.suffix.lower() in ('.csv', '.tsv'):
        return read_studies(path, analysis, nominals)
    raw = core.read(path)
    parent = path.parent
    meta = {}
    for name in ('campaign.json', 'config.json', 'manifest.json'):
        p = parent / name
        if p.is_file():
            obj = core.read(p)
            if isinstance(obj, dict):
                meta.update(obj)
    if isinstance(raw, dict) and raw.get('version') == 2 and raw.get('analyses') and raw.get('studies'):
        cfg = copy.deepcopy(raw)
        for spec in cfg['analyses'].values():
            spec['nominal_xml'] = core.absolute(spec['nominal_xml'], parent)
        for row in cfg['studies']:
            for field in ('xml', 'data_xml'):
                if row.get(field):
                    row[field] = core.absolute(row[field], parent)
        for field in ('binary', 'runtime'):
            cfg[field] = core.absolute(cfg[field], parent)
        configure_nominals(cfg, nominals, Path.cwd())
        return cfg
    rows = raw if isinstance(raw, list) else raw.get('rows') if isinstance(raw, dict) else None
    if not rows:
        raise ValueError('Use a prepared campaign folder with XML paths, or a studies.csv table')
    cfg = core.defaults()
    cfg['studies'] = []
    if isinstance(raw, dict):
        meta.update(raw)
    for field in ('binary', 'runtime'):
        if meta.get(field):
            cfg[field] = core.absolute(meta[field], parent)
    if meta.get('seed') is not None:
        cfg['seed'] = int(meta['seed'])
    if meta.get('scheduler', {}).get('account'):
        cfg['scheduler']['account'] = meta['scheduler']['account']
    configure_nominals(cfg, nominals, Path.cwd())
    for row in rows:
        key = row.get('key', '')
        parts = key.split('__', 1)
        a = core.safe(row.get('analysis') or (parts[0] if len(parts) == 2 else analysis))
        name = core.safe(row.get('study') or row.get('name') or (parts[1] if len(parts) == 2 else ''))
        xml = row.get('xml')
        if not xml:
            # The no-CV/intra-model v4 manifest records fit_label rather than xml.
            candidate = parent / 'xml' / (a + '_' + row.get('fit_label', 'nominal') + '.xml')
            if candidate.is_file():
                xml = str(candidate)
        if not xml:
            raise ValueError('No prepared XML path for ' + a + '__' + name)
        study = dict(name=name, analyses=[a], xml=core.absolute(xml, parent))
        inj = pairs(row.get('inject') or row.get('injections') or {})
        exclude = row.get('exclude', row.get('exclusions', []))
        if row.get('dial'):
            inj = {row['dial']: float(row.get('injection', 1))}
            # The legacy single-dial runners explicitly excluded their FD dial.
            if 'exclude' not in row and 'exclusions' not in row:
                exclude = [row['dial']]
        if inj:
            study['inject'] = inj
        if exclude:
            study['exclude'] = list(exclude)
        physics = pairs(row.get('physics') or {})
        if physics:
            study['physics'] = physics
        if row.get('poisson') or row.get('kind') == 'poisson':
            study['poisson'] = True
        if row.get('seed') is not None:
            study['seed'] = int(row['seed'])
        data = row.get('data_xml')
        if not data and row.get('kind') == 'data' and row.get('data_label'):
            data = str(parent / 'xml' / (a + '_' + row['data_label'] + '.xml'))
        if data:
            study['data_xml'] = core.absolute(data, parent)
        if name == 'nominal':
            configure_nominals(cfg, [a + '=' + study.pop('xml')], parent)
        cfg['studies'].append(study)
    ensure_nominals(cfg)
    return cfg


def data_directory(path, analysis, nominals):
    cfg = core.defaults()
    configure_nominals(cfg, nominals, Path.cwd())
    if not cfg['analyses']:
        raise ValueError('--data-dir needs --nominal ANALYSIS=/path/to/fit.xml')
    if len(cfg['analyses']) != 1:
        raise ValueError('Use a study table to assign data XMLs to multiple analyses')
    a = next(iter(cfg['analyses']))
    paths = sorted(Path(path).expanduser().resolve().glob('*.xml'))
    if not paths:
        raise ValueError('No XML files in data directory')
    nominal = Path(cfg['analyses'][a]['nominal_xml']).resolve()
    for p in paths:
        if p.resolve() == nominal:
            continue
        if p.stem == 'nominal':
            raise ValueError('A different data XML is named nominal.xml; rename it or use a study table')
        cfg['studies'].append(dict(name=core.safe(p.stem), analyses=[a], data_xml=str(p)))
    return cfg


def write_table(path, rows):
    path = Path(path)
    with path.open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        for row in rows:
            r = {k: row.get(k, '') for k in FIELDS}
            for field in ('inject', 'physics'):
                if isinstance(r[field], dict):
                    r[field] = ';'.join(k + '=' + str(v) for k, v in r[field].items())
            if isinstance(r['exclude'], list):
                r['exclude'] = ';'.join(r['exclude'])
            writer.writerow(r)


def sweep(args):
    axes = []
    used, names = set(), set()
    for line, row in table(args.axes):
        unknown = set(row) - {'axis', 'dials', 'values', 'exclude'}
        if unknown:
            raise ValueError('Unknown axis columns: ' + ', '.join(sorted(unknown)))
        name = core.safe(row.get('axis', ''))
        dials = items(row.get('dials'))
        values = [float(x) for x in items(row.get('values'))]
        if name in names or not dials or not values or len(set(values)) != len(values):
            raise ValueError('Each axis needs a unique name, dials and distinct values')
        if any(not core.math.isfinite(x) for x in values):
            raise ValueError('Axis values must be finite')
        if used.intersection(dials) or len(set(dials)) != len(dials):
            raise ValueError('Each dial must belong to only one axis')
        names.add(name); used.update(dials)
        axes.append(dict(name=name, dials=dials, values=values, exclude=boolean(row.get('exclude'))))
    if not axes:
        raise ValueError('No axes')
    nominals = core.assignments(args.nominal)
    templates = core.assignments(args.study_xml)
    if set(templates) - set(nominals):
        raise ValueError('--study-xml names must match --nominal analyses')
    out = args.out.expanduser().resolve()
    if out.exists():
        raise ValueError('Output table already exists: ' + str(out))
    rows = []
    for analysis, xml in nominals.items():
        core.safe(analysis)
        rows.append(dict(study='nominal', analysis=analysis, xml=core.absolute(xml, Path.cwd())))
        for combo in itertools.product(*[a['values'] for a in axes]):
            def label(v):
                return ('m' if v < 0 else 'p') + ('%g' % abs(v)).replace('.', 'd').replace('+', 'p').replace('-', 'm')
            name = '_'.join(a['name'] + '_' + label(v) for a, v in zip(axes, combo))
            if name == 'nominal':
                raise ValueError('Reserved study name')
            row = dict(study=name, analysis=analysis, xml=core.absolute(templates.get(analysis, xml), Path.cwd()), inject={}, exclude=[])
            for axis, value in zip(axes, combo):
                for dial in axis['dials']:
                    row['inject'][dial] = value
                    if axis['exclude']:
                        row['exclude'].append(dial)
            rows.append(row)
    # Validate every generated definition/dial/range before writing the table.
    cfg = core.defaults()
    cfg['analyses'] = {a: dict(nominal_xml=core.absolute(x, Path.cwd())) for a, x in nominals.items()}
    cfg['studies'] = []
    for r in rows:
        s = dict(name=r['study'], analyses=[r['analysis']])
        if r['study'] != 'nominal':
            s.update(xml=r['xml'], inject=r['inject'], exclude=r['exclude'])
        cfg['studies'].append(s)
    core.validate_config(cfg)
    core.expand_rows(cfg, Path.cwd(), out.parent / 'sweep_preflight')
    out.parent.mkdir(parents=True, exist_ok=True)
    write_table(out, rows)
    print('Wrote %d studies (%d profile fits): %s' % (len(rows), 2 * len(rows), out))
    return out


def build(args):
    if args.data_dir:
        if args.source:
            raise ValueError('Choose a source table/campaign or --data-dir')
        cfg = data_directory(args.data_dir, args.analysis, args.nominal)
    elif args.source:
        cfg = import_campaign(args.source, args.analysis, args.nominal)
    else:
        raise ValueError('Supply studies.csv, a prepared campaign folder, or --data-dir')
    cfg['work'] = core.absolute(args.out, Path.cwd())
    cfg['python'] = sys.executable
    cfg.setdefault('fc', {})['enabled'] = args.fc
    if args.toys is not None:
        cfg['fc']['toys'] = args.toys
    if args.fc_mode:
        cfg['fc']['modes'] = args.fc_mode
    for key in ('binary', 'runtime'):
        if getattr(args, key):
            cfg[key] = core.absolute(getattr(args, key), Path.cwd())
    if args.account:
        cfg['scheduler']['account'] = args.account
    cfg['smoke'] = dict(studies=2, fc_toys=3)
    core.validate_config(cfg)
    c = Path(cfg['work'])
    if c.exists():
        core.checked(c)
        if core.read(c / 'requested_config.json') != cfg:
            raise ValueError('Existing campaign uses different settings. Choose a new --out directory.')
        print('Using prepared campaign ' + str(c))
        return c
    recipe = c.with_name(c.name + '.recipe.json')
    if recipe.exists() and core.read(recipe) != cfg:
        raise ValueError('Different recipe already exists: ' + str(recipe))
    core.save(recipe, cfg)
    c = core.prepare(recipe)
    rows = core.read(c / 'plan.json')['rows']
    review = []
    for r in rows:
        review.append(dict(study=r['study'], analysis=r['analysis'], xml=r['source_xml'], inject=r['inject'], exclude=r['exclude'],
                           data_xml=r['data_xml'] or '', physics=r['physics'], poisson=r['poisson'], seed=r['seed']))
    write_table(c / 'studies.csv', review)
    print('Full study list: ' + str(c / 'studies.csv'))
    print('Smoke: at most two studies from the first analysis; FC adds three toys in one mode.')
    return c


def flow(c, production, resume=False):
    c = Path(c).resolve()
    with core.lock(c / 'flow.lock'):
        try:
            core.save(c / 'flow.json', dict(pid=os.getpid(), state='smoke', production=production, utc=core.now()))
            core.smoke(c, wait=True, resume=resume)
            if production:
                core.save(c / 'flow.json', dict(pid=os.getpid(), state='submitting', production=production, utc=core.now()))
                core.submit(c, resume=resume)
            core.save(c / 'flow.json', dict(pid=os.getpid(), state='submitted' if production else 'smoke_passed', production=production, utc=core.now()))
        except Exception as error:
            core.save(c / 'flow.json', dict(pid=os.getpid(), state='failed', production=production, error=str(error), utc=core.now()))
            raise


def launch(c, production, resume=False):
    c = Path(c).resolve()
    cfg, plan = core.checked(c)
    # Detect an already-running feeder without relying on potentially reused PIDs.
    with core.lock(c / 'flow.lock'):
        pass
    command = [cfg['python'], '-u', str(c / 'gump.py'), '_flow', str(c)]
    if production:
        command.append('--production')
    if resume:
        command.append('--resume')
    core.save(c / 'intent.json', dict(production=production, utc=core.now()))
    with (c / 'launch.log').open('a') as log:
        child = subprocess.Popen(command, cwd=str(c), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    print('Started background controller %d. You can log out.' % child.pid)
    print('Log:    tail -n 40 ' + core.shell([c / 'launch.log']))
    print('Status: ' + core.shell([cfg['python'], c / 'gump.py', 'status', c]))
    if not production:
        print('Smoke only. No production jobs will be submitted.')


def resume(c):
    c = Path(c).resolve()
    path = c / 'intent.json'
    production = bool(core.read(path).get('production')) if path.exists() else False
    launch(c, production, resume=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=core.VERSION)
    sub = parser.add_subparsers(dest='action')
    for action in ('run', 'plan', 'smoke'):
        p = sub.add_parser(action, help={'run': 'Prepare, small smoke, then feed the full campaign to PBS', 'plan': 'Prepare and show the full campaign; submit nothing', 'smoke': 'Prepare and run only two representative studies'}[action])
        p.add_argument('source', nargs='?', type=Path, help='CSV/TSV table or prepared campaign folder')
        p.add_argument('--out', required=True, type=Path, help='Your new output directory')
        p.add_argument('--analysis', default='GUMP')
        p.add_argument('--nominal', action='append', default=[], metavar='ANALYSIS=XML')
        p.add_argument('--data-dir', type=Path)
        p.add_argument('--binary'); p.add_argument('--runtime'); p.add_argument('--account')
        p.add_argument('--fc', action='store_true', help='Optional nominal FC; default 10,000 toys per selected mode')
        p.add_argument('--toys', type=int)
        p.add_argument('--fc-mode', action='append', choices=core.FC_MODES)
    for action in ('status', 'resume'):
        p = sub.add_parser(action)
        p.add_argument('campaign', type=Path)
    p = sub.add_parser('sweep', help='Generate all combinations from an axis table')
    p.add_argument('axes', type=Path)
    p.add_argument('--out', required=True, type=Path)
    p.add_argument('--nominal', action='append', required=True, metavar='ANALYSIS=XML')
    p.add_argument('--study-xml', action='append', default=[], metavar='ANALYSIS=XML', help='Optional XML with all fake-data dials defined')
    p = sub.add_parser('_flow')
    p.add_argument('campaign', type=Path)
    p.add_argument('--production', action='store_true'); p.add_argument('--resume', action='store_true')
    args = parser.parse_args()
    try:
        if args.action in ('run', 'plan', 'smoke'):
            c = build(args)
            if args.action != 'plan':
                launch(c, args.action == 'run')
        elif args.action == 'sweep':
            sweep(args)
        elif args.action == 'status':
            c = args.campaign.resolve()
            if (c / 'flow.json').exists():
                r = core.read(c / 'flow.json')
                print('Controller: ' + r['state'] + (': ' + r['error'] if r.get('error') else ''))
            core.status(c)
        elif args.action == 'resume':
            resume(args.campaign)
        elif args.action == '_flow':
            flow(args.campaign, args.production, args.resume)
        else:
            parser.print_help()
    except (ValueError, RuntimeError, OSError, KeyError, core.ET.ParseError, subprocess.CalledProcessError) as error:
        parser.exit(1, 'ERROR: ' + str(error) + '\n')


if __name__ == '__main__':
    main()
