#!/usr/bin/env python3
"""Small, restartable Aurora launcher for paired profiles and nominal-only FC.

Python 3.6+, standard library only. Run --help for the short version.
"""
from __future__ import print_function

import argparse
import contextlib
import copy
import csv
import datetime
import fcntl
import getpass
import glob
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET

VERSION = '2.1.0'
SHARED = '/flare/neutrinoGPU/hmccrigh/gump24_shared_launcher/profit_builds/PROfit_a85cd85474f5_smooth_4d9dbde4af1d'
FC_MODES = ('stat_syst', 'stat_only', 'syst_only')
NUMBER = r'[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?'
FINAL_CHI2 = re.compile(r'print_global_fit_results\s*\|\|\s*Global Best Fit chi\^2:\s*(' + NUMBER + r')')
BAD_LOG = re.compile(r'Unrecognized spline|Ignoring this injected shift|Data xml required|Data subchannel required|Bad numerical expression|Error in <TTreeFormula::Compile>|segmentation violation|segmentation fault', re.I)
DATA_READ = re.compile(r'Processing Data Spectrum|Loading Data from precalc binary input', re.I)
MPI = ['mpiexec', '-n', '1', '--ppn', '1', '--cpu-bind', 'list:1-51,53-103']


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def read(path):
    return json.loads(Path(path).read_text())


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temp.write_text(json.dumps(value, indent=2, allow_nan=False) + '\n')
        temp.replace(path)
    finally:
        if temp.exists():
            temp.unlink()


def sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def stamp(path):
    s = Path(path).stat()
    return [s.st_size, s.st_mtime_ns]


def absolute(path, base):
    return os.path.abspath(os.path.join(str(base), os.path.expandvars(os.path.expanduser(str(path)))))


def shell(args):
    return ' '.join(shlex.quote(str(x)) for x in args)


