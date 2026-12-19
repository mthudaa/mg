#!/usr/bin/env python3
"""Prepare a pinned local Avalon overlay from an explicitly downloaded archive.

Download https://codeload.github.com/AvalonSemiconductors/gf180mcu_as_sc_mcu7t3v3/tar.gz/fb59310eb0065cdcc0f8c678a546f3806fd7b48d
into the shared output tree, then select it explicitly with --archive.
The installer verifies the archive SHA256 and never changes the installed PDK.
"""

import argparse
from pathlib import Path
from mg.output_paths import _artifact_path, _output_destination, new_run_directory
from mg.standard_cells import prepare_avalon


def main(argv=None):
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', required=True)
    parser.add_argument(
        '--outdir', help='explicit output destination; default is a unique dependency run under output_root'
    )
    args = parser.parse_args(argv)
    archive = _artifact_path(args.archive, repository=root)
    outdir = (
        _output_destination(args.outdir, repository=root)
        if args.outdir is not None
        else new_run_directory('dependencies', 'avalon')
    )
    result = prepare_avalon(archive, root=root, outdir=outdir)
    print(result['overlay'])


if __name__ == '__main__':
    main()
