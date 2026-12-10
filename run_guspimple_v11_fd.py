#!/usr/bin/env python3
"""Prepare and launch GUSPIMPLE or standalone GUMPLE fake-data profiles on Aurora."""

import argparse
import csv
from datetime import datetime
import importlib.util
import io
import math
import os
from pathlib import Path
import re
import shutil
from statistics import median
import subprocess
import sys
import time
from types import SimpleNamespace
import uuid
import xml.etree.ElementTree as ET

NAME = 'run_guspimple_v11_fd.py'
REFERENCE = 'run_guspimple_v8_fd.py'
FC_REFERENCE = 'run_guspimple_v8_nominal_fc.py'
FC_MODES = ('syst_only', 'stat_syst')
FC_TOY_COUNTS = (1000, 10000)
FC_WALLTIMES_10K = {'GUSPIMPLE': '03:20:00', 'GUMPLE': '00:45:00'}
TEST_STUDIES = ('nominal', 'asym_mec')
STUDY_CSV_NAME = 'studies.csv'
STUDY_CSV_FIELDS = {'study', 'analysis', 'enabled', 'inject', 'exclude', 'physics',
                    'poisson', 'seed', 'xml', 'data_xml'}
PROFILE_WALLTIME_DEFAULT = '00:20:00'
PROFILE_WALLTIME_POLICY = {'scale': 1.5, 'startup_seconds': 120}
EXCLUDED_STUDIES = ('minerva_pzmarg',)
PLAN_VERSION = 2
XML_DIR = Path('/flare/neutrinoGPU/SBN_PROfit/sbn-joint-merge/v11')
POINTER = Path.home() / 'latest_guspimple_v11_fd.txt'
GUMPLE_POINTER = Path.home() / 'latest_gumple_dec2_fd.txt'
GUMPLE_XML = Path('/flare/neutrinoGPU/SBN_PROfit/sBruce/Dec2/sbn-rewgted-30/MAPLEMP/GumpleDec2.xml')
ACCOUNT_PATTERN = r'[A-Za-z0-9_.:+-]+'


def reference_path(explicit):
    pointer = Path.home() / 'latest_guspimple_v8_fd.txt'
    return (explicit or Path(pointer.read_text().strip())).resolve(strict=True)


