"""Transport a declared LibreLane workspace to a local or remote Docker daemon.

No checkout bind mount or Docker socket is exposed inside the container. The
PDK cache is content-attested and mounted read-only; every run container is
task-owned, has networking disabled, and exports its output before removal.
"""

from __future__ import annotations
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tarfile
import tempfile
import threading
import uuid


def _safe(root, p, *, generated=None):
    """Accept source inputs or this generated subtree, never their common parent."""
    from mg.output_paths import _reject_secrets

    root = Path(root).resolve()
    raw = Path(p)
    _reject_secrets(raw)
    resolved = raw.resolve()
    boundaries = [root] + ([Path(generated).resolve()] if generated is not None else [])
    if not any(resolved.is_relative_to(base) for base in boundaries):
        raise ValueError('container input outside worktree or generated directory')
    _reject_secrets(resolved)
    return resolved


def _generated_root(outdir):
    from mg.output_paths import output_root

    authorized = output_root()
    return authorized if outdir.is_relative_to(authorized) else outdir


def _reference_path(value, root, outdir):
    if value.startswith('dir::'):
        return _safe(root, outdir / value[5:], generated=_generated_root(outdir))
    if value.startswith('/work/'):
        return _safe(root, root / value[6:])
    if value.startswith('/generated/') and not outdir.is_relative_to(root):
        generated = _generated_root(outdir)
        return _safe(generated, generated / value[len('/generated/') :])
    return None


def container_path(path, *, root, outdir):
    """Map source to /work and external generated files to /generated.

    Outputs inside the checkout retain their existing /work-relative paths.
    An outdir under output_root also permits generated inputs from prior runs.
    Other explicit destinations authorize only their own subtree.
    """
    root = Path(root).resolve()
    outdir = Path(outdir).resolve()
    generated = _generated_root(outdir)
    path = _safe(root, path, generated=generated)
    if path.is_relative_to(root):
        return (Path('/work') / path.relative_to(root)).as_posix()
    return (Path('/generated') / path.relative_to(generated)).as_posix()


def bundle_inputs(root, outdir):
    root = Path(root).resolve()
    outdir = Path(outdir).resolve()
    files = {_safe(root, p, generated=_generated_root(outdir)) for p in outdir.rglob('*') if p.is_file()}
    config = _safe(outdir, outdir / 'config.json')
    cfg = json.loads(config.read_text())

    def visit(value):
        if isinstance(value, dict):
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
        elif isinstance(value, str):
            path = _reference_path(value, root, outdir)
            if path is not None:
                if not path.is_file():
                    raise ValueError(f'container input is missing: {path}')
                files.add(path)

    visit(cfg)
    return sorted(files)


def _mapped_config(value, root, outdir):
    if isinstance(value, dict):
        return {key: _mapped_config(child, root, outdir) for key, child in value.items()}
    if isinstance(value, list):
        return [_mapped_config(child, root, outdir) for child in value]
    if isinstance(value, str):
        path = _reference_path(value, root, outdir)
        if path is not None:
            return container_path(path, root=root, outdir=outdir)
    return value


def _run(argv, **kwargs):
    return subprocess.run(argv, check=True, capture_output=True, text=True, **kwargs)


def _send(files, base, command, *, prefix='', log):
    with Path(log).open('wb') as f:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=f, stderr=f)
        try:
            with tarfile.open(fileobj=process.stdin, mode='w|', dereference=True) as archive:
                for p in files:
                    arc = (Path(prefix) / p.relative_to(base)).as_posix()
                    archive.add(p, arcname=arc, recursive=False)
            process.stdin.close()
            if process.wait(timeout=300):
                raise RuntimeError(f'container transfer failed: {log}')
        except BaseException:
            process.kill()
            process.wait()
            raise


def pdk_transport_spec(pdk_name='gf180mcuD'):
    """What the streamed transport attests and where it mounts a PDK, from the PDK profile.

    `paths`: the attested files, in the order they are checksummed (GF180: exactly the historical list);
    `library_file`: the profile's LibreLane liberty file template (`{library}` placeholder), relative to the PDK;
    `volume_prefix` / `mount`: the Docker volume name stem and the in-container PDK directory.
    """
    from mg import pdk_profile

    profile = pdk_profile.by_name(pdk_name)
    lib_file = profile.integration_section('librelane')['lib_file']
    if not lib_file.startswith('pdk_dir::'):
        raise ValueError(f'{pdk_name}: integration.librelane.lib_file must be PDK-relative (pdk_dir::...)')
    return dict(
        name=profile.name,
        paths=['SOURCES', profile.tech_file_rel, profile.model_file_rel, profile.lvs_file_rel],
        library_file=lib_file.removeprefix('pdk_dir::'),
        volume_prefix=f'mg-ams-{profile.name.lower()}',
        mount=f'/pdk/{profile.name}',
    )


