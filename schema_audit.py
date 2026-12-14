"""Read-only MCP schema capture and explicit baseline management."""
import argparse
import ast
import hashlib
import json
import re
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import mtquant_server as backend

ROOT = Path(__file__).resolve().parent
AUDIT = ROOT / 'schema_audit'
BASELINE = AUDIT / 'baseline.json'
SECTIONS = 'portfolio leg strike_selection action_spec value_with_flag target_lock_trail sl_trail combined_action underlying_range_breakout leg_range_breakout strategy_range_breakout reexecute_settings reentry_settings wait_and_trade_settings dynamic_hedge_settings positional_settings btst_stbt_settings order_slicing premium_comparison_monitoring underlying_gap_conditions legs_pnl_cap exit_settings condition_guards'.split()


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding='utf-8')
    temp.replace(path)


def code_contract():
    files, functions, calls = {}, [], []
    for path in sorted(ROOT.iterdir()):
        if path.suffix not in {'.py', '.html', '.bat'} or path.name.startswith('test_'):
            continue
        source = path.read_text(encoding='utf-8-sig')
        files[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
        if path.suffix != '.py':
            continue
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                functions.append({'file': path.name, 'line': node.lineno, 'name': node.name, 'parameters': ast.unparse(node.args)})
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in {'call', 'resolve_tool', '_direct_call', 'describe_config_fields'}:
                calls.append({'file': path.name, 'line': node.lineno, 'expression': ast.unparse(node)})
    return {'required_tool_groups': {k: list(v) for k, v in backend.REQUIRED_TOOL_GROUPS.items()},
            'source_sha256': files, 'python_functions': functions, 'mcp_call_sites': calls,
            'scope': 'Static Python function signatures and MCP call expressions; source files included for dynamic payload and UI review.'}


def capture(mt):
    snapshot = {'format_version': 1, 'captured_at': datetime.now(timezone.utc).isoformat(),
                'tools': {}, 'config_sections': {}, 'errors': [], 'code_contract': code_contract()}
    try:
        mt.start()
        snapshot['server'] = mt.initialize()
        mt.list_tools(refresh=True)
        raw = mt._raw_tools
        snapshot['entry_points'] = raw
        snapshot['tools'] = {t['name']: t for t in raw}
        if {'list_toolsets', 'describe_tool', 'call_tool'} <= mt._direct_tools:
            groups = mt._direct_call('list_toolsets', {})
            snapshot['toolsets'] = groups
            names = sorted({n for g in groups['toolsets'] for n in g['tools']})
            for start in range(0, len(names), 10):
                batch = names[start:start + 10]
                print(f'Downloading tool schemas {start + 1}-{start + len(batch)} of {len(names)}...', flush=True)
                try:
                    result = mt._direct_call('describe_tool', {'names': batch})
                    found = set()
                    for item in result['tools']:
                        schema = item.get('input_schema', item.get('inputSchema'))
                        if item.get('name') in batch and isinstance(schema, dict):
                            found.add(item['name'])
                            snapshot['tools'][item['name']] = dict(item, inputSchema=schema)
                            snapshot['tools'][item['name']].pop('input_schema', None)
                    if set(batch) - found:
                        raise ValueError('Schemas missing: ' + ', '.join(sorted(set(batch) - found)))
                except Exception as exc:
                    snapshot['errors'].append({'tools': batch, 'error': str(exc)})
        sections = set(SECTIONS)
        description = snapshot['tools'].get('describe_config_fields', {}).get('description', '')
        match = re.search(r'nested object:\s*(.*?)\.\s*An object', description, re.S)
        if match:
            sections.update(re.findall(r'\b[a-z][a-z_]+\b', re.sub(r'\([^)]*\)', '', match.group(1))))
        pending = sorted(sections)
        while pending:
            section = pending.pop(0)
            print('Downloading config fields: ' + section, flush=True)
            fields, offset, total = [], 0, None
            try:
                while True:
                    page = mt._direct_call('describe_config_fields', {'section': section, 'limit': 100, 'offset': offset})
                    rows = page['fields']
                    total = page['total_matching']
                    if not isinstance(rows, list) or not isinstance(total, int):
                        raise ValueError('Invalid config field pagination')
                    if not rows and offset < total:
                        raise ValueError('Incomplete config field pagination')
                    existing = {f['name'] for f in fields}
                    if any(f['name'] in existing for f in rows):
                        raise ValueError('Repeated config field page')
                    fields.extend(rows)
                    offset += len(rows)
                    if offset >= total:
                        break
                snapshot['config_sections'][section] = {f['name']: f for f in fields}
                # New nested object types can introduce sections absent from old descriptions.
                for field in fields:
                    kind = str(field.get('type', '')).removesuffix('[]').rstrip('?')
                    if '_' in kind and re.fullmatch('[a-z][a-z_]+', kind) and kind not in sections:
                        sections.add(kind)
                        pending.append(kind)
            except Exception as exc:
                snapshot['errors'].append({'section': section, 'error': str(exc)})
                snapshot['config_sections'][section] = {f['name']: f for f in fields}
    except Exception as exc:
        snapshot['errors'].append({'stage': 'connection/discovery', 'error': str(exc)})
    finally:
        mt._force_close_process()
    snapshot['complete'] = not snapshot['errors']
    return snapshot


def differences(before, after, path=''):
    result = []
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(before.keys() | after.keys()):
            child = path + '/' + key.replace('~', '~0').replace('/', '~1')
            if key not in before:
                result.append({'path': child, 'change': 'added', 'after': after[key]})
            elif key not in after:
                result.append({'path': child, 'change': 'removed', 'before': before[key]})
            else:
                result.extend(differences(before[key], after[key], child))
    elif before != after:
        result.append({'path': path, 'change': 'changed', 'before': before, 'after': after})
    return result


def compare(baseline, latest):
    changes = differences({k: baseline.get(k, {}) for k in ('tools', 'config_sections', 'code_contract')},
                          {k: latest.get(k, {}) for k in ('tools', 'config_sections', 'code_contract')})
    groups = latest['code_contract']['required_tool_groups']
    used = {n for names in groups.values() for n in names}
    for item in changes:
        parts = item['path'].split('/')
        item['used_tool'] = len(parts) > 2 and parts[1] == 'tools' and parts[2] in used
    return {'comparison_valid': bool(baseline.get('complete') and latest['complete']),
            'changes': changes, 'missing_required_tools': {k: v for k, v in groups.items() if not any(n in latest['tools'] for n in v)}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--set-baseline', action='store_true', help='Explicitly accept a complete live snapshot as baseline, archiving the old baseline.')
    parser.add_argument('--startup', action='store_true', help='Capture on first launch or server version change; promote baseline only after ZIP verification.')
    args = parser.parse_args()
    baseline = json.loads(BASELINE.read_text(encoding='utf-8')) if BASELINE.exists() else None
    if args.startup and baseline and baseline.get('complete'):
        mt = backend.MTQuant(backend.MCP_EXE)
        try:
            mt.start()
            server = mt.initialize()
            if not server.get('version'):
                raise RuntimeError('MCP did not report a server version; baseline preserved.')
            previous = baseline.get('server', {})
            print('Baseline MCP version:', previous.get('version', 'unknown'))
            print('Current MCP version:', server['version'])
            if (previous.get('name'), previous.get('version')) == (server.get('name'), server['version']):
                print('MCP version unchanged. Keeping the saved baseline; no download needed.')
                return 0
            print('MCP version changed. Capturing schemas and preparing a comparison ZIP...')
        finally:
            mt._force_close_process()
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    folder = AUDIT / 'captures' / stamp
    latest = capture(backend.MTQuant(backend.MCP_EXE))
    if args.startup and not latest.get('server', {}).get('version'):
        latest['complete'] = False
        latest['errors'].append({'error': 'No server version returned; baseline cannot be accepted.'})
    write_json(folder / 'LATEST_SCHEMA.json', latest)
    write_json(folder / 'CODE_CONTRACT.json', latest['code_contract'])
    if baseline:
        write_json(folder / 'BASELINE_SCHEMA.json', baseline)
    comparison = compare(baseline, latest) if baseline else {'comparison_valid': False, 'changes': [], 'note': 'No full baseline exists yet.'}
    write_json(folder / 'CHANGES.json', comparison)
    lines = ['mtQuant schema capture', '', 'Complete: ' + str(latest['complete']),
             'Tools: ' + str(len(latest['tools'])), 'Config sections: ' + str(len(latest['config_sections'])),
             'Comparison valid: ' + str(comparison['comparison_valid']), 'Changes: ' + str(len(comparison['changes'])), '',
             'Partial captures are diagnostic evidence, not proof that tools/fields were removed.',
             'Only discovery/description operations were called; no trading or portfolio mutation tools were run.', '',
             'Changes to required tools are marked used_tool in CHANGES.json. Configuration changes need payload review.',
             'Tool schemas contain descriptions, input parameters, types, required fields, defaults and enums where the server provides them.',
             'Return contracts are captured as supplied by the server; undocumented implementation details cannot be exported.', '']
    lines.extend(f"{c['change']}: {c['path']}" for c in comparison['changes'])
    lines.extend('ERROR: ' + json.dumps(e) for e in latest['errors'])
    if args.set_baseline or args.startup:
        if latest['complete']:
            lines.append('This capture is eligible for baseline acceptance after the ZIP is verified.')
        else:
            lines.append('Baseline NOT changed: capture incomplete.')
    elif not baseline:
        lines.append('Run Set_Schema_Baseline.bat once to establish a full baseline.')
    (folder / 'SUMMARY.txt').write_text('\n'.join(lines), encoding='utf-8')
    output = AUDIT / ('mtquant_schema_changes_' + stamp + '.zip')
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(folder.iterdir()):
            archive.write(path, path.name)
        for name in latest['code_contract']['source_sha256']:
            archive.write(ROOT / name, 'PROJECT_SOURCE/' + name)
        legacy = ROOT / 'mcp_diagnostics' / 'baseline_schema.json'
        if legacy.exists():
            archive.write(legacy, 'DASHBOARD_BASELINE.json')
    with zipfile.ZipFile(output) as archive:
        if archive.testzip() is not None:
            raise RuntimeError('ZIP verification failed; baseline preserved.')
    if (args.set_baseline or args.startup) and latest['complete']:
        if baseline:
            write_json(AUDIT / 'baseline_history' / (stamp + '.json'), baseline)
        write_json(BASELINE, latest)
        print('Saved baseline MCP version:', latest.get('server', {}).get('version', 'unknown'))
        write_json(AUDIT / 'last_baseline_update.json', {'baseline_version': latest.get('server', {}).get('version'), 'report_zip': str(output), 'accepted_at': stamp})
    print('\nShare this ZIP:\n' + str(output))
    print('Capture complete.' if latest['complete'] else 'Capture incomplete. See SUMMARY.txt; baseline preserved.')
    return 0 if latest['complete'] else 1


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as exc:
        print('Schema audit failed:', exc, file=sys.stderr)
        sys.exit(1)
