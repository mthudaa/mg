"""
IC Physical Verification — DRC, LVS, PEX for AI agent tooling.

AI agent usage pattern:
    drc = run_drc("out.gds")
    if drc["clean"]:
        lvs = run_lvs("out.gds", netlist_content=netlist)
        pex = run_pex("out.gds")

Returns structured dicts — no log-parsing required.
"""

import os
import subprocess
import shutil
import re
import tempfile
import signal
import time

from mg import config as _config
from mg.config import ToolError

# ── stage results ─────────────────────────────────────────────────────
# Verification is a dependency chain, not a set of independent checks:
#
#     GDS -> DRC
#     GDS -> extraction -> extracted SPICE -> validate -> LVS -> PEX
#
# Every stage reports one of these states. SKIP is the important one: when
# extraction fails, LVS must not run at all. The previous code fell back to
# handing the raw .gds to netgen as though it were a netlist, which is not a
# wrong answer so much as an unbounded wait for one.
PASS, FAIL, SKIP, ERROR, TIMEOUT = "PASS", "FAIL", "SKIP", "ERROR", "TIMEOUT"

_ERROR_HINTS = (
    "is required by this techfile",
    "couldn't be read",
    "cifinput",
    "nothing here to extract",
    "no such file",
    "can't read",
    "error",
    "cannot open",
    "not found",
    "abort",
)


def _stage(stage, status, **kw):
    d = {
        "stage": stage,
        "status": status,
        "tool": kw.pop("tool", ""),
        "log": kw.pop("log", ""),
        "output": kw.pop("output", ""),
    }
    d.update(kw)
    return d


def _relevant_lines(text, limit=6):
    """The lines a human actually needs out of several hundred of tool output."""
    hits = [
        line_text.strip()
        for line_text in (text or "").splitlines()
        if line_text.strip() and any(h in line_text.lower() for h in _ERROR_HINTS)
    ]
    seen, out = set(), []
    for line_text in hits:
        if line_text not in seen:
            seen.add(line_text)
            out.append(line_text)
        if len(out) >= limit:
            break
    if not out:
        tail = [line_text.strip() for line_text in (text or "").splitlines() if line_text.strip()]
        out = tail[-limit:]
    return out


