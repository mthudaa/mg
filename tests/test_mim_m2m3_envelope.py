"""The agent envelope must say which deck variant judged a layout and which
compatibility patches were applied, and must not change any status.

The fixtures are the ``verification/drc_summary.json`` structure of the recorded
run ``final2/rc_filter_m2m3`` (an M2/M3 MIM judged by variant F), and a plain
variant-D result, reduced to the keys the envelope reads.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from mg.agent.handlers import verify

NBASE = "gf180-native-nbase-missing-nwell"
MIM = "gf180-mim-m2m3"


def _magic(patches, *, mim_applied):
    compat = {"schema": "mg.magic-compat/1", "patch": MIM if mim_applied else NBASE,
              "patches": [{"name": n} for n in patches],
              "patched_tech": "/x/verification/magic_compat/gf180mcuD.tech",
              "rcfile": "/x/verification/magic_compat/macro.magicrc",
              "manifest": "/x/verification/magic_compat/provenance.json"}
    return {"engine": "magic", "status": "CLEAN", "violations": 0, "rules": {},
            "compatibility": compat, "deck_config": None}


def _klayout_f(status="CLEAN"):
    return {"engine": "klayout", "status": status, "violations": 0, "rules": {},
            "compatibility": None,
            "deck_config": {"variant": "F", "metal_top": "9K", "mim_option": "A",
                            "metal_level": "6LM", "modes": ["deep", "flat"],
                            "patch": MIM, "stacks": {"m2m3": 1, "m4m5": 0, "other": 0},
                            "per_mode": {"deep": {"status": "CLEAN", "violations": 0},
                                         "flat": {"status": "CLEAN", "violations": 0}}}}


def _klayout_d(status="CLEAN"):
    return {"engine": "klayout", "status": status, "violations": 0, "rules": {},
            "compatibility": None,
            "deck_config": {"variant": "D", "metal_top": "11K", "mim_option": "B",
                            "metal_level": "5LM", "modes": ["deep"]}}


def _summary(verdict, klayout, magic):
    return {"verdict": verdict, "reason": "all configured DRC engines report clean",
            "primary": "klayout", "gds_sha256": "ef7a6becf4dbbc74",
            "results": [magic, klayout]}


class _Summary:
    def __init__(self, data):
        self.data = data

    def as_dict(self):
        return json.loads(json.dumps(self.data))


def _drc_envelope(tmp_path, monkeypatch, data):
    import mg.drc
    monkeypatch.setattr(verify, "ensure_pdk", lambda *a, **k: True)
    monkeypatch.setattr(mg.drc, "run_dual_drc", lambda *a, **k: _Summary(data))
    gds = tmp_path / "rc_filter.gds"
    gds.write_bytes(b"\0")
    ctx = SimpleNamespace(run_dir=tmp_path / "run", stage=lambda text: None)
    (tmp_path / "run" / "verification").mkdir(parents=True)
    return verify.drc({"gds": str(gds), "cell": "rc_filter", "pdk": "gf180mcuD"}, ctx)


def _codes(result, severity=None):
    return [i["code"] for i in result.issues
            if severity is None or i.get("severity") == severity]


def test_m2m3_layout_envelope_names_variant_f_and_patches(tmp_path, monkeypatch):
    data = _summary("PASS", _klayout_f(), _magic([NBASE, MIM], mim_applied=True))
    r = _drc_envelope(tmp_path, monkeypatch, data)
    assert r.metrics["deck_config"]["variant"] == "F"
    assert r.metrics["deck_config"]["mim_option"] == "A"
    assert r.metrics["compatibility_patches"] == [NBASE, MIM]
    assert "SIGNOFF_DECK_VARIANT" in _codes(r, "warning")
    warning = next(i for i in r.issues if i["code"] == "SIGNOFF_DECK_VARIANT")
    assert "F" in warning["message"] and "D" in warning["message"]
    assert "hint" in warning and "variant D" in warning["hint"]


def test_plain_variant_d_layout_has_no_warning_and_same_status(tmp_path, monkeypatch):
    magic = _magic([], mim_applied=False)
    magic["compatibility"] = None              # no Magic patch at all
    data = _summary("PASS", _klayout_d(), magic)
    r = _drc_envelope(tmp_path, monkeypatch, data)
    assert r.status == "PASS"
    assert r.metrics["deck_config"]["variant"] == "D"
    assert r.metrics["compatibility_patches"] == []
    assert "SIGNOFF_DECK_VARIANT" not in _codes(r)


def test_variant_f_verdict_is_judged_like_before(tmp_path, monkeypatch):
    # A FAIL under variant F stays FAIL, and a PASS stays PASS: the warning
    # is information only and does not feed the status.
    data = _summary("FAIL", _klayout_f(status="FAIL"), _magic([NBASE, MIM], mim_applied=True))
    r = _drc_envelope(tmp_path, monkeypatch, data)
    assert r.status == "FAIL"
    assert "SIGNOFF_DECK_VARIANT" in _codes(r, "warning")


def test_klayout_deck_config_is_kept_when_several_engines_report(tmp_path, monkeypatch):
    magic = _magic([NBASE, MIM], mim_applied=True)
    magic["deck_config"] = {"variant": "D"}          # not a sign-off configuration
    data = _summary("PASS", _klayout_f(), magic)
    r = _drc_envelope(tmp_path, monkeypatch, data)
    assert r.metrics["deck_config"]["variant"] == "F"


def test_lvs_and_pex_envelopes_list_their_patches(tmp_path, monkeypatch):
    import mg.checks
    # mg.pipeline binds run_lvs/run_pex when it is imported; import it before the
    # fakes are installed so the fakes cannot outlive this test.
    import mg.pipeline  # noqa: F401
    monkeypatch.setattr(verify, "ensure_pdk", lambda *a, **k: True)
    netlist = tmp_path / "rc.spice"
    netlist.write_text(".subckt rc_filter a b\nXM1 a b b b nfet_03v3 W=1u L=1u\n.ends\n")
    gds = tmp_path / "rc_filter.gds"
    gds.write_bytes(b"\0")
    compat = _magic([NBASE, MIM], mim_applied=True)["compatibility"]
    netgen = {"schema": "mg.netgen-compat/1", "patch": MIM, "model": "cap_mim_2f0_m2m3_noshield",
              "manifest": "/x/verification/magic_compat/netgen_provenance.json"}
    pex_file = tmp_path / "run" / "rc_filter.pex.spice"
    pex_file.parent.mkdir(parents=True)
    pex_file.write_text("C1 a b 1f\n")

    monkeypatch.setattr(mg.checks, "run_lvs", lambda *a, **k: {
        "match": True, "summary": {"message": "ok"}, "compatibility": compat,
        "netgen_compatibility": netgen})
    monkeypatch.setattr(mg.checks, "run_pex", lambda *a, **k: {
        "pex_path": str(pex_file), "compatibility": compat})

    ctx = SimpleNamespace(run_dir=tmp_path / "run", stage=lambda text: None)
    lvs = verify.lvs({"netlist": str(netlist), "gds": str(gds), "cell": "rc_filter",
                      "pdk": "gf180mcuD"}, ctx)
    assert lvs.metrics["compatibility_patches"] == [NBASE, MIM]
    assert "deck_config" not in lvs.metrics

    pex = verify.pex({"gds": str(gds), "cell": "rc_filter", "pdk": "gf180mcuD"}, ctx)
    assert pex.metrics["compatibility_patches"] == [NBASE, MIM]
    assert "SIGNOFF_DECK_VARIANT" not in _codes(pex)


def test_signoff_evidence_for_layout_generate_result(tmp_path):
    # Same helper as verify.drc, fed with the shape spice_to_gds_with_checks returns.
    from mg.pdk_profile import load
    prof = load("gf180mcuD")
    res = {"drc": _magic([NBASE, MIM], mim_applied=True),
           "drc_signoff": _summary("PASS", _klayout_f(), _magic([NBASE, MIM], mim_applied=True))}
    evidence = verify.signoff_evidence(prof, drc_signoff=res["drc_signoff"], drc_magic=res["drc"])
    assert evidence["deck_config"]["variant"] == "F"
    assert evidence["compatibility_patches"] == [NBASE, MIM]