def pdk_volume(pdk, image, outdir, *, extension=None, pdk_name='gf180mcuD'):
    spec = pdk_transport_spec(pdk_name)
    name = spec['name']
    mount = spec['mount']
    pdk = Path(pdk).resolve()
    paths = list(spec['paths'])
    expected = {s: hashlib.sha256((pdk / s).read_bytes()).hexdigest() for s in paths}
    overlay = []
    if extension:
        extension = Path(extension).resolve()
        overlay = sorted(p for p in extension.rglob('*') if p.is_file())
        for path in overlay:
            relative = path.relative_to(extension)
            if any(
                x.lower().startswith('.env') or x == '.git' for x in relative.parts
            ) or not path.resolve().is_relative_to(extension):
                raise ValueError('PDK extension contains a secret or escaping symlink')
            rel = path.relative_to(extension).as_posix()
            h = hashlib.sha256(path.read_bytes()).hexdigest()
            if (pdk / rel).exists() and hashlib.sha256((pdk / rel).read_bytes()).hexdigest() != h:
                raise ValueError('PDK extension cannot overwrite an installed PDK file')
            expected[rel] = h
    ll = json.loads((Path(outdir) / 'config.json').read_text())
    library = ll['STD_CELL_LIBRARY']
    for rel in (
        f'libs.ref/{library}/gds/{library}.gds',
        f'libs.ref/{library}/lef/{library}.lef',
        f'libs.ref/{library}/spice/{library}.spice',
        spec['library_file'].format(library=library),
    ):
        if rel not in expected:
            if not (pdk / rel).is_file():
                raise ValueError('selected standard-cell library is not installed or extended')
            expected[rel] = hashlib.sha256((pdk / rel).read_bytes()).hexdigest()
    fingerprint = hashlib.sha256(json.dumps(expected, sort_keys=True).encode()).hexdigest()
    volume = os.environ.get('MG_AMS_PDK_VOLUME', f"{spec['volume_prefix']}-{fingerprint[:16]}")
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]+', volume):
        raise ValueError('invalid PDK volume name')
    existing = subprocess.run(['docker', 'volume', 'inspect', volume], capture_output=True).returncode == 0
    if not existing:
        _run(['docker', 'volume', 'create', '--label', f'mg.ams.pdk={fingerprint}', volume])
        files = sorted(
            p
            for p in pdk.rglob('*')
            if p.is_file()
            and not any(x.lower().startswith('.env') or x == '.git' for x in p.relative_to(pdk).parts)
        )
        _send(
            files,
            pdk,
            [
                'docker',
                'run',
                '--rm',
                '-i',
                '--network',
                'none',
                '-v',
                f'{volume}:/pdk',
                image,
                'tar',
                '-xf',
                '-',
                '-C',
                '/pdk',
            ],
            prefix=name,
            log=Path(outdir) / 'pdk-transfer.log',
        )
        if overlay:
            _send(
                overlay,
                extension,
                [
                    'docker',
                    'run',
                    '--rm',
                    '-i',
                    '--network',
                    'none',
                    '-v',
                    f'{volume}:/pdk',
                    image,
                    'tar',
                    '-xf',
                    '-',
                    '-C',
                    mount,
                ],
                log=Path(outdir) / 'pdk-extension-transfer.log',
            )
    command = [
        'docker',
        'run',
        '--rm',
        '--network',
        'none',
        '-v',
        f'{volume}:/pdk:ro',
        image,
        'sha256sum',
        *[f'{mount}/{s}' for s in expected],
    ]
    observed = _run(command, timeout=120).stdout.splitlines()
    actual = {line.split(None, 1)[1].strip().removeprefix(mount + '/'): line.split()[0] for line in observed}
    if actual != expected:
        raise ValueError('PDK cache attestation differs from native PDK; use a fresh volume')
    (Path(outdir) / 'pdk-transport.json').write_text(
        json.dumps(
            dict(
                volume=volume,
                fingerprint=fingerprint,
                checked_files=expected,
                source='native PDK, copied without modification',
            ),
            indent=2,
        )
        + '\n'
    )
    return volume


