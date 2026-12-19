"""Editable SPICE subcircuits and nominal operating points for new workspaces."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Template:
    description: str
    ports: str
    body: str


TEMPLATES = {
    "blank": Template(
        "Empty subcircuit with commented MOS examples. Add devices before running checks.",
        "IN OUT VDD VSS",
        """* Replace the example ports above and add your devices here.
* XM1 OUT IN VSS VSS {nmos} W=2{u} L=0.5{u} {fingers}=2
* XM2 OUT IN VDD VDD {pmos} W=4{u} L=0.5{u} {fingers}=2""",
    ),
    "inverter": Template(
        "CMOS inverter with a low input for the first operating point.",
        "IN OUT VDD VSS",
        """* Pull-down and pull-up
XM1 OUT IN VSS VSS {nmos} W=2{u} L=0.5{u} {fingers}=2
XM2 OUT IN VDD VDD {pmos} W=4{u} L=0.5{u} {fingers}=2""",
    ),
    "current-mirror": Template(
        "Matched NMOS mirror with a diode-connected PMOS reference and voltage-biased output.",
        "REF OUT VDD VSS",
        """* Matched reference and output devices
XM1 REF REF VSS VSS {nmos} W=4{u} L=1{u} {fingers}=2
XM2 OUT REF VSS VSS {nmos} W=4{u} L=1{u} {fingers}=2
* The PMOS supplies the reference current. Probe REF without driving it.
XM3 REF REF VDD VDD {pmos} W=4{u} L=1{u} {fingers}=2""",
    ),
    "ota": Template(
        "Five-transistor OTA with an NMOS input pair and PMOS mirror load.",
        "INP INN BIAS OUT VDD VSS",
        """* Differential pair
XM1 N1  INP TAIL VSS {nmos} W=2{u} L=0.5{u} {fingers}=2
XM2 OUT INN TAIL VSS {nmos} W=2{u} L=0.5{u} {fingers}=2
* Mirror load
XM3 N1  N1 VDD VDD {pmos} W=4{u} L=0.5{u} {fingers}=2
XM4 OUT N1 VDD VDD {pmos} W=4{u} L=0.5{u} {fingers}=2
* Tail current set by BIAS
XM5 TAIL BIAS VSS VSS {nmos} W=1{u} L=0.5{u} {fingers}=1""",
    ),
}


def _nominal_model(profile, kind: str) -> str:
    """Require an unambiguous core device, independent of catalogue ordering."""
    models = profile.models(kind, layout_only=True)
    if profile.is_ihp:
        models = [model for model in models if "_lv_" in model]
    if len(models) != 1:
        raise ValueError(f"Cannot select a unique nominal {kind} for {profile.name}")
    return models[0]


def render_spice(template: str, cell: str, profile) -> str:
    """Keep all sources and analysis directives outside the editable DUT."""
    spec = TEMPLATES[template]
    units = profile.data["units"]
    body = spec.body.format(
        nmos=_nominal_model(profile, "nmos"),
        pmos=_nominal_model(profile, "pmos"),
        u="" if "unitless" in units else "u",
        fingers=profile.conventions.get("fingers", "nf"),
    )
    return f"""* {cell} | {profile.name} | nominal supply {profile.supply_v:g} V
* MOS order is drain, gate, source, bulk. {units}
* Keep testbench sources in simulation.json.
.subckt {cell} {spec.ports}
{body}
.ends {cell}
"""


def operating_point(template: str, vdd: float) -> dict:
    """Starting DC conditions in volts and amperes, editable by the designer."""
    args = {"analysis": "op", "supplies": {"VDD": vdd, "VSS": 0}, "probes": ["OUT"]}
    if template == "current-mirror":
        args["supplies"]["OUT"] = vdd / 2
        args["probes"] = ["REF", "OUT"]
    elif template == "ota":
        args["sources"] = {"INP": vdd / 2, "INN": vdd / 2, "BIAS": round(vdd * 0.4, 4)}
    else:
        args["sources"] = {"IN": 0}
    return args
