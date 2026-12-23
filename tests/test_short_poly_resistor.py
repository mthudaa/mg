"""SKY130 precision resistors at the PDK minimum length of 0.50 um."""

import re
import subprocess
from concurrent.futures import ThreadPoolExecutor

import klayout.db as db
import pytest

from mg import config, pdk_profile
from mg.magic_compat import (
    patch_poly_resistor_rule,
    prepare_magic_technology,
    read_tech_text,
    short_poly_resistor,
)


def _resistor(path, width, length, turned=False):
    layout = db.Layout()
    cell = layout.create_cell("r")

    def draw(layer, x, y):
        box = db.DTrans(int(turned), False, 0, 0) * db.DBox(-x, -y, x, y)
        cell.shapes(layout.layer(*layer)).insert(box)

    side = max(width / 2 + 0.2, 0.635)
    draw((66, 20), width / 2, length / 2 + 2.3)
    draw((66, 13), width / 2, length / 2)
    draw((79, 20), side, length / 2 + 2.5)
    draw((94, 20), side, length / 2 + 2.45)
    draw((95, 20), side, length / 2 + 2.4)
    layout.write(str(path))
    return path


@pytest.mark.parametrize("turned", [False, True])
@pytest.mark.parametrize(
    "width,length,short", [(5.73, 0.5, True), (0.35, 0.5, True), (5.73, 0.51, False), (0.35, 2, False)]
)
def test_only_the_minimum_length_is_detected(tmp_path, width, length, short, turned):
    assert short_poly_resistor(_resistor(tmp_path / "r.gds", width, length, turned)) is short


def test_unreadable_file_is_not_a_resistor(tmp_path):
    path = tmp_path / "x.gds"
    path.write_bytes(b"not a layout")
    assert short_poly_resistor(path) is False


def test_unknown_technology_text_is_left_alone():
    assert patch_poly_resistor_rule("  width xhrpoly 350\n") == ("  width xhrpoly 350\n", False)


@pytest.fixture(scope="module")
def sky():
    try:
        profile = pdk_profile.load("sky130A")
        with profile.env():
            cfg = config.pdk_config()
            read_tech_text(cfg.magic_techfile)
            tool = config.resolve_magic(cfg)
    except (OSError, RuntimeError, ValueError) as error:
        pytest.skip(f"sky130A is not installed: {error}")
    if not tool.ok:
        pytest.skip(f"Magic is not available: {tool.reason}")
    return cfg, str(tool.path)


def _errors(sky, folder, width, length, turned):
    cfg, magic = sky
    folder.mkdir()
    gds = _resistor(folder / "r.gds", width, length, turned)
    rc = prepare_magic_technology(folder, cfg, resistor=True)["rcfile"]
    script = folder / "t.tcl"
    script.write_text(
        f"gds read {gds}\nload r\nselect top cell\ndrc euclidean on\ndrc style drc(full)\nbox grow center 2um\n"
        'drc check\ndrc catchup\nputs "RESULT [drc listall why]"\nquit -noprompt\n'
    )
    run = subprocess.run(
        [magic, "-dnull", "-noconsole", "-rcfile", str(rc), str(script)],
        capture_output=True,
        text=True,
        cwd=folder,
        stdin=subprocess.DEVNULL,
        timeout=60,
    )
    assert "RESULT" in run.stdout
    return set(re.findall(r"[ux]hr\w+ resistor (width|body)", run.stdout))


def test_rule_accepts_the_minimum_and_still_rejects_smaller(sky, tmp_path):
    cases = [
        (5.73, 0.50, False, set()),
        (5.73, 0.50, True, set()),
        (0.35, 0.50, False, set()),
        (5.73, 0.49, False, {"body"}),
        (5.73, 0.48, True, {"body"}),
        (0.34, 2.00, True, {"width"}),
        (0.30, 2.00, False, {"width"}),
    ]
    with ThreadPoolExecutor(4) as pool:
        jobs = [pool.submit(_errors, sky, tmp_path / str(i), *case[:3]) for i, case in enumerate(cases)]
    assert [job.result() for job in jobs] == [case[3] for case in cases]


def test_installed_technology_is_not_modified(sky, tmp_path):
    cfg, _ = sky
    before = read_tech_text(cfg.magic_techfile)
    record = prepare_magic_technology(tmp_path, cfg, resistor=True)
    assert read_tech_text(cfg.magic_techfile) == before
    assert record["patched_tech"].startswith(str(tmp_path))