def reference_module(directory):
    path = directory / REFERENCE
    spec = importlib.util.spec_from_file_location('guspimple_v8_fd_support', str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def inventory(directory):
    if not directory.is_dir():
        raise ValueError('XML directory unavailable: ' + str(directory))
    paths = sorted(p for pattern in ('*.xml', '*/*.xml') for p in directory.glob(pattern)
                   if p.is_file())
    if not paths:
        raise ValueError('No XMLs found in ' + str(directory))
    for path in paths:
        print(path)


def task_stages(studies, smoke, max_nodes, fc_toys=1000, merge_setup=False):
    modes = ('noosc', 'osc')
    pilot = dict(key='pilot', ranks=[('osc', 'nominal')])
    inputs = dict(key='setup' if merge_setup else 'inputs',
                  ranks=[('osc' if merge_setup else 'noosc', 'nominal')])
    if smoke:
        inputs['ranks'].append(('process', smoke))
    ranks = [(mode, name) for name in studies if name != 'nominal' for mode in modes]
    production = [dict(key='profiles_' + str(i // max_nodes + 1), ranks=ranks[i:i+max_nodes])
                  for i in range(0, len(ranks), max_nodes)]
    fc = dict(key=f'fc_{fc_toys}', ranks=[(mode, 'nominal') for mode in FC_MODES])
    return [[pilot], [inputs], production, [fc]]


def duration_hours(value):
    if not re.fullmatch(r'\d{2,3}:[0-5]\d:[0-5]\d', value):
        raise ValueError('Use a positive walltime in HH:MM:SS')
    h, m, s = map(int, value.split(':'))
    seconds = 3600*h + 60*m + s
    if not seconds:
        raise ValueError('Walltime must be positive')
    return seconds / 3600


def timed_seconds(helper, receipt):
    if not receipt:
        return None
    value = receipt.get('wall_seconds')
    if isinstance(value, (int, float)) and math.isfinite(value) and value > 0:
        return value
    if receipt.get('directory'):
        command = Path(receipt['directory']) / 'command.json'
        if command.is_file():
            value = helper.read(command).get('wall_seconds')
            if isinstance(value, (int, float)) and math.isfinite(value) and value > 0:
                return value
    return None


def profile_walltime(native, context, variant):
    helper, manifest, campaign, core, _, _, rows = context
    fallback = manifest['walltimes'][2]
    policy = manifest.get('profile_walltime_policy')
    if policy is None:
        return fallback

    pilot = native.profile_receipt(core, campaign, rows['nominal'], 'osc')
    elapsed = timed_seconds(helper, pilot)
    if elapsed is None:
        print('PROFILE WALLTIME', variant, fallback, '(nominal osc fit timing unavailable)', flush=True)
        return fallback

    minutes = max(5, math.ceil((policy['scale'] * elapsed + policy['startup_seconds']) / 60))
    scaling = manifest['profile_queue'] == 'debug-scaling' and any(
        len(task['ranks']) > 1 for task in manifest['stages'][2])
    limited = scaling and minutes > 60
    if limited:
        minutes = 60
    hours, minutes = divmod(minutes, 60)
    walltime = f'{hours:02d}:{minutes:02d}:00'
    reason = f'nominal osc fit {elapsed:.1f}s × {policy["scale"]:g} + {policy["startup_seconds"]}s, rounded up'
    if limited:
        reason += '; capped by debug-scaling queue'
    print('PROFILE WALLTIME', variant, walltime, f'({reason})', flush=True)
    return walltime


def gumple_recipes(native, recipes, old_model, model):
    current = native.dial_table(model, only_injectable=False)
    prior = native.dial_table(old_model, only_injectable=False)
    localized = []
    for recipe in recipes:
        inject = {}
        for dial, shift in recipe['inject'].items():
            # In the joint recipe BIND serves GUMPLE and BindingEnergy_SBN serves SPINE.
            if (dial == 'BindingEnergy_SBN' and dial not in current and 'BIND' in current
                    and 'BIND' in recipe['inject']):
                continue
            labels = {node.get('plotname') for token, node in prior.get(dial, []) if token == dial}
            if dial not in current and not any(label in current for label in labels):
                candidate = re.sub(r'^(?:shared_|gumple_)', '', dial)
                if candidate in current:
                    dial = candidate
                elif 'multisigma_' + candidate in current:
                    dial = 'multisigma_' + candidate
            if dial in inject:
                raise RuntimeError('Multiple reference shifts resolve to ' + dial)
            inject[dial] = shift
        localized.append(dict(recipe, inject=inject))
    return localized


def gumple_inputs(model, xml, audit):
    # The preceding sBruce releases also shipped some XMLs with Fermilab paths.
    old = '/exp/sbnd/data/users/nrowe/sbn-rewgted-30/'
    new = str(GUMPLE_XML.parent.parent) + '/'
    remapped = 0
    for node in model.iter():
        name = node.get('filename', '')
        if name.startswith(old):
            node.set('filename', new + name[len(old):])
            remapped += 1
    selections = {selection for selection, pattern in audit.SELECTIONS.items()
                  for branch in model.findall('MCFile/branch')
                  if pattern.search(branch.get('associated_subchannel', ''))}
    if selections != {'gumple'}:
        raise RuntimeError('Expected standalone GUMPLE subchannels in ' + str(xml) + ': ' + repr(sorted(selections)))
    if remapped:
        print('REMAPPED DEC2 sBRUCE PATHS', remapped, flush=True)
    return remapped


def relocate_gumple_xml(core, xml, audit):
    # Keep the source XML's directory for relative inputs. The engine checks
    # filename patterns immediately after parsing, so supply the remapped tree.
    parse_xml = core.parse_xml
    model = parse_xml(xml)
    remapped = gumple_inputs(model, xml, audit)
    core.parse_xml = lambda path: model if Path(path) == xml else parse_xml(path)
    try:
        return core.relocate_xml(xml, {}, {}, False), remapped
    finally:
        core.parse_xml = parse_xml


def csv_flag(value):
    if value.lower() in ('true', 'yes', '1'):
        return True
    if value.lower() in ('false', 'no', '0'):
        return False
    raise ValueError('Expected yes/no, true/false or 1/0: ' + value)


def csv_shifts(value):
    shifts = {}
    for item in value.split(';'):
        name, separator, amount = item.partition('=')
        name = name.strip()
        if not name or not separator or name in shifts:
            raise ValueError('Expected unique NAME=VALUE shifts separated by semicolons: ' + value)
        shifts[name] = float(amount)
        if not math.isfinite(shifts[name]):
            raise ValueError('Nonfinite shift for ' + name)
    return shifts


def read_study_csv(content, path, analysis):
    reader = csv.DictReader(io.StringIO(content.decode('utf-8-sig'), newline=''), strict=True)
    columns = [name.strip() for name in reader.fieldnames or ()]
    if 'study' not in columns or len(columns) != len(set(columns)) or set(columns) - STUDY_CSV_FIELDS:
        raise ValueError(f'{path}: expected a study column and unique fields from '
                         + ', '.join(sorted(STUDY_CSV_FIELDS)))
    reader.fieldnames = columns
    studies = {}
    seen = set()
    for row in reader:
        try:
            if None in row:
                raise ValueError('Too many columns; quote fields that contain commas')
            row = {k: (v or '').strip() for k, v in row.items()}
            if not any(row.values()):
                continue
            name = row['study']
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', name) or '__' in name:
                raise ValueError('Invalid study name: ' + repr(name))
            if name in seen:
                raise ValueError('Duplicate study: ' + name)
            seen.add(name)
            if row.get('enabled') and not csv_flag(row['enabled']):
                if name == 'nominal':
                    raise ValueError('Nominal is required for the pilot and FC toys')
                continue
            if name in EXCLUDED_STUDIES:
                raise ValueError('Study is excluded from this launcher: ' + name)
            if row.get('analysis') and row['analysis'] != analysis:
                raise ValueError('Study analysis must match --analysis ' + analysis)
            if row.get('xml') or row.get('data_xml'):
                raise ValueError('Use --xml for this campaign; per-study xml and data_xml need the legacy gump.py workflow')
            overrides = {field: csv_shifts(row[field]) for field in ('inject', 'physics') if row.get(field)}
            if row.get('exclude'):
                overrides['exclude'] = [value.strip() for value in row['exclude'].split(';') if value.strip()]
            if row.get('poisson'):
                overrides['poisson'] = csv_flag(row['poisson'])
            if row.get('seed'):
                overrides['seed'] = int(row['seed'])
                if overrides['seed'] < 0:
                    raise ValueError('Seed must be a nonnegative integer')
            if name == 'nominal' and overrides.keys() - {'seed'}:
                raise ValueError('Nominal can only override the seed')
            studies[name] = overrides
        except ValueError as error:
            raise ValueError(f'{path}:{reader.line_num}: {error}') from error
    if not studies:
        raise ValueError(f'{path}: no enabled studies')
    return {'nominal': studies.pop('nominal', {}), **studies}


def csv_recipes(studies, builtins, audit):
    internal = {recipe['name']: recipe for recipe in builtins}
    external = {name for name, _, _ in audit.STUDIES}
    seed = studies['nominal'].get('seed', internal['nominal']['seed'])
    recipes, weights = [], {}
    for name, overrides in studies.items():
        if name in external:
            if overrides.keys() - {'seed'}:
                raise ValueError('Audited external study ' + name + ' can only override the seed')
            weights[name] = overrides.get('seed', seed)
            continue
        if name not in internal and not overrides.keys() & {'inject', 'exclude', 'physics', 'poisson'}:
            raise ValueError('Unknown study ' + name + '; define an injection, exclusion, physics shift or Poisson throw')
        recipe = internal.get(name, dict(name=name, seed=seed, inject={}, physics={}, poisson=False))
        recipes.append(dict(recipe, **overrides))
    return recipes, weights


def selected_weights(v8, audit, external, xml, commit, directory, allow_missing, analysis, profile_set='full',
                     requested=None):
    audit.STUDIES = [entry for entry in audit.STUDIES if entry[0] not in EXCLUDED_STUDIES
                     and (entry[0] in requested if requested is not None
                          else profile_set == 'full' or entry[0] in TEST_STUDIES)]
    if not audit.STUDIES:
        return [], {}, {}, []
    if analysis == 'GUMPLE':
        audit.SELECTIONS = {'gumple': audit.SELECTIONS['gumple']}
    candidates = [name for name, _, _ in audit.STUDIES]
    try:
        return v8.audit_weights(audit, external, xml, commit, directory, allow_missing)
    except RuntimeError as error:
        if ((analysis == 'GUMPLE' and allow_missing or requested is not None)
                and str(error) == 'No v8 reweights passed'):
            return [], {}, {}, candidates
        raise


def prepare(args, out):
    analysis = args.analysis
    csv_path = getattr(args, 'studies_csv', None)
    csv_content = csv_path.read_bytes() if csv_path else None
    csv_studies = read_study_csv(csv_content, csv_path, analysis) if csv_path else None
    profile_set = 'csv' if csv_studies is not None else args.studies
    fc_toys = args.fc_toys
    dynamic = args.profile_walltime == 'dynamic'
    profile_limit = PROFILE_WALLTIME_DEFAULT if dynamic or args.profile_walltime is None else args.profile_walltime
    prior = reference_path(args.reference)
    v8 = reference_module(prior)
    helper, receipt, _, _, reference_cfg, reference_plan, reference_rows = v8.checked(prior, 'linked')
    if helper.sha(prior / REFERENCE) != receipt['hashes'][str(prior / REFERENCE)]:
        raise RuntimeError('Existing v8 launcher changed')
    nominal = v8.pointed('latest_guspimple_v7_profiles.txt')
    build_path = args.build or Path(v8.verify_json(helper, nominal / 'settings.json')['build_dir'])
    build = helper.verified_build(build_path.resolve(strict=True))
    if args.build is None and Path(build['binary']).resolve() != Path(reference_cfg['binary']).resolve():
        raise RuntimeError('The v8 campaign used a different PROfit build. Specify its receipt with --build.')
    recipe_path = nominal / 'nominal.recipe.json'
    settings = v8.verify_json(helper, nominal / 'settings.json')
    if helper.sha(recipe_path) != settings['hashes'][str(recipe_path)]:
        raise RuntimeError('Existing nominal recipe changed')
    native = v8.load(prior / v8.NATIVE)
    source_xml = Path(reference_rows['nominal']['xml'])
    if helper.sha(source_xml) != reference_plan['hashes'][str(source_xml)]:
        raise RuntimeError('Reference v8 nominal XML changed')
    old_model = helper.parse_xml(source_xml)
    internal_recipes = native.study_recipes(reference_plan)
    internal_names = {recipe['name'] for recipe in internal_recipes}
    requested_weights = None
    if csv_studies is not None:
        internal_recipes, requested_weights = csv_recipes(csv_studies, internal_recipes, v8.load(prior / v8.AUDIT))
    if profile_set == 'test':
        internal_recipes = [recipe for recipe in internal_recipes if recipe['name'] == 'nominal']
    xmls = [p.absolute() for p in args.xml]
    if any(not p.is_file() for p in xmls) or len({p.resolve() for p in xmls}) != len(xmls):
        raise ValueError('Use distinct, existing files for --xml')
    variants = [re.sub(r'[^a-zA-Z0-9_-]+', '_', p.stem) for p in xmls]
    if len(set(variants)) != len(variants):
        raise ValueError('The selected XMLs must have distinct filename stems')
    if any(c.isspace() for c in str(out)):
        raise ValueError('Use an output path without whitespace')

    out.mkdir(parents=True, exist_ok=False)
    (out / 'engine').mkdir()
    frozen = [out / NAME, out / 'engine/launcher.py']
    if csv_content is not None:
        snapshot = out / STUDY_CSV_NAME
        snapshot.write_bytes(csv_content)
        frozen.append(snapshot)
    shutil.copyfile(Path(__file__), frozen[0])
    shutil.copyfile(prior / 'engine/launcher.py', frozen[1])
    for file in (REFERENCE, v8.NATIVE, v8.EXTERNAL, v8.AUDIT, v8.HELPER):
        shutil.copyfile(prior / file, out / file)
        frozen.append(out / file)
    candidates = (prior / 'nominal_fc/stat_syst' / FC_REFERENCE,
                  prior / 'nominal_fc/syst_only' / FC_REFERENCE, Path.home() / FC_REFERENCE)
    fc_source = args.fc_helper or next((path for path in candidates if path.is_file()), None)
    if not fc_source:
        raise RuntimeError('Cannot locate the 1,000-throw v8 FC helper. Pass --fc-helper.')
    fc = v8.load(fc_source)
    if fc.TOYS != 1000 or not set(FC_MODES).issubset(fc.THROW_MODES):
        raise RuntimeError('The FC helper does not support both required 1,000-throw modes')
    shutil.copyfile(fc_source, out / FC_REFERENCE)
    frozen.append(out / FC_REFERENCE)
    core = v8.load(frozen[1])
    core.parse_xml, core.dial_table = helper.parse_xml, native.dial_table
    external = v8.load(out / v8.EXTERNAL)
    details = {}
    study_names = external_names = None
    for variant, xml in zip(variants, xmls):
        print('AUDITING', variant, xml, flush=True)
        folder = out / variant
        folder.mkdir()
        original = folder / 'source.xml'
        shutil.copyfile(xml, original)
        # The audit helper narrows its catalogue in memory, so load a fresh copy per XML.
        audit = v8.load(out / v8.AUDIT)
        if analysis == 'GUMPLE':
            model, remapped = relocate_gumple_xml(core, xml, audit)
        else:
            model, remapped = core.relocate_xml(xml, {}, {}, False), 0
        base_xml = folder / 'nominal.xml'
        base_xml.write_text(core.dump_xml(model))
        inventory_report = helper.xml_audit(base_xml)
        if analysis == 'GUSPIMPLE' and not inventory_report['overlap_blocks']:
            raise RuntimeError('Expected statistical overlap in GUSPIMPLE XML: ' + str(xml))
        helper.save(folder / 'xml_audit.json', inventory_report)

        recipes = internal_recipes
        if analysis == 'GUMPLE':
            if csv_studies is None:
                recipes = gumple_recipes(native, internal_recipes, old_model, model)
            else:
                retain = [recipe for recipe in recipes if recipe['name'] in internal_names
                          and 'inject' not in csv_studies[recipe['name']]]
                localized = {recipe['name']: recipe for recipe in gumple_recipes(native, retain, old_model, model)}
                recipes = [localized.get(recipe['name'], recipe) for recipe in recipes]
        injectable = native.dial_table(model)
        fitted = {token for matches in injectable.values() for token, _ in matches}
        internal, blocked = native.checked_recipes(core, recipes, old_model, model, fitted)
        helper.save(folder / 'internal_injections.json', dict(ready=internal, blocked=blocked))
        invalid_custom = csv_studies is not None and any(name not in internal_names or csv_studies[name]
                                                        for name in blocked)
        if blocked and (analysis == 'GUSPIMPLE' or invalid_custom):
            raise RuntimeError('Could not map prior internal studies to ' + variant + ': ' + repr(blocked))
        if blocked:
            print('UNMAPPED INTERNAL STUDIES', variant, repr(blocked), flush=True)
        names, bindings, grids, missing = selected_weights(
            v8, audit, external, base_xml, build['commit'], folder / 'audit',
            args.allow_missing_external, analysis, profile_set, requested_weights)
        if requested_weights is not None:
            names = [name for name in requested_weights if name in bindings]
        studies = [study['name'] for study in internal] + names
        if csv_studies is not None:
            studies = [name for name in csv_studies if name in studies]
        if profile_set == 'test' and set(studies) != set(TEST_STUDIES):
            raise RuntimeError('The test requires nominal and a verified Asymmetric MEC weight in ' + variant)
        if study_names is None:
            study_names, external_names = studies, names
        if study_names != studies or external_names != names:
            raise RuntimeError('XMLs resolved different study sets; inspect the per-XML audit reports')

        nodes, added = external.external_dials(native, model, bindings, grids)
        variation = model.find('variation_list')
        if variation is None:
            raise RuntimeError('Missing variation_list in ' + str(xml))
        for node in nodes:
            variation.append(ET.fromstring(node))
        weighted = folder / 'external_weights.xml'
        weighted.write_text(core.dump_xml(model))
        rows = internal + [dict(name=name, xml=str(weighted),
                                seed=requested_weights[name] if requested_weights is not None else internal[0]['seed'],
                                inject={raw: 1 for raw in bindings[name]}, exclude=added) for name in names]
        if csv_studies is not None:
            by_name = {row['name']: row for row in rows}
            rows = [by_name[name] for name in studies]
        recipe = helper.read(recipe_path)
        recipe.update(work=str(folder / 'campaign'), binary=build['binary'], runtime=build['runtime'],
                      threads=v8.THREADS, analyses={analysis: dict(nominal_xml=str(base_xml))}, studies=rows)
        recipe['fc']['enabled'] = False
        recipe['scheduler'].update(queue='capacity', profile_walltime=profile_limit)
        new_recipe = folder / 'recipe.json'
        helper.save(new_recipe, recipe)
        campaign = Path(core.prepare(new_recipe))
        cfg, plan = core.checked(campaign)
        if (cfg['threads'] != v8.THREADS or set(row['study'] for row in plan['rows']) != set(studies)
                or len({row['cache_key'] for row in plan['rows']}) != 1 + bool(names)):
            raise RuntimeError('Prepared plan does not match the study, thread, or cache requirements')
        if analysis == 'GUMPLE' and any(row['analysis'] != analysis for row in plan['rows']):
            raise RuntimeError('Prepared plan must contain only GUMPLE rows')
        frozen.extend((original, base_xml, weighted, new_recipe, campaign / 'plan.json'))
        details[variant] = dict(xml=str(xml), sha256=helper.sha(original),
                                overlap_blocks=inventory_report['overlap_blocks'], missing=missing,
                                internal_blocked=blocked,
                                remapped_input_paths=remapped,
                                internal_dials=sorted({dial for s in internal for dial in s['inject']}))
        print('READY', variant, len(studies), 'studies;', 2*len(studies), 'profiles', flush=True)
        if missing:
            print('NO VERIFIED WEIGHT', variant, ', '.join(missing), flush=True)

    smoke = next(iter(external_names), None)
    if 'asym_mec' in external_names:
        smoke = 'asym_mec'
    stages = task_stages(study_names, smoke, args.max_nodes, fc_toys, merge_setup=args.merge_setup is not False)
    document = dict(version=PLAN_VERSION, commit=build['commit'], variants=variants, details=details,
                    analysis=analysis, studies=study_names, external=external_names,
                    profile_set=profile_set, fc_toys=fc_toys,
                    excluded_studies=EXCLUDED_STUDIES, smoke=smoke, stages=stages,
                    profile_queue=args.profile_queue,
                    walltimes=['01:00:00', args.process_walltime, profile_limit, args.fc_walltime],
                    profile_walltime_policy=PROFILE_WALLTIME_POLICY if dynamic else None,
                    hashes={str(p): helper.sha(p) for p in frozen})
    helper.save(out / 'comparison.json', document)
    (out / 'comparison.sha256').write_text(helper.sha(out / 'comparison.json') + '\n')
    if profile_set == 'full':
        pointer = GUMPLE_POINTER if analysis == 'GUMPLE' else POINTER
        pointer.write_text(str(out) + '\n')
    summary(document)


def summary(manifest):
    print('PROFIT', manifest['commit'])
    if manifest.get('version') != PLAN_VERSION:
        print('LEGACY PLAN; prepare a new directory for the parallel profiles and FC plan')
        return
    merged = manifest['stages'][1][0]['key'] == 'setup'
    titles = ('PILOT (SMOKE ONLY)', 'SETUP', 'PROFILES', 'FC') if merged else ('PILOT', 'INPUTS', 'PROFILES', 'FC')
    for title, tasks, walltime in zip(titles, manifest['stages'], manifest['walltimes']):
        if title == 'PROFILES' and manifest.get('profile_walltime_policy'):
            walltime = 'scaled from the nominal pilot fit'
        print(title, 'NODES PER JOB', [len(task['ranks']) for task in tasks],
              'WALLTIME PER JOB', walltime)
    print('PILOT nominal oscillated profile, including cache creation')
    print('PROFILES QUEUE', manifest['profile_queue'])
    print('STUDIES', manifest.get('profile_set', 'full'), len(manifest['studies']))
    if manifest.get('profile_set') == 'csv':
        print('STUDY CSV', STUDY_CSV_NAME, '(frozen in results directory)')
    print('FC', manifest.get('fc_toys', 1000), 'throws per mode, syst-only and stat+syst')
    if manifest.get('excluded_studies'):
        print('EXCLUDED STUDIES', ', '.join(manifest['excluded_studies']))


def submit(v8, out, variant, index, task, context, ledger, jobs, account):
    helper, manifest, campaign, core, cfg, _, _ = context
    key = variant + '_' + task['key']
    folder = out / variant
    log = folder / (task['key'] + '_' + str(time.time_ns()) + '.out')
    script = log.with_suffix('.pbs')
    nodes = str(len(task['ranks']))
    walltime = manifest['walltimes'][index]
    queue = manifest['profile_queue'] if index == 2 and nodes != '1' else 'capacity'
    omp_threads = 1 if index == 3 else v8.THREADS
    command = ['mpiexec', '-n', nodes, '--ppn', '1', '--cpu-bind', v8.CPU_BIND,
               cfg['python'], out / NAME, '_worker', '--out', out,
               '--variant', variant, '--task', task['key']]
    variant_index = manifest['variants'].index(variant) + 1
    script.write_text('\n'.join([
        '#!/bin/bash -l', '#PBS -N v11fd_' + str(variant_index), '#PBS -A ' + account,
        '#PBS -q ' + queue, '#PBS -l select=' + nodes, '#PBS -l place=scatter',
        '#PBS -l walltime=' + walltime, '#PBS -l filesystems=' + cfg['scheduler']['filesystems'],
        '#PBS -j oe', '#PBS -o ' + str(log), 'set -eo pipefail',
        'source ' + helper.shell([cfg['runtime']]), 'set -u',
        f'export OMP_NUM_THREADS={omp_threads} MKL_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MPIR_CVAR_ENABLE_GPU=0',
        helper.shell(command), '']))
    subprocess.check_call(['bash', '-n', str(script)])
    cfg = dict(cfg, scheduler=dict(cfg['scheduler'], account=account, queue=queue))
    record = core.qsub_one(campaign, cfg, ledger, jobs, key, script)
    record.update(log=str(log), walltime=walltime)
    helper.save(ledger, jobs)
    print('PBS LOG', log, flush=True)


def finished(core, record):
    return time.time() - record['time'] >= 120 and core.job_finished(record)


def fc_receipt(out, variant, mode):
    return out / variant / 'nominal_fc' / mode / 'SUCCESS.json'


def run_profile_rank(v8, helper, manifest, campaign, core, cfg, plan, rows, variant, key):
    task = next(task for stage in manifest['stages'] for task in stage if task['key'] == key)
    rank = int(os.environ.get('PALS_RANKID', '-1'))
    if not 0 <= rank < len(task['ranks']) or cfg['threads'] != v8.THREADS:
        raise RuntimeError('Expected a PBS rank with the requested 200-thread configuration')
    mode, name = task['ranks'][rank]
    row = rows[name]
    work = campaign / 'work'
    direct = dict(plan, mpi=[], shared_cache_root=str(work))
    if key in ('pilot', 'setup') or mode == 'process':
        core.ensure_cache(cfg, direct, row, work)
    if mode != 'process':
        if not v8.cache_ready(campaign, row):
            raise RuntimeError('Cache stage has not finished')
        original, execute = core.fit_command, core.execute
        core.fit_command = lambda *args, **kwargs: helper.profile_command(original, *args, **kwargs)
        overlap = bool(manifest['details'][variant]['overlap_blocks'])

        def verify_fit(command, dest):
            if 'profile' not in command or 'process' in command or command[command.index('-n')+1] != str(v8.THREADS):
                raise RuntimeError('Expected a cached profile using -n 200')
            log = execute(command, dest)
            if ('Fake-data overlap (' in log) != overlap or rebuilt_cache(log):
                raise RuntimeError('Profile overlap or cache usage differs from the prepared model: ' + str(dest))
            return log

        core.execute = verify_fit
        core.run_fit(cfg, direct, row, mode, work)
        if key == 'setup':
            core.run_fit(cfg, direct, row, 'noosc', work)
    print('COMPLETE', variant, mode, name, flush=True)


def rebuilt_cache(text):
    return any(marker in text for marker in ('Processing PROpeller and PROsysts from XML defined root files',
                                             'Processing all DetVar files into combined binary'))


def standalone_fc_summary(core, dest, stem, text, seed, threads, mode, toys, overlap):
    meta_path = dest / (stem + '_FC_meta.txt')
    meta = dict(line.split(': ', 1) for line in meta_path.read_text().splitlines() if ': ' in line)
    expected = dict(metric='neyman', nuniv=str(toys), nthread=str(threads), seed=str(seed),
                    throw_mode='stat+syst' if mode == 'stat_syst' else 'syst-only')
    overlap_active = meta.get('stat_overlap', '').strip().lower() not in ('', '0', 'off', 'none', 'no', 'false', 'disabled')
    if any(meta.get(key) != value for key, value in expected.items()) or (
            'stat_overlap' in meta and overlap_active != overlap):
        raise RuntimeError('FC provenance differs from the requested ensemble: ' + str(meta_path))
    root = dest / (stem + '_FC.root')
    csv_path = dest / (stem + '_FC.csv')
    core.nonempty(root, root=True)
    core.validate_fc_csv(csv_path, toys)
    clean = re.sub(r'\x1b\[[0-9;]*m', '', text)
    number = r'\s+([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)'
    matches = [re.findall(prefix + number, clean) for prefix in (
        rf'FC Corrected pval after throwing {toys} universes is',
        rf'90% Feldman-Cousins delta chi2 after throwing {toys} universes is',
        r'Delta chi bkg-min:',
    )]
    if not all(matches):
        raise RuntimeError('Missing FC summary values in ' + str(dest / 'run.log'))
    p_value, critical, observed = (float(values[-1]) for values in matches)
    if not 0 <= p_value <= 1 or not all(map(math.isfinite, (critical, observed))):
        raise RuntimeError('Invalid FC summary values in ' + str(dest / 'run.log'))
    products = (root, csv_path, meta_path, dest / 'run.log', dest / 'command.json')
    return dict(toys=toys, p_value=p_value, critical_delta_chi2_90=critical,
                observed_delta_chi2=observed, metadata=meta,
                files={str(path): core.sha(path) for path in products})


def worker(v8, out, variant, key):
    helper, manifest, campaign, core, cfg, plan, rows = v8.checked(out, variant)
    standalone = manifest.get('analysis') == 'GUMPLE'
    toys = manifest.get('fc_toys', 1000)
    fc_key = f'fc_{toys}'
    if not standalone and key not in ('pilot', 'setup', fc_key):
        return v8.worker(out, variant, key)
    if not os.environ.get('PBS_JOBID') or os.sched_getaffinity(0) != v8.CPU_MASK:
        raise RuntimeError('Expected an Aurora PBS rank with the verified CPU binding')
    if (standalone and key != fc_key) or key == 'setup':
        return run_profile_rank(v8, helper, manifest, campaign, core, cfg, plan, rows, variant, key)
    row = rows['nominal']
    work = campaign / 'work'
    direct = dict(plan, mpi=[], shared_cache_root=str(work))
    if key == 'pilot':
        core.ensure_cache(cfg, direct, row, work)
        v8.worker(out, variant, key)
        return

    rank = int(os.environ.get('PALS_RANKID', '-1'))
    if not 0 <= rank < len(FC_MODES) or cfg['threads'] != v8.THREADS:
        raise RuntimeError('Expected one 200-thread rank for each FC throw mode')
    if any(row.get(field) for field in ('inject', 'exclude', 'physics', 'data_xml', 'poisson')):
        raise RuntimeError('FC requires the unshifted nominal row')
    if not v8.cache_ready(campaign, row):
        raise RuntimeError('Verified nominal cache is missing')
    mode = FC_MODES[rank]
    receipt = fc_receipt(out, variant, mode)
    receipt.parent.mkdir(parents=True, exist_ok=True)
    fc = v8.load(out / FC_REFERENCE)
    fc.TOYS = toys
    with core.lock(receipt.parent / 'run.lock'):
        if receipt.exists():
            validate_fc_receipt(core, receipt, variant, mode, toys)
            return
        dest = receipt.parent / ('attempt_' + uuid.uuid4().hex)
        dest.mkdir()
        print('FC', variant, mode, dest, flush=True)
        cache = core.ensure_cache(cfg, direct, row, work)
        core.add_cache(cache, dest, row)
        text = core.execute(fc.command(core, cfg, plan, row, mode), dest)
        overlap = bool(manifest['details'][variant]['overlap_blocks'])
        if ('Fake-data overlap (Asimov)' in text) != overlap or rebuilt_cache(text):
            raise RuntimeError('FC overlap or cache usage differs from the prepared nominal model: ' + str(dest))
        stem = core.tag(row) + '_' + mode
        if not standalone and toys == 1000:
            result = fc.read_summary(core, dest, stem, text, row['seed'], cfg['threads'], mode)
        else:
            result = standalone_fc_summary(core, dest, stem, text, row['seed'], cfg['threads'],
                                           mode, toys, overlap)
        result.update(variant=variant, mode=mode, directory=str(dest),
                      wall_seconds=helper.read(dest / 'command.json')['wall_seconds'])
        helper.save(receipt, result)
        print('VERIFIED FC', variant, mode, 'p =', result['p_value'], flush=True)


def validate_fc_receipt(core, path, variant, mode, toys):
    result = core.validate_receipt(path)
    if (result['variant'], result['mode'], result['toys']) != (variant, mode, toys):
        raise RuntimeError('FC receipt does not match the planned ensemble: ' + str(path))
    return result


def stage_ready(v8, out, variant, task, native, context, external):
    toys = context[1].get('fc_toys', 1000)
    if task['key'] != f'fc_{toys}':
        if context[1].get('analysis') == 'GUMPLE':
            external = SimpleNamespace(check_fit=check_gumple_reweight_fit)
        if task['key'] == 'setup':
            task = dict(task, ranks=task['ranks'] + [('noosc', 'nominal')])
        return v8.ready(task, native, context, external)
    for mode in FC_MODES:
        path = fc_receipt(out, variant, mode)
        if not path.is_file():
            return False
        validate_fc_receipt(context[3], path, variant, mode, toys)
    return True


def check_gumple_reweight_fit(native, core, campaign, manifest, row, mode):
    result = native.profile_receipt(core, campaign, row, mode)
    directory = Path(result['directory'])
    log = re.sub(r'\x1b\[[0-9;]*m', '', (directory / 'run.log').read_text(errors='replace'))
    if any(not re.search(r'Injected syst: ' + re.escape(raw) + r' shifted by 1(?:\.0+)?\s*$', log, re.M)
           for raw in row['inject']):
        raise RuntimeError('Missing injected-weight diagnostics: ' + str(directory))
    if native.scanned_dials([result]) != set(manifest['scans'][mode]):
        raise RuntimeError('Fitted spline set differs from the GUMPLE nominal fit: ' + str(directory))
    return True


def launch(v8, out, args):
    helper, manifest = v8.checked(out)
    if manifest.get('version') != PLAN_VERSION:
        raise RuntimeError('Prepare a fresh directory with this launcher for the parallel and FC plan')
    native, external = v8.load(out / v8.NATIVE), v8.load(out / v8.EXTERNAL)
    ledger = out / 'jobs.json'
    lock = v8.load(out / 'engine/launcher.py').lock
    with lock(out / 'submit.lock'):
        jobs = helper.read(ledger) if ledger.exists() else {}
        for variant in manifest['variants']:
            context = list(v8.checked(out, variant))
            context[1] = dict(manifest, internal_dials=manifest['details'][variant]['internal_dials'])
            core = context[3]

            def ready(task):
                return stage_ready(v8, out, variant, task, native, context, external)

            def enqueue(index, task):
                if ready(task):
                    return
                key = variant + '_' + task['key']
                record = jobs.get(key)
                if record and record['id'] == 'SUBMITTING':
                    raise RuntimeError('Ambiguous PBS submission for ' + key)
                if record and finished(core, record):
                    if not args.retry_failed:
                        raise RuntimeError(key + ' finished without verified results: ' + record.get('log', ''))
                    jobs.setdefault('_history', []).append(dict(task=key, **jobs.pop(key)))
                if key not in jobs:
                    submit(v8, out, variant, index, task, context, ledger, jobs, args.account)

            def wait(task):
                key = variant + '_' + task['key']
                while not ready(task):
                    record = jobs[key]
                    if finished(core, record):
                        raise RuntimeError(key + ' finished without verified results: ' + record.get('log', ''))
                    time.sleep(context[4]['scheduler']['poll_seconds'])
                print('VERIFIED', key, flush=True)

            pilot, inputs, profiles, fc = manifest['stages']
            if args.smoke_only or inputs[0]['key'] != 'setup':
                enqueue(0, pilot[0])
                wait(pilot[0])
            if not args.smoke_only:
                enqueue(1, inputs[0])
                wait(inputs[0])
            if profiles:
                walltimes = list(manifest['walltimes'])
                walltimes[2] = profile_walltime(native, context, variant)
                context[1]['walltimes'] = walltimes
            if args.smoke_only:
                continue
            for task in profiles[:-1]:
                enqueue(2, task)
                wait(task)
            if profiles:
                enqueue(2, profiles[-1])
            print('ALL PROFILE JOBS ACCEPTED', variant, flush=True)
            enqueue(3, fc[0])
            if profiles:
                wait(profiles[-1])
            wait(fc[0])
    status(v8, out)


def status(v8, out):
    helper, manifest = v8.checked(out)
    native, audit = v8.load(out / v8.NATIVE), v8.load(out / v8.AUDIT)
    print('RESULTS', out)
    summary(manifest)
    ledger = out / 'jobs.json'
    if ledger.exists():
        for key, record in helper.read(ledger).items():
            if key != '_history':
                state = helper.job_state(record['id']) if record['id'] != 'SUBMITTING' else 'ambiguous'
                print('JOB', key, record['id'], state, record.get('log', ''),
                      'walltime=' + record['walltime'] if 'walltime' in record else '')
    records = []
    fc_records = []
    for variant in manifest['variants']:
        _, _, campaign, core, _, _, rows = v8.checked(out, variant)
        complete = 0
        for study, row in rows.items():
            noosc, osc = [native.profile_receipt(core, campaign, row, mode) for mode in v8.MODES]
            a, b = [float(fit['chi2']) if fit else None for fit in (noosc, osc)]
            records.append(dict(variant=variant, study=study, noosc_chi2=a, osc_chi2=b,
                                delta_chi2=a-b if a is not None and b is not None else None,
                                noosc_mcmc_frozen=(noosc or {}).get('mcmc_frozen_warning'),
                                osc_mcmc_frozen=(osc or {}).get('mcmc_frozen_warning')))
            complete += (a is not None) + (b is not None)
        print('FITS', variant, complete, 'of', len(rows)*2)
        details = manifest['details'][variant]
        if details['missing']:
            print('NO VERIFIED WEIGHT', variant, ', '.join(details['missing']))
        if details.get('internal_blocked'):
            print('UNMAPPED INTERNAL STUDIES', variant, ', '.join(details['internal_blocked']))
        for mode in FC_MODES:
            receipt = fc_receipt(out, variant, mode)
            if receipt.is_file():
                result = validate_fc_receipt(core, receipt, variant, mode, manifest.get('fc_toys', 1000))
                fc_records.append({key: result[key] for key in ('variant', 'mode', 'toys', 'p_value',
                                  'critical_delta_chi2_90', 'observed_delta_chi2', 'wall_seconds', 'directory')})
    audit.write_csv(out / 'fit_summary.csv', records)
    print('SUMMARY', out / 'fit_summary.csv')
    if fc_records:
        audit.write_csv(out / 'fc_summary.csv', fc_records)
        print('FC SUMMARY', out / 'fc_summary.csv')


def timings(prior):
    v8 = reference_module(prior)
    native = v8.load(prior / v8.NATIVE)
    for variant in v8.ROUNDS:
        helper, _, campaign, _, _, _, rows = v8.checked(prior, variant)
        for mode in v8.MODES:
            measured = []
            for row in rows.values():
                path = native.receipt_path(campaign, row, mode)
                if path.is_file():
                    seconds = helper.read(path).get('wall_seconds')
                    if isinstance(seconds, (int, float)) and seconds > 0:
                        measured.append(seconds / 60)
            if measured:
                print(f'V8 {variant} {mode} ({len(measured)}/{len(rows)} fits timed): '
                      f'minimum {min(measured):.1f}, median {median(measured):.1f}, '
                      f'maximum {max(measured):.1f} minutes')
            else:
                print(f'V8 {variant} {mode}: no recorded per-fit times')


def setup_timings(v8, out):
    helper, manifest = v8.checked(out)
    native = v8.load(out / v8.NATIVE)
    ledger = out / 'jobs.json'
    jobs = helper.read(ledger) if ledger.is_file() else {}
    qstat = shutil.which('qstat')
    for variant in manifest['variants']:
        print('VARIANT', variant, flush=True)
        for stage in ('pilot', 'inputs', 'setup'):
            job = jobs.get(variant + '_' + stage)
            if not job or job['id'] == 'SUBMITTING':
                continue
            used = None
            if qstat:
                result = subprocess.run([qstat, '-xf', job['id']], capture_output=True, text=True)
                used = re.search(r'^\s*resources_used\.walltime\s*=\s*(\S+)', result.stdout, re.M)
            print('PBS', stage, job['id'], used[1] if used else 'elapsed time unavailable', flush=True)

        _, _, campaign, core, _, _, rows = v8.checked(out, variant)
        nominal = rows['nominal']
        for row, label in ((nominal, 'Nominal cache'), (rows.get(manifest.get('smoke')), 'External-weight cache')):
            if row is None:
                continue
            path = campaign / 'work' / 'cache' / row['cache_key'] / 'READY.json'
            seconds = timed_seconds(helper, helper.read(path) if path.is_file() else None)
            print(label, f'{seconds / 60:.2f} min' if seconds is not None else 'timing unavailable')
        for mode in v8.MODES:
            seconds = timed_seconds(helper, native.profile_receipt(core, campaign, nominal, mode))
            print('Nominal', mode, 'profile', f'{seconds / 60:.2f} min' if seconds is not None else 'timing unavailable')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('inspect', 'timings', 'setup-timings', 'prepare', 'start', 'status', '_worker'))
    parser.add_argument('--xml-dir', type=Path, default=XML_DIR)
    parser.add_argument('--xml', type=Path, action='append', help='XML to run; repeat for multiple variants')
    parser.add_argument('--analysis', choices=('GUSPIMPLE', 'GUMPLE'), default='GUSPIMPLE',
                        help='GUMPLE selects standalone Dec2 by default')
    studies = parser.add_mutually_exclusive_group()
    studies.add_argument('--studies', choices=('test', 'full'),
                         help='Prepare nominal and Asymmetric MEC only (test) or the usual study catalogue (full, default)')
    studies.add_argument('--studies-csv', type=Path, metavar='PATH',
                         help='Use a CSV study list with optional inject, exclude, physics, poisson and seed overrides')
    parser.add_argument('--fc-toys', type=int, choices=FC_TOY_COUNTS,
                        help='Prepare 1,000 (default) or 10,000 nominal throws per mode')
    parser.add_argument('--out', type=Path)
    parser.add_argument('--reference', type=Path, help='Frozen v8 fake-data campaign')
    parser.add_argument('--build', type=Path, help='Alternate version-verified PROfit build')
    parser.add_argument('--account', help='Funded Aurora suballocation to use with start')
    parser.add_argument('--profile-queue', choices=('debug-scaling', 'capacity'), default='debug-scaling')
    parser.add_argument('--max-nodes', type=int, help='Optional cap on the size of a production profile batch')
    parser.add_argument('--process-walltime', default='01:00:00', help='Walltime for input staging or the merged setup job')
    setup = parser.add_mutually_exclusive_group()
    setup.add_argument('--merge-setup', dest='merge_setup', action='store_true',
                       help='Build both caches and run both nominal fits in one PBS job (default)')
    setup.add_argument('--split-setup', dest='merge_setup', action='store_false',
                       help='Run the nominal pilot and input staging as separate PBS jobs')
    parser.set_defaults(merge_setup=None)
    parser.add_argument('--profile-walltime', metavar='dynamic|HH:MM:SS',
                        help='Use a fixed profile walltime (default 00:20:00), or scale from the nominal fit with dynamic')
    parser.add_argument('--fc-walltime', help='Override the FC walltime estimated for this analysis and toy count')
    parser.add_argument('--fc-helper', type=Path, help='Alternate path to the v8 1,000-throw FC helper')
    parser.add_argument('--allow-missing-external', action='store_true')
    parser.add_argument('--smoke-only', action='store_true')
    parser.add_argument('--retry-failed', action='store_true')
    parser.add_argument('--variant', help=argparse.SUPPRESS)
    parser.add_argument('--task', help=argparse.SUPPRESS)
    args = parser.parse_args()
    os.umask(0o007)
    try:
        if args.action != 'prepare' and (args.merge_setup is not None or any(value is not None for value in (
                args.studies, args.studies_csv, args.fc_toys, args.profile_walltime, args.fc_walltime))):
            raise ValueError('Set the setup, study and walltime options during prepare.')
        if args.action == 'inspect':
            inventory(args.xml_dir)
        elif args.action == 'timings':
            timings(reference_path(args.reference))
        elif args.action == 'prepare':
            args.studies = args.studies or 'full'
            args.fc_toys = args.fc_toys or 1000
            args.fc_walltime = args.fc_walltime or (FC_WALLTIMES_10K[args.analysis] if args.fc_toys == 10000 else '00:30:00')
            if not args.xml and args.analysis == 'GUMPLE':
                args.xml = [GUMPLE_XML]
            if not args.xml:
                raise ValueError('Select each intended input explicitly with --xml')
            profile_limit = args.profile_walltime if args.profile_walltime not in (None, 'dynamic') else PROFILE_WALLTIME_DEFAULT
            for walltime in (args.process_walltime, profile_limit, args.fc_walltime):
                if duration_hours(walltime) < 1/12:
                    raise ValueError('Aurora batch walltime must be at least five minutes')
            limit = 256 if args.profile_queue == 'debug-scaling' else 16
            args.max_nodes = limit if args.max_nodes is None else args.max_nodes
            if not 1 <= args.max_nodes <= limit:
                raise ValueError('The selected profile queue allows at most ' + str(limit) + ' nodes per job')
            if args.profile_queue == 'debug-scaling' and duration_hours(profile_limit) > 1:
                raise ValueError('The debug-scaling profile queue allows up to one hour per job')
            stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
            default_parent = Path('/flare/neutrinoGPU/hmccrigh_shared/spimple_time_testing')
            prefix = 'gumple_dec2_fd_' if args.analysis == 'GUMPLE' else 'guspimple_v11_fd_'
            out = (args.out or default_parent / (prefix + stamp)).resolve()
            print('PREPARING', out, flush=True)
            prepare(args, out)
            print('RESULTS', out, flush=True)
        else:
            pointer = GUMPLE_POINTER if args.analysis == 'GUMPLE' else POINTER
            out = (args.out or Path(pointer.read_text().strip())).resolve(strict=True)
            v8 = reference_module(out)
            if args.action == 'start':
                if not args.account or not re.fullmatch(ACCOUNT_PATTERN, args.account):
                    raise ValueError('Pass a funded, approved Aurora suballocation with --account')
                launch(v8, out, args)
            elif args.action == 'status':
                status(v8, out)
            elif args.action == 'setup-timings':
                setup_timings(v8, out)
            else:
                worker(v8, out, args.variant, args.task)
        return 0
    except (ValueError, RuntimeError, OSError, KeyError, TypeError, csv.Error, ET.ParseError,
            subprocess.SubprocessError) as error:
        print('ERROR:', error, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
