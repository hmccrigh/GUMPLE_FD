#!/bin/bash
# Aurora GUMP/PROfit plots. Put beside gump.py or run from a results directory.
# Run --setup once if your Aurora Python lacks the plotting packages.
set -eu

plot_venv="${PLOT_VENV:-$HOME/.venvs/gump-plot}"
workbench=/flare/neutrinoGPU/hmccrigh/horn_workbench_python_modern/bin/python

has_packages() {
    command -v "$1" >/dev/null 2>&1 && "$1" -c '
import numpy, matplotlib, uproot
from matplotlib.axes import Axes
from uproot.behaviors.TGraphAsymmErrors import TGraphAsymmErrors
assert hasattr(Axes, "stairs")
assert hasattr(TGraphAsymmErrors, "errors")
' >/dev/null 2>&1 && {
        command -v pdfunite >/dev/null 2>&1 ||
            "$1" -c 'from pypdf import PdfWriter; assert hasattr(PdfWriter, "append")' >/dev/null 2>&1
    }
}

choose_python() {
    local candidate
    if [ -n "${PLOT_PYTHON:-}" ]; then
        if has_packages "$PLOT_PYTHON"; then
            plot_python="$PLOT_PYTHON"
            return 0
        fi
        return 1
    fi
    for candidate in "$plot_venv/bin/python" "$workbench" python3; do
        if has_packages "$candidate"; then
            plot_python="$candidate"
            return 0
        fi
    done
    return 1
}

load_frameworks() {
    local init_file status=0
    set +u
    if ! command -v module >/dev/null 2>&1; then
        for init_file in /etc/profile.d/lmod.sh /etc/profile.d/modules.sh; do
            if [ -r "$init_file" ]; then
                source "$init_file" >/dev/null 2>&1 || :
                if command -v module >/dev/null 2>&1; then
                    break
                fi
            fi
        done
    fi
    if command -v module >/dev/null 2>&1; then
        module load frameworks >/dev/null 2>&1 || status=$?
    else
        status=1
    fi
    set -u
    return "$status"
}

setup_plotting() {
    local candidate base=
    if choose_python && "$plot_python" -c 'import pypdf' >/dev/null 2>&1; then
        printf 'Plotting Python ready: %s\n' "$plot_python"
        return 0
    fi
    if [ -n "${PLOT_PYTHON:-}" ]; then
        printf '%s\n' 'PLOT_PYTHON does not have the plotting packages. Unset it to create the dedicated environment.' >&2
        return 1
    fi
    for candidate in python3 python3.12 python3.11 python3.10 "$workbench"; do
        if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c '
import sys, venv, ensurepip
assert sys.version_info >= (3, 10)
' >/dev/null 2>&1; then
            base="$candidate"
            break
        fi
    done
    if [ -z "$base" ]; then
        printf '%s\n' 'Need Python 3.10+ with venv and pip. Load Aurora frameworks, then run --setup again.' >&2
        return 1
    fi
    printf 'Setting up plotting Python in %s\n' "$plot_venv"
    if [ ! -x "$plot_venv/bin/python" ]; then
        "$base" -m venv "$plot_venv" || return
    fi
    "$plot_venv/bin/python" -m pip install --only-binary=:all: \
        numpy 'matplotlib>=3.4' 'uproot>=5.7,<6' 'pypdf>=4,<7' || return
    if ! has_packages "$plot_venv/bin/python"; then
        printf 'Plotting package import check failed in %s\n' "$plot_venv" >&2
        "$plot_venv/bin/python" -c 'import numpy, matplotlib, uproot' || :
        return 1
    fi
    printf 'Plotting Python ready: %s\n' "$plot_venv/bin/python"
}

case "${1:-}" in
    --setup)
        if ! choose_python; then
            load_frameworks || :
        fi
        setup_plotting
        exit 0
        ;;
    --help|-h)
        plot_python=python3
        ;;
    *)
        if ! choose_python; then
            load_frameworks || :
            if ! choose_python; then
                printf '%s\n' 'Need numpy, matplotlib, uproot, and either pdfunite or pypdf.' \
                    'Run bash ./plot_stuff.sh --setup once, or set PLOT_PYTHON to an existing plotting Python.' >&2
                exit 1
            fi
        fi
        ;;
esac
exec "$plot_python" - "$@" <<'GUMP_PLOTTER_PYTHON'
"""Summarize saved GUMP profiles with native PROfit spectrum pages.

One-time setup if needed: ./plot_stuff.sh --setup
From a campaign: ./plot_stuff.sh
V8 FD fits and nominal FC toys: ./plot_stuff.sh --v8 [--detector unlinked]
V11 FD plots and portable results: ./plot_stuff.sh --v11 --share
Standalone GUMPLE plots and portable results: ./plot_stuff.sh --campaign PATH --share
GumpleDec2 measurement studies: ./plot_stuff.sh --measurement [--campaign PATH]
GumpleDec2 flux studies and 10,000-toy p-values: ./plot_stuff.sh --flux [--campaign PATH]
GumpleDec2 theory and intramodel studies: ./plot_stuff.sh --theory or --intramodel
All Dec2 talk sections: ./plot_stuff.sh --all-subgroups [--campaign PATH]
Overall Dec2 summary with 10,000-toy p-values: ./plot_stuff.sh --overall [--campaign PATH]
From the launcher checkout: ./plot_stuff.sh [--campaign PATH]
Old detector comparison: ./plot_stuff.sh --old
Quick check: ./plot_stuff.sh --old --study nominal

Reports use completed profile receipts and saved ROOT products. The old
comparison pairs the original linked campaign with the successful unlinked
relaunch. Pull conventions follow analyze_9_8_profiles.py and all_studies_plots.
"""
import argparse
from collections import Counter
import csv
from datetime import datetime, timezone
import hashlib
from io import BytesIO
from itertools import product
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import xml.etree.ElementTree as ET
import zipfile


MODES = ('noosc', 'osc')
MODE_TITLES = {'noosc': 'no osc', 'osc': 'osc'}
DETECTOR_VARIANTS = ('linked', 'unlinked')
DETECTOR_TITLES = {'Detector linked': 'Detector coupled', 'Detector unlinked': 'Detector decoupled'}
FC_MODES = {'syst_only': ('Syst only', 'syst-only', 'p_syst', '#126782'),
            'stat_syst': ('Stat + syst', 'stat+syst', 'p_stat_syst', '#a34519')}
FC_PLOT_MAX = 15.
FC_ANNOTATIONS_PER_PAGE = 6
FC_FLAG_THRESHOLDS = {'p_syst': .75, 'p_stat_syst': .5}
FC_FLAG_LABEL = 'Δχ² > 1, p syst < 0.75, or p stat+syst < 0.5'
FC_PLOT_NOTE = 'Toy plots end at Δχ² = 15. P-values use the full toy bank.'
FC_NOTE = ('Each line marks the study’s observed Δχ². The p-value is the fraction of nominal toys '
           'with Δχ² ≥ that value. A zero count is shown as <1/N, the resolution of the toy bank. '
           + FC_PLOT_NOTE)
FLUX_LABELS = {
    'flux_hadprod_sw_piplus_u387': 'Hadron production π⁺, universe 387',
    'flux_horn_171p5kA': 'Horn current 171.5 kA',
    'flux_horn_nightmare': 'Horn nightmare',
}
FLUX_SHORT_LABELS = ('Hadron prod. π⁺', 'Horn 171.5 kA', 'Horn nightmare')
THEORY_LABELS = {
    'asym_mec': 'Asymmetric MEC',
    'ccqe_xsec_corr': 'CCQE cross-section correction',
    'qe_zexp_mva_to_lqcd': 'QE axial form factor (lattice QCD)',
}
LOW_Q2_LABELS = {
    'lowq2_pi_prefsi': 'Low-Q² pion enhancement (pre-FSI)',
    'lowq2_pi_postfsi': 'Low-Q² pion enhancement (post-FSI)',
}
INTRAMODEL_LABELS = {
    'qe_minus': 'QE interference −1σ',
    'qe_plus': 'QE interference +1σ',
    'sf_minus': 'Spectral function −1σ',
    'sf_plus': 'Spectral function +1σ',
    'bind_plus': 'Binding energy +1σ',
}
DEC2_SUBGROUPS = ('theory', 'measurement', 'intramodel', 'flux')
DEC2_CONTROL_LABELS = {
    'nominal': 'Nominal',
    'osc_injected': 'Injected oscillation',
    'poisson': 'Poisson throw',
}
PION_AXES = (('cpi', 'CPI'), ('ha2025', 'hA2025'), ('reint', 'Reinteraction'))
PION_SIGNS = {'plus': '+', 'minus': '−'}
PION_LABELS = {
    axis + '_' + sign: label + ' ' + PION_SIGNS[sign]
    for axis, label in PION_AXES for sign in PION_SIGNS
}
for _signs in product(PION_SIGNS, repeat=len(PION_AXES)):
    _study = '_'.join(axis + '_' + sign for (axis, _), sign in zip(PION_AXES, _signs))
    PION_LABELS[_study] = ' / '.join(label + ' ' + PION_SIGNS[sign]
                                    for (_, label), sign in zip(PION_AXES, _signs))
MEASUREMENT_COMBINED = 'ub_1p_2p_ccpi'
MEASUREMENT_COMPONENTS = ('ub1p_noWsplit', 'ub2p', 'ub_ccpi')
MEASUREMENT_LABELS = {
    'ub1p_noWsplit': 'MicroBooNE 1p inclusive',
    'ub2p': 'MicroBooNE 2p inclusive',
    'ub_ccpi': 'MicroBooNE CCπ inclusive',
    MEASUREMENT_COMBINED: 'MicroBooNE 1p + 2p + CCπ',
    'minerva_3dqelike': 'MINERvA 3D QE-like',
    't2k_nc1pi': 'T2K NC1π inclusive',
}
for _prefix, _label in (('ub1p', 'MicroBooNE 1p'), ('ub2p', 'MicroBooNE 2p'),
                         ('ub_ccpi', 'MicroBooNE CCπ'), ('t2k_nc1pi', 'T2K NC1π')):
    for _suffix, _region in (('loW', 'low W'), ('midW', 'mid W'), ('hiW', 'high W')):
        MEASUREMENT_LABELS[_prefix + '_' + _suffix] = _label + ' · ' + _region
MEASUREMENT_ORDER = tuple(
    [name for group in ('ub1p', 'ub2p', 'ub_ccpi')
     for name in MEASUREMENT_LABELS if name == group or name.startswith(group + '_')]
    + [MEASUREMENT_COMBINED, 'minerva_3dqelike']
    + [name for name in MEASUREMENT_LABELS if name.startswith('t2k_nc1pi')])
COLORS = {'noosc': '#126782', 'osc': '#c45124'}
NAVY = '#182f43'
MUTED = '#506477'
PROJECT = Path('/flare/neutrinoGPU')
SHARED = PROJECT / 'hmccrigh_shared'
OLD_RELAUNCH = SHARED / 'guspimple_detector_links_relaunch_20261116_170546_991364'
KNOWN_PHYSICS = {'dmsq', 'sinsq2thmm', 'sinsq2thmue', 'sinsq2thee',
                 'sinsq2thme', 'sinsq2thmumu', 'xi', 'ue4', 'um4', 'ut4'}
PROFILE_LINE = re.compile(
    r'\[PROfile1sig\]\s+type=(phys|syst)\s+param=(.*?)\s+BF=(\S+)\s+lo=(\S+)\s+hi=(\S+)')
NUMBER = r'([-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?)'
FIT_LINE = re.compile(r'Global Best Fit chi\^2:\s*' + NUMBER)
ACCEPTANCE_LINE = re.compile(r'MCMC acceptance is\s*' + NUMBER)
ENERGY = re.compile(r'reconstruct(?:ed|ion).*energ|reco[ _-]*e\b|e[ _-]*reco\b|e_\{reco\}', re.I)
CHANNEL_LABELS = {
    'numu1p': 'GUMPLE 1p', 'numuMP': 'GUMPLE multiproton',
    'ccqelike': 'SPINE QE-like', 'nproton': 'SPINE n-proton',
}


