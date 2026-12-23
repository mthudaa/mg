"""A separate unit-finger simulation must keep the source and effective width intact."""
import pytest

from mg.model_fingers import finger_control, model_fingers
from mg.pdk_profile import resolve

MOS = "XM5 tail vb vss vss nfet_03v3 L=1u W=2u nf=2 m=3"
DUT = ".subckt dut tail vb vss\n" + MOS + "\n.ends dut\n"


def test_unit_reference_keeps_terminals_and_width():
    profile = resolve("gf180mcuD")
    assert model_fingers(MOS, profile) == MOS
    unit, instances = finger_control(DUT, profile)
    assert instances == ["XM5"]
    assert unit == DUT.replace(MOS, "XM5 tail vb vss vss nfet_03v3 w=1u l=1u nf=1 m=6")


@pytest.mark.parametrize("text", [
    DUT.replace("nf=2", "nf=1"), DUT + DUT, DUT.replace("nf=2", "nf=2 AS=1p"),
    DUT.replace("nf=2", "nf=2\n+ AD=1p"), DUT.replace("nf=2", "nf={n}"),
    DUT.replace("nf=2", "nf=200"), DUT.replace("nf=2", "nf=2 nf=1"),
])
def test_finger_control_refuses_incomplete_conversion(text):
    with pytest.raises(ValueError):
        finger_control(text, resolve("gf180mcuD"))


def test_other_models_are_not_reinterpreted():
    with pytest.raises(ValueError, match="GF180"):
        finger_control(DUT, resolve("sky130A"))
