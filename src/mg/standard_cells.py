"""Reproducible project-local 3.3 V standard-cell overlay; native PDK untouched."""

import json
from pathlib import Path, PurePosixPath
import tarfile

from mg.composition import digest
from mg.output_paths import _artifact_path, _output_destination, _display_path

AVALON_COMMIT = 'fb59310eb0065cdcc0f8c678a546f3806fd7b48d'
AVALON_SHA256 = '91e6c15afe3b88342d32aefee46b51779b282462e3451840aaf6b858ff035208'
AVALON_REPOSITORY = 'https://github.com/AvalonSemiconductors/gf180mcu_as_sc_mcu7t3v3'
PROVIDER_CONFIG = 'libs.tech/librelane/gf180mcu_as_sc_mcu7t3v3/config.tcl'
CONFIG_SHA256 = 'b9bb0ec782e6c00b2fba804557be712409488a2d60e351a9d2a367d683cc7363'
ADDITION = '\n# MG pinned LibreLane 3.0.17 requires an explicit checked timing corner.\nset ::env(TIMING_VIOLATION_CORNERS) "nom_tt_025C_3v30"\n'


def _safe_members(archive, prefix):
    selected = []
    for member in archive.getmembers():
        p = PurePosixPath(member.name)
        if p.is_absolute() or '..' in p.parts or not p.parts or p.parts[0] != prefix:
            raise ValueError('unsafe archive path')
        if member.isdir():
            continue
        if not member.isfile():
            raise ValueError('unsafe archive link or special file')
        relative = PurePosixPath(*p.parts[1:])
        if str(relative) in ('LICENSE', 'README.md') or relative.parts[0] == 'pdk':
            selected.append((member, relative))
    return selected


def prepare_avalon(archive, *, root, outdir):
    root = Path(root).resolve()
    archive = _artifact_path(archive, repository=root)
    outdir = _output_destination(outdir, repository=root)
    if digest(archive) != AVALON_SHA256:
        raise ValueError('standard-cell archive hash mismatch')
    if outdir.exists() and any(outdir.iterdir()):
        raise ValueError('dependency output must be empty; preserve existing evidence')
    with tarfile.open(archive) as source:
        members = _safe_members(source, 'gf180mcu_as_sc_mcu7t3v3-' + AVALON_COMMIT)
        payload = {str(p): source.extractfile(m).read() for m, p in members}
    import hashlib

    config = payload.get('pdk/' + PROVIDER_CONFIG, b'')
    if hashlib.sha256(config).hexdigest() != CONFIG_SHA256:
        raise ValueError('provider config hash mismatch')
    if not {'LICENSE', 'README.md'} <= payload.keys():
        raise ValueError('provider license/readme missing')
    payload['pdk/' + PROVIDER_CONFIG] = config + ADDITION.encode()
    outdir.mkdir(parents=True, exist_ok=True)
    for name, contents in payload.items():
        path = outdir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
    record = dict(
        repository=AVALON_REPOSITORY,
        commit=AVALON_COMMIT,
        archive_sha256=AVALON_SHA256,
        overlay=_display_path(outdir / 'pdk', root),
        compatibility=dict(
            operation='add required nominal timing-violation corner only',
            original_sha256=CONFIG_SHA256,
            adapted_sha256=digest(outdir / 'pdk' / PROVIDER_CONFIG),
        ),
        files={name: digest(outdir / name) for name in payload},
    )
    (outdir / 'dependency.json').write_text(json.dumps(record, indent=2) + '\n')
    return record