def sha(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def read_json(path):
    return json.loads(path.read_text())


def read_manifest(path):
    companion = path.with_suffix('.sha256')
    if companion.is_file() and sha(path) != companion.read_text().strip():
        raise ValueError('Manifest checksum changed: ' + str(path))
    return read_json(path)


def looks_like_run(path):
    return is_v8_run(path) or bool(v11_variants(path)) or any((path / name).is_file() for name in
               ('plan.json', 'relaunch.json', 'campaign/plan.json', 'unlinked_campaign/plan.json', 'profiles.json'))


def is_v8_run(path):
    return (path / 'comparison.json').is_file() and all(
        (path / variant / 'campaign/plan.json').is_file() for variant in DETECTOR_VARIANTS)


def v11_variants(path):
    manifest = path / 'comparison.json'
    if not manifest.is_file() or not (path / 'run_guspimple_v11_fd.py').is_file():
        return ()
    record = read_manifest(manifest)
    variants = record.get('variants', [])
    if (not variants or not all(isinstance(label, str) and re.fullmatch(r'[A-Za-z0-9_-]+', label)
                                for label in variants) or len(set(variants)) != len(variants)):
        raise ValueError('Invalid v11 variants in ' + str(manifest))
    if not all((path / label / 'campaign/plan.json').is_file() for label in variants):
        raise ValueError('V11 manifest references a missing campaign: ' + str(manifest))
    return tuple(variants)


def latest_run(cwd):
    for place in (cwd,) + tuple(cwd.parents):
        if looks_like_run(place):
            return place
    candidates = set()
    roots = {cwd, SHARED, SHARED / 'spimple_time_testing', PROJECT / 'hmccrigh'}
    for root in roots:
        if not root.is_dir():
            continue
        # Named Aurora runs plus ordinary campaign subdirectories beside gump.py.
        paths = root.iterdir() if root == cwd else (
            p for pattern in ('guspimple*', 'gump*', 'v7_nominal_profiles*', 'v6flip_nominal*')
            for p in root.glob(pattern))
        candidates.update(p.resolve() for p in paths if p.is_dir() and looks_like_run(p))
    for filename in ('latest_gumple_dec2_fd.txt', 'latest_guspimple_v11_fd.txt', 'latest_guspimple_v8_fd.txt',
                     'latest_guspimple_v7_profiles.txt', 'latest_guspimple_v6_profiles.txt',
                     'latest_ready_setup.txt', 'latest_guspimple_detlinks_relaunch.txt',
                     'guspimple_campaign_setup/latest_ready_setup.txt'):
        pointer = Path.home() / filename
        if pointer.is_file():
            target = Path(pointer.read_text().strip()).expanduser().resolve()
            if looks_like_run(target):
                candidates.add(target)
    if not candidates:
        raise ValueError('No campaign found. Run inside its results folder or pass --campaign PATH.')
    def last_result(path):
        dates = []
        children = [path, path / 'campaign', path / 'unlinked_campaign']
        if is_v8_run(path):
            children.extend(path / variant / 'campaign' for variant in DETECTOR_VARIANTS)
        children.extend(path / variant / 'campaign' for variant in v11_variants(path))
        if (path / 'profiles.json').is_file():
            try:
                children.append(Path(read_manifest(path / 'profiles.json')['campaign']))
            except (OSError, ValueError, KeyError):
                pass
        for child in children:
            dates.extend(p.stat().st_mtime_ns for mode in MODES for p in
                         (child / 'work/results').glob('*/' + mode + '/SUCCESS.json'))
        return max(dates, default=0)
    newest = sorted((last_result(p), str(p), p) for p in candidates)[-1]
    if not newest[0]:
        raise ValueError('No completed profile receipts among detected campaigns. Pass --campaign PATH.')
    return newest[2]


def select_v8_run(path):
    for candidate in (path, path.parent, path.parent.parent):
        if is_v8_run(candidate):
            if candidate == path:
                return candidate, None
            variant = path.relative_to(candidate).parts[0]
            if variant in DETECTOR_VARIANTS:
                return candidate, variant
    return None, None


def select_v11_run(path):
    for candidate in (path, path.parent, path.parent.parent):
        variants = v11_variants(candidate)
        if variants:
            if candidate == path:
                return candidate, variants
            variant = path.relative_to(candidate).parts[0]
            if variant in variants:
                return candidate, (variant,)
    return None, ()


def load_sources(run, filters):
    relaunch = run / 'relaunch.json'
    if relaunch.is_file():
        manifest = read_manifest(relaunch)
        linked = Path(manifest['linked_campaign']).resolve()
        linked_rows = {row['key']: row for row in read_manifest(linked / 'plan.json')['rows']}
        selected = []
        for row in manifest['rows']:
            earlier = linked_rows[row['key']]
            for field in ('study', 'analysis', 'seed', 'inject', 'physics', 'exclude', 'poisson',
                          'data_xml'):
                if row.get(field) != earlier.get(field):
                    raise ValueError('Linked/unlinked study definitions differ: ' + row['key'])
            selected.append(earlier)
        specs = [('Detector linked', linked, selected),
                 ('Detector unlinked', run, manifest['rows'])]
    else:
        root = next((p for p in (run, run / 'campaign', run / 'unlinked_campaign')
                     if (p / 'plan.json').is_file()), None)
        if root is None:
            # The v6 profile helper stores receipts in its source trial campaign.
            if (run / 'profiles.json').is_file():
                root = Path(read_manifest(run / 'profiles.json')['campaign'])
            else:
                raise ValueError('Campaign plan not found under ' + str(run))
        specs = [('Campaign', root, read_manifest(root / 'plan.json')['rows'])]
    result = []
    for label, root, rows in specs:
        chosen = [row for row in rows if not filters or
                  row['study'] in filters or row['key'] in filters]
        if any(not re.fullmatch(r'[A-Za-z0-9_.-]+', row['key']) or row['key'] in ('.', '..')
               for row in chosen):
            raise ValueError('Invalid campaign study key')
        if len({row['key'] for row in chosen}) != len(chosen):
            raise ValueError('Duplicate study keys in ' + str(root))
        result.append((label, root, chosen))
    known = {value for _, _, rows in result for row in rows for value in (row['key'], row['study'])}
    if set(filters) - known:
        raise ValueError('Study not in this report: ' + ', '.join(sorted(set(filters) - known)))
    if not known:
        raise ValueError('Selected manifest has no studies')
    return result


def pull_category(name, tag='', detector_variation=False):
    name = re.sub(r'^(?:(?:gumple|spine|shared)[_:-]+)+', '', name.lower())
    if re.search(r'\bflux\b', tag) or re.match(
            r'flux|horn|toroidcalibration|protonmiss|kplus|kminus|kzero|piplus|piminus|'
            r'expskin|nucleon|piontot|pionqe|pionine|hadprod|beam', name):
        return 'Beam flux'
    if re.search(r'pot|normalization|background', tag) or re.search(r'(^pot\b|^pot_|dirt|cosmic|corsika|offbeam)', name):
        return 'Normalization / backgrounds'
    if re.search(r'\b(?:fsi|g4)\b', tag) or re.search(
            r'frg4|frincl|frkin|mfp|abs_pi|cex_pi|inel_pi|piprod_pi|reint|hadr.*fsi', name):
        return 'FSI / hadron transport'
    if re.search(r'\b(qe|mec|nuclear.model)\b', tag) or re.search(
            r'ccqe|qeintf|qeinterference|crpa|hartree|spectral|mec|zexp|lfg|^sf[_\s]|^bind', name):
        return 'QE / MEC / nuclear model'
    if detector_variation or re.search(r'\bdet(?:ector)?\b', tag) or re.match(
            r'sce|gain|trigger|wiremod|^wm[-_]|mattmod|dent|smear|biasededx|biasdedx|'
            r'chargescale|[ew]cathode|^z0[_ ]|^alpha[_ ]|^beta[_ ]|^r[_ ]', name):
        return 'Detector response'
    if re.search(r'cross.section|otherxsec|\bres\b', tag) or re.search(
            r'geniereweight|xsec|ccres|ncres|nonres|coh|ncel|theta.?delta|rdec', name):
        return 'Other interaction model'
    if re.search(r'\bstat\b|mc.?stats?', tag) or re.search(r'^mc.?stat', name):
        return 'MC statistics'
    return 'Unclassified'


def xml_details(path):
    result = {'channels': {}, 'labels': {}, 'limits': {}, 'categories': {}}
    if not path or not Path(path).is_file():
        return result
    raw = re.sub(r'<!--.*?-->|<\?xml[^>]*\?>', '', Path(path).read_text(), flags=re.S)
    raw = re.sub(r'&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[\da-fA-F]+;)', '&amp;', raw)
    raw = re.sub(r"""([A-Za-z_:][\w:.-]*\s*=\s*)(["'])(.*?)\2""",
                 lambda m: m[1] + m[2] + m[3].replace('<', '&lt;') + m[2], raw, flags=re.S)
    tree = ET.fromstring('<fragment>' + raw + '</fragment>')
    classifications = {}
    for node in tree.iter():
        if node.tag not in ('allowlist', 'systematic', 'variation', 'HistVarSection'):
            continue
        name = (node.text or '').strip() if node.tag in ('allowlist', 'systematic') else ''
        name = name or node.get('name', '')
        if not name:
            continue
        category = pull_category(name, node.get('tag', '').lower(),
                                 detector_variation=node.tag in ('variation', 'HistVarSection'))
        if category != 'Unclassified':
            for alias in {name, name.replace(':', '_', 1), node.get('plotname')} - {None, ''}:
                classifications.setdefault(alias, set()).add(category)
    result['categories'] = {name: next(iter(groups)) for name, groups in classifications.items() if len(groups) == 1}
    modes = [n.get('name') for n in tree.iter('mode') if n.get('name')]
    detectors = [n.get('name') for n in tree.iter('detector') if n.get('name')]
    for node in tree.iter('channel'):
        name = node.get('name')
        if not name:
            continue
        bins = next((child for child in node if child.tag in ('bins', 'bins2D')), None)
        unit = node.get('unit', '')
        bin_unit = bins.get('unit', '').split(';')[0] if bins is not None else ''
        if not ENERGY.search(unit + ' ' + bin_unit):
            continue
        edges = None
        if bins is not None:
            raw_edges = bins.get('edgesx') if bins.tag == 'bins2D' else bins.get('edges')
            if raw_edges:
                edges = [float(v) for v in re.split(r'[\s,]+', raw_edges.strip())]
            elif bins.tag == 'bins' and all(bins.get(k) for k in ('min', 'max', 'nbins')):
                edges = np.linspace(float(bins.get('min')), float(bins.get('max')),
                                    int(bins.get('nbins')) + 1)
        for mode in modes:
            for detector in detectors:
                key = '{}_{}_{}'.format(mode, detector, name)
                result['channels'][key] = (detector, CHANNEL_LABELS.get(name, name), unit, edges)
    for node in tree.iter():
        name = node.get('name')
        if name and node.get('plotname'):
            result['labels'][name] = node.get('plotname')
        if name and node.get('restrict'):
            try:
                low, high = [float(x) for x in node.get('restrict').split(',')]
            except ValueError:
                continue
            if np.isfinite([low, high]).all() and low <= high:
                result['limits'][name] = low, high
    return result


def scan_identities(lines, scan_path, count):
    matches = []
    for line in lines:
        match = PROFILE_LINE.search(line)
        if match:
            matches.append(match.groups())
    if len(matches) == count and len({m[1] for m in matches}) == count:
        return [(m[0], m[1]) for m in matches], 'verified run log'
    # Some older builds write the ordered raw IDs only in the scan-point table.
    if scan_path is not None and scan_path.is_file():
        indices = {}
        valid = True
        with scan_path.open(errors='replace') as stream:
            for line in stream:
                if line.startswith('#') or not line.strip():
                    continue
                parts = line.split()
                if len(parts) < 5 or not parts[0].isdigit() or parts[1] not in ('model', 'spline'):
                    valid = False
                    break
                idx = int(parts[0])
                row = ('phys' if parts[1] == 'model' else 'syst', ' '.join(parts[2:-3]))
                if idx in indices and indices[idx] != row:
                    valid = False
                    break
                indices[idx] = row
        if valid and set(indices) == set(range(count)) and len(set(indices.values())) == count:
            return [indices[i] for i in range(count)], 'native scan-point indices'
    return None, None


def graph_values(graph):
    x, center = (np.asarray(a, dtype=float) for a in graph.values())
    low = np.asarray(graph.errors('low')[1], dtype=float)
    high = np.asarray(graph.errors('high')[1], dtype=float)
    if not (len(x) == len(center) == len(low) == len(high)):
        raise ValueError('Unequal asymmetric graph array lengths')
    return x, center, center - np.abs(low), center + np.abs(high)


def read_pulls(root, keys, lines, scan_path, details, token, notices):
    hist = root['global_fit_result']
    centers = np.asarray(hist.values(flow=False), dtype=float)
    raw_labels = hist.axes[0].labels(flow=False)
    labels = [] if raw_labels is None else list(raw_labels)
    if not labels or len(labels) != len(centers):
        raise ValueError('Missing/unaligned global-fit parameter labels')
    try:
        x, grid, lower, upper = graph_values(root['one_sigma_errs'])
        if not np.allclose(x, np.arange(len(x)) + .5, rtol=0, atol=1e-4):
            raise ValueError('Unexpected parameter index coordinates in one_sigma_errs')
    except (AttributeError, KeyError, ValueError, TypeError) as error:
        notices.append('Profile intervals unavailable: ' + str(error))
        grid = lower = upper = None

    # The noosc ROOT fit can retain the fixed physics slots even when the
    # one-sigma graph and scan log start at the first nuisance.
    physics_prefix = 0
    for label in labels:
        if str(label).lower() not in KNOWN_PHYSICS:
            break
        physics_prefix += 1
    count = len(grid) if grid is not None else len(centers)
    identities, origin = scan_identities(lines, scan_path, count)
    offset = len(centers) - count
    if offset not in (0, physics_prefix) or offset < 0:
        notices.append('Profile interval count differs from fit vector; keeping centers only')
        grid = lower = upper = None
        identities, origin = None, None
        offset = 0

    chain_names = [key for key in keys if key.endswith('_mcmc_chain')]
    chain = []
    if len(chain_names) == 1:
        chain = list(root[chain_names[0]].keys(recursive=False))
        if len(chain) != len(centers) or len(set(chain)) != len(chain):
            chain = []
    if identities and origin == 'native scan-point indices':
        # The points table may not be included in the launcher's checksum map.
        # Check names against the frozen XML, raw bin labels or ordered tree.
        for i, (_, name) in enumerate(identities, start=offset):
            if (name != labels[i] and details['labels'].get(name) != labels[i] and
                    (not chain or chain[i] != name.replace(':', '_', 1))):
                identities, origin = None, None
                break
    if identities:
        labels_align = all(
            name == labels[i] or name not in details['labels'] or details['labels'][name] == labels[i]
            for i, (_, name) in enumerate(identities, start=offset)
        )
        if not labels_align:
            notices.append('Scan names disagree with the XML display labels; using fit metadata')
            identities, origin = None, None

    graph_ids = [key[:-8] for key in keys if key.endswith('_profile')]
    labels_count = Counter(labels)
    scope = token.split('|')[0]
    rows = []
    skipped = 0
    for index, (label, center) in enumerate(zip(labels, centers)):
        slot = index - offset
        identity = identities[slot] if identities and 0 <= slot < len(identities) else None
        if index < physics_prefix or (identity and identity[0] == 'phys'):
            continue
        if not np.isfinite(center):
            skipped += 1
            continue
        if identity:
            name, id_source = identity[1], origin
        elif chain:
            exact = [name for name in graph_ids if name.replace(':', '_', 1) == chain[index]]
            if len(exact) == 1:
                name, id_source = exact[0], 'ROOT chain branches and scan keys'
            else:
                name, id_source = chain[index], 'ROOT chain branch'
        else:
            from_xml = [raw for raw, display in details['labels'].items() if display == label]
            if len(from_xml) == 1 and labels_count[label] == 1:
                name, id_source = from_xml[0], 'unique frozen XML display label'
            elif labels_count[label] == 1:
                name, id_source = '@label:' + scope + ':' + label, 'display label in this treatment'
            else:
                name = '@unresolved:' + token + ':' + str(index)
                id_source = 'ambiguous display label; kept separate'
        low = high = grid_center = None
        if grid is not None and 0 <= slot < len(grid):
            three = (grid[slot], lower[slot], upper[slot])
            if np.isfinite(three).all():
                grid_center, low, high = map(float, three)
        outside = low is not None and (center < low - 1e-6 or center > high + 1e-6)
        restrictions = details['limits'].get(name)
        category = details['categories'].get(name)
        if not category:
            category = details['categories'].get(label) or pull_category(name if not name.startswith('@') else label)
        rows.append(dict(parameter=name, label=str(label), index=index, pull=float(center),
                         category=category,
                         grid_minimum=grid_center, interval_low=low, interval_high=high,
                         outside_interval=bool(outside), identity_source=id_source,
                         restrict_low=restrictions[0] if restrictions else None,
                         restrict_high=restrictions[1] if restrictions else None))
    duplicate = [name for name, n in Counter(row['parameter'] for row in rows).items() if n > 1]
    if duplicate:
        raise ValueError('Duplicate nuisance identities: ' + ', '.join(duplicate))
    if skipped:
        notices.append('{} nonfinite fit centers omitted'.format(skipped))
    if any(row['parameter'].startswith('@') for row in rows):
        notices.append('Some raw nuisance IDs could not be resolved. See identity_source in pulls.csv.')
    return rows


def hist_values(root, key):
    hist = root[key]
    vals, edges = hist.to_numpy(flow=False)
    if not (np.isfinite(vals).all() and np.isfinite(edges).all() and np.all(np.diff(edges) > 0)):
        raise ValueError('Nonfinite/invalid histogram ' + key)
    return hist, vals, edges


def read_band(root, key, edges, values, notices):
    if key not in root:
        return None
    try:
        x, center, low, high = graph_values(root[key])
        if (len(x) != len(values) or not np.isfinite([low, high]).all() or
                not np.allclose(x, (edges[1:] + edges[:-1]) / 2, rtol=1e-6, atol=1e-8) or
                not np.allclose(center, values, rtol=1e-5, atol=1e-6)):
            raise ValueError('band center/binning differs from the histogram')
        return low, high
    except (AttributeError, ValueError, TypeError, KeyError) as error:
        notices.append('{} skipped: {}'.format(key, error))
        return None


def read_spectra(root, keys, details, frozen, notices):
    results = {}
    for key in keys:
        if not key.endswith('_cv1d'):
            continue
        prefix = key[:-5]
        # These are the native unsuffixed projections, including the correctly
        # projected covariance band for a 2D fitted observable.
        try:
            cv_hist, cv, edges = hist_values(root, key)
            x_title = cv_hist.member('fXaxis').member('fTitle')
            expected = details['channels'].get(prefix)
            if expected:
                detector, channel, unit, expected_edges = expected
                if expected_edges is not None and (
                        len(expected_edges) != len(edges) or
                        not np.allclose(edges, expected_edges, rtol=1e-6, atol=1e-8)):
                    raise ValueError('saved projection does not use the XML energy-bin edges')
                if not ENERGY.search(x_title):
                    x_title = unit if ENERGY.search(unit) else 'Reconstructed energy'
            elif ENERGY.search(x_title):
                pieces = prefix.split('_', 2)
                detector = pieces[1] if len(pieces) == 3 else 'Channels'
                channel = pieces[-1]
            else:
                continue
            data_hist, data, data_edges = hist_values(root, prefix + '_data')
            _, fit, fit_edges = hist_values(root, prefix + '_bestfit')
            if not (np.array_equal(data_edges, edges) and np.array_equal(fit_edges, edges)):
                raise ValueError('CV, data and fitted histograms have different bin edges')
            errors = np.asarray(data_hist.errors(flow=False), dtype=float)
            pre = read_band(root, prefix + '_preerrband', edges, cv, notices)
            post = None if frozen else read_band(root, prefix + '_posterrband', edges, fit, notices)
            y_title = cv_hist.member('fYaxis').member('fTitle') or 'Native bin content'
            results[prefix] = dict(detector=detector, channel=channel, x_title=x_title,
                                   y_title=y_title, edges=edges, cv=cv, data=data,
                                   data_error=errors, fit=fit, pre_band=pre, post_band=post)
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            notices.append('Spectrum {} unavailable: {}'.format(prefix, error))
    missing = set(details['channels']) - set(results)
    if missing:
        notices.append('Missing expected energy spectra: ' + ', '.join(sorted(missing)))
    if not results:
        notices.append('No usable reconstructed-energy spectra in this ROOT file')
    return results


def result_record(root, row, mode, details):
    folder = root / 'work/results' / row['key'] / mode
    receipt = folder / 'SUCCESS.json'
    result = dict(state='pending', chi2=None, frozen=False, changed_min=False,
                  receipt=str(receipt), receipt_sha256=None, root=None, root_sha256=None,
                  native_hists_pdf=None, native_hists_sha256=None,
                  warnings=[], pulls=[], spectra={})
    if not receipt.is_file():
        failed = folder / 'FAILED.json'
        if failed.is_file():
            result['state'] = 'failed'
            result['warnings'].append('Profile failure recorded in ' + str(failed))
        return result
    try:
        rec = read_json(receipt)
        if rec.get('toys') is not None:
            raise ValueError('Receipt is for FC toys')
        chi2 = float(rec['chi2'])
        if not math.isfinite(chi2):
            raise ValueError('Nonfinite chi2 in receipt')
        dest = Path(rec['directory']).resolve()
        files = {Path(p).resolve(): digest for p, digest in rec['files'].items()}
        roots = [p for p in files if p.parent == dest and p.name.endswith('_PROfile.root')]
        log = dest / 'run.log'
        if len(roots) != 1 or log not in files:
            raise ValueError('Receipt does not identify exactly one profile ROOT file and log')
        root_file = roots[0]
        for path in (root_file, log):
            if sha(path) != files[path]:
                raise ValueError('Output checksum mismatch: ' + str(path))
        lines = log.read_text(errors='replace').splitlines()
        parsed = [float(m[1]) for line in lines for m in FIT_LINE.finditer(line)]
        if parsed and not math.isclose(parsed[-1], chi2, rel_tol=2e-5, abs_tol=1e-8):
            raise ValueError('Receipt chi2 disagrees with the final log value')
        frozen = bool(rec.get('mcmc_frozen_warning')) or any(
            'chain is frozen' in line.lower() for line in lines)
        acceptances = [float(m[1]) for line in lines for m in ACCEPTANCE_LINE.finditer(line)]
        frozen = frozen or any(value == 0 for value in acceptances)
        changed_min = any('PROfile found a lower global minimum' in line or
                          "adopting it as the global best fit" in line for line in lines)
        result.update(state='complete', chi2=chi2, frozen=frozen, changed_min=changed_min,
                      receipt_sha256=sha(receipt), root=str(root_file), root_sha256=files[root_file])
    except (OSError, KeyError, TypeError, ValueError) as error:
        result['state'] = 'invalid'
        result['warnings'].append(str(error))
        return result

    native_hists = root_file.with_name(root_file.stem + '_hists.pdf')
    try:
        with native_hists.open('rb') as stream:
            if stream.read(5) != b'%PDF-':
                raise ValueError('invalid PDF header')
        digest = sha(native_hists)
        registered = files.get(native_hists.resolve())
        if registered is not None and registered != digest:
            raise ValueError('output checksum mismatch')
        result.update(native_hists_pdf=str(native_hists), native_hists_sha256=digest)
    except (OSError, ValueError) as error:
        result['warnings'].append('Native PROfit spectra unavailable for {} ({})'.format(native_hists.name, error))
    if frozen:
        result['warnings'].append('Zero-acceptance or frozen MCMC reported. Check the native postfit band before interpreting it.')
    if changed_min:
        result['warnings'].append('Scan adopted a lower minimum. Saved spectra use the earlier fit.')
    points = root_file.with_name(root_file.stem + '_points.txt')
    try:
        with uproot.open(root_file) as handle:
            keys = handle.keys(cycle=False, recursive=False)
            try:
                result['pulls'] = read_pulls(handle, keys, lines, points, details,
                                             str(root) + '|' + row['key'] + '|' + mode,
                                             result['warnings'])
            except (AttributeError, KeyError, TypeError, ValueError) as error:
                result['warnings'].append('Pulls unavailable: ' + str(error))
            result['spectra'] = read_spectra(handle, keys, details, frozen, result['warnings'])
    except (OSError, AttributeError, KeyError, TypeError, ValueError) as error:
        result['warnings'].append('Cannot read profile ROOT: ' + str(error))
    return result


def collect(sources):
    studies = {}
    all_results = {}
    xml_cache = {}
    for label, root, rows in sources:
        for row in rows:
            key = row['key']
            studies.setdefault(key, row)
            xml = row.get('xml')
            if xml not in xml_cache:
                try:
                    xml_cache[xml] = (xml_details(xml), None)
                except (ET.ParseError, OSError, ValueError) as error:
                    xml_cache[xml] = (xml_details(None), str(error))
            details, problem = xml_cache[xml]
            for mode in MODES:
                found = result_record(root, row, mode, details)
                if problem:
                    found['warnings'].append('XML metadata could not be read: ' + problem)
                all_results[label, key, mode] = found
                print('{} | {} | {} | {}'.format(label, key, mode, found['state']), flush=True)
    return studies, all_results


def delta(pair):
    a, b = [pair[m]['chi2'] for m in MODES]
    return None if a is None or b is None else a - b


def format_chi(value):
    return '—' if value is None else '{:.7g}'.format(value)


def pair_for(results, label, key):
    return {mode: results[label, key, mode] for mode in MODES}


def study_name(row, multiple=False):
    text = row.get('display_name') or row['study'].replace('_minus', ' −').replace('_plus', ' +').replace('_', ' ')
    return row['analysis'] + ' / ' + text if multiple else text


def chunks(values, size):
    for i in range(0, len(values), size):
        yield values[i:i + size]


def write_csv(path, columns, rows):
    with path.open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)