def safe(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', value):
        raise ValueError('Use letters, numbers, dots, underscores or hyphens for names: ' + str(value))
    if '__' in value:
        raise ValueError('Double underscores are reserved for analysis__study names')
    return value


def keys(obj, allowed, where):
    if not isinstance(obj, dict):
        raise ValueError(where + ' must be a JSON object')
    unknown = set(obj) - set(allowed.split())
    if unknown:
        raise ValueError('Unknown ' + where + ' settings: ' + ', '.join(sorted(unknown)))


@contextlib.contextmanager
def lock(path, blocking=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            raise RuntimeError('Another process is using ' + str(path))
        yield


def parse_xml(path):
    # PROfit permits multiple top-level elements and ROOT-style raw && expressions.
    text = re.sub(r'<\?xml[^>]*\?>', '', Path(path).read_text())
    text = re.sub(r'&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)', '&amp;', text)
    return ET.fromstring('<root>' + text + '</root>')


def dump_xml(tree):
    return '<?xml version="1.0"?>\n' + '\n'.join(ET.tostring(n, encoding='unicode') for n in tree) + '\n'


def signature(node):
    return (node.tag, tuple(sorted(node.attrib.items())), (node.text or '').strip(), tuple(signature(n) for n in node))


def data_layout(tree):
    result = []
    for node in tree:
        if node.tag in ('mode', 'detector', 'channel'):
            node = copy.deepcopy(node)
            for sub in list(node.findall('subchannel')):
                node.remove(sub)
            result.append(signature(node))
    return result


def dial_table(tree):
    result = {}
    for n in list(tree.iter('systematic')) + list(tree.iter('allowlist')):
        if n.get('type') != 'spline':
            continue
        text = (n.text or '').strip()
        name = n.get('name', '')
        # Match PROconfig: element text, then the name attribute. DetVar names
        # such as BIND are already identifiers; do not invent a weight prefix.
        token = text or name
        if not token:
            continue
        for alias in (token, name, n.get('plotname')):
            if alias:
                result.setdefault(alias, []).append((token, n))
    return result


def canonical_dial(table, name, value=None):
    matches = table.get(name, [])
    tokens = {x[0] for x in matches}
    if len(tokens) != 1:
        raise ValueError('Missing or ambiguous spline: ' + name + '. Use the exact spline identifier from your XML.')
    token = next(iter(tokens))
    if value is not None:
        if isinstance(value, bool) or not math.isfinite(float(value)):
            raise ValueError('Injection must be finite: ' + name)
        for _, node in matches:
            if node.get('restrict'):
                limits = [float(x) for x in re.split(r'[,\s]+', node.get('restrict').strip()) if x]
                if len(limits) != 2 or not limits[0] <= float(value) <= limits[1]:
                    raise ValueError('Injection outside restrict bounds for ' + name)
    return token


def relocate_xml(path, patterns, inputs, hash_inputs):
    tree = parse_xml(path)
    for n in tree.iter():
        if not n.get('filename'):
            continue
        pattern = absolute(n.get('filename'), Path(path).parent)
        n.set('filename', pattern)
        matches = sorted(glob.glob(pattern))
        if not matches:
            raise ValueError('No input files match: ' + pattern)
        patterns[pattern] = matches
        for p in matches:
            if not Path(p).is_file() or not Path(p).stat().st_size or not os.access(p, os.R_OK):
                raise ValueError('Missing, empty or unreadable input: ' + p)
            if p not in inputs:
                inputs[p] = dict(stat=stamp(p), sha256=sha(p) if hash_inputs else None)
    return tree


def runtime_command(runtime, args):
    return ['bash', '-c', 'set -eo pipefail; source "$1"; shift; exec "$@"', 'campaign', str(runtime)] + [str(x) for x in args]


def capture(args):
    return subprocess.check_output(args, stderr=subprocess.STDOUT, universal_newlines=True)


def defaults():
    return dict(version=2, work='/flare/neutrinoGPU/$USER/my_fake_data_campaign', binary=SHARED + '/build/bin/PROfit',
                runtime=SHARED + '/gump24_runtime.sh', python=sys.executable, threads=102, seed=240607,
                analyses={}, studies=[dict(name='nominal')],
                scheduler=dict(account='neutrinoGPU::SBN_PROfit_2026', queue='capacity', filesystems='home:flare',
                               profile_walltime='02:00:00', fc_walltime='12:00:00', smoke_walltime='02:00:00', max_user_jobs=5, poll_seconds=30),
                fc=dict(enabled=False, toys=10000, modes=list(FC_MODES)),
                smoke=dict(studies=2, fc_toys=3), hash_inputs=False)


def validate_config(cfg):
    keys(cfg, 'version work binary runtime python threads seed analyses studies scheduler fc smoke hash_inputs', 'config')
    if cfg.get('version') != 2:
        raise ValueError('Expected version: 2')
    if not cfg.get('analyses') or not cfg.get('studies'):
        raise ValueError('Configure at least one analysis and study')
    keys(cfg.get('scheduler', {}), 'account queue filesystems profile_walltime fc_walltime smoke_walltime max_user_jobs poll_seconds', 'scheduler')
    keys(cfg.get('fc', {}), 'enabled toys modes', 'fc')
    keys(cfg.get('smoke', {}), 'studies fc_toys', 'smoke')
    d = defaults()
    for k in ('threads', 'seed', 'python', 'hash_inputs'):
        cfg.setdefault(k, d[k])
    for k in ('scheduler', 'fc', 'smoke'):
        for name, value in d[k].items():
            cfg.setdefault(k, {}).setdefault(name, value)
    for name in ('threads', 'seed'):
        if type(cfg[name]) is not int or (cfg[name] < 1 if name == 'threads' else cfg[name] < 0):
            raise ValueError(name + ' must be a valid integer')
    if cfg['threads'] > 102:
        raise ValueError('threads cannot exceed the 102 logical CPUs in the Aurora binding')
    scheduler = cfg['scheduler']
    if type(scheduler['max_user_jobs']) is not int or not 1 <= scheduler['max_user_jobs'] <= 5:
        raise ValueError('max_user_jobs must be between 1 and 5')
    if not isinstance(scheduler['poll_seconds'], (int, float)) or not 1 <= scheduler['poll_seconds'] <= 60:
        raise ValueError('poll_seconds must be between 1 and 60')
    for name in ('account', 'queue', 'filesystems'):
        if not isinstance(scheduler[name], str) or not re.fullmatch(r'[A-Za-z0-9_:.+,-]+', scheduler[name]):
            raise ValueError('Invalid PBS ' + name)
    for name in ('profile_walltime', 'fc_walltime', 'smoke_walltime'):
        value = scheduler[name]
        if not isinstance(value, str) or not re.fullmatch(r'\d{2,3}:[0-5]\d:[0-5]\d', value) or not any(int(x) for x in value.split(':')):
            raise ValueError('Use HH:MM:SS for ' + name)
    fc = cfg['fc']
    if type(fc['enabled']) is not bool or type(cfg['hash_inputs']) is not bool:
        raise ValueError('enabled and hash_inputs must be true or false')
    if type(fc['toys']) is not int or fc['toys'] < 1:
        raise ValueError('fc.toys must be a positive integer')
    if not isinstance(fc['modes'], list) or not fc['modes'] or len(set(fc['modes'])) != len(fc['modes']) or any(x not in FC_MODES for x in fc['modes']):
        raise ValueError('FC modes are stat_syst, stat_only, syst_only (no duplicates)')
    fc['modes'] = [x for x in FC_MODES if x in fc['modes']]
    for field in ('studies', 'fc_toys'):
        if type(cfg['smoke'][field]) is not int or cfg['smoke'][field] < 1:
            raise ValueError('smoke.' + field + ' must be a positive integer')
    for name, spec in cfg['analyses'].items():
        safe(name)
        keys(spec, 'nominal_xml', 'analysis ' + name)
        if not spec.get('nominal_xml'):
            raise ValueError('Analysis needs nominal_xml: ' + name)


def expand_rows(cfg, base, c):
    rows, xmls, patterns, inputs = [], {}, {}, {}
    for study in cfg['studies']:
        keys(study, 'name analyses xml data_xml inject exclude physics poisson seed', 'study')
        safe(study['name'])
        if not isinstance(study.get('inject', {}), dict) or not isinstance(study.get('exclude', []), list):
            raise ValueError('inject is an object; exclude is a list')
        scope = study.get('analyses', list(cfg['analyses']))
        if not isinstance(scope, list) or not scope or len(set(scope)) != len(scope):
            raise ValueError('analyses must be a nonempty list without duplicates')
        for analysis in scope:
            if analysis not in cfg['analyses']:
                raise ValueError('Unknown analysis: ' + str(analysis))
            if study['name'] == 'nominal' and any(study.get(x) for x in ('xml', 'data_xml', 'inject', 'exclude', 'physics', 'poisson')):
                raise ValueError('Nominal always uses nominal_xml without injections/exclusions/data overrides')
            if study.get('data_xml') and any(study.get(x) for x in ('inject', 'physics', 'poisson')):
                raise ValueError('Choose data_xml or fake-data injections/throws; mixing them can silently ignore the injection')
            physics = study.get('physics', {})
            if not isinstance(physics, dict) or any(not isinstance(k, str) or not re.fullmatch(r'[A-Za-z0-9_]+', k) or isinstance(v, bool) or not math.isfinite(float(v)) for k, v in physics.items()):
                raise ValueError('physics must map parameter names to finite values')
            if type(study.get('poisson', False)) is not bool:
                raise ValueError('poisson must be true or false')
            seed = study.get('seed', cfg['seed'])
            if type(seed) is not int or seed < 0:
                raise ValueError('Study seed must be a nonnegative integer')
            source = absolute(study.get('xml', cfg['analyses'][analysis]['nominal_xml']), base)
            tree = relocate_xml(source, patterns, inputs, cfg['hash_inputs'])
            text = dump_xml(tree)
            digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
            frozen = str(c / 'xml' / (digest + '.xml'))
            xmls[frozen] = text
            table = dial_table(tree)
            inject = {}
            for name, value in study.get('inject', {}).items():
                token = canonical_dial(table, name, value)
                if token in inject:
                    raise ValueError('Same spline injected twice through different aliases: ' + token)
                inject[token] = float(value)
            exclude = [canonical_dial(table, name) for name in study.get('exclude', [])]
            if len(set(exclude)) != len(exclude):
                raise ValueError('Repeated exclusions')
            row = dict(key=analysis + '__' + study['name'], analysis=analysis, study=study['name'], xml=frozen,
                       source_xml=source, cache_key=digest, inject=inject, exclude=exclude, data_xml=None,
                       physics=physics, poisson=study.get('poisson', False), seed=seed)
            if study.get('data_xml'):
                data = relocate_xml(absolute(study['data_xml'], base), patterns, inputs, cfg['hash_inputs'])
                if data_layout(tree) != data_layout(data):
                    raise ValueError('Data and fit XML detector/POT/channel/binning layouts differ for ' + row['key'])
                channels = data.findall('channel')
                if not channels or any([n.get('name') for n in x.findall('subchannel')] != ['data'] for x in channels):
                    raise ValueError('data_xml needs exactly one subchannel named data per channel; supply a prepared data XML')
                body = dump_xml(data)
                datahash = hashlib.sha256(body.encode('utf-8')).hexdigest()
                row['data_xml'] = str(c / 'xml' / (datahash + '.xml'))
                xmls[row['data_xml']] = body
            rows.append(row)
    if len({r['key'] for r in rows}) != len(rows):
        raise ValueError('Duplicate analysis/study names')
    for analysis in cfg['analyses']:
        if not any(r['analysis'] == analysis and r['study'] == 'nominal' for r in rows):
            raise ValueError('Add a nominal study for ' + analysis)
    return rows, xmls, patterns, inputs


def pbs(c, cfg, job, action, args, walltime):
    if re.search(r'\s', str(c)):
        raise ValueError('Use a campaign work path without whitespace (PBS output paths)')
    s = cfg['scheduler']
    command = [cfg['python'], str(c / 'launcher.py'), action, str(c)] + args
    lines = ['#!/bin/bash -l', '#PBS -N gc_' + job[:60], '#PBS -A ' + s['account'], '#PBS -q ' + s['queue'],
             '#PBS -l select=1', '#PBS -l walltime=' + walltime, '#PBS -l filesystems=' + s['filesystems'],
             '#PBS -j oe', '#PBS -o ' + str(c / 'logs' / (job + '.out')), 'set -eo pipefail',
             'source ' + shlex.quote(cfg['runtime']), 'set -u', 'export OMP_NUM_THREADS=' + str(cfg['threads']),
             'export OMP_PLACES=cores OMP_PROC_BIND=spread MPIR_CVAR_ENABLE_GPU=0', shell(command)]
    path = c / 'jobs' / (job + '.pbs')
    path.write_text('\n'.join(lines) + '\n')
    subprocess.check_call(['bash', '-n', str(path)])
    return str(path)


def prepare(config_path):
    config_path = Path(config_path).resolve()
    cfg = read(config_path)
    validate_config(cfg)
    base = config_path.parent
    for k in ('work', 'binary', 'runtime', 'python'):
        cfg[k] = absolute(cfg[k], base)  # Preserve venv interpreter symlinks.
    c = Path(cfg['work'])
    if c.exists():
        raise ValueError('Campaign already exists. Use smoke/submit/resume with that folder, or set a new work path.')
    if re.search(r'\s', str(c)):
        raise ValueError('Use a work path without whitespace')
    for k in ('binary', 'runtime', 'python'):
        if not Path(cfg[k]).is_file() or not os.access(cfg[k], os.R_OK):
            raise ValueError('Missing/unreadable ' + k + ': ' + cfg[k])
    if not os.access(cfg['binary'], os.X_OK) or not os.access(cfg['python'], os.X_OK):
        raise ValueError('PROfit and Python must be executable')
    capture(runtime_command(cfg['runtime'], [cfg['python'], '-c', 'import sys; assert sys.version_info >= (3,6)']))
    helptext = capture(runtime_command(cfg['runtime'], [cfg['binary'], '--help']))
    for flag in ('--use-fake-data', '--syst-only', '--inject-systs', '--exclude-systs'):
        if flag not in helptext:
            raise ValueError('Selected PROfit does not advertise ' + flag)
    if cfg['fc']['enabled']:
        check_fc_help(cfg)
    rows, xmls, patterns, inputs = expand_rows(cfg, base, c)
    if any(r['data_xml'] for r in rows) and '--data' not in helptext:
        raise ValueError('Selected PROfit does not advertise --data')
    if any(r['poisson'] for r in rows) and '--poisson-throw' not in helptext:
        raise ValueError('Selected PROfit does not advertise --poisson-throw')
    # All input validation above happens before creating the campaign.
    c.mkdir(parents=True)
    for folder in ('xml', 'jobs', 'logs', 'work', 'smoke'):
        (c / folder).mkdir()
    shutil.copyfile(str(Path(__file__).resolve()), str(c / 'launcher.py'))
    bulk = Path(__file__).resolve().parent / 'gump.py'
    if bulk.is_file():
        shutil.copyfile(str(bulk), str(c / 'gump.py'))
    shutil.copyfile(cfg['runtime'], str(c / 'runtime.sh'))
    cfg['runtime'] = str(c / 'runtime.sh')
    for path, text in xmls.items():
        Path(path).write_text(text)
    save(c / 'config.json', cfg)
    save(c / 'requested_config.json', read(config_path))
    tasks = []
    # Nominal FC ensembles enter the queue first, before any profile jobs.
    if cfg['fc']['enabled']:
        for mode in cfg['fc']['modes']:
            for row in rows:
                if row['study'] == 'nominal':
                    tasks.append(dict(key='fc__' + row['analysis'] + '__' + mode, kind='fc', row=row['key'], mode=mode))
    for row in rows:
        tasks.append(dict(key='profiles__' + row['key'], kind='profiles', row=row['key']))
    for t in tasks:
        wall = cfg['scheduler']['fc_walltime' if t['kind'] == 'fc' else 'profile_walltime']
        t['pbs'] = pbs(c, cfg, t['key'], '_task', [t['key']], wall)
    smoke_job = pbs(c, cfg, 'smoke', '_smoke', [], cfg['scheduler']['smoke_walltime'])
    for name, command in [('smoke', ['smoke', str(c), '--wait']), ('submit', ['submit', str(c)]), ('status', ['status', str(c)])]:
        path = c / (name + '.sh')
        path.write_text('#!/bin/bash\nset -euo pipefail\nexec ' + shell([cfg['python'], str(c / 'launcher.py')] + command) + ' "$@"\n')
        path.chmod(0o755)
    frozen = [p for p in c.rglob('*') if p.is_file()]
    hashes = {str(p): sha(p) for p in frozen}
    hashes[cfg['binary']] = sha(cfg['binary'])
    hashes[cfg['python']] = sha(cfg['python'])
    plan = dict(version=VERSION, created_utc=now(), rows=rows, tasks=tasks, smoke_job=smoke_job,
                hashes=hashes, inputs=inputs, patterns=patterns, mpi=MPI, smoke=cfg['smoke'])
    save(c / 'plan.json', plan)
    (c / 'plan.sha256').write_text(sha(c / 'plan.json') + '\n')
    commands = []
    for row in rows:
        for mode in ('noosc', 'osc'):
            commands.append(dict(study=row['key'], mode=mode, argv=fit_command(cfg, plan, row, mode)))
    for t in tasks:
        if t['kind'] == 'fc':
            row = next(r for r in rows if r['key'] == t['row'])
            commands.append(dict(study=row['key'], mode=t['mode'], argv=fit_command(cfg, plan, row, t['mode'], cfg['fc']['toys'])))
    save(c / 'commands.json', commands)
    print('READY: %d studies, %d profiles, %d nominal FC ensembles' % (len(rows), 2 * len(rows), sum(t['kind'] == 'fc' for t in tasks)))
    print('Campaign: ' + str(c))
    print('Smoke:    bash ' + shell([c / 'smoke.sh']))
    print('Submit:   bash ' + shell([c / 'submit.sh']))
    return c


def checked(c, deep=False):
    c = Path(c).resolve()
    if sha(c / 'plan.json') != (c / 'plan.sha256').read_text().strip():
        raise RuntimeError('Frozen plan changed; use a new campaign for changed settings')
    plan, cfg = read(c / 'plan.json'), read(c / 'config.json')
    for p, digest in plan['hashes'].items():
        if sha(p) != digest:
            raise RuntimeError('Frozen dependency changed: ' + p)
    for pattern, files in plan['patterns'].items():
        if sorted(glob.glob(pattern)) != files:
            raise RuntimeError('Input file list changed: ' + pattern)
    for p, record in plan['inputs'].items():
        if stamp(p) != record['stat'] or (deep and record['sha256'] and sha(p) != record['sha256']):
            raise RuntimeError('Input changed: ' + p)
    return cfg, plan


def check_fc_help(cfg):
    text = capture(runtime_command(cfg['runtime'], [cfg['binary'], 'fc', '--help']))
    required = ['--pval']
    if 'stat_only' in cfg['fc']['modes']:
        required.append('--stat-only-throws')
    if 'syst_only' in cfg['fc']['modes']:
        required.append('--syst-only-throws')
    for flag in required:
        if flag not in text:
            raise ValueError('Selected binary lacks ' + flag)


def tag(row):
    return 'gc_' + row['key']


def base_command(cfg, plan, row):
    return plan['mpi'] + [cfg['binary'], '-x', row['xml'], '-t', tag(row), '-n', str(cfg['threads']), '--seed', str(row['seed'])]


def fit_command(cfg, plan, row, mode, toys=None):
    cmd = base_command(cfg, plan, row) + ['-o', mode]
    if row['data_xml']:
        cmd += ['--data', row['data_xml']]
    else:
        cmd += ['--use-fake-data']
    if row['inject']:
        cmd += ['--inject-systs']
        for name, value in row['inject'].items():
            cmd += [name, str(value)]
    if row['physics']:
        cmd += ['--inject']
        for name, value in row['physics'].items():
            cmd += [name, str(value)]
    if row['poisson']:
        cmd += ['--poisson-throw']
    if row['exclude']:
        cmd += ['--exclude-systs'] + row['exclude']
    if mode in ('noosc', 'osc'):
        return cmd + (['--syst-only'] if mode == 'noosc' else []) + ['profile']
    if row['study'] != 'nominal' or mode not in FC_MODES or not toys:
        raise ValueError('FC is nominal-only; unknown mode or toy count')
    cmd += ['fc', '-u', str(toys), '--pval']
    if mode == 'stat_only':
        cmd += ['--stat-only-throws']
    elif mode == 'syst_only':
        cmd += ['--syst-only-throws']
    return cmd


def execute(cmd, dest):
    dest.mkdir(parents=True, exist_ok=True)
    save(dest / 'command.json', dict(argv=cmd, cwd=str(dest), started_utc=now()))
    print('RUN ' + str(dest) + '\n  ' + shell(cmd), flush=True)
    with (dest / 'run.log').open('w') as log:
        subprocess.check_call(cmd, cwd=str(dest), stdout=log, stderr=subprocess.STDOUT)
    text = (dest / 'run.log').read_text(errors='replace')
    bad = BAD_LOG.search(text)
    if bad:
        raise RuntimeError(bad.group(0) + '; see ' + str(dest / 'run.log'))
    return text


def nonempty(path, root=False):
    path = Path(path)
    if not path.is_file() or not path.stat().st_size:
        raise RuntimeError('Missing/empty output: ' + str(path))
    if root:
        with path.open('rb') as stream:
            if stream.read(4) != b'root':
                raise RuntimeError('Invalid ROOT header: ' + str(path))


def link(source, target):
    if target.is_symlink() or target.exists():
        if target.resolve() != source.resolve():
            raise RuntimeError('Wrong cache link: ' + str(target))
    else:
        target.symlink_to(source)


def ensure_cache(cfg, plan, row, root):
    cache = root / 'cache' / row['cache_key']
    with lock(cache / 'process.lock', blocking=True):
        receipt = cache / 'READY.json'
        if receipt.exists():
            r = read(receipt)
            for suffix, expected in r['files'].items():
                path = Path(r['directory']) / ('cache_' + suffix)
                nonempty(path)
                if sha(path) != expected:
                    raise RuntimeError('Process cache changed: ' + str(path))
            return Path(r['directory'])
        dest = cache / ('attempt_' + uuid.uuid4().hex)
        cmd = plan['mpi'] + [cfg['binary'], '-x', row['xml'], '-t', 'cache', '-n', str(cfg['threads']), '--use-fake-data', 'process']
        execute(cmd, dest)
        files = {}
        for suffix in ('prop.bin', 'syst.bin'):
            p = dest / ('cache_' + suffix)
            nonempty(p)
            files[suffix] = sha(p)
        save(receipt, dict(directory=str(dest), files=files))
        return dest


def add_cache(cache, dest, row):
    dest.mkdir(parents=True, exist_ok=True)
    for suffix in ('prop.bin', 'syst.bin'):
        link(cache / ('cache_' + suffix), dest / (tag(row) + '_' + suffix))


def ensure_data(cfg, plan, row, root, cache):
    folder = root / 'data' / row['key']
    with lock(folder / 'data.lock', blocking=True):
        receipt = folder / 'READY.json'
        if receipt.exists():
            r = read(receipt)
            path = Path(r['file'])
            nonempty(path)
            if sha(path) != r['sha256']:
                raise RuntimeError('Data cache changed: ' + str(path))
            return path
        dest = folder / ('attempt_' + uuid.uuid4().hex)
        add_cache(cache, dest, row)
        cmd = base_command(cfg, plan, row) + ['--data', row['data_xml'], '-o', 'prefit', 'plot', '--no-frac-syst', '--band-throws', '1']
        text = execute(cmd, dest)
        if not DATA_READ.search(text):
            raise RuntimeError('No evidence that PROfit read --data; see ' + str(dest / 'run.log'))
        path = dest / (tag(row) + '_data.bin')
        nonempty(path)
        save(receipt, dict(file=str(path), sha256=sha(path)))
        return path


def validate_fc_csv(path, toys):
    count = 0
    with Path(path).open(newline='', encoding='utf-8-sig') as stream:
        reader = csv.DictReader(stream)
        if not {'chi2_syst', 'chi2_osc'}.issubset(reader.fieldnames or []):
            raise RuntimeError('FC CSV lacks chi2_syst/chi2_osc: ' + str(path))
        for row in reader:
            count += 1
            values = [float(row[k]) for k in ('chi2_syst', 'chi2_osc')]
            if not all(math.isfinite(x) and x >= 0 for x in values):
                raise RuntimeError('Failed/nonfinite FC toy row %d: %s' % (count, path))
    if count != toys:
        raise RuntimeError('Expected %d FC toy rows, got %d: %s' % (toys, count, path))


def validate_receipt(path):
    r = read(path)
    for p, expected in r['files'].items():
        nonempty(p, root=p.endswith('.root'))
        if sha(p) != expected:
            raise RuntimeError('Completed result changed: ' + p)
    return r


def run_fit(cfg, plan, row, mode, root, toys=None):
    folder = root / 'results' / row['key'] / mode
    with lock(folder / 'run.lock'):
        success = folder / 'SUCCESS.json'
        if success.exists():
            r = validate_receipt(success)
            if r.get('toys') != toys:
                raise RuntimeError('Toy count differs from completed result')
            print('SKIP complete ' + row['key'] + ' ' + mode, flush=True)
            return r
        dest = folder / ('attempt_' + uuid.uuid4().hex)
        try:
            cache = ensure_cache(cfg, plan, row, root)
            add_cache(cache, dest, row)
            if row['data_xml']:
                data = ensure_data(cfg, plan, row, root, cache)
                link(data, dest / (tag(row) + '_data.bin'))
            text = execute(fit_command(cfg, plan, row, mode, toys), dest)
            if row['data_xml'] and not DATA_READ.search(text):
                raise RuntimeError('Profile did not report reading the separate data spectrum; inspect ' + str(dest / 'run.log'))
            stem = tag(row) + '_' + mode
            result = dict(directory=str(dest), completed_utc=now(), toys=toys, files={})
            if mode in ('noosc', 'osc'):
                products = [dest / (stem + '_PROfile.root')]
                matches = FINAL_CHI2.findall(re.sub(r'\x1b\[[0-9;]*m', '', text))
                if not matches or not math.isfinite(float(matches[-1])):
                    raise RuntimeError('Final adopted global chi2 missing from ' + str(dest / 'run.log'))
                result['chi2'] = float(matches[-1])
            else:
                products = [dest / (stem + '_FC.root'), dest / (stem + '_FC.csv')]
                nonempty(products[1])
                validate_fc_csv(products[1], toys)
            for p in products + [dest / 'run.log', dest / 'command.json']:
                nonempty(p, root=p.suffix == '.root')
                result['files'][str(p)] = sha(p)
            save(success, result)
            latest = folder / 'latest'
            temp = folder / ('latest.' + uuid.uuid4().hex)
            temp.symlink_to(dest.name)
            temp.replace(latest)
            if (folder / 'FAILED.json').exists():
                (folder / 'FAILED.json').unlink()
            return result
        except Exception as error:
            save(folder / 'FAILED.json', dict(error=str(error), directory=str(dest), utc=now()))
            raise


def run_pair(cfg, plan, row, root):
    values, errors = {}, []
    for mode in ('noosc', 'osc'):
        try:
            values[mode] = run_fit(cfg, plan, row, mode, root)['chi2']
        except Exception as error:
            errors.append(str(error))
    if errors:
        raise RuntimeError('; '.join(errors))
    delta = values['noosc'] - values['osc']
    if delta < -1e-4:
        save(root / 'results' / row['key'] / 'PAIR_FAILED.json', dict(delta_chi2=delta, utc=now()))
        raise RuntimeError('Osc fit is worse than noosc (delta chi2=%g). Inspect minima before using the result.' % delta)
    return values


def task_done(c, task, verify=True):
    root = c / 'work' / 'results' / task['row']
    modes = ('noosc', 'osc') if task['kind'] == 'profiles' else (task['mode'],)
    records = []
    for mode in modes:
        receipt = root / mode / 'SUCCESS.json'
        if not receipt.is_file():
            return False
        records.append(validate_receipt(receipt) if verify else read(receipt))
    if task['kind'] == 'profiles' and records[0]['chi2'] - records[1]['chi2'] < -1e-4:
        return False
    return True


def run_task(c, key):
    cfg, plan = checked(c)
    task = next((t for t in plan['tasks'] if t['key'] == key), None)
    if task is None:
        raise ValueError('Unknown task ' + key)
    row = next(r for r in plan['rows'] if r['key'] == task['row'])
    with lock(c / 'work' / (key + '.lock')):
        if task['kind'] == 'profiles':
            run_pair(cfg, plan, row, c / 'work')
        else:
            run_fit(cfg, plan, row, task['mode'], c / 'work', cfg['fc']['toys'])


def smoke_rows(plan):
    # A bounded execution check: first analysis, nominal plus a few variations.
    first = plan['rows'][0]['analysis']
    rows = [r for r in plan['rows'] if r['analysis'] == first]
    rows = sorted(rows, key=lambda r: r['study'] != 'nominal')
    return rows[:plan.get('smoke', {}).get('studies', 2)]


def smoke_success(c, verify=True):
    p = c / 'smoke' / 'SUCCESS.json'
    if not p.exists():
        return False
    receipt = read(p)
    if receipt['plan_sha256'] != sha(c / 'plan.json'):
        raise RuntimeError('Smoke receipt belongs to a different plan')
    if verify:
        for file, digest in receipt['receipts'].items():
            if sha(file) != digest:
                raise RuntimeError('Smoke result receipt changed: ' + file)
            validate_receipt(file)
    return True


def run_smoke(c):
    cfg, plan = checked(c)
    with lock(c / 'smoke' / 'run.lock'):
        if smoke_success(c):
            print('SKIP: smoke already passed')
            return
        try:
            for row in smoke_rows(plan):
                run_pair(cfg, plan, row, c / 'smoke')
            if cfg['fc']['enabled']:
                modes = cfg['fc']['modes']
                mode = 'stat_syst' if 'stat_syst' in modes else modes[0]
                row = next(r for r in smoke_rows(plan) if r['study'] == 'nominal')
                run_fit(cfg, plan, row, mode, c / 'smoke', cfg['smoke']['fc_toys'])
            receipts = {str(p): sha(p) for p in (c / 'smoke' / 'results').glob('*/*/SUCCESS.json')}
            save(c / 'smoke' / 'SUCCESS.json', dict(completed_utc=now(), plan_sha256=sha(c / 'plan.json'), receipts=receipts,
                                                  profiles=2 * len(smoke_rows(plan)), fc_toys_per_mode=cfg['smoke']['fc_toys'] if cfg['fc']['enabled'] else 0))
            if (c / 'smoke' / 'FAILED.json').exists():
                (c / 'smoke' / 'FAILED.json').unlink()
            print('SMOKE PASSED: outputs and final chi2 validated; production is ready to submit.', flush=True)
        except Exception as error:
            save(c / 'smoke' / 'FAILED.json', dict(error=str(error), utc=now()))
            raise


def active_jobs():
    text = capture(['qstat', '-u', getpass.getuser()])
    return set(re.findall(r'^\s*(\d+(?:\.[A-Za-z0-9_.-]+)?)\s+', text, re.M))


def job_finished(record):
    r = subprocess.run(['qstat', '-f', record['id']], stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    text = r.stdout + '\n' + r.stderr
    if r.returncode:
        if 'unknown job id' not in text.lower() and 'unknown job' not in text.lower():
            raise RuntimeError('Cannot establish previous job state: ' + text.strip())
        if time.time() - record['time'] < 120:
            raise RuntimeError('Job not yet visible to qstat. Wait two minutes before resuming; no duplicate was submitted.')
        return True
    match = re.search(r'job_state\s*=\s*([A-Z])', text)
    if not match:
        raise RuntimeError('Cannot read job_state for ' + record['id'])
    return match.group(1) in ('F', 'X')


def qsub_one(c, cfg, ledger, records, key, job):
    while True:
        active = active_jobs()
        if len(active) >= cfg['scheduler']['max_user_jobs']:
            print('WAIT: %d total user jobs; waiting for a slot for %s' % (len(active), key), flush=True)
            time.sleep(cfg['scheduler']['poll_seconds'])
            continue
        records[key] = dict(id='SUBMITTING', time=time.time())
        save(ledger, records)
        # A killed/interrupted qsub deliberately leaves SUBMITTING for reconciliation.
        result = subprocess.run(['qsub', str(job)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        if result.returncode:
            error = result.stdout + '\n' + result.stderr
            del records[key]
            save(ledger, records)
            if 'per-user limit' in error.lower():
                print('WAIT: PBS per-user limit; retrying ' + key, flush=True)
                time.sleep(cfg['scheduler']['poll_seconds'])
                continue
            raise RuntimeError('qsub failed for ' + key + ': ' + error.strip())
        jid = result.stdout.strip()
        if not re.fullmatch(r'\d+(?:\.[A-Za-z0-9_.-]+)?', jid):
            raise RuntimeError('Ambiguous qsub reply; inspect qstat and submissions.json before retrying: ' + repr(jid))
        records[key] = dict(id=jid, time=time.time())
        save(ledger, records)
        print('SUBMITTED ' + key + ' ' + jid, flush=True)
        return records[key]


def submit(c, resume=False):
    cfg, plan = checked(c)
    if not smoke_success(c):
        raise RuntimeError('Smoke has not passed. Run bash ' + str(c / 'smoke.sh') + ' first.')
    ledger = c / 'submissions.json'
    with lock(c / 'submit.lock'):
        records = read(ledger) if ledger.exists() else {}
        for task in plan['tasks']:
            key = task['key']
            previous = records.get(key)
            if task['kind'] == 'profiles' and (c / 'work' / 'results' / task['row'] / 'PAIR_FAILED.json').exists():
                raise RuntimeError('Bad paired minima for ' + task['row'] + '. Inspect them and use a new recipe/seed; resubmitting the same completed fits would not fix this.')
            if previous and previous['id'] == 'SUBMITTING':
                raise RuntimeError('Ambiguous previous qsub for ' + key + '; reconcile qstat and submissions.json first.')
            if task_done(c, task):
                print('SKIP complete ' + key, flush=True)
                continue
            if previous:
                if not resume or not job_finished(previous):
                    print('SKIP recorded ' + key + ' ' + previous['id'], flush=True)
                    continue
                records.setdefault('_history', []).append(dict(key=key, record=previous))
                del records[key]
                save(ledger, records)
            qsub_one(c, cfg, ledger, records, key, task['pbs'])
    print('All requested submissions recorded. Use status to check completion.', flush=True)


def smoke(c, wait=False, resume=False):
    cfg, plan = checked(c)
    if smoke_success(c):
        print('PASS: smoke already finished')
        return
    ledger = c / 'smoke' / 'submissions.json'
    with lock(c / 'smoke' / 'submit.lock'):
        records = read(ledger) if ledger.exists() else {}
        record = records.get('smoke')
        if record and record['id'] == 'SUBMITTING':
            raise RuntimeError('Ambiguous smoke submission; reconcile qstat and smoke/submissions.json.')
        if record and resume and job_finished(record):
            records.setdefault('_history', []).append(dict(record=record))
            del records['smoke']
            save(ledger, records)
            record = None
            if (c / 'smoke' / 'FAILED.json').exists():
                (c / 'smoke' / 'FAILED.json').unlink()
        if record is None:
            record = qsub_one(c, cfg, ledger, records, 'smoke', plan['smoke_job'])
        else:
            print('SKIP recorded smoke ' + record['id'])
    if not wait:
        print('Smoke submitted. Check status, or run smoke --wait to follow it.')
        return
    while not smoke_success(c):
        if (c / 'smoke' / 'FAILED.json').exists():
            raise RuntimeError('Smoke failed: ' + read(c / 'smoke' / 'FAILED.json')['error'] + '. See logs/smoke.out')
        if time.time() - record['time'] > 120 and job_finished(record):
            raise RuntimeError('Smoke job ended without a success receipt. Inspect logs/smoke.out; use smoke --resume after fixing the external issue.')
        print('WAIT: smoke job ' + record['id'] + '; log: ' + str(c / 'logs' / 'smoke.out'), flush=True)
        time.sleep(cfg['scheduler']['poll_seconds'])
    print('PASS: Aurora smoke finished. Production: bash ' + str(c / 'submit.sh'))


def status(c):
    cfg, plan = checked(c)
    passed = smoke_success(c)
    print('Smoke: ' + ('PASS' if passed else 'FAILED' if (c / 'smoke' / 'FAILED.json').exists() else 'pending'))
    if (c / 'smoke' / 'FAILED.json').exists() and not passed:
        print('  ' + read(c / 'smoke' / 'FAILED.json')['error'])
    rows = []
    for row in plan['rows']:
        result = dict(analysis=row['analysis'], study=row['study'], chi2_noosc='', chi2_osc='', delta_chi2='', state='pending')
        for mode in ('noosc', 'osc'):
            p = c / 'work' / 'results' / row['key'] / mode / 'SUCCESS.json'
            if p.exists():
                result['chi2_' + mode] = validate_receipt(p)['chi2']
            failed = p.with_name('FAILED.json')
            if failed.exists():
                result['state'] = 'failed'
                print('  ' + row['key'] + ' ' + mode + ': ' + read(failed)['error'])
        if result['state'] == 'pending' and any(result[k] != '' for k in ('chi2_noosc', 'chi2_osc')):
            result['state'] = 'partial'
        if result['chi2_noosc'] != '' and result['chi2_osc'] != '':
            result['delta_chi2'] = result['chi2_noosc'] - result['chi2_osc']
            result['state'] = 'complete' if result['delta_chi2'] >= -1e-4 else 'check_minima'
        rows.append(result)
        print('%-36s %s' % (row['key'], result['state']))
    for task in plan['tasks']:
        if task['kind'] == 'fc':
            failed = c / 'work' / 'results' / task['row'] / task['mode'] / 'FAILED.json'
            state = 'complete' if task_done(c, task) else 'failed' if failed.exists() else 'pending'
            print('%-36s %s' % (task['key'], state))
            if state == 'failed':
                print('  ' + read(failed)['error'])
    with (c / 'results.csv').open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=['analysis', 'study', 'chi2_noosc', 'chi2_osc', 'delta_chi2', 'state'])
        writer.writeheader()
        writer.writerows(rows)
    complete = sum(task_done(c, t) for t in plan['tasks'])
    print('%d/%d production tasks complete. Summary: %s' % (complete, len(plan['tasks']), c / 'results.csv'))


def assignments(values, numeric=False):
    result = {}
    for value in values:
        if '=' not in value:
            raise ValueError('Expected NAME=VALUE: ' + value)
        key, value = value.split('=', 1)
        if key in result:
            raise ValueError('Repeated NAME: ' + key)
        result[key] = float(value) if numeric else value
    return result


def init(args):
    p = args.config.resolve()
    if p.exists():
        raise ValueError('Config exists: ' + str(p))
    cfg = defaults()
    cfg['work'] = args.work or cfg['work']
    cfg['binary'] = args.binary or cfg['binary']
    cfg['runtime'] = args.runtime or cfg['runtime']
    cfg['scheduler']['account'] = args.account or cfg['scheduler']['account']
    cfg['fc']['enabled'] = args.fc
    cfg['analyses'] = {safe(k): dict(nominal_xml=absolute(v, Path.cwd())) for k, v in assignments(args.nominal).items()}
    for k in ('work', 'binary', 'runtime'):
        cfg[k] = absolute(cfg[k], Path.cwd())
    save(p, cfg)
    print('Wrote ' + str(p) + '. Add studies, then prepare it.')


def add(args):
    p = args.config.resolve()
    cfg = read(p)
    row = dict(name=safe(args.name))
    if args.analysis:
        row['analyses'] = args.analysis
    for name in ('xml', 'data_xml'):
        if getattr(args, name):
            row[name] = absolute(getattr(args, name), Path.cwd())
    if args.inject:
        row['inject'] = assignments(args.inject, numeric=True)
    if args.exclude:
        row['exclude'] = args.exclude
    if args.physics:
        row['physics'] = assignments(args.physics, numeric=True)
    if args.poisson:
        row['poisson'] = True
    if args.seed is not None:
        row['seed'] = args.seed
    cfg['studies'].append(row)
    validate_config(cfg)
    # Resolve dials, XMLs and files now, before modifying the user's recipe.
    expand_rows(cfg, p.parent, Path(absolute(cfg['work'], p.parent)))
    save(p, cfg)
    print('Added ' + row['name'] + ' to ' + str(p))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=VERSION)
    sub = parser.add_subparsers(dest='action')
    p = sub.add_parser('init', help='Write a ready-to-edit JSON recipe')
    p.add_argument('config', type=Path)
    p.add_argument('--nominal', action='append', required=True, metavar='ANALYSIS=XML')
    p.add_argument('--work')
    p.add_argument('--binary')
    p.add_argument('--runtime')
    p.add_argument('--account')
    p.add_argument('--fc', action='store_true', help='Enable 10,000-toy nominal FC in all three modes')
    p = sub.add_parser('add', help='Add a study without editing JSON')
    p.add_argument('config', type=Path)
    p.add_argument('--name', required=True)
    p.add_argument('--analysis', action='append', help='Limit to an analysis; default: all configured analyses')
    p.add_argument('--xml', help='Fit XML for this study; default: nominal XML')
    p.add_argument('--data-xml', help='Separate, already-prepared data XML; use with nominal fit XML')
    p.add_argument('--inject', action='append', default=[], metavar='SPLINE=SHIFT')
    p.add_argument('--exclude', action='append', default=[], metavar='SPLINE')
    p.add_argument('--physics', action='append', default=[], metavar='PARAMETER=VALUE', help='Physics signal injection (PROfit --inject)')
    p.add_argument('--poisson', action='store_true', help='Poisson-fluctuate the fake data')
    p.add_argument('--seed', type=int, help='Seed for this dataset; shared by both profiles')
    p = sub.add_parser('prepare', help='Validate inputs and freeze a campaign, without submitting')
    p.add_argument('config', type=Path)
    for action in ('smoke', 'submit', 'resume', 'status', 'audit', '_smoke', '_task'):
        p = sub.add_parser(action)
        p.add_argument('campaign', type=Path)
        if action == 'smoke':
            p.add_argument('--wait', action='store_true')
            p.add_argument('--resume', action='store_true')
        if action == 'audit':
            p.add_argument('--deep', action='store_true')
        if action == '_task':
            p.add_argument('key')
    p = sub.add_parser('dials', help='List enabled spline identifiers and plot labels in an XML')
    p.add_argument('xml', type=Path)
    args = parser.parse_args()
    try:
        if args.action in ('init', 'add'):
            globals()[args.action](args)
        elif args.action == 'prepare':
            prepare(args.config)
        elif args.action == 'dials':
            seen = set()
            for alias, matches in sorted(dial_table(parse_xml(args.xml)).items()):
                for token, node in matches:
                    if token not in seen:
                        seen.add(token)
                        print('%-70s %s %s' % (token, node.get('plotname', ''), node.get('restrict', '')))
        elif args.action:
            c = args.campaign.resolve()
            if args.action == '_task':
                run_task(c, args.key)
            elif args.action == '_smoke':
                run_smoke(c)
            elif args.action == 'smoke':
                smoke(c, args.wait, args.resume)
            elif args.action in ('submit', 'resume'):
                submit(c, args.action == 'resume')
            elif args.action == 'status':
                status(c)
            elif args.action == 'audit':
                checked(c, args.deep)
                print('PASS: frozen dependencies, input lists and fingerprints match')
        else:
            parser.print_help()
    except (ValueError, RuntimeError, OSError, ET.ParseError, subprocess.CalledProcessError) as error:
        parser.exit(1, 'ERROR: ' + str(error) + '\n')


if __name__ == '__main__':
    main()
