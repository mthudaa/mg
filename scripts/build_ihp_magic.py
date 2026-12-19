"""Offline build of the optional SG13G2 HBT DRC or SKY130 PNP PEX engine.

Build the pinned Git tree in a temporary directory. Do not touch the source
checkout, the PDK, the production Magic build or its startup files.
"""

import argparse
import hashlib
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile

REVISION = "6ca126a72484ac58d1a7116fe5a32ce162b9a15c"
SOURCE_HASH = "6d853a6b88563075508902e175d7f458c6f96e283de81fe9cf92c00967495fa3"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fix_search(path):
    if digest(path) != SOURCE_HASH:
        raise ValueError("Unexpected Magic CIF implementation")
    code = path.read_text()
    pos = code.index("/* Data structure for bloat-all function */")
    code = (
        code[:pos]
        + """/* MG: A CIF seed may overlap several disjoint native islands.
 * Queue every unvisited seed. PUSHTILE guards against duplicates. */
static int
cifSeedAll(Tile *tile, TileType dinfo, Stack **stack)
{
    PUSHTILE(tile, dinfo, *stack);
    return 0;
}

"""
        + code[pos:]
    )
    call = "connect, cifFoundFunc, (ClientData)(&BloatStack)"
    assert code.count(call) == 1
    code = code.replace(
        call,
        """connect, (type == CIF_SOLIDTYPE && op->co_opcode == CIFOP_BLOATALL)
                        ? cifSeedAll : cifFoundFunc, (ClientData)(&BloatStack)""",
    )
    path.write_text(code)


RES_HASH = "371902b0ce99fcb58e4071bbfc19bbd78f60fd37c4bd2aef85854c5f00175177"


def fix_terminal_boundary(path):
    """Exclude the four synthetic TiNewPlane boundary tiles from the flood.

    PNP collector extraction can reach space/w on the well plane. Its sentinel
    has body -1 and is not a valid index into the terminal type mask.
    """
    if digest(path) != RES_HASH:
        raise ValueError("Unexpected Magic resistance implementation")
    code = path.read_text()
    start = code.index("/* Top */", code.index("ResAddTerminalPlumbing("))
    end = code.index("ResUnmarkTerminal", start)
    flood = code[start:end]
    if flood.count("if (TTMaskHasType") != 4:
        raise ValueError("Unexpected terminal traversal")
    flood = flood.replace(
        "if (TTMaskHasType", "if (TiGetBody(tp2) != (ClientData)-1 &&\n\t\t    TTMaskHasType"
    )
    path.write_text(code[:start] + flood + code[end:])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="local Magic Git checkout with revision " + REVISION)
    parser.add_argument("--tcl-lib", type=Path, help="directory containing Tcl/Tk config scripts")
    parser.add_argument(
        "--sky130-pnp",
        action="store_true",
        help="Build only the SKY130 PNP resistance fix in a separate prefix",
    )
    args = parser.parse_args()
    if sys.prefix == sys.base_prefix:
        parser.error("Run with the MG virtual environment Python")
    stock = Path(os.environ.get("MG_MAGIC") or shutil.which("magic") or "magic").resolve()
    if not stock.is_file():
        parser.error("Select the stock Magic executable with MG_MAGIC")
    dest = Path(sys.prefix) / "share/mg" / ("sky130-pnp-magic" if args.sky130_pnp else "ihp-magic")
    if dest.exists():
        parser.error("Refusing to overwrite " + str(dest))
    with tempfile.TemporaryDirectory(prefix="mg-ihp-magic-") as tmp:
        src = Path(tmp)
        archive = src / "magic.tar"
        subprocess.run(
            [
                "git",
                "--no-replace-objects",
                "-C",
                str(args.source.resolve()),
                "archive",
                "--format=tar",
                "-o",
                str(archive),
                REVISION,
            ],
            check=True,
        )
        subprocess.run(["tar", "-xf", str(archive)], cwd=src, check=True)
        if args.sky130_pnp:
            target = src / "resis/ResUtils.c"
            fix_terminal_boundary(target)
        else:
            target = src / "cif/CIFgen.c"
            fix_search(target)
        configure = ["./configure", "--prefix=" + str(dest)]
        if args.tcl_lib:
            lib = str(args.tcl_lib.resolve())
            configure += ["--with-tcl=" + lib, "--with-tk=" + lib, "LDFLAGS=-Wl,-rpath," + lib]
        for cmd in (configure, ["make", "-j4"], ["make", "install"]):
            subprocess.run(cmd, cwd=src, check=True)
        record = dict(
            patch="sky130-pnp-boundary" if args.sky130_pnp else "ihp-magic-cif-bloat-all",
            revision=REVISION,
            stock_sha256=digest(stock),
            original_sha256=RES_HASH if args.sky130_pnp else SOURCE_HASH,
            patched_sha256=digest(target),
            binary_sha256=digest(dest / "bin/magic"),
            library_sha256=digest(dest / "lib/magic/tcl/tclmagic.so"),
        )
        (dest / "build.json").write_text(json.dumps(record, indent=2) + "\n")


if __name__ == "__main__":
    main()