def load_nominal_ensembles(run, variant, revision='v8', toy_count=1000, followup=None):
    campaign = (run / variant / 'campaign').resolve()
    path = campaign / 'plan.json'
    manifest = read_manifest(run / 'comparison.json')
    if manifest['hashes'].get(str(path)) != sha(path):
        raise ValueError('Comparison manifest does not match ' + str(path))
    plan = read_manifest(path)
    analysis = 'GUSPIMPLE' if revision == 'v8' else manifest.get('analysis', 'GUSPIMPLE')
    if analysis not in ('GUSPIMPLE', 'GUMPLE'):
        raise ValueError('Unsupported fake-data analysis: ' + str(analysis))
    nominal_rows = [row for row in plan['rows'] if row['study'] == 'nominal']
    if len(nominal_rows) != 1 or nominal_rows[0]['analysis'] != analysis:
        raise ValueError('Expected one ' + analysis + ' nominal study in ' + str(path))
    nominal = nominal_rows[0]
    nominal_xml = Path(nominal['xml'])
    nominal_sha = sha(nominal_xml)
    if plan['hashes'].get(str(nominal_xml)) != nominal_sha:
        raise ValueError('Nominal XML checksum differs from the frozen plan: ' + str(nominal_xml))
    ensembles = {}
    provenance = {'revision': revision, 'analysis': analysis,
                  'nominal_xml': str(nominal_xml), 'nominal_xml_sha256': nominal_sha,
                  'definition': 'Empirical upper tail of nominal toys at each study’s profile Δχ²', 'modes': {}}
    overlap = True
    if revision == 'v8':
        links_path = run / 'detector_links.csv'
        if manifest['hashes'].get(str(links_path)) != sha(links_path):
            raise ValueError('Detector link audit checksum differs from the comparison manifest.')
        with links_path.open(newline='') as stream:
            links = list(csv.DictReader(stream))
        provenance.update(detector=variant, detector_prior_pairs=len(links),
                          detector_prior_coefficients=sorted({float(row['rho_' + variant]) for row in links}))
    else:
        details = manifest['details'][variant]
        if followup is None:
            toy_count = manifest.get('fc_toys', toy_count)
            if toy_count not in (1000, 10000):
                raise ValueError('Unsupported nominal toy count in the v11 manifest.')
        source_xml = run / variant / 'source.xml'
        overlap = bool(details['overlap_blocks'])
        if sha(source_xml) != details['sha256'] or (analysis == 'GUSPIMPLE' and not overlap):
            raise ValueError('V11 source XML or statistical overlap disagrees with the run manifest')
        provenance.update(variant=variant, input_xml=details['xml'], source_xml_sha256=details['sha256'],
                          missing=details['missing'], internal_blocked=details.get('internal_blocked', {}),
                          excluded_studies=manifest.get('excluded_studies', []))
    provenance['stat_overlap'] = overlap
    if followup is not None and (toy_count != 10000 or analysis != 'GUMPLE' or revision != 'v11'):
        raise ValueError('The 10,000-toy follow-up format applies to standalone GUMPLE.')
    for mode, (label, throw_mode, _, _) in FC_MODES.items():
        if followup is not None:
            folder = run / 'followup_10k_ub' / 'nominal_fc' / mode
            seed = followup['tasks'][mode]['seed']
        else:
            folder = (run / 'nominal_fc' / mode / variant if revision == 'v8'
                      else run / variant / 'nominal_fc' / mode)
            seed = nominal['seed']
        receipt = folder / 'SUCCESS.json'
        note = dict(receipt=str(receipt))
        provenance['modes'][mode] = note
        try:
            rec = read_json(receipt)
            meta = rec['metadata']
            expected = int(rec['toys'])
            matched = (rec['detector'] == variant if revision == 'v8'
                       else rec['variant'] == variant and rec['mode'] == mode and expected == toy_count)
            reported_overlap = str(meta.get('stat_overlap', '')).strip().lower() not in (
                '', '0', 'off', 'none', 'no', 'false', 'disabled')
            overlap_matches = reported_overlap == overlap
            if analysis == 'GUMPLE' and 'stat_overlap' not in meta:
                overlap_matches = True  # Standalone launcher verifies XML overlap in the native log.
            if (not matched or meta['throw_mode'] != throw_mode or meta['metric'] != 'neyman'
                    or str(meta['seed']) != str(seed) or int(meta['nuniv']) != expected
                    or not overlap_matches or expected <= 0):
                raise ValueError('FC receipt does not match the nominal variant and throw configuration')
            dest = Path(rec['directory']).resolve()
            if folder.resolve() not in dest.parents:
                raise ValueError('FC receipt references an attempt outside the expected detector and throw mode')
            files = [(Path(p).resolve(), digest) for p, digest in rec['files'].items()
                     if p.endswith('_FC.csv') and Path(p).resolve().parent == dest]
            if len(files) != 1 or sha(files[0][0]) != files[0][1]:
                raise ValueError('The FC CSV is missing or does not match its receipt')
            fc_csv, digest = files[0]
            toy_delta = []
            with fc_csv.open(newline='', encoding='utf-8-sig') as stream:
                reader = csv.DictReader(stream)
                if not {'chi2_syst', 'chi2_osc'}.issubset(reader.fieldnames or []):
                    raise ValueError('FC CSV is missing chi2_syst or chi2_osc')
                for index, toy in enumerate(reader, 2):
                    a, b = float(toy['chi2_syst']), float(toy['chi2_osc'])
                    if not (math.isfinite(a) and math.isfinite(b) and a >= 0 and b >= 0):
                        raise ValueError('Invalid FC fit values on CSV line ' + str(index))
                    toy_delta.append(a - b)
            if len(toy_delta) != expected:
                raise ValueError('Expected {} nominal toys; read {}'.format(expected, len(toy_delta)))
            ensembles[mode] = np.array(toy_delta)
            note.update(toys=expected, csv=str(fc_csv), csv_sha256=digest, receipt_sha256=sha(receipt))
            print('{} nominal FC {}: {} verified toys'.format(variant, label, expected), flush=True)
        except (OSError, KeyError, TypeError, ValueError) as error:
            note['problem'] = str(error)
            print('WARNING: {} {} FC unavailable: {}'.format(variant, label, error), file=sys.stderr)
    return ensembles, provenance


def empirical_tail(ensemble, observed):
    if ensemble is None or observed is None or observed < -1e-4:
        return None, None, None
    count = int(np.count_nonzero(ensemble >= observed))
    return count / len(ensemble), count, len(ensemble)


def format_tail(value, count, toys):
    if value is None:
        return '—'
    return '<{:.4g}'.format(1 / toys) if count == 0 else '{:.4g}'.format(value)


def export_data(out, results, sources, ensembles, fc_provenance):
    summaries, pulls, spectra, provenance = [], [], [], []
    for label, root, rows in sources:
        for row in rows:
            key = row['key']
            pair = pair_for(results, label, key)
            item = dict(treatment=label, analysis=row['analysis'], study=row['study'], key=key)
            warnings = []
            for mode, fit in pair.items():
                warnings.extend(mode + ': ' + w for w in fit['warnings'])
                provenance.append(dict(item, mode=mode, definition=row,
                                       **{k: v for k, v in fit.items() if k not in ('pulls', 'spectra')}))
                pulls.extend(dict(item, mode=mode, **pull) for pull in fit['pulls'])
                for prefix, spectrum in fit['spectra'].items():
                    pre, post = spectrum['pre_band'], spectrum['post_band']
                    for i, data in enumerate(spectrum['data']):
                        spectra.append(dict(item, mode=mode, channel=prefix,
                            x_title=spectrum['x_title'], y_title=spectrum['y_title'],
                            low_edge=spectrum['edges'][i], high_edge=spectrum['edges'][i+1],
                            fake_data=data, data_error=spectrum['data_error'][i],
                            cv=spectrum['cv'][i], fitted=spectrum['fit'][i],
                            pre_low=None if pre is None else pre[0][i],
                            pre_high=None if pre is None else pre[1][i],
                            post_low=None if post is None else post[0][i],
                            post_high=None if post is None else post[1][i]))
            dchi = delta(pair)
            if dchi is not None and dchi < -1e-4:
                warnings.append('Osc minimum is higher than the noosc minimum')
            summaries.append(dict(item, chi2_noosc=pair['noosc']['chi2'],
                                  chi2_osc=pair['osc']['chi2'], delta_chi2=dchi,
                                  noosc_state=pair['noosc']['state'], osc_state=pair['osc']['state'],
                                  noosc_pulls=len(pair['noosc']['pulls']), osc_pulls=len(pair['osc']['pulls']),
                                  noosc_spectra=len(pair['noosc']['spectra']),
                                  osc_spectra=len(pair['osc']['spectra']),
                                  noosc_native_hists=pair['noosc']['native_hists_pdf'] is not None,
                                  osc_native_hists=pair['osc']['native_hists_pdf'] is not None,
                                  warnings=' | '.join(warnings)))
            if fc_provenance is not None:
                for mode, (_, _, field, _) in FC_MODES.items():
                    value, count, n = empirical_tail(ensembles.get(mode), dchi)
                    summaries[-1].update({field: value, field + '_exceedances': count, field + '_toys': n})
    base = ['treatment', 'analysis', 'study', 'key']
    main_columns = ['study', 'chi2_noosc', 'chi2_osc', 'delta_chi2', 'p_syst', 'p_stat_syst']
    if fc_provenance is not None:
        write_csv(out / 'summary.csv', main_columns, summaries)
        tail_columns = [field + suffix for field in ('p_syst', 'p_stat_syst')
                        for suffix in ('_exceedances', '_toys')]
        write_csv(out / 'fc_pvalue_counts.csv', main_columns + tail_columns, summaries)
        toy_rows = (dict(throw_mode=mode, toy=index, delta_chi2=float(value))
                    for mode, samples in ensembles.items() for index, value in enumerate(samples, 1))
        write_csv(out / 'fc_toys.csv', ['throw_mode', 'toy', 'delta_chi2'], toy_rows)
        (out / 'fc_provenance.json').write_text(json.dumps(fc_provenance, indent=2) + '\n')
    write_csv(out / ('fit_coverage.csv' if fc_provenance is not None else 'summary.csv'),
              base + ['chi2_noosc', 'chi2_osc', 'delta_chi2', 'noosc_state',
              'osc_state', 'noosc_pulls', 'osc_pulls', 'noosc_spectra', 'osc_spectra',
              'noosc_native_hists', 'osc_native_hists', 'warnings'],
              summaries)
    write_csv(out / 'pulls.csv', base + ['mode', 'parameter', 'label', 'category', 'index', 'pull',
              'grid_minimum', 'interval_low', 'interval_high', 'outside_interval',
              'identity_source', 'restrict_low', 'restrict_high'], pulls)
    write_csv(out / 'ereco.csv', base + ['mode', 'channel', 'x_title', 'y_title', 'low_edge',
              'high_edge', 'fake_data', 'data_error', 'cv', 'fitted', 'pre_low', 'pre_high',
              'post_low', 'post_high'], spectra)
    (out / 'provenance.json').write_text(json.dumps(provenance, indent=2) + '\n')
    return summaries


