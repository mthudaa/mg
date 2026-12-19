#!/usr/bin/env python3
"""Qualify fixed and mixed pin constraints on inverter/OTA in both ring modes."""

import argparse
import json

from qualify_macros import output_path, qualify


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', required=True, help='repository-relative completed reference matrix')
    parser.add_argument('--out', required=True, help='fresh repository-relative output directory')
    args = parser.parse_args()
    baseline, destination = output_path(args.baseline), output_path(args.out)
    if destination.exists():
        parser.error('output directory exists; choose a fresh run')
    rows = []
    for design in ['inverter', 'ota_5t']:
        for mode in ['ordinary', 'dnwell']:
            candidates = list((baseline / design / mode).glob('*.interface.json'))
            if len(candidates) != 1:
                parser.error(f'baseline interface missing/ambiguous for {design}/{mode}')
            interface = json.loads(candidates[0].read_text())
            width, height = interface['bounds'][2:]
            fixed = {
                'outline': [width, height],
                'pins': {
                    p['name']: {'rect': p['rect'], 'layer': p['layer'], 'direction': p['direction']}
                    for p in interface['pins']
                },
            }
            signals = [p for p in interface['pins'] if p['direction'] not in ('power', 'ground')]
            hybrid = {
                'pins': {
                    signals[0]['name']: {'edge': 'W', 'layer': 'met4'},
                    signals[-1]['name']: {'edge': 'E'},
                }
            }
            for name, config in [('fixed', fixed), ('hybrid', hybrid)]:
                directory = destination / design / mode / name
                row = qualify(design, mode, directory, config)
                row['pin_mode'] = name
                (directory / 'requested-config.json').write_text(json.dumps(config, indent=2) + '\n')
                rows.append(row)
                (destination / 'summary.json').write_text(json.dumps(rows, indent=2, default=str) + '\n')
                print(
                    json.dumps(
                        {k: row.get(k) for k in ('design', 'guardring', 'pin_mode', 'status', 'error')}
                    ),
                    flush=True,
                )
    return 0 if all(r['status'] == 'PASS' for r in rows) else 1


if __name__ == '__main__':
    raise SystemExit(main())
