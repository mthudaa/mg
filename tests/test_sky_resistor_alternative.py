"""Stock-deck warnings and opt-in alternatives must preserve the source."""
import hashlib
import json
from types import SimpleNamespace

import pytest

from mg.agent.handlers.netlist import check
from mg.netlist_check import check_netlist
from mg.pdk_profile import resolve
from mg.sky_resistor import MODEL, alternative, propose


def bank(count=114, length="0.50"):
    units = [f"XR{i} A B VSS {MODEL} W=5.73 L={length}" for i in range(count)]
    return "\n".join([".subckt bank A B VSS", *units, ".ends bank", ""])


@pytest.mark.parametrize("length,code", [
    ("0.49", "SKY_POLY_LENGTH"), ("0.50", "SKY_POLY_STOCK_LENGTH"),
    ("0.505", "SKY_POLY_STOCK_LENGTH"), ("0.51", None),
])
def test_thresholds_do_not_resize(length, code):
    checked = check_netlist(bank(length=length), resolve("sky130A"))
    assert [i["code"] for i in checked["issues"] if i["code"].startswith("SKY_POLY")] == (
        [code] if code else []
    )
    assert len(checked["devices"]) == 114
    assert all(d["params"]["l"] == length for d in checked["devices"])


def test_separate_bank_alternative_is_opt_in(tmp_path):
    src = tmp_path / "bank.spice"
    src.write_text(bank())
    args = dict(netlist=str(src), pdk="sky130A")
    context = SimpleNamespace(run_dir=tmp_path)
    before = check(args, context)
    assert before.status == "PASS" and not before.artifacts
    result = check(dict(args, resistor_alternative=True), context)
    assert result.status == "PASS" and src.read_text() == bank()
    info = json.loads((tmp_path / "resistor-alternative.json").read_text())
    candidate = (tmp_path / "resistor-alternative.spice").read_text()
    assert info["applied"] is False
    assert info["source_sha256"] == hashlib.sha256(src.read_bytes()).hexdigest()
    assert info["alternative_sha256"] == hashlib.sha256(candidate.encode()).hexdigest()
    proposed = check_netlist(candidate, resolve("sky130A"))
    assert len(proposed["devices"]) == 116
    assert not [i for i in proposed["issues"] if i["severity"] == "error" or i["code"].startswith("SKY_POLY")]
    assert candidate.count("l=0.51") == 85 and candidate.count("l=0.52") == 31
    assert len({d["name"] for d in proposed["devices"]}) == 116
    plan = info["banks"][0]
    assert abs(plan["original_ohm"] / plan["proposed_ohm"] - 1) < 5e-4


def test_only_units_with_identical_ordered_ports_are_grouped():
    text = bank().replace(".ends bank", "Xother A B VSS unknown\n.ends bank")
    more = [f"XB{i} B A VSS {MODEL.upper()} l=.5 w=5.730" for i in range(114)]
    candidate, plans = alternative(text.replace(".ends bank", "\n".join(more + [".ends bank"])))
    assert [p["nodes"] for p in plans] == [("a", "b", "vss"), ("b", "a", "vss")]
    assert "Xother A B VSS unknown\n" in candidate
    assert candidate.count("XRMG_BANK_") == 4
    assert alternative(bank().replace("XR0 A B VSS", "XR0 A B VDD")) is None


@pytest.mark.parametrize("invalid", [
    bank(1), bank(114, "0.51"), bank() + bank(), bank().replace(".ends bank", ""),
    bank().replace("XR0 ", "xrmg_bank_0_114 "), bank().replace("XR1 ", "xr0 "),
    bank().replace("L=0.50", "L=0.50 m=2", 1), bank().replace("XR0", "+ XR0"),
])
def test_ambiguous_or_infeasible_bank_is_not_rewritten(invalid):
    assert alternative(invalid) is None
    assert propose(0) is None


@pytest.mark.parametrize("mode", ["valid", "unsupported", "source", "candidate", "tamper", "drc"])
def test_layout_alternative_binds_both_inputs_and_keeps_real_verdict(tmp_path, monkeypatch, mode):
    from pathlib import Path

    from mg.agent.envelope import Result
    from mg.agent.handlers import flow
    from mg.sky_resistor import generate_alternative

    source = tmp_path / "original.spice"
    source.write_text(bank(1 if mode == "unsupported" else 114))
    original = source.read_bytes()
    calls = []

    def validate(tool, args, ctx, step):
        assert tool == "netlist.check"
        folder = ctx.run_dir / step
        folder.mkdir()
        result = check(args, SimpleNamespace(run_dir=folder))
        if (mode, step) in (("source", "original_check"), ("candidate", "alternative_check")):
            return result.set("FAIL", "intentional invalid control")
        if mode == "tamper" and step == "alternative_check":
            Path(args["netlist"]).write_text("* replaced during validation")
        return result

    def generate(args, ctx):
        calls.append(args)
        assert Path(args["netlist"]) != source
        return Result(tool="layout.generate").set("FAIL" if mode == "drc" else "PASS", "layout")

    monkeypatch.setattr(flow, "_call", validate)
    result = generate_alternative(dict(netlist=str(source), pdk="sky130A"),
                                  SimpleNamespace(run_dir=tmp_path), generate)
    assert source.read_bytes() == original
    assert result.status == ("PASS" if mode == "valid" else "FAIL")
    if mode in ("valid", "drc"):
        evidence = result.metrics["resistor_alternative"]
        assert evidence["original_layout"] == "NOT RUN" and evidence["added_units"] == 2
        assert evidence["source_sha256"] == hashlib.sha256(original).hexdigest()
        assert evidence["alternative_sha256"] == hashlib.sha256(Path(calls[0]["netlist"]).read_bytes()).hexdigest()
        assert result.issues[-1]["code"] == "REVISED_RESISTOR_BANK"
    else:
        assert not calls and result.issues[0]["code"] == "RESISTOR_ALTERNATIVE_UNAVAILABLE"