def run_tool(tool, argv, *, stage, workdir, timeout=None, stdin_text=None, env=None):
    """Run one external EDA command with a bounded timeout and full logging.

    Returns a stage dict. stdout and stderr are always written to
    ``<workdir>/logs/<stage>.log`` — never discarded, because the failure that
    matters ("Magic version ... is required by this techfile") only ever
    appears there. The console gets a summary; the log keeps everything.

    On timeout the whole process group is killed, so a hung netgen cannot
    outlive the call and stall the rest of the regression.
    """
    timeout = timeout or _config.tool_timeout(tool)
    logs = _config.log_dir(workdir)
    log_path = str(logs / f"{stage}.log")
    started = time.time()

    try:
        proc = subprocess.Popen(
            list(argv),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.PIPE if stdin_text is not None else None,
            text=True,
            cwd=workdir,
            env=env or os.environ.copy(),
            start_new_session=True,
        )
    except (OSError, ValueError) as e:
        with open(log_path, "w") as f:
            f.write(f"failed to launch {argv[0]}: {e}\n")
        return _stage(stage, ERROR, tool=tool, log=log_path, message=f"could not launch {tool}: {e}")

    timed_out = False
    try:
        out, err = proc.communicate(input=stdin_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            proc.wait(timeout=10)
        except Exception:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                pass
        out, err = proc.communicate()

    elapsed = time.time() - started
    with open(log_path, "w") as f:
        f.write(f"$ {' '.join(argv)}\n")
        f.write(f"cwd: {workdir}\n")
        f.write(f"timeout: {timeout}s   elapsed: {elapsed:.1f}s\n")
        f.write(f"exit: {'TIMEOUT' if timed_out else proc.returncode}\n")
        f.write("\n--- stdout ---\n" + (out or ""))
        f.write("\n--- stderr ---\n" + (err or ""))

    blob = (out or "") + "\n" + (err or "")
    if timed_out:
        return _stage(
            stage,
            TIMEOUT,
            tool=tool,
            log=log_path,
            output=blob,
            timeout=timeout,
            elapsed=elapsed,
            command=" ".join(argv),
            message=(
                f"{tool} exceeded {timeout}s during {stage} and "
                f"was terminated. Raise MG_{tool.upper()}_TIMEOUT "
                f"if the design is genuinely this large."
            ),
            relevant=_relevant_lines(blob),
        )
    rc = proc.returncode
    sig = -rc if rc is not None and rc < 0 else None
    return _stage(
        stage,
        PASS if rc == 0 else FAIL,
        tool=tool,
        log=log_path,
        output=blob,
        returncode=rc,
        signal=sig,
        elapsed=elapsed,
        command=" ".join(argv),
        relevant=_relevant_lines(blob),
    )


def validate_spice_netlist(path, *, require_subckt=True):
    """Confirm a file really is a SPICE netlist before netgen sees it.

    Guards the specific accident this project hit: passing a ``.gds`` to
    netgen as if it were an extracted netlist. netgen does not reject it — it
    sits there, and the regression stops at the first circuit.
    """
    if not path:
        return False, "no netlist path was produced"
    if not os.path.isfile(path):
        return False, f"file does not exist: {path}"
    if os.path.getsize(path) == 0:
        return False, f"file is empty: {path}"
    if os.path.splitext(path)[1].lower() in (".gds", ".gds2", ".gdsii", ".svg", ".png", ".oas"):
        return False, (
            f"{os.path.basename(path)} is layout/binary data, not a "
            f"SPICE netlist — refusing to hand it to netgen"
        )
    try:
        with open(path, "rb") as f:
            head = f.read(8192)
    except OSError as e:
        return False, f"cannot read {path}: {e}"
    if b"\x00" in head:
        return False, f"{os.path.basename(path)} is binary, not a SPICE netlist"
    try:
        text = head.decode("utf-8", errors="replace").lower()
    except Exception:
        return False, f"{os.path.basename(path)} is not decodable text"
    if require_subckt and ".subckt" not in text:
        return False, (
            f"{os.path.basename(path)} contains no .subckt definition — extraction produced nothing usable"
        )
    return True, ""


def _find_eda_scripts():
    """Locate the iic-*.sh verification scripts.

    The package lives at <repo>/src/mg while the EDA shell scripts stay with
    the Chipathon design directory, so the path is discovered rather than
    assumed. Honours MG_SCRIPTS_DIR for unusual layouts.
    """
    override = os.environ.get("MG_SCRIPTS_DIR")
    if override and os.path.isfile(os.path.join(override, "iic-drc.sh")):
        return os.path.abspath(override)
    here = os.path.dirname(os.path.abspath(__file__))
    # The repository root is where pyproject.toml sits next to src/ — the same
    # rule config.repo_root() uses. Looking for .git instead failed in any
    # copy without git metadata (a release tarball, `git archive`, a CI
    # artifact) and sent every DRC/PEX call to a script path that does not
    # exist.
    root = here
    for _ in range(6):
        root = os.path.dirname(root)
        if (
            os.path.isfile(os.path.join(root, "pyproject.toml")) and os.path.isdir(os.path.join(root, "src"))
        ) or os.path.isdir(os.path.join(root, ".git")):
            break
    for cand in (
        os.path.join(root, "projects", "chipathon2026", "designs", "notebooks", "chipathon2026-D", "scripts"),
        os.path.join(root, "scripts"),
        os.path.join(here, "..", "..", "scripts"),
    ):
        if os.path.isfile(os.path.join(cand, "iic-drc.sh")):
            return os.path.abspath(cand)
    return os.path.abspath(
        os.path.join(root, "projects", "chipathon2026", "designs", "notebooks", "chipathon2026-D", "scripts")
    )


SCRIPT_DIR = _find_eda_scripts()
IIC_DRC = os.path.join(SCRIPT_DIR, "iic-drc.sh")
IIC_LVS = os.path.join(SCRIPT_DIR, "iic-lvs.sh")
IIC_PEX = os.path.join(SCRIPT_DIR, "iic-pex.sh")

__all__ = [
    "check_tools",
    "validate_gds",
    "extract_layout_netlist",
    "fix_port_order",
    "parse_subckt_headers",
    "permute_mosfet_sd",
    "run_drc",
    "run_lvs",
    "run_pex",
]


def _check_env():
    missing = [v for v in ["PDK_ROOT", "PDK", "PDKPATH"] if v not in os.environ]
    if missing:
        raise EnvironmentError(
            f"Missing env vars: {', '.join(missing)}. "
            "Set PDK_ROOT=/foss/pdks, PDK=gf180mcuD, "
            "PDKPATH=/foss/pdks/gf180mcuD"
        )


def _check_script(path):
    if not os.path.isfile(path):
        raise FileNotFoundError(f"Verification script not found: {path}")


def check_tools():
    """Check if all verification tools (Magic, netgen) are available.

    Returns:
        dict: {magic: bool, netgen: bool, magic_path: str|None,
               netgen_path: str|None, pdk_ok: bool, message: str}
    """
    magic = shutil.which("magic")
    netgen = shutil.which("netgen")
    pdk_ok = all(k in os.environ for k in ["PDK_ROOT", "PDK", "PDKPATH"])
    status = []
    if not magic:
        status.append("MAGIC MISSING")
    if not netgen:
        status.append("NETGEN MISSING")
    if not pdk_ok:
        status.append("PDK ENV MISSING")
    return {
        "magic": magic is not None,
        "netgen": netgen is not None,
        "magic_path": magic,
        "netgen_path": netgen,
        "pdk_ok": pdk_ok,
        "message": "; ".join(status) if status else "All tools OK",
    }


def validate_gds(gds_path, cell_name=None, min_size=100):
    """Validate a GDS file exists, has content, and contains the expected cell.

    Args:
        gds_path: Path to GDS file.
        cell_name: Expected top cell name (optional).
        min_size: Minimum file size in bytes (default 100).

    Returns:
        dict: {valid: bool, size: int, cell: str|None,
               message: str, cells: list}
    """
    result = {"valid": False, "size": 0, "cell": None, "message": "", "cells": []}
    gds_path = os.path.abspath(gds_path)
    if not os.path.isfile(gds_path):
        result["message"] = f"File not found: {gds_path}"
        return result
    size = os.path.getsize(gds_path)
    result["size"] = size
    if size < min_size:
        result["message"] = f"File too small ({size}B < {min_size}B)"
        return result
    try:
        import gdstk

        lib = gdstk.read_gds(gds_path)
        cells = [c.name for c in lib.cells]
        result["cells"] = cells
        top = lib.top_level()
        if top:
            result["cell"] = top[0].name
        if cell_name and cell_name not in cells:
            result["message"] = f"Cell '{cell_name}' not found in GDS (have: {cells})"
            return result
        result["valid"] = True
        result["message"] = f"GDS OK: {size}B, {len(cells)} cells, top={result['cell']}"
    except Exception as e:
        result["message"] = f"GDS read error: {e}"
    return result


# ── Layout extraction ────────────────────────────────────────────────


def extract_layout_netlist(
    gds_path, cell_name=None, workdir=None, timeout=300, netlist_text=None, mim_model=None
):
    """Extract SPICE netlist from GDS using Magic (no-RC / LVS mode).

    Args:
        gds_path: Path to GDS file.
        cell_name: Top cell name (auto from filename if None).
        workdir: Working directory (temp dir if None).
        timeout: Max seconds (default 300).
        netlist_text, mim_model: only for a layout with a Metal2/Metal3 MIM:
            which ``cap_mim_*_m2m3_noshield`` model the extracted device is
            named after (see :mod:`mg.mim_m2m3`).

    Returns:
        dict: {netlist_path: str|None, raw_ports: list, log: str,
               success: bool}
    """
    _check_env()
    gds_path = os.path.abspath(gds_path)
    if not os.path.isfile(gds_path):
        raise FileNotFoundError(f"GDS not found: {gds_path}")
    cell = cell_name or os.path.splitext(os.path.basename(gds_path))[0]
    wd = os.path.abspath(workdir) if workdir else tempfile.mkdtemp(prefix="lvs_")
    os.makedirs(wd, exist_ok=True)
    ext_script = os.path.join(wd, "extract.tcl")
    out_path = os.path.join(wd, f"{cell}_extracted.spice")

    with open(ext_script, "w") as f:
        f.write("crashbackups stop\ndrc off\n")
        f.write(f"gds read {gds_path}\nload {cell}\nexpand\n")
        f.write("select top cell\n")
        f.write(f"extract path {wd}\n")
        f.write("extract no capacitance\nextract no coupling\n")
        f.write("extract no resistance\nextract no length\nextract all\n")
        f.write("ext2spice lvs\n")
        f.write(f"ext2spice -p {wd} -o {out_path}\n")
        f.write("quit -noprompt\n")

    cfg = _config.pdk_config()
    try:
        magic = _config.magic_bin()
    except ToolError as e:
        return {
            "netlist_path": None,
            "raw_ports": [],
            "log": str(e),
            "success": False,
            "status": ERROR,
            "stage": "extraction",
            "message": str(e),
        }

    from mg import mim_m2m3

    try:
        compat = mim_m2m3.prepare_compat(
            wd, gds_path, cfg, cell=cell, model=mim_model, netlist_text=netlist_text, m2m3_only=True
        )
    except mim_m2m3.MimPatchError as exc:
        return {
            "netlist_path": None,
            "raw_ports": [],
            "log": str(exc),
            "success": False,
            "status": ERROR,
            "stage": "extraction",
            "message": str(exc),
        }
    if cfg.pdk == "ihp-sg13g2":
        from mg.ihp_verify import emitter_contact

        compat = emitter_contact(wd, cfg, gds_path)
    st = run_tool(
        "magic",
        [
            magic,
            "-dnull",
            "-noconsole",
            "-rcfile",
            compat["rcfile"] if compat else str(cfg.magicrc),
            ext_script,
        ],
        stage="magic_extract",
        workdir=wd,
        timeout=timeout or _config.tool_timeout("magic"),
    )
    log = st.get("output", "").strip()

    # A file on disk is not a successful extraction. Magic writes a netlist
    # even when it never managed to read the cell — the result is a .subckt
    # with no devices, which LVS then "compares" against the real schematic.
    ok, why = validate_spice_netlist(out_path)
    if st["status"] in (TIMEOUT, ERROR):
        ok, why = False, st.get("message", st["status"])
    if ok and not _netlist_has_devices(out_path):
        ok, why = (
            False,
            (f"{os.path.basename(out_path)} has a .subckt but no devices — Magic read no geometry"),
        )

    bjt_normalization = {"count": 0, "checked_count": 0}
    if ok:
        from mg.magic_compat import normalize_bjt_file, BJTOrderError

        try:
            bjt_normalization = normalize_bjt_file(out_path, cfg=cfg)
        except (BJTOrderError, OSError, UnicodeError) as exc:
            ok, why = False, f"BJT terminal-order qualification failed: {exc}"
            bjt_normalization = {
                "status": FAIL,
                "count": 0,
                "checked_count": 0,
                "message": why,
                "raw_path": out_path,
            }
    raw_ports = []
    if ok:
        with open(out_path) as f:
            for line in f:
                if line.startswith(".subckt"):
                    raw_ports = line.strip().split()[2:]
                    break

    return {
        "netlist_path": out_path if ok else None,
        "raw_ports": raw_ports,
        "log": log,
        "success": ok,
        "status": PASS if ok else (st["status"] if st["status"] in (TIMEOUT, ERROR) else FAIL),
        "stage": "extraction",
        "tool": magic,
        "log_path": st.get("log"),
        "message": "" if ok else why,
        "relevant": st.get("relevant", []),
        "bjt_normalization": bjt_normalization,
        "pnp_normalization": bjt_normalization,
        "compatibility": compat,
    }


def _netlist_has_devices(path):
    """True if an extracted netlist contains at least one device instance."""
    try:
        with open(path) as f:
            for line in f:
                t = line.strip()
                if t and t[0] in "XxMmRrCcDdQq" and not t.lower().startswith(".s"):
                    return True
    except OSError:
        return False
    return False


def parse_subckt_headers(text):
    """Parse the ``.subckt`` headers of a SPICE text.

    ``+`` continuation lines are joined to their header. Tokens of the form
    ``name=value`` (and a bare ``params:`` keyword) are parameters, not ports.

    Returns:
        list[dict]: one entry per subcircuit, in file order, with ``name``,
        ``ports`` (list), ``start`` (index of the header's first line) and
        ``end`` (index one past its last continuation line) in
        ``text.split("\\n")`` line numbering.
    """
    lines = text.split("\n")
    heads = []
    i = 0
    while i < len(lines):
        tokens = lines[i].split()
        if tokens and tokens[0].lower() == ".subckt" and len(tokens) >= 2:
            j = i + 1
            while j < len(lines) and lines[j].lstrip().startswith("+"):
                tokens += lines[j].lstrip()[1:].split()
                j += 1
            ports = [t for t in tokens[2:] if "=" not in t and t.lower() != "params:"]
            heads.append({"name": tokens[1], "ports": ports, "start": i, "end": j})
            i = j
        else:
            i += 1
    return heads


def _select_subckt(heads, cell):
    """The header named ``cell`` (case-insensitive); else the only one."""
    if cell:
        for h in heads:
            if h["name"].lower() == cell.lower():
                return h
    if len(heads) == 1:
        return heads[0]
    return None


def fix_port_order(extracted_path, correct_order, out_path=None, cell=None):
    """Reorder the ports of the extracted ``cell`` to the schematic order.

    AI agents should use run_lvs(auto_fix_ports=True) instead of calling
    this directly.

    Only the ``.subckt`` named ``cell`` (case-insensitive) is rewritten; when
    ``cell`` is None or absent and the file holds exactly one subcircuit,
    that one is used. The ports are reordered only when the extracted port
    multiset equals ``correct_order`` compared case-insensitively; the output
    uses the schematic's spelling and order. If the sets differ, or the cell
    cannot be identified, the file is left untouched and a warning is printed.

    Args:
        extracted_path: Path to extracted .spice file.
        correct_order: List of port names in correct order.
        out_path: Output path (default: overwrite input).
        cell: Name of the subcircuit to fix.

    Returns:
        str: Path to the netlist (``out_path`` or ``extracted_path``).
    """
    out = out_path or extracted_path
    with open(extracted_path) as f:
        text = orig = f.read()
    lines = text.split("\n")
    head = _select_subckt(parse_subckt_headers(text), cell)
    if head is None:
        print(
            f"  [LVS] port fix skipped: no unique .subckt {cell or ''} in {os.path.basename(extracted_path)}"
        )
    else:
        want = sorted(p.lower() for p in correct_order)
        have = sorted(p.lower() for p in head["ports"])
        if want != have:
            missing = sorted(p for p in correct_order if p.lower() not in have)
            extra = sorted(p for p in head["ports"] if p.lower() not in want)
            print(
                f"  [LVS] port fix skipped for {head['name']}: extracted "
                f"ports differ from the schematic (missing in layout: "
                f"{missing}; extra in layout: {extra})"
            )
        else:
            lines[head["start"] : head["end"]] = [".subckt " + head["name"] + " " + " ".join(correct_order)]
            text = "\n".join(lines)
    if out != extracted_path or text != orig:
        with open(out, "w") as f:
            f.write(text)
    return out


# ── PEX: subcircuit passive geometry ──────────────────────────────────

_SCALE_RE = re.compile(
    r"^\s*\.option[s]?\s+.*\bscale\s*=\s*([0-9.eE+-]+[a-zA-Z]*)", re.IGNORECASE | re.MULTILINE
)
_PASSIVE_GEOM_RE = re.compile(r"\b(r_width|r_length|c_width|c_length)=([0-9.eE+-]+)(?=\s|$)", re.IGNORECASE)
_DIODE_GEOM_RE = re.compile(r"\b(area|pj|perim)=([0-9.eE+-]+)(?=\s|$)", re.IGNORECASE)
_SPICE_VALUE_RE = re.compile(r"([0-9.]+(?:[eE][+-]?[0-9]+)?)(meg|[fpnumkg])?", re.IGNORECASE)
_SI_SUFFIX = {"f": 1e-15, "p": 1e-12, "n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1e3, "meg": 1e6, "g": 1e9}


def _spice_value(text):
    """``5n`` -> 5e-09, ``1e-9`` -> 1e-09 (SPICE suffix rules)."""
    m = _SPICE_VALUE_RE.fullmatch(text.strip())
    if not m:
        raise ValueError(f"not a SPICE number: {text!r}")
    return float(m.group(1)) * _SI_SUFFIX.get((m.group(2) or "").lower(), 1.0)


def rescale_subckt_passives(text):
    """Put Magic's scaled passive geometry back into real units.

    Magic writes ``.option scale=5n`` and gives every device its geometry in
    those units. ngspice applies ``scale`` to MOSFET instance geometry, but
    NOT to parameters handed to a subcircuit — and gf180's ``ppolyf_u*`` and
    MIM models are subcircuits taking ``r_width``/``r_length`` (or
    ``c_width``/``c_length``). A resistor extracted as ``r_width=200
    r_length=5000`` was therefore simulated as 200 m by 5000 m: the sheet
    ratio survives, but the width correction (``r_dw``), and with it R,
    are wrong, and the post-layout result is not the layout. Here those
    values are multiplied by the scale and written in um. Unitless values
    only; a value that already carries a unit is left alone.

    Returns ``(text, number_of_lines_changed)``.
    """
    m = _SCALE_RE.search(text)
    if not m:
        return text, 0
    try:
        scale = _spice_value(m.group(1))
    except ValueError:
        return text, 0
    out, n = [], 0
    for line in text.splitlines(keepends=True):
        if line[:1] in ("D", "d") and _DIODE_GEOM_RE.search(line):
            # ngspice applies ``scale`` to MOSFET geometry only: a diode
            # extracted as ``area=409600 pj=2560`` (scale units) would be
            # simulated as 409600 m^2. Area scales by scale^2, perimeter by
            # scale; written in SI so the value no longer depends on scale.
            def _dio(g):
                k = g.group(1).lower()
                f = scale * scale if k == "area" else scale
                return f"{g.group(1)}={float(g.group(2)) * f:.6g}"

            new = _DIODE_GEOM_RE.sub(_dio, line)
            if new != line:
                n += 1
                line = new
        elif line[:1] in ("X", "x") and _PASSIVE_GEOM_RE.search(line):
            new = _PASSIVE_GEOM_RE.sub(
                lambda g: f"{g.group(1)}={float(g.group(2)) * scale / 1e-6:.6g}u", line
            )
            if new != line:
                n += 1
                line = new
        out.append(line)
    return "".join(out), n


# ── MOSFET Drain-Source permute ───────────────────────────────────────

_MOSFET_MODELS = {"nfet_03v3", "pfet_03v3", "nfet_06v0", "pfet_06v0"}


def _active_profile():
    """The PDK profile the environment selects (``$PDK``), else the default."""
    try:
        from mg import pdk_profile

        return pdk_profile.resolve(None)
    except Exception:
        return None


def _default_mosfet_models(profile=None):
    """MOSFET models whose D/S may be permuted, for the active PDK.

    GF180 keeps its historical literal set. Another PDK uses the layout MOS
    models of its own profile, never GF180's names.
    """
    profile = profile or _active_profile()
    if profile is None or getattr(profile, "family", "gf180") == "gf180":
        return set(_MOSFET_MODELS)
    return {m for m in profile.models(layout_only=True) if profile.kind_of(m) in ("nmos", "pmos")}


def _std_cell_alignment_applies(profile=None):
    """GF180 standard-cell model renaming applies to the GF180 family only."""
    profile = profile or _active_profile()
    return profile is None or getattr(profile, "family", "gf180") == "gf180"


_NATIVE_PASSIVE_RENAME = {"r_width": "w", "r_length": "l", "c_width": "w", "c_length": "l"}


def native_passive_lvs_text(text, profile=None):
    """The schematic text netgen compares for sky130 native passives.

    Returns ``(text, n_lines_changed)``; GF180 (and no profile) get the text
    back untouched.

    The pipeline spells a passive's W/L as ``r_width/r_length`` or
    ``c_width/c_length`` (GF180 primitives' names). sky130's models and Magic's
    extraction use ``w``/``l``, so on a sky130 profile the PDK names are
    restored on ``XR``/``XC`` and ``XDUMMY_P`` passive lines. A
    resistor model fixes its own width (``..._0p35`` is 0.35 um) and Magic
    prints only ``l``: a ``w`` equal to that width is dropped, any other value
    is kept so the comparison reports it. The extracted ``l`` is still compared
    against the schematic ``l`` by netgen, so a wrong length does not match.
    """
    profile = profile or _active_profile()
    if profile is None or getattr(profile, "family", "gf180") != "sky130":
        return text, 0
    widths = profile.data.get("passives", {}).get("res_xhigh_po", {}).get("widths_um", {})
    out, changed = [], 0
    for line in text.splitlines(keepends=True):
        st = line.lstrip()
        if not st.upper().startswith(("XR", "XC", "XDUMMY_P")) or "sky130_fd_pr__" not in st:
            out.append(line)
            continue
        new = line
        for old_name, pdk_name in _NATIVE_PASSIVE_RENAME.items():
            new = re.sub(rf"\b{old_name}\s*=", f"{pdk_name}=", new, flags=re.IGNORECASE)
        for model, fixed in widths.items():
            if re.search(rf"\b{re.escape(model)}\b", new, flags=re.IGNORECASE):
                m = re.search(r"\s+\bw=([0-9.eE+-]+)(?=\s|$)", new)
                if m and abs(float(m.group(1)) - fixed) < 1e-9:
                    new = new[: m.start()] + new[m.end() :]
        if new != line:
            changed += 1
        out.append(new)
    return "".join(out), changed


def _swap_ad_as_pd_ps(rest):
    """Swap ad↔as and pd↔ps in a parameter string (used on X-lines)."""
    rest = re.sub(r'\b(ad)=(\S+)', r'_AD_=\2', rest, flags=re.IGNORECASE)
    rest = re.sub(r'\b(as)=(\S+)', r'ad=\2', rest, flags=re.IGNORECASE)
    rest = re.sub(r'_AD_=', 'as=', rest)
    rest = re.sub(r'\b(pd)=(\S+)', r'_PD_=\2', rest, flags=re.IGNORECASE)
    rest = re.sub(r'\b(ps)=(\S+)', r'pd=\2', rest, flags=re.IGNORECASE)
    rest = re.sub(r'_PD_=', 'ps=', rest)
    return rest


def permute_mosfet_sd(spice_content, models=None, swap_params=True):
    """Align drain↔source across multi-finger MOSFET instances.

    For **nf > 1** Magic extraction produces multiple X-instances per
    device with *alternating* D/S (interdigitated fingers).  Permuting
    **all** of them would just swap both and leave them mismatched.

    This function groups instances by device (model + gate + body) and
    permutes *every other* instance within each group so that all
    instances of the same device share the same D/S orientation.

    For **nf = 1** (single instances) no permutation is applied — the
    netgen ``permute 1 3`` rule already handles single-finger D/S
    swapping during LVS.

    Handles both **X-instances** (extracted) and **M-instances**
    (schematic).  For X-instances the ``ad``↔``as`` and ``pd``↔``ps``
    parameters are also swapped on permuted lines.

    Example (nf=2, before → after)::

        X0 a_n676_4419# VBN vss vss nfet_03v3 ad=1.4p … as=3p …
        X1 vss VBN a_n676_4419# vss nfet_03v3 ad=3p … as=1.4p …

        X0 a_n676_4419# VBN vss vss nfet_03v3 ad=1.4p … as=3p …   ← kept
        X1 a_n676_4419# VBN vss vss nfet_03v3 as=1.4p … ad=3p …   ← permuted

    Usage::

        fixed = permute_mosfet_sd(extracted_spice)
        # or only NMOS:
        fixed = permute_mosfet_sd(spice, models=["nfet_03v3"])

    Args:
        spice_content: SPICE netlist as a string.
        models: Model names to align.  Defaults to all recognised
            MOSFET models of the active PDK (GF180: nfet_03v3, pfet_03v3,
            nfet_06v0, pfet_06v0; sky130A: the profile's layout MOS models).
        swap_params: If True, also swap ad↔as and pd↔ps on X-lines.

    Returns:
        str: Netlist with D/S aligned across finger instances.
    """
    target = set(models) if models else _default_mosfet_models()
    alt = "|".join(re.escape(m) for m in sorted(target, key=len, reverse=True))
    if not alt:
        return spice_content

    # Pattern for both X… and M… MOSFET lines:
    #   X0  d g s b  nfet_03v3  ad=… as=… …
    #   MM1 d g s b  pfet_03v3  W=… L=… …
    mos_re = re.compile(
        r'^([XM]\S+)\s+'  # device name  (group 1)
        r'(\S+)\s+'  # drain node   (group 2)
        r'(\S+)\s+'  # gate node    (group 3)
        r'(\S+)\s+'  # source node  (group 4)
        r'(\S+)\s+'  # body node    (group 5)
        r'(' + alt + r')\b'  # model name   (group 6)
        r'(.*)$',  # rest of line (group 7)
        re.IGNORECASE,
    )

    lines = spice_content.split('\n')

    # ── First pass: group instances by device ──
    #  key = (model, gate, body)  →  list of line indices
    from collections import defaultdict

    groups = defaultdict(list)
    parsed = {}  # line_index → (dev, drain, gate, source, body, model, rest)

    for i, line in enumerate(lines):
        m = mos_re.match(line.strip())
        if not m:
            continue
        dev, drain, gate, source, body, model, rest = m.groups()
        key = (model.upper(), gate.upper(), body.upper())
        groups[key].append(i)
        parsed[i] = (dev, drain, gate, source, body, model, rest)

    # ── Mark every-other instance within each group for permute ──
    permute_set = set()
    for indices in groups.values():
        indices.sort()
        # Permute instances at positions 1, 3, 5… (0-based) within the group
        for j in range(1, len(indices), 2):
            permute_set.add(indices[j])

    # ── Second pass: rebuild, permuting only marked lines ──
    out = []
    for i, line in enumerate(lines):
        if i not in permute_set or i not in parsed:
            out.append(line)
            continue

        dev, drain, gate, source, body, model, rest = parsed[i]
        # Swap drain ↔ source
        new_line = f"{dev} {source} {gate} {drain} {body} {model}"

        if swap_params and dev.upper().startswith('X'):
            rest = _swap_ad_as_pd_ps(rest)

        new_line += " " + rest.lstrip()
        out.append(new_line)

    return '\n'.join(out)


# ── DRC ──────────────────────────────────────────────────────────────


class CellNotInGDS(ValueError):
    """The requested top cell is not a cell of the GDS (never guessed around)."""


def sha256_file(path):
    """Full SHA-256 of a file (``""`` when it is missing).

    ``flow_runtime.file_digest`` keeps a 16-character digest for the older
    provenance fields; this is the one to quote as input identity.
    """
    import hashlib

    if not path or not os.path.isfile(path):
        return ""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def stage_gds_for_cell(gds_path, cell, resdir, require_cell=True):
    """Path of a GDS whose file stem is ``cell``, for the shell wrappers.

    ``iic-drc.sh`` and ``iic-pex.sh`` take the top cell from the GDS *file
    stem*, so ``x_iter14.gds`` whose top is ``sar12b_top`` would be loaded as
    ``x_iter14``.  When the stem differs the GDS is copied to
    ``<resdir>/<cell>.gds`` and that copy is used (a different existing file of
    that name is never overwritten; a hash-named subdirectory is used then).  The cell must exist in the
    GDS: a name that is not there raises :class:`CellNotInGDS` (naming the
    top-level cells) rather than letting the checker run on nothing.
    ``require_cell=False`` only copies (PEX keeps its previous behaviour).
    """
    import gdstk

    if require_cell:
        try:
            names = list(gdstk.read_rawcells(gds_path))
        except Exception as exc:  # noqa: BLE001
            raise CellNotInGDS(f"cannot read {os.path.basename(gds_path)} as GDS: {exc}") from exc
        if cell not in names:
            try:
                tops = [c.name for c in gdstk.read_gds(gds_path).top_level()]
            except Exception:  # noqa: BLE001
                tops = []
            raise CellNotInGDS(
                f"cell {cell!r} is not in {os.path.basename(gds_path)}; "
                f"top-level cells: {', '.join(tops[:8]) or 'none found'}; "
                f"pass the cell name explicitly"
            )
    staged = os.path.join(resdir, f"{cell}.gds")
    if os.path.abspath(gds_path) == os.path.abspath(staged):
        return staged
    import shutil

    digest = sha256_file(gds_path)
    if os.path.isfile(staged) and sha256_file(staged) != digest:
        # A different file already has that name: never overwrite it. The
        # wrappers need the file stem to be the cell name, so the copy goes in
        # a directory named for the content hash instead.
        sub = os.path.join(resdir, f"gds_{digest[:12]}")
        os.makedirs(sub, exist_ok=True)
        staged = os.path.join(sub, f"{cell}.gds")
    if not os.path.isfile(staged) or sha256_file(staged) != digest:
        shutil.copy2(gds_path, staged)
    return staged


def input_provenance(gds_path, cell, schematic=None):
    """What a verification result was computed from: the same record for DRC,
    LVS and PEX so their results can be tied to one GDS by ``gds_sha256``.

    ``gds_sha256`` is the full SHA-256; ``schematic_sha256`` is present when a
    schematic/netlist took part (LVS). ``pdk`` is the active PDK name.
    """
    try:
        pdk = _config.pdk_config().pdk
    except Exception:  # noqa: BLE001
        pdk = None
    rec = {"gds": os.path.abspath(gds_path), "gds_sha256": sha256_file(gds_path), "cell": cell, "pdk": pdk}
    if schematic:
        rec["schematic"] = os.path.abspath(schematic)
        rec["schematic_sha256"] = sha256_file(schematic)
    return rec


def keep_input_gds(gds_path, cell, resdir):
    """Keep a copy of the input GDS in the run directory (``<cell>.gds``).

    Returns the copy's path; the original is used when it already is that
    file. A different file already named ``<cell>.gds`` is not overwritten:
    the copy is then ``<cell>.input.gds``; if a different file already has that
    name too, the copy is ``<cell>.input.<sha256[:12]>.gds``. No existing file
    is ever overwritten.
    """
    import shutil

    gds_path = os.path.abspath(gds_path)
    dest = os.path.join(resdir, f"{cell}.gds")
    if os.path.abspath(dest) == gds_path:
        return dest
    digest = sha256_file(gds_path)
    if os.path.isfile(dest) and sha256_file(dest) != digest:
        dest = os.path.join(resdir, f"{cell}.input.gds")
        if os.path.isfile(dest) and sha256_file(dest) != digest:
            dest = os.path.join(resdir, f"{cell}.input.{digest[:12]}.gds")
    if not os.path.isfile(dest):
        shutil.copy2(gds_path, dest)
    return dest


def _drc_via_engine(gds_path, cell_name, engine, workdir, timeout):
    """Run KLayout (or both engines) through mg.drc and adapt the result.

    Returns run_drc()'s dict shape so callers do not have to care which
    implementation answered. A verdict is only ever CLEAN when a report was
    actually parsed; NOT_CONFIGURED and ERROR stay distinct from FAIL,
    because "the checker did not run" is not "the layout is clean".
    """
    from mg.drc import DRCStatus, SignoffVerdict, get_engine, run_dual_drc

    workdir = os.path.abspath(workdir) if workdir else os.getcwd()
    os.makedirs(workdir, exist_ok=True)

    def adapt(res, summary=None):
        clean = res.status == DRCStatus.CLEAN
        status = {DRCStatus.CLEAN: PASS, DRCStatus.FAIL: FAIL}.get(res.status, ERROR)
        return {
            "clean": clean,
            "status": status,
            "stage": "drc",
            "report_path": res.report_path,
            "error_count": res.violations if res.status in (DRCStatus.CLEAN, DRCStatus.FAIL) else -1,
            "rules_violated": sorted(res.rules or {}),
            "rule_counts": dict(res.rules or {}),
            "layout_load_errors": ([res.message] if res.status == DRCStatus.ERROR and res.message else []),
            "log": res.message or "",
            "log_path": res.log_path,
            "tool": res.tool,
            "engine": res.engine,
            "summary": summary or f"DRC: {res.summary()}",
        }

    if engine == "klayout":
        res = get_engine("klayout").run(gds_path, cell_name=cell_name, workdir=workdir, timeout=timeout)
        return adapt(res)

    signoff = run_dual_drc(gds_path, cell_name=cell_name, workdir=workdir, verbosity=0)
    primary = signoff.get("klayout") or (signoff.results[0] if signoff.results else None)
    if primary is None:
        return {
            "clean": False,
            "status": ERROR,
            "stage": "drc",
            "report_path": None,
            "error_count": -1,
            "rules_violated": [],
            "layout_load_errors": ["no DRC engine produced a result"],
            "log": signoff.reason,
            "log_path": None,
            "tool": "",
            "engine": "both",
            "summary": "DRC: NO ENGINE AVAILABLE",
        }
    out = adapt(primary, summary=f"DRC: {signoff.verdict} — {signoff.reason}")
    # On "both", the reconciled verdict decides, not either engine alone.
    out["clean"] = signoff.verdict == SignoffVerdict.PASS
    out["status"] = PASS if out["clean"] else FAIL
    out["engine"] = "both"
    out["signoff"] = signoff.as_dict()
    return out


def run_drc(gds_path, cell_name=None, engine="magic", workdir=None, clean=False, timeout=600):
    """Run Design Rule Check via iic-drc.sh.

    Args:
        gds_path: Path to GDS file.
        cell_name: Top cell name (auto from filename if None).
        engine: "magic" (default), "klayout", or "both".
        workdir: Working directory (default: current dir).
        clean: Remove previous result files.
        timeout: Max seconds (default 600).

    Returns:
        dict: {clean: bool, report_path: str|None, error_count: int,
               log: str, summary: str}  — summary is a 1-line AI-readable
               string like "DRC: CLEAN" or "DRC: 12 ERRORS".
    """
    _check_env()
    _check_script(IIC_DRC)
    gds_path = os.path.abspath(gds_path)
    if not os.path.isfile(gds_path):
        raise FileNotFoundError(f"GDS not found: {gds_path}")
    if os.path.getsize(gds_path) == 0:
        raise ValueError(f"GDS is empty: {gds_path}")
    cell = cell_name or os.path.splitext(os.path.basename(gds_path))[0]

    if engine in ("klayout", "both"):
        # Delegate to mg.drc, which is the real KLayout implementation.
        #
        # This used to shell out to iic-drc.sh with -k/-b, and every part of
        # that path was broken:
        #   * the script finds KLayout with `command -v klayout`, ignoring
        #     $MG_KLAYOUT -- and the project pins KLayout by absolute path
        #     precisely because distributions ship no `klayout` package;
        #   * it reads the deck from libs.tech/klayout/drc/<pdk>_mr.drc,
        #     which this PDK does not contain (the deck is under
        #     libs.tech/klayout/tech/drc/gf180mcu.drc);
        #   * it writes <cell>.klayout.drc.{feol,beol,density}.xml, while
        #     this function only ever looked for <stem>.magic.drc.rpt, so a
        #     KLayout report was never read even when one existed;
        #   * with no report parsed, the verdict fell through to a log
        #     substring test for "No DRC errors"/"CONGRATULATIONS" -- Magic's
        #     phrases. On engine="both" a Magic-clean run could therefore
        #     report DRC: CLEAN while KLayout had failed or found violations.
        # mg.drc.KLayoutDRC does it correctly: it honours the resolved
        # binary, uses the shipped deck, and reads the .lyrdb it produces.
        return _drc_via_engine(gds_path, cell, engine, workdir, timeout)

    # iic-drc.sh derives the cell from the GDS file stem: run it on a copy
    # named after the requested cell, never on a silently different one.
    resdir = os.path.abspath(workdir) if workdir else os.getcwd()
    os.makedirs(resdir, exist_ok=True)
    try:
        gds_for_drc = stage_gds_for_cell(gds_path, cell, resdir)
    except CellNotInGDS as exc:
        return {
            "clean": False,
            "status": ERROR,
            "stage": "drc",
            "report_path": None,
            "error_count": -1,
            "rules_violated": [],
            "layout_load_errors": [str(exc)],
            "log": str(exc),
            "summary": f"DRC: CELL NOT IN GDS ({exc})",
        }

    engine_flag = "-m"
    cmd = ["bash", IIC_DRC, engine_flag]
    if clean:
        cmd += ["-c"]
    if workdir:
        cmd += ["-w", os.path.abspath(workdir)]
    cmd.append(gds_for_drc)

    env = os.environ.copy()
    try:
        # Pin the exact verified binary; the script falls back to `magic` on
        # PATH only if this is unset, and PATH is precisely what we do not
        # want to trust here.
        env["MG_MAGIC"] = _config.magic_bin()
    except ToolError as e:
        return {
            "clean": False,
            "status": ERROR,
            "stage": "drc",
            "report_path": None,
            "error_count": -1,
            "rules_violated": [],
            "layout_load_errors": [],
            "log": str(e),
            "summary": "DRC: NO USABLE MAGIC",
        }

    from mg import mim_m2m3

    try:
        compatibility = mim_m2m3.prepare_compat(
            os.path.abspath(workdir) if workdir else os.getcwd(), gds_path, _config.pdk_config(), cell=cell
        )
    except mim_m2m3.MimPatchError as exc:
        return {
            "clean": False,
            "status": ERROR,
            "stage": "drc",
            "report_path": None,
            "error_count": -1,
            "rules_violated": [],
            "layout_load_errors": [],
            "log": str(exc),
            "summary": f"DRC: CANNOT CONFIGURE ({exc})",
        }
    if compatibility:
        env["MG_MAGIC_RCFILE"] = compatibility["rcfile"]
    elif _config.pdk_config().pdk == "ihp-sg13g2":
        from mg.ihp_verify import hbt_drc_engine

        compatibility = hbt_drc_engine(gds_for_drc, env["MG_MAGIC"], resdir)
        if compatibility:
            env["MG_MAGIC"] = compatibility["engine"]
            env.pop("CAD_ROOT", None)
    # A report that already existed before this run is stale unless the run
    # rewrote it (same rule as PEX's previous_stat check); it is never deleted.
    gds_stem_pre = os.path.splitext(os.path.basename(gds_for_drc))[0]
    prior_reports = {}
    for stem in (gds_stem_pre, cell):
        cand = os.path.join(resdir, f"{stem}.magic.drc.rpt")
        if os.path.isfile(cand):
            prior_reports[cand] = os.stat(cand).st_mtime_ns
    st = run_tool(
        "magic",
        ["bash"] + cmd[1:] if cmd[0] == "bash" else cmd,
        stage="magic_drc",
        workdir=os.path.abspath(workdir) if workdir else os.getcwd(),
        timeout=timeout or _config.tool_timeout("magic"),
        env=env,
    )
    if st["status"] == TIMEOUT:
        return {
            "clean": False,
            "status": TIMEOUT,
            "stage": "drc",
            "report_path": None,
            "error_count": -1,
            "rules_violated": [],
            "layout_load_errors": [],
            "log": st.get("message", ""),
            "log_path": st.get("log"),
            "summary": f"DRC: TIMEOUT after {st.get('timeout')}s",
        }
    if st["status"] == ERROR:
        return {
            "clean": False,
            "status": ERROR,
            "stage": "drc",
            "report_path": None,
            "error_count": -1,
            "rules_violated": [],
            "layout_load_errors": [],
            "log": st.get("message", ""),
            "log_path": st.get("log"),
            "summary": "DRC: COULD NOT RUN",
        }

    log = st.get("output", "")

    # iic-drc.sh names the report after the GDS FILE it was given, which is
    # now always the cell name (see stage_gds_for_cell).
    gds_stem = os.path.splitext(os.path.basename(gds_for_drc))[0]
    report = None
    for stem in (gds_stem, cell):
        cand = os.path.join(resdir, f"{stem}.magic.drc.rpt")
        if os.path.isfile(cand) and (
            cand not in prior_reports or os.stat(cand).st_mtime_ns != prior_reports[cand]
        ):
            report = cand
            break

    # The report ends with "[INFO] COUNT: <n>" — the number of error tiles.
    # Counting non-blank lines (the old behaviour) counted Magic's banner too.
    errors = None
    rules_hit = []
    if report:
        try:
            with open(report) as f:
                for line in f:
                    m = re.search(r"COUNT:\s*(\d+)", line)
                    if m:
                        errors = int(m.group(1))
                    elif (
                        line.strip()
                        and not line.startswith(" ")
                        and not line.startswith("-")
                        and "COUNT" not in line
                        and "[INFO]" not in line
                        and line.strip() != cell
                        and line.strip() != gds_stem
                    ):
                        rules_hit.append(line.strip())
        except Exception:
            pass

    # "COUNT: 0" on its own does NOT mean the layout is clean. Magic prints a
    # zero count just as happily when it never read the GDS at all — an
    # unreadable cell yields zero error tiles because there is no geometry to
    # check. A clean result therefore has to be corroborated: the run must
    # not have failed, and the log must not carry any of the signatures of a
    # layout that was never loaded.
    load_failures = [
        (r"is required by this techfile", "Magic is too old for this techfile"),
        (r"[Nn]othing in \"?cifinput", "techfile has no cifinput section — GDS cannot be read"),
        (r"[Cc]ell\s+\S+\s+couldn't be read", "the top cell could not be read"),
        (r"[Nn]othing here to extract", "Magic found no geometry"),
        (r"[Nn]o such file or directory", "an input file was missing"),
    ]
    blocked = [why for pat, why in load_failures if re.search(pat, log)]

    if blocked:
        is_clean = False
        errors = -1 if errors in (None, 0) else errors
        summary = f"DRC: FAILED TO READ LAYOUT ({blocked[0]})"
    elif errors is None:
        is_clean = "No DRC errors" in log or "CONGRATULATIONS" in log
        errors = 0 if is_clean else -1
        summary = "DRC: CLEAN" if is_clean else "DRC: NO REPORT PARSED"
    else:
        is_clean = errors == 0
        summary = "DRC: CLEAN" if is_clean else f"DRC: {errors} ERROR TILES"

    return {
        "clean": is_clean,
        "status": PASS if is_clean else FAIL,
        "stage": "drc",
        "report_path": report,
        "error_count": errors,
        "rules_violated": rules_hit,
        "layout_load_errors": blocked,
        "log": log.strip(),
        "log_path": st.get("log"),
        "tool": env.get("MG_MAGIC", "magic"),
        "summary": summary,
        "compatibility": compatibility,
        "cell": cell,
        "gds_loaded": gds_for_drc,
        "inputs": input_provenance(gds_path, cell),
    }


# ── LVS ──────────────────────────────────────────────────────────────

_SUBCKT_PORT_RE = re.compile(r"\.subckt\s+(\S+)\s+(.+)")


# ── unused-device filter ────────────────────────────────────────────────

#: A MOS model, by name. Only these are ever filtered.
_MOS_MODEL_RE = re.compile(r"(nfet|pfet|nmos|pmos)", re.IGNORECASE)


def filter_unused_mos(text):
    """Remove MOS instances whose four terminals are all on one net.

    A dummy gate is drawn as a transistor with drain, gate, source and bulk
    tied together. No voltage exists across any of its terminals at any
    bias, so it carries no current and is not part of the circuit; the
    schematic does not list it, and comparing it would fail LVS for a
    device that does nothing. Sign-off decks handle this the same way (an
    "unused device" filter applied to both netlists before comparison).

    This is deliberately the narrowest possible filter. A device with even
    one terminal on a different net — a grounded-gate clamp, a MOS
    capacitor, a switch that is merely off — is kept. Net names are compared
    exactly as written. And it cannot turn a mismatch into a match: it only
    removes devices, so a real device that a routing short has tied together
    disappears from the layout side and is then *missing* against the
    schematic.

    Returns ``(filtered_text, removed)`` where ``removed`` is a list of
    ``{"name", "model", "net"}`` in netlist order.
    """
    lines = text.split("\n")
    out, removed = [], []
    i = 0
    while i < len(lines):
        j = i + 1
        while j < len(lines) and lines[j].lstrip().startswith("+"):
            j += 1
        head = lines[i]
        tok = head.split()
        is_dummy = False
        if tok and tok[0][:1].upper() in ("X", "M") and len(tok) >= 6:
            nodes, model = tok[1:5], tok[5]
            if "=" not in model and _MOS_MODEL_RE.search(model) and len(set(nodes)) == 1:
                is_dummy = True
                removed.append({"name": tok[0], "model": model, "net": nodes[0]})
        if not is_dummy:
            out.extend(lines[i:j])
        i = j
    return "\n".join(out), removed


def _dummy_mode(sch_text):
    """``"explicit"`` when the schematic lists fully shorted MOS (its dummy
    gates), so LVS compares them as devices; ``"filtered"`` otherwise."""
    return "explicit" if filter_unused_mos(sch_text)[1] else "filtered"


def _parse_lvs_summary(report_path):
    """Parse netgen LVS report into structured AI-readable dict."""
    if not report_path or not os.path.isfile(report_path):
        return {
            "match": False,
            "device_mismatch": None,
            "net_mismatch": None,
            "mismatch_counts_reason": "no netgen report was produced",
            "port_swaps": [],
            "missing_devices": [],
            "message": "No report",
        }
    with open(report_path) as f:
        text = f.read()
    # "Circuits match uniquely" alone is NOT a pass: netgen prints it even
    # when it also reports property errors (e.g. a device built at twice the
    # netlist width) or when top-level pin matching failed.  Reporting those
    # as "LVS OK" is exactly the false pass this flow must not produce.
    # Only the TOP circuit's final result counts: a hierarchical report prints
    # "Circuits match uniquely" for every matched subcircuit, and one of those
    # lines says nothing about the top level.
    finals = re.findall(r"^Final result:\s*(.*)$", text, re.MULTILINE)
    if finals:
        topology_ok = "Circuits match uniquely" in finals[-1]
    else:
        verdicts = re.findall(r"Circuits match uniquely|Netlists do not match", text)
        topology_ok = bool(verdicts) and verdicts[-1] == "Circuits match uniquely"
    property_errors = "Property errors were found" in text
    pin_failure = "failed pin matching" in text
    match = topology_ok and not property_errors and not pin_failure
    # Counts of the TOP circuit: netgen prints one "Number of ..." line per
    # compared (sub)circuit and the top level comes last. The two columns are
    # separated by "|" with no guaranteed space after it.
    counts = {}
    for line in text.split("\n"):
        m = re.match(r"\s*Number of (devices|nets):\s+(\d+)\b.*?\|\s*Number of \1:\s+(\d+)\b", line)
        if m:
            counts[m.group(1)] = (int(m.group(2)), int(m.group(3)))
    # Devices netgen could not pair up, from the last "Subcircuit summary"
    # table (the top circuit's): a row whose other side is "(no matching
    # element)". Equal device counts do not mean the devices match (e.g. 06v0
    # vs 05v0 models).
    unmatched = {"layout": 0, "schematic": 0}
    tables = text.split("Subcircuit summary:")
    for row in tables[-1].split("\n") if len(tables) > 1 else []:
        if "|" not in row:
            continue
        left, right = (c.strip() for c in row.split("|", 1))
        for side, mine, other in (("layout", left, right), ("schematic", right, left)):
            n = re.match(r"^\S+\s+\((\d+)", other)
            if mine.startswith("(no matching element)") and n:
                unmatched[side] += int(n.group(1))
    dev_m, net_m, counts_reason, counts_equal = None, None, None, False
    if topology_ok:
        # Top circuit matches uniquely: no device or net differs.
        dev_m, net_m = 0, 0
        if property_errors:
            # match stays False: the counts are 0 because the topology agrees,
            # and the reason says what is wrong instead.
            counts_reason = "property errors only (see report)"
    elif "devices" in counts and "nets" in counts:
        dev_m = max(
            abs(counts["devices"][0] - counts["devices"][1]), unmatched["layout"], unmatched["schematic"]
        )
        net_m = abs(counts["nets"][0] - counts["nets"][1])
        if dev_m == 0 and net_m == 0:
            # Counts agree but the circuits do not match: 0 would read as
            # "nothing differs", which is false.
            dev_m = net_m = None
            counts_equal = True
            counts_reason = "counts equal; devices or connectivity differ, see report"
    else:
        counts_reason = (
            "netgen report has no 'Number of devices/nets' "
            "lines for the top circuit and the circuits do not "
            "match uniquely"
        )
    swaps = re.findall(r"(\w+)\s+\|\s+(\w+)\s+\*\*Mismatch", text)
    missing = re.findall(r"no matching.*?Instance:\s+(\S+)", text)
    if match:
        message = "LVS OK"
    elif pin_failure:
        message = "LVS FAIL: top-level pin matching failed"
    elif property_errors and topology_ok:
        message = "LVS FAIL: topology matches but device properties differ"
    else:
        message = "LVS MISMATCH"

    props = re.findall(r"^\s*(\w+) circuit1:\s*(\S+)\s+circuit2:\s*(\S+)", text, re.MULTILINE)
    return {
        "match": match,
        "topology_match": topology_ok,
        "property_errors": property_errors,
        "pin_matching_failed": pin_failure,
        "property_mismatches": [{"param": a, "layout": b, "schematic": c} for a, b, c in props[:20]],
        "device_mismatch": dev_m,
        "net_mismatch": net_m,
        "mismatch_counts_reason": counts_reason,
        "counts_equal": counts_equal,
        "unmatched_devices": unmatched,
        "device_counts": (
            {"layout": counts["devices"][0], "schematic": counts["devices"][1]}
            if "devices" in counts
            else None
        ),
        "net_counts": (
            {"layout": counts["nets"][0], "schematic": counts["nets"][1]} if "nets" in counts else None
        ),
        "port_swaps": [(a, b) for a, b in swaps],
        "missing_devices": missing,
        "message": message,
    }


def _flatten_netlist(extracted_path, out_path=None):
    """Pass-through: extracted netlist with port-order fix only.

    Magic's ``ext2spice lvs`` produces X-instances (e.g.
    ``X0 d g s b nfet_03v3 ...``) which netgen compares directly against
    the schematic's M-elements using the PDK setup file for pin mapping.
    """
    out = out_path or extracted_path.replace(".spice", "_flat.spice")
    import shutil

    shutil.copy2(extracted_path, out)
    return out


def _mos_alt():
    """Regex alternation of the active PDK's drawn MOS models (GF180: the
    historical ``pfet_03v3|nfet_03v3``)."""
    profile = _active_profile()
    if profile is None or getattr(profile, "family", "gf180") == "gf180":
        return "pfet_03v3|nfet_03v3"
    return "|".join(re.escape(m) for m in sorted(_default_mosfet_models(profile)))


def _match_extracted_to_schematic(xtr_lines, xtr_ports, sch_lines, sch_ports):
    """Match extracted X-instances to schematic M-instances by topology.

    Returns:
        (merged_map, xtr_node_to_sch_net):
            merged_map: dict mapping internal node → set of merged schematic net names
            xtr_node_to_sch_net: dict mapping internal node → single merged net name
    """
    xtr_devs = []
    sch_devs = []

    for line in xtr_lines:
        m = re.match(r'X(\d+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(' + _mos_alt() + r')\s', line)
        if m:
            idx, d, g, s, b, model = m.groups()
            wm = re.search(r'\bw=(\S+)', line, re.IGNORECASE)
            w = wm.group(1) if wm else "?"
            xtr_devs.append((int(idx), model, d, g, s, b, w))

    for line in sch_lines:
        m = re.match(r'XM(\d+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(' + _mos_alt() + r')\s', line)
        if m:
            idx, d, g, s, b, model = m.groups()
            wm = re.search(r'W=(\S+)', line)
            w = wm.group(1) if wm else "?"
            sch_devs.append((int(idx), model, d, g, s, b, w))

    node_to_sch_net = {}
    used_sch = set()

    for xd in xtr_devs:
        xi, xm, xdrain, xgate, xsrc, xbody, xw = xd
        best_match = None
        best_score = -1
        for sd in sch_devs:
            si, sm, sdrain, sgate, ssrc, sbody, sw = sd
            if si in used_sch:
                continue
            score = 0
            if xm == sm:
                score += 10
            if sdrain in sch_ports:
                if xdrain == sdrain:
                    score += 8
                elif xdrain not in xtr_ports:
                    score -= 5
            if sgate in sch_ports:
                if xgate == sgate:
                    score += 8
                elif xgate not in xtr_ports:
                    score -= 5
            if xw != "?" and sw != "?" and xw.upper() == sw.upper():
                score += 5
            if xsrc.upper() in ("VDD", "VSS") and ssrc.upper() in ("VDD", "VSS"):
                score += 2
            if xbody.upper() in ("VDD", "VSS") and sbody.upper() in ("VDD", "VSS"):
                score += 2
            if score > best_score:
                best_score = score
                best_match = sd
        if best_match:
            si, sm, sdrain, sgate, ssrc, sbody, sw = best_match
            used_sch.add(si)
            pins_xtr = [xdrain, xgate, xsrc, xbody]
            pins_sch = [sdrain, sgate, ssrc, sbody]
            for pxtr, psch in zip(pins_xtr, pins_sch):
                if pxtr not in xtr_ports:
                    if pxtr not in node_to_sch_net:
                        node_to_sch_net[pxtr] = set()
                    node_to_sch_net[pxtr].add(psch)
                elif psch not in sch_ports:
                    # Port pin reused for internal connection — track it
                    if pxtr not in node_to_sch_net:
                        node_to_sch_net[pxtr] = set()
                    node_to_sch_net[pxtr].add(psch)

    merged_map = {}
    for node, nets in node_to_sch_net.items():
        if len(nets) > 1:
            merged_map[node] = nets
    return merged_map, node_to_sch_net


def _merge_schematic_nets(sch_content, merge_map):
    """DISABLED — retained only to document why automatic net merging is off.

    This rewrote the *schematic* netlist to match whatever the layout
    extracted, which makes LVS compare the layout against itself: any
    router-induced short became "correct" instead of being reported.
    The only call site is commented out in run_lvs() and must stay that
    way. If LVS reports a merged net, fix the layout, not the netlist.
    """
    raise RuntimeError(
        "_merge_schematic_nets is disabled: it masks real shorts by editing the schematic to match the layout"
    )
    # --- original implementation retained below, unreachable ---

    lines = sch_content.split('\n')
    port_nets = set()
    for line in lines:
        if line.startswith('.subckt '):
            port_nets.update(line.split()[2:])
            break

    all_nets_to_merge = set()
    for nets in merge_map.values():
        all_nets_to_merge.update(nets)

    if not all_nets_to_merge:
        return sch_content

    chosen = {}
    for nets in merge_map.values():
        if nets & port_nets:
            target = min(nets & port_nets)
        else:
            target = min(nets)
        for n in nets:
            chosen[n] = target

    out_lines = []
    for line in lines:
        if line.startswith('.subckt '):
            parts = line.split()
            ports = parts[2:]
            new_ports = []
            for p in ports:
                p2 = chosen.get(p, p)
                if p2 not in new_ports:
                    new_ports.append(p2)
            out_lines.append(' '.join([parts[0], parts[1]] + new_ports))
        elif line.startswith('+') or line.startswith('.lib') or line.startswith('.ends'):
            out_lines.append(line)
        else:
            tokens = line.split()
            new_tokens = [chosen.get(t, t) for t in tokens]
            out_lines.append(' '.join(new_tokens))
    return '\n'.join(out_lines)


_STD_CELL_SUBCKT = re.compile(r"^\.subckt\s+gf180mcu_\S+.*?^\.ends\b[^\n]*", re.M | re.S | re.I)


def align_std_cell_models(text):
    """Name GF180 standard-cell MOS models the way Magic extracts them.

    The standard-cell SPICE declares nfet_06v0/pfet_06v0; the Magic tech
    extracts the same devices as nfet_05v0/pfet_05v0, so a composed parent
    carrying fill/tap/endcap cells never matches as exported. Only
    ``.subckt gf180mcu_*`` bodies are rewritten — macro leaves are never
    touched. Returns ``(text, devices_renamed)``.
    """
    changed = 0

    def rewrite(m):
        nonlocal changed
        new, n = re.subn(r"\b([np]fet)_06v0\b", r"\1_05v0", m.group(0))
        changed += n
        return new

    out = _STD_CELL_SUBCKT.sub(rewrite, text)
    return out, changed


def _netgen_pdk_names():
    """``(PDK_ROOT, PDK, PDKPATH)`` for the netgen setup lookup.

    The environment wins (``profile.env()`` sets it for a whole call). With
    ``$PDK`` unset the profile default is used, which is gf180mcuD, so a bare
    GF180 call resolves exactly as before and a sky130 call never falls back
    to a hardcoded GF180 name.
    """
    root = os.environ.get('PDK_ROOT', '/foss/pdks')
    pdk = os.environ.get('PDK')
    if not pdk:
        prof = _active_profile()
        pdk = prof.name if prof is not None else 'gf180mcuD'
    return root, pdk, os.environ.get('PDKPATH', f'{root}/{pdk}')


#: The legacy GF180 text, kept as the fallback when no profile is available.
_LEGACY_PERMUTE_MODELS = ["pfet_03v3", "nfet_03v3"]


def lvs_setup_text(setup_text, profile=None):
    """Netgen setup used by run_lvs: the PDK file, adjusted for MG.

    * ``permute default`` is removed where the PDK constant says so (it
      reorders top-cell ports); the PDK file still permutes its own devices.
    * An unconditional drain-source permute is appended for every model in
      ``profile.lvs_permute_models``, so the model names always come from the
      PDK in play. GF180 yields exactly the text this function replaced.
    """
    from mg.pdk_rules import pdk_constant

    if profile is None:
        models, strip = _LEGACY_PERMUTE_MODELS, True
    else:
        models = profile.lvs_permute_models
        strip = bool(pdk_constant(profile, "lvs_strip_permute_default"))
    if strip:
        setup_text = setup_text.replace("permute default\n", "")
    tail = '\n# Unconditional drain-source permute for MOSFETs\n'
    for model in models:
        tail += f'permute "-circuit1 {model}" 1 3\npermute "-circuit2 {model}" 1 3\n'
    return setup_text + tail


def _prepare_lvs_inputs(gds_path, cell, wd, netlist_content, netlist_path, auto_fix_ports):
    """Preserve input provenance before adapting the schematic to the active PDK."""
    if netlist_content is not None:
        sch_path = os.path.join(wd, f"{cell}.sch.spice")
        with open(sch_path, "w") as f:
            f.write(netlist_content)
    elif netlist_path is not None:
        sch_path = os.path.abspath(netlist_path)
    else:
        raise ValueError("Provide netlist_path or netlist_content")

    inputs = input_provenance(gds_path, cell, schematic=sch_path)
    inputs["gds_copy"] = keep_input_gds(gds_path, cell, wd)
    with open(sch_path) as f:
        sch_text = f.read()
    # sky130 native passives: compare under the PDK's own parameter names.
    sch_text, _native_changed = native_passive_lvs_text(sch_text)
    if _native_changed:
        sch_path = os.path.join(wd, f"{cell}.lvs_native_passives.spice")
        with open(sch_path, "w") as f:
            f.write(sch_text)

    sch_ports = []
    _sch_head = _select_subckt(parse_subckt_headers(sch_text), cell)
    if _sch_head is not None:
        sch_ports = list(_sch_head["ports"])
    elif auto_fix_ports and "subckt" in sch_text.lower():
        print(
            f"  [LVS] port fix skipped: schematic has no .subckt named "
            f"{cell} and is not a single-subcircuit file"
        )
    return sch_path, sch_text, sch_ports, inputs


def _netgen_setup_path():
    """Resolve the active PDK setup including installations with symlinks."""
    _pdk_root, _pdk, _pdkpath = _netgen_pdk_names()
    setup_path = os.path.join(_pdkpath, 'libs.tech', 'netgen', f'{_pdk}_setup.tcl')
    # Resolve symlinks (volare uses relative symlinks that may break)
    if not os.path.isfile(setup_path):
        setup_path = os.path.realpath(setup_path)
    if not os.path.isfile(setup_path):
        # Fallback: search under PDK_ROOT
        import glob as _glob

        candidates = _glob.glob(f'{_pdk_root}/**/{_pdk}/libs.tech/netgen/{_pdk}_setup.tcl', recursive=True)
        if candidates:
            setup_path = candidates[0]
    if not os.path.isfile(setup_path):
        raise FileNotFoundError(
            f"PDK netgen setup not found: {setup_path}. "
            f"Check PDK_ROOT={_pdk_root}, PDK={_pdk}, PDKPATH={_pdkpath}"
        )
    return setup_path


def _write_netgen_setup(wd, compatibility):
    """Write a run-local setup, keeping installed PDK files unchanged."""
    setup_path = _netgen_setup_path()
    # Custom setup: no permute default (prevents top-cell port reordering),
    # but add unconditional drain-source permute for MOSFETs
    custom_setup = os.path.join(wd, "lvs_custom_setup.tcl")
    with open(setup_path) as f:
        setup_text = f.read()
    setup_text = lvs_setup_text(setup_text, _active_profile())
    netgen_compat = None
    if compatibility and compatibility.get("patch") == "gf180-mim-m2m3":
        from mg import mim_m2m3

        setup_text, netgen_compat = mim_m2m3.netgen_setup_compat(
            setup_text, wd, model=compatibility["model"], original_path=setup_path
        )
    with open(custom_setup, "w") as f:
        f.write(setup_text)
    return custom_setup, netgen_compat


def _invoke_netgen(xtr_file, report_file, *, cell, sch_path, custom_setup, wd, timeout):
    """Run netgen LVS. Returns (stage_dict, report_path_or_None).

    The netlist is re-validated here as well as at the call site. This is
    the last point before a file is handed to a tool that will happily
    block forever on the wrong kind of input, so it is worth checking
    twice rather than trusting a caller.
    """
    ok, why = validate_spice_netlist(xtr_file)
    if not ok:
        return _stage("lvs", ERROR, tool="netgen", message=f"refusing to run netgen: {why}"), None
    try:
        netgen = _config.netgen_bin()
    except ToolError as e:
        return _stage("lvs", ERROR, tool="netgen", message=str(e)), None

    st = run_tool(
        "netgen",
        [netgen, "-batch", "lvs", f"{xtr_file} {cell}", f"{sch_path} {cell}", custom_setup, report_file],
        stage="netgen_lvs",
        workdir=wd,
        timeout=timeout or _config.tool_timeout("netgen"),
    )
    return st, (report_file if os.path.isfile(report_file) else None)


def _netgen_failure(result, cell, inputs):
    """Preserve the LVS result schema when Netgen did not produce a report."""
    st = result or _stage("lvs", ERROR, tool="netgen", message="netgen unavailable")
    msg = st.get("message") or (
        f"netgen exceeded {st.get('timeout')}s and was terminated"
        if st.get("status") == TIMEOUT
        else "netgen could not be run"
    )
    detail = "\n".join(f"    {line_text}" for line_text in st.get("relevant", [])[:5])
    text = (
        f"[ERROR][NETGEN_LVS]\n\n  design : {cell}\n"
        f"  tool   : {st.get('tool')}\n  {msg}\n"
        + (f"\nRelevant output:\n{detail}\n" if detail else "")
        + (f"\nFull log:\n  {st.get('log')}\n" if st.get("log") else "")
    )
    print(text)
    return {
        "match": False,
        "status": st.get("status", ERROR),
        "stage": "lvs",
        "report_path": None,
        "log": text,
        "inputs": inputs,
        "summary": {
            "match": False,
            "status": st.get("status", ERROR),
            "topology_match": False,
            "property_errors": False,
            "pin_matching_failed": False,
            "property_mismatches": [],
            "device_mismatch": None,
            "net_mismatch": None,
            "mismatch_counts_reason": "netgen did not produce a report",
            "port_swaps": [],
            "missing_devices": [],
            "message": msg,
        },
    }


def run_lvs(
    gds_path,
    netlist_path=None,
    netlist_content=None,
    cell_name=None,
    workdir=None,
    auto_fix_ports=True,
    auto_permute_sd=False,
    timeout=600,
    expected_unused_mos=None,
):
    """Run Layout vs Schematic via netgen with auto port-order fix + flatten.

    Keep schematic nets distinct so a routing short remains visible to
    Netgen. Port-order correction only changes the extracted netlist.

    Usage:
        lvs = run_lvs("out.gds", netlist_content=netlist)
        if lvs["match"]:
            print("LVS passed!")
        else:
            s = lvs["summary"]
            print(f"Port swaps: {s['port_swaps']}")

    Args:
        gds_path: Path to GDS layout.
        netlist_path: Path to schematic SPICE netlist.
        netlist_content: SPICE netlist string (saved to temp file).
        cell_name: Top cell name (auto from GDS filename if None).
        workdir: Working directory (temp dir if None).
        auto_fix_ports: If True, extracts layout netlist and reorders its
            ports to match the schematic before running LVS.
        auto_permute_sd: If True and the first LVS attempt mismatches,
            also tries a drain↔source-permuted version of the extracted
            netlist and returns the better result.
        timeout: Max seconds (default 600).
        expected_unused_mos: How many dummy gates the layout was drawn with.
            Fully shorted MOS devices are filtered from both netlists before
            the comparison (see :func:`filter_unused_mos`); when this is
            given and the number filtered from the layout differs, LVS FAILS
            — the layout contains a shorted device nobody asked for, or is
            missing one that was. ``None`` skips the count check only.

    Returns:
        dict: {match: bool, report_path: str|None, log: str,
               summary: dict}  — summary has keys: match, device_mismatch,
               net_mismatch, port_swaps, missing_devices, message, and
               unused_mos_filtered ({layout, schematic, expected, devices}).
    """
    _check_env()
    gds_path = os.path.abspath(gds_path)
    if not os.path.isfile(gds_path):
        raise FileNotFoundError(f"GDS not found: {gds_path}")
    cell = cell_name or os.path.splitext(os.path.basename(gds_path))[0]
    wd = os.path.abspath(workdir) if workdir else tempfile.mkdtemp(prefix="lvs_")
    os.makedirs(wd, exist_ok=True)

    sch_path, sch_text, sch_ports, inputs = _prepare_lvs_inputs(
        gds_path, cell, wd, netlist_content, netlist_path, auto_fix_ports
    )

    # Extract layout
    bjt_lvs_defaults = {"count": 0, "checked_count": 0}
    xtr = extract_layout_netlist(gds_path, cell, wd, timeout=timeout, netlist_text=sch_text)
    profile = _active_profile()
    if profile is not None and profile.name == "ihp-sg13cmos5l" and re.search(r"(?i)\bcap_cmomf\b", sch_text):
        from mg.ihp_verify import mom_lvs

        native, path = mom_lvs(profile, gds_path, cell, sch_text, wd, timeout)
        inputs["native_lvs"] = native
        if not path:
            return dict(
                match=False,
                status=FAIL,
                inputs=inputs,
                stage="lvs",
                tool="KLayout",
                summary={"message": "IHP KLayout MOM comparison failed"},
                report_path=native["report_path"],
                log_path=native["log_path"],
            )
        xtr.update(success=True, netlist_path=path)
    if xtr["success"]:
        # Compare the extracted topology as-is. Merging schematic nets to
        # compensate for source/drain swaps can mask real shorts. Netgen
        # handles legal swaps through the PDK setup.

        flat_path = _flatten_netlist(xtr["netlist_path"])
        if sch_ports and auto_fix_ports:
            fix_port_order(flat_path, sch_ports, cell=cell)
        xtr_path = flat_path

        # Dummy gates are in the layout and not in the schematic. Filter the
        # fully shorted MOS devices from BOTH sides — the same rule for both,
        # so a schematic that lists its dummies still compares correctly —
        # and keep the unfiltered extraction on disk for PEX and inspection.
        with open(flat_path) as f:
            filtered, unused_layout = filter_unused_mos(f.read())
        sch_filtered, unused_sch = filter_unused_mos(sch_text)
        dummy_mode = _dummy_mode(sch_text)
        # dummy_mode "explicit": the schematic lists its dummy gates, so they
        # are compared as devices and nothing is removed from either side.
        if unused_layout and dummy_mode == "filtered":
            xtr_path = os.path.join(wd, f"{cell}_extracted_lvs.spice")
            with open(xtr_path, "w") as f:
                f.write(filtered)
        if unused_sch and dummy_mode == "filtered":
            sch_path = os.path.join(wd, f"{cell}.lvs_schematic.spice")
            with open(sch_path, "w") as f:
                f.write(sch_filtered)
        # Composed parents carry GF180 standard cells whose SPICE names the
        # 6V models while Magic extracts 05v0: align the comparison copy only.
        with open(sch_path) as f:
            sch_cmp = f.read()
        if _std_cell_alignment_applies():
            sch_aligned, std_renamed = align_std_cell_models(sch_cmp)
        else:
            sch_aligned, std_renamed = sch_cmp, 0
        if std_renamed:
            sch_path = os.path.join(wd, f"{cell}.lvs_schematic.spice")
            with open(sch_path, "w") as f:
                f.write(sch_aligned)
            print(
                f"  [LVS] standard-cell models aligned to the Magic "
                f"extraction: {std_renamed} devices (06v0 -> 05v0)"
            )
        unused = {
            "layout": len(unused_layout),
            "schematic": len(unused_sch),
            "expected": expected_unused_mos,
            "devices": unused_layout,
            "std_cell_models_aligned": std_renamed,
            "removed": dummy_mode == "filtered",
        }
        if dummy_mode == "explicit":
            print(
                f"  [LVS] dummy gates compared explicitly: {len(unused_sch)} "
                f"listed in the schematic, {len(unused_layout)} in the layout"
            )
        elif unused_layout or unused_sch:
            print(
                f"  [LVS] unused-device filter: {len(unused_layout)} fully "
                f"shorted MOS removed from the layout netlist, "
                f"{len(unused_sch)} from the schematic"
            )
        # Native BJT extraction omits semantic defaults that a schematic may
        # spell out. Complete BOTH comparison copies, using qualified active
        # model defaults; never edit raw extraction, schematic inputs or PEX.
        from mg.magic_compat import prepare_bjt_lvs_comparison, BJTOrderError

        try:
            bjt_lvs_defaults = prepare_bjt_lvs_comparison(
                xtr_path, sch_path, workdir=wd, cfg=_config.pdk_config()
            )
        except (BJTOrderError, OSError, UnicodeError) as exc:
            message = f"BJT LVS default qualification failed: {exc}"
            return {
                "match": False,
                "status": FAIL,
                "stage": "lvs",
                "report_path": None,
                "inputs": inputs,
                "log": message,
                "summary": {"match": False, "status": FAIL, "message": message},
                "bjt_lvs_defaults": {"status": FAIL, "message": message},
                "bjt_normalization": xtr.get("bjt_normalization", {"count": 0}),
                "pnp_normalization": xtr.get("pnp_normalization", {"count": 0}),
            }
        xtr_path = bjt_lvs_defaults["layout_path"]
        sch_path = bjt_lvs_defaults["schematic_path"]
    else:
        # LVS depends on extraction; without an extracted netlist there is
        # nothing to compare and the stage is SKIPPED, not failed-open.
        #
        # This branch used to read `xtr_path = gds_path`, handing netgen the
        # raw GDS as though it were a netlist. netgen does not reject binary
        # input — it waits, and the regression stopped dead at the first
        # circuit. Never substitute a different file for a missing one.
        msg = xtr.get("message") or "Magic extraction produced no usable netlist"
        bjt_normalization = xtr.get("bjt_normalization", {})
        lvs_status = FAIL if bjt_normalization.get("status") == FAIL else SKIP
        detail = "\n".join(f"    {line_text}" for line_text in xtr.get("relevant", [])[:5])
        report_txt = (
            f"[ERROR][MAGIC_EXTRACTION]\n\n"
            f"Magic failed while extracting:\n"
            f"  design : {cell}\n"
            f"  GDS    : {gds_path}\n"
            f"  tool   : {xtr.get('tool', 'magic')}\n\n"
            f"  {msg}\n"
            + (f"\nRelevant output:\n{detail}\n" if detail else "")
            + "\nLVS was SKIPPED because no valid extracted SPICE netlist "
            "was generated.\n" + (f"\nFull log:\n  {xtr.get('log_path')}\n" if xtr.get("log_path") else "")
        )
        print(report_txt)
        return {
            "match": False,
            "status": lvs_status,
            "stage": "lvs",
            "skipped_because": "extraction",
            "inputs": inputs,
            "extraction": {k: xtr.get(k) for k in ("status", "message", "log_path", "tool")},
            "report_path": None,
            "bjt_normalization": bjt_normalization,
            "pnp_normalization": xtr.get("pnp_normalization", bjt_normalization),
            "log": report_txt,
            "summary": {
                "match": False,
                "status": lvs_status,
                "topology_match": False,
                "property_errors": False,
                "pin_matching_failed": False,
                "property_mismatches": [],
                "device_mismatch": None,
                "net_mismatch": None,
                "mismatch_counts_reason": "LVS was skipped: no extracted netlist",
                "port_swaps": [],
                "missing_devices": [],
                "message": "LVS SKIPPED — Magic extraction did not produce a "
                "valid netlist (see extraction log)",
            },
        }

    from functools import partial

    _compat = xtr.get("compatibility")
    custom_setup, netgen_compat = _write_netgen_setup(wd, _compat)
    compare = partial(
        _invoke_netgen, cell=cell, sch_path=sch_path, custom_setup=custom_setup, wd=wd, timeout=timeout
    )

    # ── First attempt: original extracted netlist ──
    report = os.path.join(wd, f"{cell}.lvs.out")
    r, report_path = compare(xtr_path, report)

    if r is None or r.get("status") in (ERROR, TIMEOUT):
        return _netgen_failure(r, cell, inputs)

    log = r.get("output", "")
    summary = _parse_lvs_summary(report_path)

    # ── Fallback: permute D/S and retry ──
    if not summary["match"] and auto_permute_sd and xtr.get("success"):
        print("  [LVS] mismatch — retrying with permuted D/S…")
        try:
            perm_path = os.path.join(wd, f"{cell}_permuted_flat.spice")
            with open(xtr_path) as f:
                perm_content = permute_mosfet_sd(f.read())
            with open(perm_path, "w") as f:
                f.write(perm_content)
            report2 = os.path.join(wd, f"{cell}.lvs_permuted.out")
            r2, report_path2 = compare(perm_path, report2)
            if r2 is not None and r2.get("status") not in (ERROR, TIMEOUT):
                log2 = r2.get("output", "")
                summary2 = _parse_lvs_summary(report_path2)
                if summary2["match"]:
                    print("  [LVS] permuted D/S → MATCH ✓")
                    report_path = report_path2
                    log = log2
                    summary = summary2
                else:
                    print("  [LVS] permuted D/S still MISMATCH — issue is NOT D/S ordering")
                    log += "\n\n--- permuted retry ---\n" + log2
            else:
                print("  [LVS] permuted retry failed (netgen error)")
        except Exception as e:
            print(f"  [LVS] permute fallback error: {e}")

    summary["unused_mos_filtered"] = unused
    summary["dummy_mode"] = dummy_mode
    if dummy_mode == "explicit":
        summary["dummies_compared"] = unused["schematic"]
        if expected_unused_mos is not None and unused["schematic"] != int(expected_unused_mos):
            summary["match"] = False
            summary["message"] = (
                f"LVS FAIL: the schematic lists {unused['schematic']} dummy gate(s) "
                f"but the layout was drawn with {int(expected_unused_mos)}; "
                f"netgen said: {summary.get('message')}"
            )
            print(f"  [LVS] {summary['message']}")
    elif expected_unused_mos is not None and unused["layout"] - unused["schematic"] != int(
        expected_unused_mos
    ):
        # Not a tolerance: the placer knows how many dummy gates it drew.
        # Any other number means a device is fully shorted that should not
        # be, or a dummy is not where it was drawn.
        summary["match"] = False
        summary["message"] = (
            f"LVS FAIL: {unused['layout']} fully shorted MOS device(s) were "
            f"filtered from the layout ({unused['schematic']} from the "
            f"schematic) but the layout was drawn with "
            f"{int(expected_unused_mos)} dummy gate(s); netgen said: "
            f"{summary.get('message')}"
        )
        print(f"  [LVS] {summary['message']}")
    summary["status"] = PASS if summary["match"] else FAIL
    return {
        "match": summary["match"],
        "status": summary["status"],
        "stage": "lvs",
        "report_path": report_path,
        "inputs": inputs,
        "log": log.strip(),
        "summary": summary,
        "tool": r.get("tool", "netgen"),
        "log_path": r.get("log"),
        "bjt_lvs_defaults": bjt_lvs_defaults,
        "compatibility": _compat,
        "netgen_compatibility": netgen_compat,
        "bjt_normalization": xtr.get("bjt_normalization", {"count": 0}),
        "pnp_normalization": xtr.get("pnp_normalization", {"count": 0}),
    }


# ── PEX ──────────────────────────────────────────────────────────────


def _pex_provenance(env, pex_compat, resdir, cell, mode, mode_labels, gds=None):
    """What produced a PEX netlist: extractor script, Magic binary and version,
    rcfile, technology deck and extraction commands/style. Best effort and
    additive: a field that cannot be determined is None, never an error. Also
    written next to the netlist as ``pex_provenance.json``."""
    import json

    cfg = None
    try:
        cfg = _config.pdk_config()
    except Exception:  # noqa: BLE001
        pass
    info = getattr(_config, "_CACHE", {}).get("magic")
    rcfile = env.get("MG_MAGIC_RCFILE") or (str(cfg.magicrc) if cfg else None)
    deck = None
    if pex_compat and pex_compat.get("patched_tech"):
        deck = str(pex_compat["patched_tech"])
    elif cfg:
        deck = str(cfg.magic_techfile)
    commands, style = [], None
    tcl = os.path.join(resdir, f"pex_{cell}.tcl")
    try:
        with open(tcl) as f:
            commands = [
                line_text.strip()
                for line_text in f
                if line_text.strip().startswith(("extract", "ext2spice", "extresist"))
            ]
        style = next(
            (line_text.split(None, 2)[2] for line_text in commands if line_text.startswith("extract style")),
            "technology default (no `extract style` command)",
        )
    except OSError:
        pass
    # Name the binary the run used: MG_MAGIC in the run environment wins over the
    # (process-wide, possibly stale) cached detection. The cached version is only
    # reported when it belongs to that same binary.
    magic_path = env.get("MG_MAGIC") or getattr(info, "path", None)
    info_path = getattr(info, "path", None)
    same = bool(
        magic_path and info_path and os.path.realpath(str(magic_path)) == os.path.realpath(str(info_path))
    )
    prov = {
        "extractor_script": os.path.abspath(IIC_PEX),
        "gds_sha256": sha256_file(gds),
        "gds": os.path.abspath(gds) if gds else None,
        "cell": cell,
        "magic_path": magic_path,
        "magic_version": (getattr(info, "version_string", None) or None) if same else None,
        "rcfile": rcfile,
        "deck": deck,
        "extract_style": style,
        "extract_commands": commands,
        "mode": mode_labels.get(mode, str(mode)),
        "tcl_script": tcl if commands else None,
    }
    try:
        with open(os.path.join(resdir, "pex_provenance.json"), "w") as f:
            json.dump(prov, f, indent=2)
            f.write("\n")
    except OSError:
        pass
    return prov


def _align_pex_ports(path, schematic, cell, extracted_cell):
    """Match a flat top-level PEX interface to its source without renaming any net."""
    with open(schematic) as f:
        source = [h for h in parse_subckt_headers(f.read()) if h["name"].lower() == cell.lower()]
    with open(path) as f:
        text = f.read()
    heads = parse_subckt_headers(text)
    if len(source) != 1 or len(heads) != 1 or heads[0]["name"].lower() != extracted_cell.lower():
        return
    head = heads[0]
    # fix_port_order rewrites the declaration. Leave parameterized headers intact.
    header = " ".join(text.split("\n", head["end"])[head["start"] : head["end"]])
    if "=" in header or "params:" in header.lower():
        return
    if head["ports"] != source[0]["ports"]:
        fix_port_order(path, source[0]["ports"], cell=extracted_cell)


def run_pex(
    gds_path,
    cell_name=None,
    mode=2,
    subcircuit=True,
    pex_name=None,
    workdir=None,
    permute_sd=False,
    timeout=600,
    mim_model=None,
):
    """Run Parasitic Extraction via iic-pex.sh.

    Args:
        gds_path: Path to GDS layout.
        cell_name: Top cell name (auto from filename if None).
        mode: 1=C-decoupled, 2=C-coupled (default), 3=full-RC.
        subcircuit: Include .subckt definition.
        pex_name: Output subcircuit name (default: cell_name).
        workdir: Working directory (default: current dir).
        permute_sd: If True, apply drain↔source permutation to the
            output PEX netlist so that D/S assignment matches the
            schematic (safe for symmetric MOSFETs).
        timeout: Max seconds (default 600).
        mim_model: for a layout with a Metal2/Metal3 MIM, the model the
            extracted capacitor is named after. Default: the one used by the
            schematic ``<workdir>/<cell>.spice`` when present, else
            ``cap_mim_2f0_m2m3_noshield`` (recorded as model_source).

    Returns:
        dict: {pex_path: str|None, mode: str, log: str,
               summary: str}  — summary is e.g. "PEX: OK (C-coupled)".
    """
    _check_env()
    _check_script(IIC_PEX)
    gds_path = os.path.abspath(gds_path)
    if not os.path.isfile(gds_path):
        raise FileNotFoundError(f"GDS not found: {gds_path}")
    cell = cell_name or os.path.splitext(os.path.basename(gds_path))[0]

    resdir = os.path.abspath(workdir) if workdir else os.getcwd()
    os.makedirs(resdir, exist_ok=True)

    # iic-pex.sh derives cell name from filename, so copy GDS to match cell name
    gds_for_pex = stage_gds_for_cell(gds_path, cell, resdir, require_cell=False)

    cmd = ["bash", IIC_PEX, "-m", str(mode), "-s", "1" if subcircuit else "0"]
    if pex_name:
        cmd += ["-n", pex_name]
    if workdir:
        cmd += ["-w", resdir]
    cmd.append(gds_for_pex)

    base = pex_name or cell
    expected_pex = os.path.join(resdir, f"{base}.pex.spice")
    previous_stat = os.stat(expected_pex) if os.path.isfile(expected_pex) else None

    env = os.environ.copy()
    try:
        # Same as run_drc: pin the verified Magic. Without it the script looks
        # only on PATH, which an MG-built Magic is deliberately not on.
        env["MG_MAGIC"] = _config.magic_bin()
    except ToolError as e:
        return {"pex_path": None, "mode": str(mode), "log": str(e), "summary": f"PEX: ERROR ({e})"}
    from mg import mim_m2m3

    sch_file = os.path.join(resdir, f"{cell}.spice")
    try:
        pex_compat = mim_m2m3.prepare_compat(
            resdir,
            gds_path,
            _config.pdk_config(),
            cell=cell,
            model=mim_model,
            netlist_text=open(sch_file).read() if os.path.isfile(sch_file) else None,
            m2m3_only=True,
        )
    except mim_m2m3.MimPatchError as exc:
        return {
            "pex_path": None,
            "mode": str(mode),
            "log": str(exc),
            "status": FAIL,
            "summary": f"PEX: ERROR ({exc})",
        }
    if _config.pdk_config().pdk == "ihp-sg13g2":
        from mg.ihp_verify import emitter_contact

        pex_compat = emitter_contact(resdir, _config.pdk_config(), gds_path)
    if pex_compat:
        # iic-pex.sh honours MG_MAGIC_RCFILE like iic-drc.sh.
        env["MG_MAGIC_RCFILE"] = pex_compat["rcfile"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, cwd=resdir)
    except subprocess.TimeoutExpired:
        return {"pex_path": None, "mode": str(mode), "log": "PEX timed out", "summary": "PEX: TIMEOUT"}

    log = r.stdout + "\n" + r.stderr
    pex_path = expected_pex
    current_stat = os.stat(pex_path) if os.path.isfile(pex_path) else None
    if (
        r.returncode != 0
        or current_stat is None
        or current_stat.st_size == 0
        or (previous_stat is not None and current_stat.st_mtime_ns == previous_stat.st_mtime_ns)
    ):
        pex_path = None

    # Qualify native BJT interfaces before any PEX post-processing: the PNP
    # order is mapped to the model's CBE (EBC technologies reordered, CBE ones
    # identity), NPN CBES identity. Preserve raw bytes for every mapping.
    bjt_normalization = {"count": 0, "checked_count": 0}
    if pex_path:
        from mg.magic_compat import normalize_bjt_file, BJTOrderError

        try:
            bjt_normalization = normalize_bjt_file(pex_path, cfg=_config.pdk_config())
        except (BJTOrderError, OSError, UnicodeError) as exc:
            bjt_normalization = {
                "status": FAIL,
                "count": 0,
                "checked_count": 0,
                "raw_path": pex_path,
                "message": f"BJT terminal-order qualification failed: {exc}",
            }
            log += "\n" + bjt_normalization["message"]
            pex_path = None

    # ── Post-process: subcircuit passives under `.option scale` ──
    rescaled = 0
    if pex_path:
        try:
            with open(pex_path) as f:
                original = f.read()
            fixed, rescaled = rescale_subckt_passives(original)
            if rescaled:
                with open(pex_path, "w") as f:
                    f.write(fixed)
                log += (
                    f"\n[PEX] {rescaled} subcircuit passive(s): r_/c_ width and "
                    f"length converted from .option scale units to um"
                )
        except Exception as e:  # noqa: BLE001
            log += f"\n[PEX] passive rescaling skipped: {e}"

    # Magic may put the substrate first, even when the schematic lists it last.
    # Do this before recording the delivered netlist hash.
    if pex_path and subcircuit and os.path.isfile(sch_file):
        _align_pex_ports(pex_path, sch_file, cell, base)

    # ── Post-process: permute D/S if requested ──
    if pex_path and permute_sd:
        try:
            with open(pex_path) as f:
                original = f.read()
            permuted = permute_mosfet_sd(original)
            with open(pex_path, "w") as f:
                f.write(permuted)
        except Exception:
            pass  # keep original on any error

    if pex_path and bjt_normalization.get("checked_count"):
        import hashlib
        import json

        with open(pex_path, "rb") as delivered:
            bjt_normalization["delivered_sha256"] = hashlib.sha256(delivered.read()).hexdigest()
        with open(bjt_normalization["manifest"], "w") as f:
            json.dump(bjt_normalization, f, indent=2)
            f.write("\n")
        log += (
            f"\n[PEX] qualified {bjt_normalization['checked_count']} native BJT(s); "
            f"reordered {bjt_normalization['count']} PNP(s), preserved NPN CBES"
        )
    mode_labels = {1: "C-decoupled", 2: "C-coupled", 3: "full-RC"}
    from mg.pex import extraction_inventory

    inventory = extraction_inventory(open(pex_path).read()) if pex_path else {}
    provenance = _pex_provenance(env, pex_compat, resdir, cell, mode, mode_labels, gds=gds_path)
    return {
        "pex_path": pex_path,
        "mode": mode_labels.get(mode, str(mode)),
        "provenance": provenance,
        "inputs": input_provenance(gds_path, cell),
        "returncode": r.returncode,
        "inventory": inventory,
        "status": PASS if pex_path else FAIL,
        "log": log.strip(),
        "bjt_normalization": bjt_normalization,
        "pnp_normalization": bjt_normalization,
        "compatibility": pex_compat,
        "summary": f"PEX: {'OK' if pex_path else 'FAILED'} ({mode_labels.get(mode, str(mode))})",
    }
