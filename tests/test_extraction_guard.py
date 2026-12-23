"""A netlist that lost devices must neither fail a good layout nor reach simulation."""

import pytest

from mg.extraction_guard import confirm_mismatch, confirm_pex, mos_count

DEVICES = [f"X{i} d{i} g s b nfet_03v3 w=2u l=1u" for i in range(4)] + ["X9 a b cap_mim"]


def netlist(path, count):
    path.parent.mkdir(exist_ok=True)
    path.write_text("* layout\n.subckt cell d g s b\n" + "\n".join(DEVICES[4 - count :]) + "\n.ends\n")
    return str(path)


def lvs(tmp_path, first, *repeats):
    """Confirm a mismatch whose extractions found the given transistor counts."""
    netlist(tmp_path / "cell_extracted.spice", first)
    counts, calls = iter(repeats), []

    def compare(folder):
        calls.append(folder)
        count = next(counts)
        path = tmp_path / folder / "cell_extracted.spice"
        netlist(path, count)
        return {"match": count == 4}

    return confirm_mismatch(compare, {"match": False}, "cell", str(tmp_path)), calls


def test_repeatable_mismatch_stays_a_failure(tmp_path):
    result, calls = lvs(tmp_path, 3, 3)
    assert not result["match"] and len(calls) == 1
    assert result["extraction_repeats"] == {"runs": 2, "reproducible": True}


def test_single_bad_extraction_is_outvoted_and_kept_as_evidence(tmp_path):
    result, calls = lvs(tmp_path, 3, 4, 4)
    assert result["match"] and len(calls) == 2
    assert result["extraction_repeats"]["devices"] == [4, 5, 5]
    assert mos_count(tmp_path / "cell_extracted.spice") == 4
    assert mos_count(tmp_path / "cell_extracted.rejected.spice") == 3


@pytest.mark.parametrize("repeats", [(4, 3), (4, 2)])
def test_one_matching_extraction_is_not_enough(tmp_path, repeats):
    result, _ = lvs(tmp_path, 3, *repeats)
    assert not result["match"] and result["extraction_repeats"]["reproducible"] is False


@pytest.mark.parametrize(
    "first, second, kept",
    [
        (4, None, True),  # agrees with LVS, not repeated
        (3, 4, True),  # repeated once
        (3, 3, True),  # repeatable difference is recorded, not hidden
        (3, 2, False),  # no two runs agree
    ],
)
def test_pex_transistors_are_checked_against_lvs(tmp_path, first, second, kept):
    reference = netlist(tmp_path / "lvs.spice", 4)
    runs = []

    def extract():
        runs.append(1)
        return {"pex_path": netlist(tmp_path / "again.spice", second), "status": "PASS"}

    result = confirm_pex(extract, {"pex_path": netlist(tmp_path / "pex.spice", first)}, reference)
    assert bool(result["pex_path"]) is kept and len(runs) == (second is not None)
    if second is not None:
        assert result["mos_count"] == {"lvs": 4, "pex": [first, second]}


def test_no_reference_means_no_repeat():
    result = {"pex_path": None}
    assert confirm_pex(pytest.fail, result, None) is result
