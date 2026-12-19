"""File-based tests for the LVS port-order fixer (no netgen needed)."""

from pathlib import Path

from mg.checks import fix_port_order, parse_subckt_headers


HIER = """\
* extracted
.subckt child a b
X0 a b nfet_03v3 w=1u l=1u
.ends
.subckt top VDD VSS OUT IN
X1 OUT IN VSS VSS nfet_03v3 w=1u l=1u
X2 IN OUT child
.ends
"""


def _write(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "x.spice"
    p.write_text(text)
    return p


def test_parse_headers_joins_continuations(tmp_path):
    text = ".SUBCKT top a b\n+ c d\nX0 a b c d foo\n.ends\n.subckt other x\n.ends\n"
    heads = parse_subckt_headers(text)
    assert [h["name"] for h in heads] == ["top", "other"]
    assert heads[0]["ports"] == ["a", "b", "c", "d"]
    assert (heads[0]["start"], heads[0]["end"]) == (0, 2)
    assert (heads[1]["start"], heads[1]["end"]) == (4, 5)


def test_hierarchical_rewrites_only_top_cell(tmp_path):
    p = _write(tmp_path, HIER)
    fix_port_order(str(p), ["IN", "OUT", "VDD", "VSS"], cell="top")
    out = p.read_text().splitlines()
    assert ".subckt child a b" in out
    assert ".subckt top IN OUT VDD VSS" in out
    # body untouched
    assert "X1 OUT IN VSS VSS nfet_03v3 w=1u l=1u" in out
    assert "X2 IN OUT child" in out


def test_reorder_is_case_insensitive_and_keeps_schematic_spelling(tmp_path):
    p = _write(tmp_path, ".subckt Top vdd vss out\nX0 vdd vss out foo\n.ends\n")
    fix_port_order(str(p), ["OUT", "VDD", "VSS"], cell="TOP")
    lines = p.read_text().splitlines()
    assert lines[0] == ".subckt Top OUT VDD VSS"
    assert lines[1] == "X0 vdd vss out foo"


def test_mismatched_set_leaves_file_untouched_and_warns(tmp_path, capsys):
    p = _write(tmp_path, HIER)
    fix_port_order(str(p), ["IN", "OUT", "VDD", "BOGUS"], cell="top")
    assert p.read_text() == HIER
    msg = capsys.readouterr().out
    assert "VSS" in msg and "BOGUS" in msg
    assert "missing" in msg.lower() and "extra" in msg.lower()


def test_duplicate_ports_compare_as_multiset(tmp_path):
    p = _write(tmp_path, ".subckt top a a b\n.ends\n")
    fix_port_order(str(p), ["a", "b", "b"], cell="top")
    assert p.read_text() == ".subckt top a a b\n.ends\n"


def test_continuation_header_is_replaced_whole(tmp_path):
    text = ".subckt top a b\n+ c\nX0 a b c foo\n.ends\n"
    p = _write(tmp_path, text)
    fix_port_order(str(p), ["c", "b", "a"], cell="top")
    assert p.read_text() == ".subckt top c b a\nX0 a b c foo\n.ends\n"


def test_legacy_single_subckt_call_still_works(tmp_path):
    p = _write(tmp_path, ".subckt only a b c\nX0 a b c foo\n.ends\n")
    fix_port_order(str(p), ["c", "a", "b"])
    assert p.read_text().splitlines()[0] == ".subckt only c a b"


def test_cell_absent_with_single_subckt_falls_back(tmp_path):
    p = _write(tmp_path, ".subckt only a b\n.ends\n")
    fix_port_order(str(p), ["b", "a"], cell="missing_cell")
    assert p.read_text().splitlines()[0] == ".subckt only b a"


def test_cell_absent_with_multiple_subckts_is_untouched(tmp_path, capsys):
    p = _write(tmp_path, HIER)
    fix_port_order(str(p), ["IN", "OUT", "VDD", "VSS"], cell="nope")
    assert p.read_text() == HIER
    assert "nope" in capsys.readouterr().out


def test_out_path_is_written_and_input_kept(tmp_path):
    p = _write(tmp_path, ".subckt only a b\n.ends\n")
    out = tmp_path / "o.spice"
    assert fix_port_order(str(p), ["b", "a"], out_path=str(out)) == str(out)
    assert out.read_text().splitlines()[0] == ".subckt only b a"
    assert p.read_text().splitlines()[0] == ".subckt only a b"