def page(title, subtitle, *, size=(11.7, 8.3), treatment=None):
    fig = plt.figure(figsize=size)
    if treatment in DETECTOR_TITLES:
        title += ' — ' + DETECTOR_TITLES[treatment]
    elif treatment and treatment.startswith('Standalone GUMPLE / '):
        subtitle += '  /  ' + treatment.removeprefix('Standalone GUMPLE / ')
    fig.text(.065, .943, title, color=NAVY, size=22, weight='bold')
    fig.text(.065, .906, subtitle, color=MUTED, size=10)
    return fig


def finish(pdf, fig, note=None):
    if note:
        wrapped = '\n'.join(textwrap.wrap(note, width=150))
        fig.text(.065, .029, wrapped, color=MUTED, size=8, va='bottom')
    pdf.savefig(fig)
    plt.close(fig)


def make_table(ax, headers, data, widths, fontsize=10):
    ax.axis('off')
    table = ax.table(cellText=data, colLabels=headers, colWidths=widths, cellLoc='left',
                     colLoc='left', loc='upper left', bbox=[0, 0, 1, 1])
    table.auto_set_font_size(False)
    table.set_fontsize(fontsize)
    for (row, col), cell in table.get_celld().items():
        cell.set_edgecolor('#ffffff')
        cell.PAD = .09
        if row == 0:
            cell.set_facecolor(NAVY)
            cell.get_text().set_color('white')
            cell.get_text().set_weight('bold')
        else:
            cell.set_facecolor('#eef4f8' if row % 2 else '#f8fafd')
            cell.get_text().set_color(NAVY)
    return table


def study_cover(pdf, row, labels, results):
    key = row['key']
    treatment = labels[0] if len(labels) == 1 else None
    fig = page(study_name(row)[:1].upper() + study_name(row)[1:], row['analysis'] + '  /  Fake-data profile results',
               treatment=treatment)
    data = []
    notes = []
    native_order = []
    for label in labels:
        pair = pair_for(results, label, key)
        data.append([label, format_chi(pair['noosc']['chi2']), format_chi(pair['osc']['chi2']),
                     format_chi(delta(pair)), '/'.join(pair[m]['state'] for m in MODES)])
        for mode, fit in pair.items():
            if fit['native_hists_pdf']:
                native_order.append((label + ' ' if len(labels) > 1 else '') + MODE_TITLES[mode])
            if fit['warnings']:
                notes.append('{} / {}: {}'.format(label, mode, ' | '.join(fit['warnings'])))
        if delta(pair) is not None and delta(pair) < -1e-4:
            notes.append(label + ': Osc minimum is higher than the noosc minimum.')
    height = .046 * (len(data)+1)
    make_table(fig.add_axes([.065, .84-height, .87, height]),
               ['Treatment', 'χ² noosc', 'χ² osc', 'Δχ²', 'Fit status'],
               data, [.26, .13, .13, .13, .35])
    definition = ['Seed: ' + str(row.get('seed', 'unspecified'))]
    for field, heading in (('inject', 'Injected nuisance shifts'), ('physics', 'Injected physics'),
                           ('exclude', 'Excluded nuisances'), ('data_xml', 'Separate data XML')):
        if row.get(field):
            value = row[field]
            if isinstance(value, dict):
                value = ', '.join('{} = {:+g}'.format(k, float(v)) for k,v in value.items())
            if isinstance(value, list):
                value = ', '.join(value)
            definition.append(heading + ': ' + value)
    if row.get('poisson'):
        definition.append('Poisson-fluctuated fake data')
    if len(definition) == 1:
        definition.append('Nominal fake data')
    y = .78-height
    native_note = ['Original spectrum PDFs follow the pull pages in ' + ', '.join(native_order) + ' order.'] if native_order else []
    panels = [('Study definition', definition), ('Native PROfit spectra', native_note), ('Fit and plot notes', notes)]
    cut = False
    for heading, paragraphs in panels:
        if not paragraphs:
            continue
        fig.text(.065, y, heading, fontsize=12, weight='bold', color=NAVY, va='top')
        y -= .032
        for paragraph in paragraphs:
            wrapped = textwrap.wrap(paragraph, width=122, break_long_words=True)
            if y - .023*len(wrapped) < .083:
                cut = True
                break
            fig.text(.065, y, '\n'.join(wrapped), fontsize=9.5, color=MUTED, va='top')
            y -= .023*len(wrapped) + .011
        y -= .025
        if cut:
            fig.text(.065, max(.073, y), 'Full notes and study settings are in provenance.json.',
                     fontsize=9, color=MUTED, va='top')
            break
    finish(pdf, fig, 'Δχ² = χ²(noosc) − χ²(osc). A dash indicates an unavailable fit or fit pair.')


def display_labels(mapping):
    counts = Counter(mapping.values())
    return {key: label if counts[label] == 1 else '{} [{}]'.format(label, key if not key.startswith('@') else 'unresolved ' + key.rsplit(':', 1)[-1])
            for key, label in mapping.items()}


