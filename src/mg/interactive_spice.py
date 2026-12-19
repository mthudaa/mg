"""Bounded interactive ngspice feedback without restarting analog state."""

import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import time
import uuid


class InteractiveSpice:
    def __init__(self, deck, workdir, timeout=180):
        self.workdir = Path(workdir).resolve()
        self.workdir.mkdir(parents=True, exist_ok=True)
        (self.workdir / 'input.spice').write_text(deck)
        self.process = subprocess.Popen(
            ['xvfb-run', '-a', 'ngspice', '-i', '-n', 'input.spice'],
            cwd=self.workdir,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.process.stdout, selectors.EVENT_READ)
        self.buffer = b''
        self.transcript = []
        self.timeout = timeout
        self.started = False
        try:
            self.command('set noaskquit\nset numdgt=15\nset nomoremode\nset num_threads=1')
        except BaseException:
            self.close()
            raise

    def command(self, command):
        marker = ('__MG_' + uuid.uuid4().hex + '__').encode()
        self.process.stdin.write(command.encode() + b'\necho ' + marker + b'\n')
        self.process.stdin.flush()
        deadline = time.monotonic() + self.timeout
        while marker not in self.buffer:
            if time.monotonic() > deadline:
                raise TimeoutError('ngspice feedback deadline exceeded')
            if not self.selector.select(0.5):
                continue
            data = os.read(self.process.stdout.fileno(), 65536)
            if not data:
                raise RuntimeError(
                    'ngspice closed unexpectedly: ' + self.buffer[-1200:].decode(errors='replace')
                )
            self.buffer += data
        reply, self.buffer = self.buffer.split(marker, 1)
        text = reply.decode(errors='replace')
        self.transcript.append(command + '\n' + text)
        if re.search(r'(?:^|\n)(?:Error:|Fatal error:|Error on line)', text):
            raise RuntimeError(text[-1500:])
        return text

    def start(self, first_stop, finish, step=1e-6):
        if self.started:
            raise ValueError('one transient per interactive session; resume it instead')
        self.command(f'stop when time >= {first_stop:.15g}\ntran {step:.15g} {finish:.15g} 0 {step:.15g}')
        self.started = True

    def resume(self, stop):
        if not self.started:
            raise ValueError('transient has not started')
        commands = ['delete all']
        if stop is not None:
            commands.append(f'stop when time >= {stop:.15g}')
        self.command('\n'.join(commands + ['resume']))

    def alter(self, sources):
        commands = []
        for name, value in sources.items():
            if not re.fullmatch(r'V[A-Za-z0-9_]+', name):
                raise ValueError('invalid voltage source identifier')
            commands.append(f'alter {name} dc = {float(value):.15g}')
        self.command('\n'.join(commands))

    def values(self, probes):
        commands = ['let mg_last_time=time[length(time)-1]', 'print mg_last_time']
        for i, p in enumerate(probes):
            if not re.fullmatch(r'[A-Za-z0-9_.$#\[\]/]+', p):
                raise ValueError('invalid node probe')
            commands += [f'let mg_value_{i}=v({p})[length(v({p}))-1]', f'print mg_value_{i}']
        reply = self.command('\n'.join(commands))
        values = dict(
            (k, float(v)) for k, v in re.findall(r'(mg_last_time|mg_value_\d+)\s*=\s*([-+0-9.eE]+)', reply)
        )
        if len(values) != len(probes) + 1:
            raise RuntimeError('missing analog feedback samples')
        return {
            'time_s': values['mg_last_time'],
            **{p: values[f'mg_value_{i}'] for i, p in enumerate(probes)},
        }

    def save(self, probes, name='tran.dat'):
        from mg.analysis import SimResult, _parse_wrdata

        if Path(name).name != name or not name.endswith('.dat'):
            raise ValueError('invalid waveform filename')
        self.command(f'wrdata {name} ' + ' '.join(f'v({p})' for p in probes))
        r = SimResult(analysis='tran', workdir=str(self.workdir))
        _parse_wrdata(r, str(self.workdir / name), 'time', probes)
        if not r.ok:
            raise RuntimeError('interactive transient produced no waveform')
        return r

    def close(self):
        try:
            if self.process.poll() is None:
                try:
                    self.process.stdin.write(b'quit\n')
                    self.process.stdin.flush()
                    self.process.wait(timeout=10)
                except (BrokenPipeError, OSError, subprocess.TimeoutExpired):
                    for sig in (signal.SIGTERM, signal.SIGKILL):
                        try:
                            os.killpg(self.process.pid, sig)
                        except ProcessLookupError:
                            break
                        try:
                            self.process.wait(timeout=10)
                            break
                        except subprocess.TimeoutExpired:
                            continue
        finally:
            self.selector.close()
            for stream in (self.process.stdin, self.process.stdout):
                stream.close()
            (self.workdir / 'transcript.log').write_text('\n'.join(self.transcript))

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