@contextlib.contextmanager
def _cleanup_on_sigterm():
    """Turn SIGTERM into an exception, so that a cancelled job removes its container.

    A handler that is already installed, such as the one of a job process, stays.
    """
    main = threading.current_thread() is threading.main_thread()
    if not main or signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL:
        yield
        return

    def stop(signum, frame):
        raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


@_cleanup_on_sigterm()
def execute_streamed(argv, *, root, outdir, pdk, image, log, timeout, pdk_name='gf180mcuD'):
    """Stream separate source/output trees, rewriting only the transported config."""
    root = Path(root).resolve()
    outdir = Path(outdir).resolve()
    log = _safe(outdir, log)
    files = [p for p in bundle_inputs(root, outdir) if p != log and p.name != 'input-transfer.log']
    composition = _safe(outdir, outdir / 'composition.json')
    extension = json.loads(composition.read_text()).get('pdk_extension') if composition.is_file() else None
    if extension:
        from mg.output_paths import _artifact_path

        extension = _artifact_path(extension, repository=root, must_exist=False)
    volume = pdk_volume(pdk, image, outdir, extension=extension, pdk_name=pdk_name)
    name = 'mg-ams-' + uuid.uuid4().hex[:12]
    workdir = container_path(outdir, root=root, outdir=outdir)
    command_args = []
    for argument in argv:
        argument = str(argument)
        if Path(argument).is_absolute() and any(
            Path(argument).is_relative_to(base) for base in (outdir, root)
        ):
            argument = container_path(argument, root=root, outdir=outdir)
        command_args.append(argument)
    _run(
        [
            'docker',
            'run',
            '-d',
            '--name',
            name,
            '--network',
            'none',
            '--security-opt',
            'label=disable',
            '-v',
            f'{volume}:/pdk:ro',
            image,
            'tail',
            '-f',
            '/dev/null',
        ],
        timeout=60,
    )
    try:
        config = outdir / 'config.json'
        original_config = config.read_bytes()
        source_files = [p for p in files if p.is_relative_to(root) and p != config]
        generated_files = [p for p in files if not p.is_relative_to(root) and p != config]
        transfer = ['docker', 'exec', '-i', name, 'tar', '-xf', '-', '-C', '/']
        if source_files:
            _send(source_files, root, transfer, prefix='work', log=outdir / 'input-transfer.log')
        if generated_files:
            _send(
                generated_files,
                _generated_root(outdir),
                transfer,
                prefix='generated',
                log=outdir / 'output-transfer.log',
            )
        # Rewrite in a temporary copy; native recipes remain valid on the host.
        with tempfile.TemporaryDirectory(prefix='mg-container-') as temporary:
            staged = Path(temporary) / 'config.json'
            staged.write_text(
                json.dumps(_mapped_config(json.loads(original_config), root, outdir), indent=2) + '\n'
            )
            _send(
                [staged],
                Path(temporary),
                transfer,
                prefix=workdir.lstrip('/'),
                log=outdir / 'config-transfer.log',
            )
        _run(['docker', 'exec', name, 'chown', '-R', f'{os.getuid()}:{os.getgid()}', workdir])
        command = [
            'docker',
            'exec',
            '--user',
            f'{os.getuid()}:{os.getgid()}',
            '-e',
            'HOME=/tmp',
            '-w',
            workdir,
            name,
            *command_args,
        ]
        with log.open('w') as stream:
            try:
                result = subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT, timeout=timeout)
            except subprocess.TimeoutExpired:
                result = None
        try:
            _run(['docker', 'cp', f'{name}:{workdir}/.', str(outdir)], timeout=300)
        finally:
            # Copy-back includes the translated config. Restore the host recipe
            # atomically, replacing any exported symlink rather than following it.
            with tempfile.NamedTemporaryFile(dir=outdir, prefix='.config-', delete=False) as restored:
                restored.write(original_config)
            os.replace(restored.name, config)
        return {
            'status': 'PASS' if result is not None and result.returncode == 0 else 'FAIL',
            'returncode': result.returncode if result is not None else None,
            'transport': 'stream',
            'log': str(log.relative_to(root)) if log.is_relative_to(root) else str(log),
        }
    finally:
        subprocess.run(['docker', 'rm', '-f', name], capture_output=True, timeout=60)
