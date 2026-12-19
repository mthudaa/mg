import pytest

from mg import pdk_profile
from mg.matching.patterns import balanced_pair_2d, common_centroid_2d
from mg.matching.scoring import score_pattern
from mg.netlist_check import check_netlist


@pytest.mark.parametrize("units", [4, 8, 12, 16])
def test_compensate_diagonal_gradient(units):
    grid = balanced_pair_2d(units, units)
    for row in grid:
        assert row.count("A") == row.count("B") == units // 2
    for pitch in [(2.95, 10.85), (1, 1)]:
        score = score_pattern("balanced", grid, pitch_x=pitch[0], pitch_y=pitch[1])
        assert score.centroid_error == pytest.approx(0)
        assert score.second_moment_error == pytest.approx(0)


def test_preserve_ratio_and_impossible_rows():
    for a, b in [(2, 2), (4, 6), (3, 3)]:
        assert balanced_pair_2d(a, b) == common_centroid_2d({"A": a, "B": b})


def test_passive_review_and_rf_limit():
    result = check_netlist(""".subckt bank p n vss
XR1 p n vss ppolyf_u_1k r_width=1u r_length=10u
XR2 p n vss ppolyf_u_1k r_width=1u r_length=10u
XR3 p n vss ppolyf_u_1k r_width=1u r_length=11u
XC1 p n cap_mim_2f0_m4m5_noshield c_width=10u c_length=10u
XC2 p n cap_mim_2f0_m4m5_noshield c_width=10u c_length=10u
L1 p n 1n
.ends""", pdk_profile.load("gf180mcuD"))
    assert not result["metrics"]["layout_supported"]
    assert any("self-resonance" in i.get("hint", "") for i in result["issues"])
    groups = result["metrics"]["passive_matching_candidates"]
    assert [g["devices"] for g in groups] == [["XR1", "XR2"], ["XC1", "XC2"]]


def test_ranking_sees_cross_term_and_preserves_label_names():
    from mg.matching.scoring import directional_curvature, gradient_mismatch, rank_patterns

    quad = [list("AB"), list("BA")]
    assert gradient_mismatch(quad, quadratic=1) == 0
    assert directional_curvature(quad, 2, 3) == pytest.approx(3)
    assert score_pattern("quad", quad, quadratic=1).quadratic_mismatch == 0.5
    ranked = rank_patterns({"XM1": 4, "XM2": 4}, max_aspect=2)
    assert ranked[0].name == "balanced_2d"
    assert set(ranked[0].grid[0]) == {"XM1", "XM2"}


def test_distributed_wire_coupling_requires_an_rc_path():
    from mg.matching.balance import capacitance_balance
    deck = """R1 outp outp.n1 5
R2 outp.t1 outp.n1 20
R3 outn.t2 outn 6
R4 outp outn 1k
C1 outp.t1 outn.t2 2f
C2 outp.n1 vss 4f
C3 outn vss 4f
C4 outp.t1 outp.n1 100f
C5 outp.n9 vss 1p"""
    pair, = capacitance_balance(deck, {"outp": "outn", "outn": "outp"})["pairs"]
    assert pair["total_f"] == pytest.approx([6e-15, 6e-15], abs=1e-21)
    assert pair["opposite_switching_f"] == pytest.approx([8e-15, 8e-15], abs=1e-21)


def test_offset_yield_keeps_inconclusive_trials():
    from mg.matching.offset import _stats, offset_yield
    result = offset_yield([-0.001, 0.002, float("nan"), None], 0.001)
    assert (result["lower"], result["upper"]) == (0.25, 0.75)
    assert result["unresolved"] == 2
    assert offset_yield([], 0.001)["upper"] is None
    assert _stats([float("nan"), 1.0])["sigma_v"] is None
    with pytest.raises(ValueError):
        offset_yield([0], float("inf"))