def short_label(value, width):
    if len(value) <= width:
        return value
    tail = min(20, width // 3)
    return value[:width-tail-1] + '…' + value[-tail:]


def pull_category_page(pdf, row, label, pair):
    ranked = {mode: sorted((p for p in fit['pulls'] if abs(p['pull']) > 1e-6),
                           key=lambda p: -abs(p['pull']))[:20] for mode, fit in pair.items()}
    if not any(fit['pulls'] for fit in pair.values()):
        return
    fig = page('Largest pulls by category', '{}  /  {}'.format(study_name(row), label), size=(13.8, 8.4),
               treatment=label)
    for i, mode in enumerate(MODES):
        x = .065 + i * .455
        fig.text(x, .829, MODE_TITLES[mode].capitalize(), size=15, weight='bold', color=COLORS[mode])
        pulls = ranked[mode]
        if not pulls:
            report = 'No nonzero pulls' if pair[mode]['pulls'] else 'Pulls unavailable'
            fig.text(x, .76, report, size=11, color=MUTED)
            continue
        count = Counter(p['category'] for p in pulls)
        text = '   ·   '.join('{} ({})'.format(category, n) for category, n in count.most_common())
        fig.text(x, .782, 'Category counts among the {} largest pulls'.format(len(pulls)),
                 size=10, color=NAVY, weight='bold', va='top')
        fig.text(x, .749, '\n'.join(textwrap.wrap(text, 62)), size=9.5, color=MUTED, va='top')
        entries = [[short_label(p['label'], 36), p['category'], '{:+.3f}'.format(p['pull'])] for p in pulls[:8]]
        height = .043 * (len(entries) + 1)
        make_table(fig.add_axes([x, .615-height, .425, height]),
                   ['Nuisance', 'Category', 'Pull [σ]'], entries, [.46, .42, .12], fontsize=8.4)
    finish(pdf, fig, 'Ranked separately by absolute fitted pull in each mode. Counts omit pulls within 10⁻⁶ of zero. See pulls.csv for raw nuisance IDs and full category assignments.')


def fit_pulls(pdf, row, label, pair):
    by_mode = {mode: {p['parameter']: p for p in fit['pulls']} for mode, fit in pair.items()}
    names = {}
    for pulls in by_mode.values():
        for name, pull in pulls.items():
            names.setdefault(name, pull['label'])
    if not names:
        return
    display = display_labels(names)
    ordered = sorted(names, key=lambda name: (
        -max(abs(pulls[name]['pull']) for pulls in by_mode.values() if name in pulls), name))
    pages = list(chunks(ordered, 24))
    for number, ids in enumerate(pages, 1):
        fig = page('Nuisance pulls', '{}  /  {}  /  Part {} of {}'.format(study_name(row), label, number, len(pages)),
                   size=(13.1, 8.8), treatment=label)
        ax = fig.add_axes([.36, .12, .57, .71])
        ax.axvline(0, color='#667b8b', lw=.8)
        ax.grid(axis='x', alpha=.20)
        ax.set_axisbelow(True)
        for i, name in enumerate(ids):
            both = [by_mode[m].get(name) for m in MODES]
            p = next(p for p in both if p is not None)
            low = max(-1, p['restrict_low']) if p['restrict_low'] is not None else -1
            high = min(1, p['restrict_high']) if p['restrict_high'] is not None else 1
            if low <= high:
                ax.hlines(i, low, high, color='#dce5ed', lw=5, zorder=1)
            for j, mode in enumerate(MODES):
                p = both[j]
                if p is None:
                    continue
                ypos = i + (-.15 if j == 0 else .15)
                color = COLORS[mode]
                if p['interval_low'] is not None:
                    ax.hlines(ypos, p['interval_low'], p['interval_high'], color=color, lw=1.1)
                    ax.plot([p['interval_low'], p['interval_high']], [ypos, ypos],
                            linestyle='none', marker='|', ms=4, color=color)
                ax.plot(p['pull'], ypos, marker='o' if p['interval_low'] is not None else 'x',
                        ms=3.8, mfc='white' if p['outside_interval'] else color, color=color)
        ax.set_yticks(range(len(ids)))
        ax.set_yticklabels([short_label(display[i], 64) for i in ids], fontsize=7.5)
        ax.set_ylim(len(ids)-.52, -.52)
        ax.set_xlabel('Fitted shift [prior sigma]')
        handles = [Line2D([], [], marker='o', linestyle='none', color=COLORS[m], label=m) for m in MODES]
        handles.append(Line2D([], [], color='#dce5ed', lw=5, label='±1 prior reference'))
        fig.legend(handles=handles, loc='upper right', bbox_to_anchor=(.94,.89), ncol=3,
                   fontsize=8.5, frameon=False)
        finish(pdf, fig, 'Ranked by the larger absolute pull across the osc and no-osc fits. Intervals use the profile Δχ² = 1 scan and may end at a scan bound. An open circle marks a center outside its interval; × marks a missing interval.')


def append_native_spectra(generated, native_pages, target, treatment=None):
    """Append original PDF pages and keep the report when one source cannot be read."""
    issues = []
    if not native_pages:
        generated.replace(target)
        return issues
    pdfunite = shutil.which('pdfunite')
    if pdfunite and treatment not in DETECTOR_TITLES:
        merged = generated.with_name('merged.pdf')
        for label, source in native_pages:
            status = subprocess.run([pdfunite, str(generated), str(source), str(merged)],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if status.returncode == 0 and merged.is_file():
                merged.replace(generated)
            else:
                issues.append('{} — {} ({})'.format(label, source, status.stderr.strip() or 'pdfunite failed'))
                if merged.is_file():
                    merged.unlink()
        generated.replace(target)
        return issues

    from pypdf import PdfReader, PdfWriter
    from pypdf.errors import PdfReadError
    writer = PdfWriter()
    writer.append(str(generated), outline_item='Study summary and pulls', import_outline=False)
    for label, source in native_pages:
        try:
            reader = PdfReader(str(source))
            if not len(reader.pages):
                raise ValueError('PDF has no pages')
            if treatment in DETECTOR_TITLES:
                first = len(writer.pages)
                for original in reader.pages:
                    if original.rotation:
                        original.transfer_rotation_to_content()
                    box = original.cropbox
                    width, height = float(box.width), float(box.height)
                    header_height = 25
                    page_with_title = writer.add_blank_page(width, height + header_height)
                    page_with_title.merge_translated_page(original, -float(box.left), -float(box.bottom))
                    with BytesIO() as title_pdf:
                        header = plt.figure(figsize=(width / 72, header_height / 72))
                        title = label + ' — ' + DETECTOR_TITLES[treatment]
                        header.text(.025, .43, title, fontsize=10, weight='bold', color=NAVY)
                        header.savefig(title_pdf, format='pdf')
                        plt.close(header)
                        title_pdf.seek(0)
                        page_with_title.merge_translated_page(PdfReader(title_pdf).pages[0], 0, height)
                writer.add_outline_item(label, first)
            else:
                writer.append(reader, outline_item=label, import_outline=False)
        except (OSError, PdfReadError, ValueError) as error:
            issues.append('{} — {} ({})'.format(label, source, error))
    with target.open('wb') as stream:
        writer.write(stream)
    return issues


def tail_label(row, field):
    return format_tail(row[field], row[field + '_exceedances'], row[field + '_toys'])


def label_fc_studies(ax, entries, field='p_syst'):
    """Label observed lines in up to two rows, with leaders to the data axis."""
    entries = sorted((entry for entry in entries if entry[0]['delta_chi2'] is not None),
                     key=lambda entry: entry[0]['delta_chi2'])
    tiers = 2 if len(entries) > 3 else 1
    columns = math.ceil(len(entries) / tiers)
    for i, (row, name, color) in enumerate(entries):
        value = row['delta_chi2']
        off_scale = value > FC_PLOT_MAX
        col, tier = divmod(i, tiers)
        tail = tail_label(row, field)
        p_label = 'p stat+syst' if field == 'p_stat_syst' else 'p syst'
        tail = p_label + (' ' if tail.startswith('<') else ' = ') + tail
        if off_scale:
            tail += ' · Δχ² ' + format_chi(value) + ' →'
        y = .97 - tier * .19
        ax.annotate(name + '\n' + tail,
                    xy=(min(value, FC_PLOT_MAX), y - .29),
                    xycoords=ax.get_xaxis_transform(),
                    xytext=((col + .5) / columns, y), textcoords='axes fraction',
                    ha='center', va='top', fontsize=8, color=NAVY, zorder=6,
                    bbox=dict(facecolor='white', edgecolor='none', alpha=.92, pad=1.1),
                    arrowprops=dict(arrowstyle='->' if off_scale else '-', color=color, lw=.75,
                                    shrinkA=1, shrinkB=0),
                    annotation_clip=False)


def draw_fc_study_line(ax, value, color, linestyle='-', *, highlight=True):
    if value is not None and value <= FC_PLOT_MAX:
        ax.axvline(value, color=color, linestyle=linestyle,
                   alpha=.95 if highlight else .25, lw=1.45 if highlight else .65)


def fc_distribution_page(pdf, ensemble, s, study, label):
    fig = page('Nominal FC toy distributions', study_name(study), size=(14.4, 9.2), treatment=label)
    observed = s['delta_chi2'] if s['delta_chi2'] is not None and s['delta_chi2'] >= -1e-4 else None
    bins, limits = fc_histogram_axes(ensemble, [observed] if observed is not None else [])
    for i, (mode, (caption, _, field, color)) in enumerate(FC_MODES.items()):
        ax = fig.add_axes([.085, .51 - i*.364, .83, .286])
        values = ensemble.get(mode)
        if values is None:
            ax.axis('off')
            ax.text(.5, .5, caption + ' nominal toy ensemble unavailable', ha='center', va='center',
                    transform=ax.transAxes, color=MUTED)
            continue
        peak = draw_toy_hist(ax, values, bins, color)
        style_toy_axes(ax, limits, peak)
        if observed is not None:
            draw_fc_study_line(ax, observed, '#85386a')
            label_fc_studies(ax, [(s, study_name(study), '#85386a')], field)
        header = '{}  /  {:,} toys  /  p = {}'.format(caption, len(values), tail_label(s, field))
        count, n = s[field + '_exceedances'], s[field + '_toys']
        if count is not None:
            header += '  ({} / {})'.format(count, n)
        if s['delta_chi2'] is not None:
            header += '  /  observed Δχ² = ' + format_chi(s['delta_chi2'])
        ax.set_title(header, loc='left', fontsize=11, weight='bold', color=NAVY, pad=7)
    finish(pdf, fig, FC_NOTE)


def fc_histogram_axes(ensembles, observed):
    minima = [float(values.min()) for values in ensembles.values() if len(values)]
    low = min([0., *minima, *observed])
    bins = np.linspace(low, FC_PLOT_MAX, 54)
    return bins, (low - .02 * (FC_PLOT_MAX - low), FC_PLOT_MAX)


def draw_toy_hist(ax, values, bins, color, *, fill=True):
    counts, _ = np.histogram(values, bins=bins)
    if fill:
        ax.stairs(counts, bins, fill=True, color=color, alpha=.18)
    ax.stairs(counts, bins, color=color, lw=1.35)
    return counts.max()


def style_toy_axes(ax, limits, peak, *, linear=False):
    if not linear:
        ax.set_yscale('symlog', linthresh=1)
    ax.set_ylim(0, max(1, peak) * (1.12 if linear else 1.55))
    ax.set_xlim(*limits)
    ax.set_xticks(np.arange(0, FC_PLOT_MAX + 1, 3))
    ax.set_ylabel('Toys per bin')
    ax.set_xlabel('Δχ² = χ²(no osc) − χ²(osc)')
    ax.grid(axis='y', alpha=.18)


def draw_fc_histograms(ax, ensembles, observed, *, linear, legend=True):
    bins, limits = fc_histogram_axes(ensembles, observed)
    handles = []
    peak = 0
    for mode, (caption, _, _, color) in FC_MODES.items():
        toys = ensembles.get(mode)
        if toys is None:
            handles.append(Line2D([], [], color='#a6afb8', lw=1, linestyle=':',
                                  label=caption + ' toys unavailable'))
        else:
            peak = max(peak, draw_toy_hist(ax, toys, bins, color, fill=not linear))
            handles.append(Line2D([], [], color=color, lw=2, label='{} ({:,} toys)'.format(caption, len(toys))))
    style_toy_axes(ax, limits, peak, linear=linear)
    if legend:
        ax.legend(handles=handles, loc='upper left', bbox_to_anchor=(0, -.22), ncol=2,
                  fontsize=8.5, frameon=False, borderaxespad=0)
    return handles


PULL_SUMMARY_CATEGORY = {
    'Beam flux': 'flux', 'Normalization / backgrounds': 'norm/bkg',
    'FSI / hadron transport': 'FSI', 'QE / MEC / nuclear model': 'xsec',
    'Other interaction model': 'xsec', 'Detector response': 'detector',
    'MC statistics': 'MC stat', 'Unclassified': 'unclassified',
}


def flag_studies(summaries, results, label):
    for row in summaries:
        observed = row['delta_chi2']
        delta_flag = observed is not None and observed > 1.
        p_flags = [field for field, cutoff in FC_FLAG_THRESHOLDS.items()
                   if row[field] is not None and row[field] < cutoff]
        biggest = {}
        for mode, fit in pair_for(results, label, row['key']).items():
            for pull in fit['pulls']:
                previous = biggest.get(pull['parameter'])
                if previous is None or abs(pull['pull']) > abs(previous['pull']):
                    biggest[pull['parameter']] = dict(pull, mode=mode)
        ranked = sorted(biggest.values(), key=lambda p: (-abs(p['pull']), p['parameter']))
        strongest = ranked[0] if ranked else None
        pull_flag = strongest is not None and abs(strongest['pull']) > .8
        top = [p for p in ranked if abs(p['pull']) > 1e-6][:10]
        counts = Counter(PULL_SUMMARY_CATEGORY.get(p['category'], p['category']) for p in top)
        category_text = ', '.join('{}/{} {}'.format(n, len(top), name)
                                  for name, n in counts.most_common() if n > 2)
        p_text = ('p both' if len(p_flags) > 1 else
                  {'p_syst': 'p syst', 'p_stat_syst': 'p stat+syst'}.get(next(iter(p_flags), '')))
        flags = [value for value in ('Δχ²' if delta_flag else '', p_text, '|pull|' if pull_flag else '') if value]
        yield dict(row=row, flags=flags, plot_flag=delta_flag or bool(p_flags),
                   priority=(not delta_flag, not bool(p_flags), not pull_flag),
                   strongest=strongest, categories=category_text)


def flag_table(fig, flagged, studies, top, bottom, *, full=False):
    def cell_chi(value):
        return '—' if value is None else '{:.5g}'.format(value)

    fig.text(.065, top, 'Flagged fake-data studies', fontsize=13, weight='bold', color=NAVY, va='top')
    fig.text(.065, top - .024, FC_FLAG_LABEL + ', or |pull| > 0.8σ',
             fontsize=8.5, color=MUTED, va='top')
    if not flagged:
        fig.text(.065, top - .068, 'No studies passed these thresholds.', fontsize=9, color=MUTED)
        return
    limit = top - .043
    entries = []
    for item in flagged:
        row, pull = item['row'], item['strongest']
        if pull is None:
            strongest = '—'
        else:
            strongest = '{}\n{:+.3f}σ ({})'.format(
                short_label(pull['label'], 26), pull['pull'], MODE_TITLES[pull['mode']])
        categories = '\n'.join(textwrap.wrap(item['categories'], 24)) or '—'
        study = studies[row['key']]
        name = '\n'.join(textwrap.wrap(study.get('short_name', study_name(study)), 21))
        flags = '\n'.join(textwrap.wrap(', '.join(item['flags']), 18))
        entries.append([name, flags,
                        cell_chi(row['chi2_noosc']), cell_chi(row['chi2_osc']), cell_chi(row['delta_chi2']),
                        '{}\n{}'.format(tail_label(row, 'p_syst'), tail_label(row, 'p_stat_syst')),
                        strongest, categories])
    height = min(limit - bottom, (.035 if full else .027) * (len(entries) + 1))
    widths = [.158, .121, .069, .065, .057, .125, .233, .172]
    make_table(fig.add_axes([.065, limit-height, .88 if full else .542, height]),
               ['Study', 'Flagged for', 'χ²\nno osc', 'χ²\nosc', 'Δχ²', 'p syst /\np stat+syst',
                'Largest pull', 'Top-10 pull\ncategories'], entries, widths, fontsize=8.2)


def detector_definition(provenance):
    if provenance.get('analysis') == 'GUMPLE':
        overlap_status = 'enabled' if provenance['stat_overlap'] else 'disabled'
        return 'Standalone GUMPLE uses the supplied XML. Statistical overlap is ' + overlap_status + '.'
    if provenance.get('revision') == 'v11':
        return 'GUSPIMPLE v11 uses the supplied XML correlation settings. Statistical overlap is included.'
    pairs = provenance['detector_prior_pairs']
    coefficients = provenance['detector_prior_coefficients']
    rho = ', '.join('{:g}'.format(value) for value in coefficients)
    if provenance['detector'] == 'linked':
        definition = ('{} matched GUMPLE–SPINE detector nuisance pairs have prior correlation ρ = {}. '
                      'Each selection retains its own fitted dial.').format(pairs, rho)
    else:
        definition = ('{} matched GUMPLE–SPINE detector nuisance pairs have no direct prior correlation (ρ = {}). '
                      'Each selection retains its own fitted dial.').format(pairs, rho)
    return definition + ' Statistical overlap is included.'


def fd_overview(pdf, ensembles, summaries, studies, label, results, provenance, *,
                linear_toys=False, title='Fake-data studies and nominal FC toys'):
    size = (16.4, 9.8)
    assessments = list(flag_studies(summaries, results, label))
    flagged = sorted((a for a in assessments if a['flags']), key=lambda a: a['priority'])
    highlighted = [a for a in assessments if a['plot_flag']]
    styles = ('-', '--', '-.', ':')
    palette = plt.get_cmap('tab10').colors
    markers = {a['row']['key']: (palette[i % len(palette)], styles[(i // len(palette)) % len(styles)])
               for i, a in enumerate(highlighted)}
    annotations = []
    label_order = sorted(highlighted, key=lambda item: (
        item['row']['p_syst'] if item['row']['p_syst'] is not None else math.inf,
        -item['row']['delta_chi2']))
    for item in label_order:
        row = item['row']
        study = studies[row['key']]
        annotations.append((row, study.get('short_name', study_name(study)), markers[row['key']][0]))
    analysis_title = 'GUMPLE' if provenance.get('analysis') == 'GUMPLE' else 'GUMPLE + SPINE'
    fig = page(title,
               analysis_title + '  /  Matched nominal toy ensembles',
               size=size, treatment=label)
    fig.text(.065, .874, detector_definition(provenance), fontsize=9.5, color=MUTED, va='top')

    ax = fig.add_axes([.095, .543, .499, .253])
    observed = [a['row']['delta_chi2'] for a in assessments if a['row']['delta_chi2'] is not None]
    draw_fc_histograms(ax, ensembles, observed, linear=linear_toys)
    for a in assessments:
        row = a['row']
        color, style = markers.get(row['key'], (MUTED, '-'))
        draw_fc_study_line(ax, row['delta_chi2'], color, style, highlight=a['plot_flag'])
    label_fc_studies(ax, annotations[:FC_ANNOTATIONS_PER_PAGE])
    ax.set_title('Nominal FC toy distributions', loc='left', fontsize=13, weight='bold', color=NAVY, pad=9)

    right = fig.add_axes([.739, .119, .218, .677])
    right.set_title('Observed Δχ² by study', loc='left', fontsize=13, weight='bold', color=NAVY, pad=9)
    right.axvline(0, color='#b4c1cb', lw=.8)
    right.axvline(1, color=NAVY, linestyle=':', lw=1.35, label='Δχ² = 1')
    right.set_xlabel('Observed Δχ²')
    right.set_ylim(len(summaries)-.5, -.5)
    extent = [0., 1., *observed]
    pad = max(.09, (max(extent) - min(extent)) * .045)
    right.set_xlim(min(extent)-pad, max(extent)+pad)
    right.grid(axis='x', alpha=.18)
    right.set_yticks(range(len(summaries)))
    right.set_yticklabels([studies[s['key']].get('short_name', study_name(studies[s['key']]))
                           for s in summaries], fontsize=8.4)
    for i, a in enumerate(assessments):
        row = a['row']
        color, _ = markers.get(row['key'], ('#8aa1ae', None))
        if row['delta_chi2'] is not None:
            right.scatter(row['delta_chi2'], i, color=color, s=22 if a['plot_flag'] else 12, zorder=3)
        tick = right.get_yticklabels()[i]
        tick.set_color(color if a['plot_flag'] else MUTED)
        tick.set_weight('bold' if a['plot_flag'] else 'normal')
    right.legend(loc='lower right', fontsize=8.5, framealpha=.95)

    table_top = .437
    per_page = max(1, int((table_top-.110) / .027) - 1)
    flag_table(fig, flagged[:per_page], studies, table_top, .070)
    if len(flagged) > per_page:
        fig.text(.605, table_top, 'Continued on next page', ha='right', va='top', fontsize=8, color=MUTED)
    note = ('Annotations show syst-only upper-tail p-values. Plot highlights use ' + FC_FLAG_LABEL + '. '
            'Pulls are ranked once per knob by the larger absolute shift from the two fits. '
            'Top-10 categories are listed at three or more entries. <1/N denotes zero exceedances. ' + FC_PLOT_NOTE)
    if len(annotations) > FC_ANNOTATIONS_PER_PAGE:
        fig.text(.605, .457, 'Additional plot labels on the following pages',
                 ha='right', fontsize=8, color=MUTED)
    finish(pdf, fig, note)
    for portion in chunks(annotations[FC_ANNOTATIONS_PER_PAGE:], FC_ANNOTATIONS_PER_PAGE):
        fig = page('Nominal FC toy distributions', 'Flagged-study annotations continued',
                   size=size, treatment=label)
        axis = fig.add_axes([.105, .21, .795, .61])
        draw_fc_histograms(axis, ensembles, observed, linear=linear_toys)
        for row, _, color in portion:
            draw_fc_study_line(axis, row['delta_chi2'], color, markers[row['key']][1])
        label_fc_studies(axis, portion)
        finish(pdf, fig, 'Annotations give the upper-tail p-value from syst-only toys. ' + FC_PLOT_NOTE)
    for portion in chunks(flagged[per_page:], 16):
        fig = page('Flagged fake-data studies', 'Flagged table continued', size=size, treatment=label)
        flag_table(fig, portion, studies, .851, .09, full=True)
        finish(pdf, fig, note)


def delta_pages(pdf, summaries, studies, report_label=None, fc_provenance=None, *, section=None):
    if report_label is not None:
        table_rows = [[study_name(studies[s['key']]), format_chi(s['chi2_noosc']), format_chi(s['chi2_osc']),
                       format_chi(s['delta_chi2']), tail_label(s, 'p_syst'), tail_label(s, 'p_stat_syst')]
                      for s in summaries]
        for start in range(0, len(table_rows), 15):
            column = table_rows[start:start + 15]
            subtitle = 'Studies {} to {} of {}'.format(start + 1, start + len(column), len(table_rows))
            fig = page(section or 'Fake-data fit summary', subtitle, treatment=report_label)
            height = .042 * (len(column) + 1)
            make_table(fig.add_axes([.065, .85-height, .87, height]),
                       ['Study', 'χ² no osc', 'χ² osc', 'Δχ²', 'p syst', 'p stat + syst'],
                       column, [.32, .13, .13, .12, .14, .16])
            note = ('Δχ² = χ²(no osc) − χ²(osc). P-values use the matched nominal toy banks. '
                    'A dash marks an unavailable or invalid input. A zero exceedance count is shown as <1/N.')
            if fc_provenance and start + len(column) == len(table_rows):
                for field, detail in (('missing', 'Weights unavailable'), ('internal_blocked', 'Dials unmapped'),
                                      ('excluded_studies', 'Excluded')):
                    names = fc_provenance.get(field)
                    if names:
                        note += ' {}: {}.'.format(detail, ', '.join(names))
            finish(pdf, fig, note)
        return
    table_rows = [[study_name(studies[s['key']], True), s['treatment'],
                   format_chi(s['chi2_noosc']), format_chi(s['chi2_osc']),
                   format_chi(s['delta_chi2']), s['noosc_state'] + '/' + s['osc_state']]
                  for s in summaries]
    for number, column in enumerate(chunks(table_rows, 14), 1):
        fig = page('Fake-data fit summary', 'Fit minima and Δχ²  /  Table {}'.format(number))
        height = min(.67, .044*(len(column)+1))
        make_table(fig.add_axes([.065, .85-height, .87, height]),
                   ['Analysis / Study', 'Treatment', 'χ² noosc', 'χ² osc', 'Δχ²', 'Fit status'],
                   column, [.24, .18, .11, .11, .11, .25])
        finish(pdf, fig, 'Δχ² = χ²(noosc) − χ²(osc). Negative values are retained. A dash indicates an unavailable fit or fit pair. See summary.csv for fit and ROOT coverage notes.')
    for batch in chunks(list(studies), 18):
        fig = page('Δχ² by study', 'Difference between the noosc and osc profile minima')
        ax = fig.add_axes([.24,.14,.68,.67])
        labels = list(dict.fromkeys(s['treatment'] for s in summaries))
        markers = ['o', 'D', '^', 'v']
        colors = ['#126782', '#c45124', '#746096', '#286749']
        for idx, label in enumerate(labels):
            found = {s['key']: s['delta_chi2'] for s in summaries if s['treatment']==label}
            positions = [(found[k], y + (idx-(len(labels)-1)/2)*.22)
                         for y,k in enumerate(batch) if k in found and found[k] is not None]
            if positions:
                x, y = zip(*positions)
                ax.scatter(x, y, marker=markers[idx%len(markers)], color=colors[idx%len(colors)],
                           s=30, label=label, zorder=3)
        ax.set_yticks(range(len(batch)))
        ax.set_yticklabels([study_name(studies[k], len({r['analysis'] for r in studies.values()}) > 1)
                            for k in batch], fontsize=9)
        ax.set_ylim(len(batch)-.5, -.5)
        ax.axvline(0, color='#879baa', lw=1)
        ax.grid(axis='x', alpha=.25)
        ax.set_xlabel('Δχ²')
        if ax.get_legend_handles_labels()[0]:
            ax.legend(loc='best', frameon=False)
        finish(pdf, fig, 'A study with either fit missing is left blank for that treatment.')


def pull_matrices(pdf, out, studies, labels, results):
    index = {}
    max_shift = {}
    for label in labels:
        for key in studies:
            for mode in MODES:
                for pull in results[label,key,mode]['pulls']:
                    name = pull['parameter']
                    index.setdefault(name, pull['label'])
                    max_shift[name] = max(max_shift.get(name, 0), abs(pull['pull']))
    if not index:
        return
    shown = display_labels(index)
    color_range = max(1., max(max_shift.values()))
    cmap = plt.get_cmap('coolwarm').copy()
    cmap.set_bad('#e5ebf0')
    ids = list(studies)
    matrices = []
    for label in labels:
        for mode in MODES:
            lookup = {key: {p['parameter']: p['pull'] for p in results[label,key,mode]['pulls']} for key in ids}
            maxima = {}
            for pulls in lookup.values():
                for name, value in pulls.items():
                    maxima[name] = max(maxima.get(name, 0), abs(value))
            if not maxima:
                continue
            csvname = 'pull_matrix_' + re.sub(r'[^a-z]+', '_', label.lower()).strip('_') + '_' + mode + '.csv'
            with (out / csvname).open('w', newline='') as stream:
                writer = csv.writer(stream)
                writer.writerow(['parameter', 'label'] + ids)
                for name in index:
                    writer.writerow([name, index[name]] + [lookup[key].get(name) for key in ids])
            top = sorted(maxima, key=lambda name: (-maxima[name], name))[:20]
            matrices.append((label, mode, lookup, top))
    for label, mode, lookup, top in matrices:
        title = 'Top 20 pulls, ' + MODE_TITLES[mode]
        for col_number, keys in enumerate(chunks(ids, 10), 1):
            subtitle = label
            if len(ids) > 10:
                subtitle += '  /  Study group ' + str(col_number)
            fig = page(title, subtitle, size=(13.1, 8.9), treatment=label)
            ax = fig.add_axes([.39,.14,.49,.68])
            matrix = np.array([[lookup[key].get(name, np.nan) for key in keys] for name in top])
            im = ax.imshow(matrix, aspect='auto', cmap=cmap, vmin=-color_range, vmax=color_range,
                           interpolation='nearest')
            ax.set_xticks(np.arange(len(keys)))
            multi = len({studies[k]['analysis'] for k in keys}) > 1
            ax.set_xticklabels([study_name(studies[k], multi) for k in keys],
                               fontsize=8, rotation=30, ha='right')
            ax.set_yticks(np.arange(len(top)))
            ax.set_yticklabels([short_label(shown[name], 70) for name in top], fontsize=7.5)
            for i, j in np.ndindex(matrix.shape):
                value = matrix[i,j]
                if np.isfinite(value):
                    # Avoid signed negative zero after rounding.
                    text = '{:+.2f}'.format(0. if abs(value)<.005 else value)
                    ax.text(j,i,text,ha='center',va='center',fontsize=7,
                            color='white' if abs(value)>color_range*.77 else NAVY)
            cax = fig.add_axes([.9,.25,.016,.46])
            fig.colorbar(im, cax=cax, label='Postfit pull [prior sigma]')
            finish(pdf, fig, 'Signed fitted nuisance centers. Gray cells indicate missing values. Color scale is shared across the matrices in this report.')


def output_report(out, sources, studies, results, ensembles=None, fc_provenance=None):
    labels = [label for label, _, _ in sources]
    report_label = labels[0] if fc_provenance is not None else None
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        raise ValueError('Output already exists: ' + str(out))
    with tempfile.TemporaryDirectory(prefix='.plot_stuff_', dir=str(out.parent)) as temporary:
        staging = Path(temporary) / 'report'
        staging.mkdir()
        (staging / 'studies').mkdir()
        summaries = export_data(staging, results, sources, ensembles, fc_provenance)
        by_key = {s['key']: s for s in summaries}
        with PdfPages(staging / 'summary.pdf') as pdf:
            if fc_provenance is not None:
                fd_overview(pdf, ensembles, summaries, studies, report_label, results, fc_provenance)
            delta_pages(pdf, summaries, studies, report_label, fc_provenance)
            pull_matrices(pdf, staging, studies, labels, results)
        build_issues = []
        for key, row in studies.items():
            generated = Path(temporary) / 'generated.pdf'
            native_pages = []
            with PdfPages(generated) as pdf:
                study_cover(pdf, row, labels, results)
                if fc_provenance is not None:
                    fc_distribution_page(pdf, ensembles, by_key[key], row, report_label)
                for label in labels:
                    pair = pair_for(results, label, key)
                    pull_category_page(pdf, row, label, pair)
                    fit_pulls(pdf, row, label, pair)
                    for mode in MODES:
                        native = pair[mode]['native_hists_pdf']
                        if native:
                            parts = ['Native PROfit spectra', MODE_TITLES[mode]]
                            if report_label is None:
                                parts.insert(1, label)
                            native_pages.append((' / '.join(parts), Path(native)))
            issues = append_native_spectra(generated, native_pages, staging / 'studies' / (key + '.pdf'),
                                           treatment=report_label)
            build_issues.extend(key + ' / ' + issue for issue in issues)
        if build_issues:
            (staging / 'pdf_merge_warnings.txt').write_text('\n'.join(build_issues) + '\n')
            print('WARNING: Some native spectrum PDFs could not be appended. See pdf_merge_warnings.txt.', file=sys.stderr)
        staging.rename(out)


def render_report(run, out, filters, fc_source=None, require_complete=False):
    sources = load_sources(run, filters)
    ensembles, provenance = None, None
    if fc_source is not None:
        root, variant, revision = fc_source
        ensembles, provenance = load_nominal_ensembles(root, variant, revision)
        if revision == 'v8':
            label = 'Detector ' + variant
        elif provenance['analysis'] == 'GUMPLE':
            label = 'Standalone GUMPLE / ' + variant
        else:
            label = 'GUSPIMPLE v11 / ' + variant.removeprefix('combined_gumple_spine_v11_')
        sources = [(label, campaign, rows) for _, campaign, rows in sources]
    for label, root, rows in sources:
        print('{}: {} ({} studies)'.format(label, root, len(rows)), flush=True)
    studies, results = collect(sources)
    states = Counter(r['state'] for r in results.values())
    messages = [w for result in results.values() for w in result['warnings']]
    if require_complete:
        if set(ensembles or {}) != set(FC_MODES):
            raise ValueError('Both verified nominal FC ensembles are required for this results bundle')
        if states['complete'] != len(results):
            raise ValueError('The results bundle requires complete profile receipts: ' + ' | '.join(messages[:4]))
    if not states['complete']:
        raise ValueError('No verified profiles. ' + ' | '.join(messages[:4]))
    if not any(r['pulls'] or r['spectra'] or r['native_hists_pdf'] for r in results.values()):
        if fc_source is None:
            raise ValueError('Verified minima found but no usable ROOT plots. ' + ' | '.join(messages[:4]))
        print('WARNING: No usable ROOT pulls or spectra. Writing the table and toy plots.', file=sys.stderr)
    if fc_source is not None and any(r['native_hists_pdf'] for r in results.values()):
        try:
            import pypdf
        except ImportError as error:
            raise ValueError('Native-page titles need pypdf. Run bash ./plot_stuff.sh --setup.') from error
    output_report(out, sources, studies, results, ensembles, provenance)
    print('PLOTS', out, flush=True)
    print('SUMMARY', out / 'summary.pdf', flush=True)
    print('FIT COVERAGE', ', '.join('{} {}'.format(n, s) for s, n in states.items()), flush=True)
    warnings = sum(bool(r['warnings']) for r in results.values())
    if warnings:
        coverage = 'fit_coverage.csv' if fc_source is not None else 'summary.csv'
        print('See {} and provenance.json for notes on {} fit(s).'.format(coverage, warnings), flush=True)
    return sources, results


def standalone_dec2_rows(run, variant):
    manifest_path = run / 'comparison.json'
    manifest = read_manifest(manifest_path)
    if manifest.get('analysis') != 'GUMPLE':
        raise ValueError('Select a standalone GUMPLE campaign.')
    campaign = run / variant / 'campaign'
    plan_path = campaign / 'plan.json'
    if manifest['hashes'].get(str(plan_path)) != sha(plan_path):
        raise ValueError('Dec2 profile plan does not match the frozen campaign.')
    return campaign, {row['study']: row for row in read_manifest(plan_path)['rows']}


def dec2_followup_plan(run, variant):
    followup = run / 'followup_10k_ub'
    plan = read_json(followup / 'plan.json')
    if (Path(plan['run']).resolve() != run or plan['manifest_sha256'] != sha(run / 'comparison.json')
            or plan['analysis'] != 'GUMPLE' or plan['variant'] != variant):
        raise ValueError('The Dec2 follow-up does not match this campaign.')
    if sha(followup / 'run_gumple_dec2_followup.py') != plan['launcher_sha256']:
        raise ValueError('The Dec2 follow-up launcher changed.')
    return followup, plan


def selected_dec2_rows(rows, names, label):
    names = tuple(names)
    missing = [name for name in names if name not in rows]
    if missing:
        raise ValueError(label + ' studies missing from the source plan: ' + ', '.join(missing))
    return [rows[name] for name in names]


def intramodel_sources(run, variant):
    campaign, by_study = standalone_dec2_rows(run, variant)
    followup, plan = dec2_followup_plan(run, variant)
    nominal, binding = selected_dec2_rows(by_study, ('nominal', 'bind_plus'), 'Nominal and binding')
    families = {
        'qe': ('multisigma_QEInterference_SBN_v3_QEIntf_dial_', 6),
        'sf': ('multisigma_CCQETemplateReweight_SBN_v3_LFGToSF_q0bin', 5),
    }
    rows = {row['study']: row for row in plan['intramodel_rows']}
    label = 'Standalone GUMPLE / ' + variant
    correct = selected_dec2_rows(rows, (name for name in INTRAMODEL_LABELS if name != 'bind_plus'), 'Intra-model')
    for row in correct:
        name = row['study']
        family, sign = name.split('_')
        prefix, count = families[family]
        expected = {prefix + str(i): -1. if sign == 'minus' else 1. for i in range(count)}
        if row != dict(nominal, key='GUMPLE__' + name, study=name, inject=expected):
            raise ValueError('Invalid grouped intramodel recipe for ' + name)
        for mode in MODES:
            proof = followup / 'work/results' / row['key'] / mode / 'VERIFIED.json'
            if not proof.is_file() or read_json(proof) != dict(study=name, inject=expected):
                raise ValueError('Missing verified intramodel ' + mode + ' fit for ' + name)
    return [(label, followup, correct), (label, campaign, [binding])]


def pion_sources(run, variant, names, nominal):
    out = run / 'pion_standalones_and_combos'
    plan_path = out / 'pion_plan.json'
    plan = read_manifest(plan_path)
    if (not plan_path.with_suffix('.sha256').is_file() or Path(plan['run']).resolve() != run
            or plan['source_manifest_sha256'] != sha(run / 'comparison.json')
            or Path(plan['nominal_xml']).resolve() != Path(nominal['xml']).resolve()):
        raise ValueError('Pion plan does not match the frozen Dec2 campaign.')
    campaign = out / 'campaign'
    profile_plan = campaign / 'plan.json'
    if not profile_plan.with_suffix('.sha256').is_file():
        raise ValueError('Missing frozen pion profile plan checksum.')
    rows = {row['study']: row for row in read_manifest(profile_plan)['rows']}
    closure = rows['pion_cv_closure']
    proof_path = campaign / 'work/results' / closure['key'] / 'noosc'
    proof = read_json(proof_path / 'PION_VERIFIED.json')
    closure_sha = proof.get('closure_receipt_sha256')
    if (proof['study'] != 'pion_cv_closure' or proof['mode'] != 'noosc' or proof['inject']
            or not proof['closure_histograms']
            or (closure_sha and closure_sha != sha(proof_path / 'SUCCESS.json'))):
        raise ValueError('Missing verified pion closure against nominal Dec2.')
    selected = selected_dec2_rows(rows, names, 'Pion')
    exclude = {'multisigma_fdwgt_' + name for name in PION_LABELS}
    for row in selected:
        name = row['study']
        expected = {'multisigma_fdwgt_' + name: 1.}
        if (row['key'] != 'GUMPLE__' + name or row['inject'] != expected or not exclude <= set(row['exclude'])
                or any(row[field] != closure[field] for field in ('xml', 'cache_key', 'analysis', 'physics', 'poisson', 'seed'))
                or row['seed'] != nominal['seed']):
            raise ValueError('Pion profile recipe differs from the closed study setup for ' + name)
        for mode in MODES:
            path = campaign / 'work/results' / row['key'] / mode / 'PION_VERIFIED.json'
            if not path.is_file() or read_json(path) != dict(study=name, mode=mode, inject=expected):
                raise ValueError('Missing verified pion ' + mode + ' fit for ' + name)
    return [('Standalone GUMPLE / ' + variant, campaign, selected)]


def measurement_sources(run, variant):
    campaign, by_study = standalone_dec2_rows(run, variant)
    singles = [name for name in MEASUREMENT_ORDER if name != MEASUREMENT_COMBINED]
    missing = set(singles) - set(by_study)
    if missing:
        raise ValueError('Measurement fits missing from the source plan: ' + ', '.join(sorted(missing)))
    followup, plan = dec2_followup_plan(run, variant)
    if plan['components'] != list(MEASUREMENT_COMPONENTS):
        raise ValueError('The combined MicroBooNE follow-up has an unexpected component list.')
    combined = plan['combined_row']
    reference = by_study[MEASUREMENT_COMPONENTS[0]]
    expected = {dial: value for name in MEASUREMENT_COMPONENTS
                for dial, value in by_study[name]['inject'].items()}
    if (combined['study'] != MEASUREMENT_COMBINED or combined['key'] != 'GUMPLE__' + MEASUREMENT_COMBINED
            or any(combined.get(field) != reference.get(field) for field in (
                'analysis', 'xml', 'seed', 'cache_key', 'exclude', 'physics', 'data_xml', 'poisson'))
            or combined['inject'] != expected or not expected or any(value != 1 for value in expected.values())
            or not set(expected) <= set(combined['exclude'])):
        raise ValueError('Invalid combined MicroBooNE recipe.')
    for mode in MODES:
        proof = followup / 'work/results' / combined['key'] / mode / 'VERIFIED.json'
        if not proof.is_file() or read_json(proof)['inject'] != expected:
            raise ValueError('Missing verified combined MicroBooNE ' + mode + ' fit.')
    label = 'Standalone GUMPLE / ' + variant
    by_study[MEASUREMENT_COMBINED] = combined
    sources = [(label, followup if name == MEASUREMENT_COMBINED else campaign,
                [dict(by_study[name], display_name=MEASUREMENT_LABELS[name])])
               for name in MEASUREMENT_ORDER]
    return label, sources, plan


def dec2_fit_table(pdf, summaries, studies, label, title, ensembles, assessments=None):
    headers = ['Study', 'χ² no osc', 'χ² osc', 'Δχ²', 'p syst', 'p stat+syst']
    widths = [.38, .124, .124, .124, .124, .124]
    data = [[study_name(studies[row['key']]), format_chi(row['chi2_noosc']),
             format_chi(row['chi2_osc']), format_chi(row['delta_chi2']),
             tail_label(row, 'p_syst'), tail_label(row, 'p_stat_syst')] for row in summaries]
    if assessments is not None:
        headers += ['Flagged for', 'Largest pull', 'Top-10 pull categories']
        widths = [.235, .073, .073, .067, .076, .079, .103, .168, .126]
        for cells, item in zip(data, assessments):
            strongest = item['strongest']
            pull = '—' if strongest is None else '{} ({:+.2f}σ, {})'.format(
                short_label(strongest['label'], 21), strongest['pull'], MODE_TITLES[strongest['mode']])
            cells.extend([', '.join(item['flags']) or '—', pull, item['categories'] or '—'])
    size = (16.4 if assessments is not None else 14.4, max(8.1, 2 + .21 * (len(data) + 1)))
    subtitle = '{:,} studies  /  {:,} nominal FC toys per mode'.format(len(data), len(ensembles['syst_only']))
    fig = page(title, subtitle, size=size, treatment=label)
    height = min(.75, .34 * (len(data) + 1) / size[1])
    table = make_table(fig.add_axes([.065, .851 - height, .88, height]), headers, data, widths,
                       fontsize=9 if assessments is not None else 11)
    for i, row in enumerate(summaries, 1):
        if row['p_syst'] is not None and row['p_syst'] < FC_FLAG_THRESHOLDS['p_syst']:
            table[i, 4].get_text().set_weight('bold')
            table[i, 4].get_text().set_color('#8f432b')
    note = 'Δχ² = χ²(no osc) − χ²(osc). Bold marks p syst < 0.75. <1/N marks zero exceedances.'
    if assessments is not None:
        note += ' Flags use ' + FC_FLAG_LABEL + ', or |pull| > 0.8σ. Top-10 categories appear at three or more entries.'
    finish(pdf, fig, note)


def dec2_delta_page(pdf, summaries, studies, label):
    names = [study_display_short(studies[row['key']]) for row in summaries]
    positions = np.arange(len(names))
    fig = page('Observed Δχ² by study', 'Difference between the two profile minima',
               size=(14.4, max(8.1, 2.2 + .19 * len(names))), treatment=label)
    ax = fig.add_axes([.31, .13, .62, .72])
    ax.axvline(0, color='#879baa', linewidth=1)
    ax.axvline(1, color=MUTED, linestyle=':', label='Δχ² = 1')
    colors = ['#8f432b' if row['study'] == 'minerva_3dqelike' else
              '#71466f' if row['study'] == MEASUREMENT_COMBINED else '#126782' for row in summaries]
    delta_values = [row['delta_chi2'] for row in summaries]
    ax.scatter(delta_values, positions, color=colors, s=25, zorder=3)
    lo, hi = min(0, *delta_values), max(1, *delta_values)
    pad = max(.06, .06 * (hi - lo))
    ax.set_xlim(lo - pad, hi + pad)
    ax.set_xlabel('χ²(no osc) − χ²(osc)')
    ax.set_yticks(positions)
    ax.set_yticklabels(names, fontsize=9)
    ax.set_ylim(len(names) - .5, -.5)
    ax.legend(loc='best', fontsize=8, frameon=False)
    ax.grid(axis='x', alpha=.17)
    finish(pdf, fig)


def study_display_short(row):
    return row.get('short_name') or study_name(row)


def dec2_ensembles(run, variant, require_10k):
    if read_manifest(run / 'comparison.json').get('fc_toys') == 10000:
        ensembles, provenance = load_nominal_ensembles(run, variant, 'v11')
        if set(ensembles) == set(FC_MODES):
            return ensembles, provenance
    receipts = run / 'followup_10k_ub' / 'nominal_fc'
    has_10k = all((receipts / mode / 'SUCCESS.json').is_file() for mode in FC_MODES)
    if has_10k or require_10k:
        _, plan = dec2_followup_plan(run, variant)
        ensembles, provenance = load_nominal_ensembles(run, variant, 'v11', 10000, plan)
        if set(ensembles) == set(FC_MODES):
            return ensembles, provenance
        if require_10k:
            raise ValueError('This report requires both verified 10,000-toy Dec2 FC ensembles.')
    ensembles, provenance = load_nominal_ensembles(run, variant, 'v11')
    if set(ensembles) != set(FC_MODES):
        raise ValueError('The report requires both verified Dec2 nominal toy ensembles.')
    return ensembles, provenance


def subgroup_pulls(results, label, studies):
    peak = {}
    columns = []
    for mode in MODES:
        for key in studies:
            fit = results[label, key, mode]
            by_name = {}
            for pull in fit['pulls']:
                name = pull['parameter']
                if name not in by_name or abs(pull['pull']) > abs(by_name[name]['pull']):
                    by_name[name] = pull
                if name not in peak or abs(pull['pull']) > abs(peak[name]['pull']):
                    peak[name] = pull
            columns.append((mode, key, by_name))
    top = sorted(peak, key=lambda name: (-abs(peak[name]['pull']), name))[:20]
    return top, peak, columns


def subgroup_pull_page(pdf, out, studies, results, label, group):
    top, peak, columns = subgroup_pulls(results, label, studies)
    if not top:
        raise ValueError('No nuisance pulls are available for the ' + group + ' matrix.')
    names = display_labels({name: peak[name]['label'] for name in top})
    matrix = np.asarray([[pulls.get(name, {}).get('pull', np.nan)
                          for _, _, pulls in columns] for name in top])
    noosc, osc = np.split(matrix, len(MODES), axis=1)
    use_osc = np.isfinite(osc) & (~np.isfinite(noosc) | (np.abs(osc) > np.abs(noosc)))
    shown = np.where(use_osc, osc, noosc)
    scale = max(1., *(abs(peak[name]['pull']) for name in top))
    cmap = plt.get_cmap('coolwarm').copy()
    cmap.set_bad('#e5ebf0')

    fig = page('Top {} {}-study pulls'.format(len(top), group),
               'Each cell shows the larger absolute pull from the two fits, with its sign',
               size=(max(14.4, 10 + .20 * len(studies)), 8.1), treatment=label)
    ax = fig.add_axes([.275, .28, .466, .54])
    im = ax.imshow(shown, interpolation='nearest', aspect='auto', cmap=cmap, vmin=-scale, vmax=scale)
    short_names = [study_display_short(row) for row in studies.values()]
    ax.set_xticks(range(len(studies)))
    ax.set_xticklabels(short_names, fontsize=8.2, rotation=90 if len(studies) > 10 else 45,
                       ha='center' if len(studies) > 10 else 'right')
    ax.set_yticks(range(len(top)))
    ax.set_yticklabels([short_label(names[name], 54) for name in top], fontsize=8.5)
    if len(studies) <= 24:
        for i, j in np.ndindex(shown.shape):
            value = shown[i, j]
            if np.isfinite(value):
                ax.text(j, i, '{:+.2f}'.format(0. if abs(value) < .005 else value),
                        ha='center', va='center', fontsize=7.2, color='white' if abs(value) > .77*scale else NAVY)
    colorbar = fig.colorbar(im, cax=fig.add_axes([.755, .37, .01, .36]))
    colorbar.ax.tick_params(labelsize=8)
    colorbar.ax.set_title('σ', fontsize=9)

    categories = Counter(PULL_SUMMARY_CATEGORY.get(peak[name]['category'], 'unclassified') for name in top)
    captions = {'xsec': 'Cross section', 'FSI': 'FSI / transport', 'flux': 'Flux',
                'detector': 'Detector response', 'norm/bkg': 'Normalization / backgrounds',
                'MC stat': 'MC statistics', 'unclassified': 'Unclassified'}
    tick_labels = dict(captions, detector='Detector', **{'norm/bkg': 'Norm. / bkg.', 'MC stat': 'MC stat.'})
    ranked = sorted(categories, key=lambda name: (-categories[name], name))
    counts = [categories[name] for name in ranked]
    bars_ax = fig.add_axes([.831, .33, .139, .41])
    bars_ax.set_title('Nuisance categories', fontsize=11, color=NAVY, loc='left')
    bars = bars_ax.bar(range(len(ranked)), counts, color=COLORS['noosc'], width=.68)
    bars_ax.set_xticks(range(len(ranked)))
    bars_ax.set_xticklabels([tick_labels[name] for name in ranked], fontsize=8, rotation=55, ha='right')
    bars_ax.set_ylim(0, max(counts) + 1.4)
    bars_ax.set_yticks(range(0, max(counts) + 1, 2 if max(counts) > 8 else 1))
    bars_ax.tick_params(axis='y', labelsize=8)
    bars_ax.bar_label(bars, padding=3, color=NAVY, fontsize=9)
    bars_ax.grid(axis='y', alpha=.16)
    finish(pdf, fig, 'Dials are ranked by their largest absolute pull across the report. '
           'Bars count the categories of those same dials. Gray cells indicate unavailable pulls.')

    # Preserve the separate fits in the numeric export.
    column_names = [studies[key]['study'] + '_' + mode for mode, key, _ in columns]
    write_csv(out / 'top20_pulls.csv', ['parameter', 'label', 'category', 'max_abs_pull', *column_names],
              [dict(parameter=name, label=peak[name]['label'], category=peak[name]['category'],
                    max_abs_pull=abs(peak[name]['pull']), **{
                        col: value if np.isfinite(value) else None
                        for col, value in zip(column_names, matrix[i])})
               for i, name in enumerate(top)])
    write_csv(out / 'pull_category_counts.csv', ['category', 'count'],
              [dict(category=captions[name], count=categories[name]) for name in ranked])


def subgroup_pvalue_page(pdf, summaries, ensembles, label, group, short_names):
    toys = len(ensembles['syst_only'])
    count = len(summaries)
    legend_columns = 5 if count > 14 else 3
    legend_rows = math.ceil((count + len(FC_MODES)) / legend_columns)
    bottom = .17 + .016 * legend_rows
    fig = page(group.capitalize() + '-study p-values',
               'Nominal Feldman–Cousins ensembles, {:,} toys per mode'.format(toys),
               size=(16.4 if count > 24 else 14.4, max(8.1, 4 + .21 * count)), treatment=label)
    ax = fig.add_axes([.09, bottom, .48, .82 - bottom])
    p_axis = fig.add_axes([.76, bottom, .195, .82 - bottom])
    observed = [row['delta_chi2'] for row in summaries]
    handles = draw_fc_histograms(ax, ensembles, observed, linear=True, legend=False)
    palette = plt.get_cmap('tab20').colors
    styles = ('--', ':', '-.')
    for i, (value, name) in enumerate(zip(observed, short_names)):
        color = palette[i % len(palette)]
        style = styles[(i // len(palette)) % len(styles)]
        draw_fc_study_line(ax, value, color, style)
        if value > FC_PLOT_MAX:
            name += ' (Δχ² ' + format_chi(value) + ')'
        handles.append(Line2D([], [], color=color, ls=style, label=name))
    fig.legend(handles=handles, loc='lower left', bbox_to_anchor=(.065, .057),
               ncol=legend_columns, fontsize=8.5, frameon=False)
    p_axis.set_title('Empirical p-values', loc='left', color=NAVY)
    positions = np.arange(count)
    for j, (_, (_, _, field, color)) in enumerate(FC_MODES.items()):
        for i, row in enumerate(summaries):
            p = row[field]
            if p is None:
                continue
            marker = '<' if row[field + '_exceedances'] == 0 else ('o' if j == 0 else 'D')
            x = 1 / row[field + '_toys'] if marker == '<' else p
            p_axis.plot(x, i + (-.13 if j == 0 else .13), marker=marker, fillstyle='none',
                        color=color, markersize=5.2, linestyle='none')
    p_axis.set_xlim(-.03, 1.03)
    p_axis.set_ylim(count-.5, -.5)
    p_axis.set_yticks(positions)
    p_axis.set_yticklabels(short_names, fontsize=8.1)
    for tick, row in zip(p_axis.get_yticklabels(), summaries):
        if row['p_syst'] is not None and row['p_syst'] < FC_FLAG_THRESHOLDS['p_syst']:
            tick.set_weight('bold')
    p_axis.set_xlabel('Nominal-toy upper-tail p-value')
    p_axis.grid(axis='x', alpha=.18)
    finish(pdf, fig, 'Bold names mark p syst < 0.75. Triangles mark zero exceedances at the 1/{:,} bound. '.format(toys)
           + FC_PLOT_NOTE)


def subgroup_sources(run, variant, scope):
    label = 'Standalone GUMPLE / ' + variant
    if scope == 'measurement':
        _, sources, _ = measurement_sources(run, variant)
        return 'Measurement-based', 'measurement', MEASUREMENT_LABELS, {}, sources
    if scope == 'intramodel':
        return 'Intra-model', 'intra-model', INTRAMODEL_LABELS, {}, intramodel_sources(run, variant)
    campaign, rows = standalone_dec2_rows(run, variant)
    if scope == 'flux':
        sources = [(label, campaign, selected_dec2_rows(rows, FLUX_LABELS, 'Flux'))]
        return 'Flux', 'flux', FLUX_LABELS, dict(zip(FLUX_LABELS, FLUX_SHORT_LABELS)), sources
    direct = dict(THEORY_LABELS, **LOW_Q2_LABELS)
    sources = [(label, campaign, selected_dec2_rows(rows, direct, 'Theory'))]
    sources += pion_sources(run, variant, PION_LABELS, rows['nominal'])
    abbreviations = dict(zip(direct, ('Asymmetric MEC', 'CCQE correction', 'QE axial FF',
                                    'Low-Q² pre-FSI', 'Low-Q² post-FSI')))
    abbreviations.update({name: caption.replace('Reinteraction', 'Reint.') for name, caption in PION_LABELS.items()})
    return 'Theory-based', 'theory', dict(direct, **PION_LABELS), abbreviations, sources


def labeled_subgroup(run, variant, scope):
    title, group, captions, short_names, sources = subgroup_sources(run, variant, scope)
    named = [(treatment, source, [dict(row, display_name=captions[row['study']],
                                       short_name=short_names.get(row['study'], captions[row['study']]))
                                  for row in rows]) for treatment, source, rows in sources]
    return title, group, named


def complete_dec2_profiles(sources, group):
    studies, results = collect(sources)
    incomplete = [key + '/' + mode for (_, key, mode), fit in results.items() if fit['state'] != 'complete']
    if incomplete:
        raise ValueError('Unverified ' + group + ' profiles: ' + ', '.join(incomplete))
    return studies, results


def dec2_summary_pages(pdf, out, summaries, studies, results, label, title, group, ensembles):
    assessments = list(flag_studies(summaries, results, label)) if group == 'overall' else None
    dec2_fit_table(pdf, summaries, studies, label, title, ensembles, assessments)
    subgroup_pull_page(pdf, out, studies, results, label, group)
    subgroup_pvalue_page(pdf, summaries, ensembles, label, group,
                         [study_display_short(studies[row['key']]) for row in summaries])
    if group != 'flux':
        dec2_delta_page(pdf, summaries, studies, label)


def render_subgroup(run, variant, out, scope, banks):
    ensembles, provenance = banks
    title, group, sources = labeled_subgroup(run, variant, scope)
    label = sources[0][0]
    studies, results = complete_dec2_profiles(sources, group)
    if out.exists():
        raise ValueError('Output already exists: ' + str(out))
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.' + scope + '_', dir=str(out.parent)) as temporary:
        stage = Path(temporary) / 'report'
        stage.mkdir()
        scoped = dict(provenance, scope='measurement_based' if scope == 'measurement' else scope,
                      missing=[], internal_blocked={})
        summaries = export_data(stage, results, sources, ensembles, scoped)
        with PdfPages(stage / 'summary.pdf') as pdf:
            dec2_summary_pages(pdf, stage, summaries, studies, results, label,
                               'GUMPLE ' + title.lower() + ' fake-data studies', group, ensembles)
        stage.rename(out)
    if any(not fit['pulls'] for fit in results.values()):
        print('WARNING: Some {} pulls could not be read. See fit_coverage.csv.'.format(group), file=sys.stderr)


def render_dec2_overall(run, variant, out, banks):
    ensembles, provenance = banks
    label = 'Standalone GUMPLE / ' + variant
    campaign, base = standalone_dec2_rows(run, variant)
    controls = [dict(row, display_name=DEC2_CONTROL_LABELS[row['study']])
                for row in selected_dec2_rows(base, DEC2_CONTROL_LABELS, 'Control')]
    sections = {'Controls': [(label, campaign, controls)]}
    for scope in DEC2_SUBGROUPS:
        title, _, sources = labeled_subgroup(run, variant, scope)
        sections[title] = sources
    section_by_study = {}
    for title, sources in sections.items():
        for _, _, rows in sources:
            for row in rows:
                name = row['study']
                if name in section_by_study:
                    raise ValueError('Duplicate study in overall report: ' + name)
                section_by_study[name] = title
    # Include any other completed studies in the original Dec2 plan.
    excluded = set(provenance.get('excluded_studies', ()))
    other = [row for name, row in base.items() if name not in section_by_study and name not in excluded]
    if other:
        title = 'Other studies'
        sections[title] = [(label, campaign, other)]
        section_by_study.update((row['study'], title) for row in other)
    sources = [source for section in sections.values() for source in section]
    studies, results = complete_dec2_profiles(sources, 'overall Dec2')
    scoped = dict(provenance, scope='overall', sections=section_by_study,
                  missing=[name for name in provenance['missing'] if name not in section_by_study],
                  internal_blocked={name: reason for name, reason in provenance['internal_blocked'].items()
                                    if name not in section_by_study})
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.dec2_overall_', dir=str(out.parent)) as temp:
        stage = Path(temp) / 'report'
        stage.mkdir()
        summaries = export_data(stage, results, sources, ensembles, scoped)
        with PdfPages(stage / 'summary.pdf') as pdf:
            dec2_summary_pages(pdf, stage, summaries, studies, results, label,
                               'GUMPLE overall fake-data summary', 'overall', ensembles)
        stage.rename(out)
    if any(not fit['pulls'] for fit in results.values()):
        print('WARNING: Some pulls could not be read. See fit_coverage.csv.', file=sys.stderr)


def render_dec2_subgroups(run, variant, out, scope):
    if out.exists():
        raise ValueError('Output already exists: ' + str(out))
    banks = dec2_ensembles(run, variant, require_10k=scope != 'measurement')
    if scope == 'all-subgroups':
        out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.dec2_subgroups_', dir=str(out.parent)) as temp:
            stage = Path(temp) / 'reports'
            for group in DEC2_SUBGROUPS:
                render_subgroup(run, variant, stage / group, group, banks)
            stage.rename(out)
        reports = [out / group for group in DEC2_SUBGROUPS]
    else:
        if scope == 'overall':
            render_dec2_overall(run, variant, out, banks)
        else:
            render_subgroup(run, variant, out, scope, banks)
        reports = [out]
    for folder in reports:
        print('SUMMARY', folder / 'summary.pdf', flush=True)
        print('FIT TABLE', folder / 'summary.csv', flush=True)


def share_v11(run, variants, out):
    archive = out.with_name(out.name + '.zip')
    if out.exists() or archive.exists():
        raise ValueError('Results directory or ZIP already exists: ' + str(out))
    out.parent.mkdir(parents=True, exist_ok=True)
    manifest = read_manifest(run / 'comparison.json')
    with tempfile.TemporaryDirectory(prefix='.guspimple_share_', dir=str(out.parent)) as temporary:
        stage = Path(temporary) / out.name
        stage.mkdir()
        index = []

        def include(source, relative, expected=None):
            target = stage / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            digest = sha(target)
            if expected is not None and expected != digest:
                raise ValueError('Copied artifact differs from its run receipt: ' + str(source))
            index.append(dict(path=str(relative), aurora_source=str(source), sha256=digest))

        def include_attempt(receipt, relative):
            receipt = receipt.resolve()
            record = read_json(receipt)
            attempt = Path(record['directory']).resolve()
            if receipt.parent not in attempt.parents:
                raise ValueError('Unexpected result attempt directory in ' + str(receipt))
            include(receipt, relative / receipt.name)
            checksums = {Path(path).resolve(): digest for path, digest in record['files'].items()}
            for source, digest in sorted(checksums.items()):
                if source.parent == attempt and source.suffix in ('.root', '.pdf', '.csv', '.txt', '.log', '.json'):
                    include(source, relative / source.name, digest)
            for source in sorted(attempt.iterdir()):
                if (not source.is_file() or source.is_symlink() or source.resolve() in checksums
                        or (source.suffix not in ('.pdf', '.csv', '.txt') and source.name != 'command.json')):
                    continue
                include(source, relative / source.name)

        for filename in ('fit_summary.csv', 'fc_summary.csv'):
            include(run / filename, Path(filename))
        provenance = Path('provenance')
        for filename in ('comparison.json', 'comparison.sha256', 'jobs.json', 'run_guspimple_v11_fd.py'):
            source = run / filename
            include(source, provenance / filename, manifest['hashes'].get(str(source)))

        for variant in variants:
            folder = run / variant
            plot_dir = stage / 'plots'
            if len(variants) > 1:
                plot_dir /= variant
            sources, results = render_report(folder / 'campaign', plot_dir, [], (run, variant, 'v11'),
                                             require_complete=True)
            raw = Path('results') / variant
            for label, _, rows in sources:
                for row in rows:
                    for mode in MODES:
                        receipt = Path(results[label, row['key'], mode]['receipt'])
                        include_attempt(receipt, raw / 'profiles' / row['key'] / mode)
            for mode in FC_MODES:
                include_attempt(folder / 'nominal_fc' / mode / 'SUCCESS.json', raw / 'nominal_fc' / mode)
            for name in ('source.xml', 'nominal.xml', 'external_weights.xml', 'recipe.json',
                         'campaign/plan.json', 'campaign/plan.sha256', 'xml_audit.json',
                         'internal_injections.json', 'audit/study_summary.csv',
                         'audit/weight_coverage.csv', 'audit/provenance.json'):
                source = folder / name
                if source.is_file():
                    include(source, provenance / variant / name, manifest['hashes'].get(str(source)))
            for source in sorted(folder.glob('*.out')) + sorted(folder.glob('*.pbs')):
                include(source, provenance / variant / 'pbs' / source.name)

        skipped = ['{}: {}'.format(variant, ', '.join(manifest['details'][variant]['missing']) or 'none')
                   for variant in variants]
        unmapped = ['{}: {}'.format(variant, ', '.join(manifest['details'][variant].get('internal_blocked', {})) or 'none')
                    for variant in variants]
        title = ('Standalone GUMPLE' if manifest.get('analysis') == 'GUMPLE' else 'GUSPIMPLE v11')
        (stage / 'README.txt').write_text('\n'.join([
            title + ' fake-data results', '', 'PROfit commit ' + manifest['commit'],
            'Start with plots/summary.pdf (under each variant folder for a multi-variant report).',
            'Individual study PDFs and machine-readable plot data are also under plots/.',
            'fit_summary.csv has the no-oscillation and oscillation minima and their difference.',
            'fc_summary.csv has nominal p-values and critical Delta chi-squared values.',
            'Each nominal FC ensemble contains {:,} throws.'.format(manifest.get('fc_toys', 1000)),
            'results/ contains verified profile and FC outputs with their receipts.',
            'provenance/source_files.csv maps the original Aurora paths to paths in this bundle.',
            'The original run receipts retain their Aurora paths.', '',
            'Studies skipped because external weights could not be verified:', *skipped, '',
            'Studies skipped because internal dials could not be mapped:', *unmapped, '',
            'Excluded by the campaign plan: ' + (', '.join(manifest.get('excluded_studies', [])) or 'none'), '']))
        write_csv(stage / provenance / 'source_files.csv', ['path', 'aurora_source', 'sha256'], index)
        members = sorted(path.relative_to(stage) for path in stage.rglob('*') if path.is_file())
        (stage / 'SHA256SUMS').write_text(''.join(f'{sha(stage / path)}  {path}\n' for path in members))
        staged_archive = Path(temporary) / archive.name
        with zipfile.ZipFile(staged_archive, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=4) as output:
            for relative in members + [Path('SHA256SUMS')]:
                output.write(stage / relative, arcname=str(Path(out.name) / relative))
        with zipfile.ZipFile(staged_archive) as output:
            bad = output.testzip()
            if bad:
                raise ValueError('ZIP verification failed for ' + bad)
        stage.rename(out)
        staged_archive.rename(archive)
    print('SHARE DIRECTORY', out, flush=True)
    print('SHARE ZIP', archive, flush=True)
    if len(variants) == 1:
        print('SUMMARY', out / 'plots/summary.pdf', flush=True)


def main():
    parser = argparse.ArgumentParser(prog='./plot_stuff.sh', description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--campaign', type=Path, help='Campaign or detector-comparison folder')
    source.add_argument('--old', action='store_true', help='Plot the old linked/unlinked GUSPIMPLE runs')
    source.add_argument('--v8', action='store_true', help='V8 fake-data fits with their nominal FC toy banks')
    source.add_argument('--v11', action='store_true', help='Latest v11 fake-data campaign and nominal FC toys')
    parser.add_argument('--detector', choices=DETECTOR_VARIANTS, help='V8 detector treatment (default: both as separate reports)')
    parser.add_argument('--out', type=Path, help='New output folder (default: CAMPAIGN/plots/TIMESTAMP)')
    parser.add_argument('--study', action='append', default=[], help='Repeat to select individual studies')
    parser.add_argument('--share', action='store_true', help='Build a v11 results directory and a verified ZIP')
    report = parser.add_mutually_exclusive_group()
    report.add_argument('--measurement', dest='subgroup', action='store_const', const='measurement',
                        help='Build the Dec2 measurement-based report')
    report.add_argument('--flux', dest='subgroup', action='store_const', const='flux',
                        help='Build the Dec2 flux report')
    report.add_argument('--theory', dest='subgroup', action='store_const', const='theory',
                        help='Build the Dec2 theory report, including all pion variations')
    report.add_argument('--intramodel', dest='subgroup', action='store_const', const='intramodel',
                        help='Build the Dec2 intra-model report')
    report.add_argument('--all-subgroups', dest='subgroup', action='store_const', const='all-subgroups',
                        help='Build all four Dec2 reports with the same verified 10,000-toy ensembles')
    report.add_argument('--overall', dest='subgroup', action='store_const', const='overall',
                        help='Build the overall Dec2 summary with both verified 10,000-toy ensembles')
    args = parser.parse_args()
    try:
        global np, plt, PdfPages, Line2D, uproot
        import numpy as np
        import matplotlib
        matplotlib.use('Agg')
        import matplotlib.pyplot as plt
        from matplotlib.backends.backend_pdf import PdfPages
        from matplotlib.lines import Line2D
        import uproot
        if args.subgroup:
            if args.old or args.v8 or args.v11 or args.detector or args.study or args.share:
                raise ValueError('Choose --' + args.subgroup + ' with an optional --campaign or --out.')
            pointer = Path.home() / 'latest_gumple_dec2_fd.txt'
            run = args.campaign or Path(pointer.read_text().strip())
        elif args.v8 or args.v11:
            revision = 'v8' if args.v8 else 'v11'
            pointer = Path.home() / ('latest_guspimple_' + revision + '_fd.txt')
            run = Path(pointer.read_text().strip())
        else:
            run = OLD_RELAUNCH if args.old else args.campaign or latest_run(Path.cwd().resolve())
        run = run.expanduser().resolve()
        print('CAMPAIGN', run, flush=True)
        stamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%fZ')
        v11_root, v11_choices = select_v11_run(run)
        if args.subgroup:
            if v11_root is None or len(v11_choices) != 1:
                raise ValueError('Select one standalone Dec2 campaign for --' + args.subgroup + '.')
            out = args.out or v11_root / 'plots' / (args.subgroup + '_' + stamp)
            render_dec2_subgroups(v11_root, v11_choices[0], out.expanduser().resolve(), args.subgroup)
            return 0
        if v11_root is not None:
            if args.detector or args.v8:
                raise ValueError('V11 reports follow the selected XML variant. Use --campaign to select its directory.')
            if args.share:
                if args.study:
                    raise ValueError('Use --share without --study for the complete run bundle.')
                out = args.out or v11_root / (v11_root.name + '_share_' + stamp)
                share_v11(v11_root, v11_choices, out.expanduser().resolve())
            else:
                out = (args.out or v11_root / 'plots' / ('fd_fc_' + stamp)).expanduser().resolve()
                for variant in v11_choices:
                    child_out = out if len(v11_choices) == 1 else out / variant
                    render_report(v11_root / variant / 'campaign', child_out, args.study,
                                  (v11_root, variant, 'v11'))
            return 0
        if args.v11 or args.share:
            raise ValueError('No v11 campaign at ' + str(run))

        v8_root, detected_variant = select_v8_run(run)
        if v8_root is None:
            if args.v8 or args.detector:
                raise ValueError('No v8 detector campaign at ' + str(run))
            out = (args.out or run / 'plots' / stamp).expanduser().resolve()
            render_report(run, out, args.study)
            return 0

        if args.detector and detected_variant and args.detector != detected_variant:
            raise ValueError('--detector disagrees with the selected campaign directory')
        preferred = args.detector or detected_variant
        variants = [preferred] if preferred else DETECTOR_VARIANTS
        out = (args.out or v8_root / 'plots' / ('fd_fc_' + stamp)).expanduser().resolve()
        if out.exists():
            raise ValueError('Output already exists: ' + str(out))
        failures = []
        for variant in variants:
            child_out = out if preferred else out / variant
            try:
                render_report(v8_root / variant / 'campaign', child_out, args.study, (v8_root, variant, 'v8'))
            except (OSError, KeyError, TypeError, ValueError) as error:
                print('ERROR: Detector {}: {}'.format(variant, error), file=sys.stderr)
                failures.append(variant)
        if len(failures) == len(variants):
            return 1
        if failures:
            print('WARNING: Partial report at {}. Missing {}.'.format(out, ', '.join(failures)), file=sys.stderr)
        else:
            print('REPORT DIRECTORY', out, flush=True)
        return 0
    except (ImportError, OSError, KeyError, TypeError, ValueError) as error:
        print('ERROR:', error, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
GUMP_PLOTTER_PYTHON
