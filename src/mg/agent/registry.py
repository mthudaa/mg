"""The one list of agent tools. CLI, MCP, OpenCode wrappers and docs read it.

A tool is a name, a one-line summary, a JSON-Schema for its input and a
handler named by string (``"module:function"``), so listing tools never
imports the layout stack. ``long`` tools run as background jobs (see
:mod:`mg.agent.runio`); the rest run in-process.

Names are dotted (``layout.generate``); the CLI spells them as nested
commands (``mg layout generate``) and also accepts the dotted form. MCP
names cannot contain dots, so tools that share an ``mcp`` group are
published as one MCP tool with a selector argument (``verify`` with
``check: drc|lvs|pex``) — fewer, coarser tools keep the schema an agent
has to carry in every prompt small.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from mg.project_templates import TEMPLATES


@dataclass(frozen=True)
class Tool:
    id: str
    summary: str
    schema: Dict[str, Any]
    handler: str
    long: bool = False
    #: MCP exposure: None = not published; "" = published under its own
    #: name (dots -> underscores); "group:key=value" = merged into MCP tool
    #: ``group`` and selected when argument ``key`` equals ``value``.
    mcp: Optional[str] = ""
    stage: Optional[str] = None  # stage directory inside a design workspace
    examples: tuple = ()
    #: a light tool gets a run directory only inside a design workspace;
    #: a one-off static check should not leave a directory behind
    light: bool = False

    @property
    def group(self) -> str:
        return self.id.split(".")[0]

    @property
    def cli(self) -> str:
        return "mg " + self.id.replace(".", " ")

    def as_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "cli": self.cli,
            "summary": self.summary,
            "long": self.long,
            "input_schema": self.schema,
            "examples": list(self.examples),
        }


# ── schema helpers ────────────────────────────────────────────────────


def _obj(props: Dict[str, Any], required: List[str] = (), positional: List[str] = ()) -> Dict[str, Any]:
    s: Dict[str, Any] = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        s["required"] = list(required)
    if positional:
        s["x-positional"] = list(positional)
    return s


def _isolation_option():
    return S(
        "Hybrid complementary MOS cores support dnwell or unified_dnwell on GF180MCU-D, "
        "SKY130A and SG13G2. Use auto for ordinary Hybrid wells. SG13CMOS5L forbids "
        "deep wells. Default off for blanket deep N-wells. Auto retains required device isolation.",
        enum=["dnwell", "unified_dnwell", "auto"],
    )


def S(desc: str, **kw) -> Dict[str, Any]:
    return {"type": "string", "description": desc, **kw}


def N(desc: str, **kw) -> Dict[str, Any]:
    return {"type": "number", "description": desc, **kw}


def I(desc: str, **kw) -> Dict[str, Any]:  # noqa: E743 - public schema shorthand
    return {"type": "integer", "description": desc, **kw}


def B(desc: str, **kw) -> Dict[str, Any]:
    return {"type": "boolean", "description": desc, **kw}


def A(desc: str, items: str = "string", **kw) -> Dict[str, Any]:
    return {"type": "array", "items": {"type": items}, "description": desc, **kw}


def O(desc: str, **kw) -> Dict[str, Any]:  # noqa: E743 - public schema shorthand
    return {"type": "object", "description": desc, **kw}


_TT_ROUTER = (
    " Preset: router=\"tinytapeout\" or {\"preset\": \"tinytapeout\", ...overrides} for TinyTapeout "
    "analog (physical Metal1-Metal4, rails on met4, no Metal5). sky130A: device met1,met2 / routing "
    "met2-met5 / access met3 / rails met5, all gLayout names = PHYSICAL met1-met4, rails on physical "
    "met4; gf180mcuD: Metal1-Metal4, rails Metal4. An override that puts routing or rails on Metal5 "
    "is refused before layout, and the final GDS is scanned for Metal5 shapes (issue NO_METAL5). "
    "WARNING: sky130A layer names are gLayout glayers (glayer met2 = physical met1); results report "
    "the physical names as routing_physical."
)


def ROUTER(desc: str) -> Dict[str, Any]:
    """Discoverable layer controls, retaining the other RouterConfig knobs.

    Also accepts the bare preset name (a string), e.g. ``tinytapeout``.
    """

    def metals(description, default):
        return A(description, minItems=1, uniqueItems=True, default=default)

    obj = O(
        desc + _TT_ROUTER,
        properties={
            "preset": S("Named per-PDK layer preset", enum=["tinytapeout"]),
            "device_connection_layers": metals(
                "Added local device connections/short escapes; native cell metal stays fixed",
                ["met1", "met2"],
            ),
            "routing_layers": metals(
                "Contiguous general maze-routing layers", ["met2", "met3", "met4", "met5"]
            ),
            "direction_mode": S(
                "Physical odd metals vertical, even horizontal. Strict grid moves on GF180 by default. Preferred uses wrong_direction_cost.",
                enum=["strict", "preferred"],
            ),
            "access_layer": S(
                "Grid handoff; must belong to routing_layers (M3 when available)", default="met3"
            ),
            "supply_rail_layer": S("Supply rail metal; default supply pins follow it", default="met5"),
        },
        additionalProperties=True,
    )
    return {**obj, "type": ["object", "string"]}


def FILE_OR_OBJ(desc: str) -> Dict[str, Any]:
    return {
        "type": ["object", "string"],
        "description": desc + " (inline JSON object, or a path to a .json file)",
    }


_COMPONENTS = FILE_OR_OBJ(
    "Generated component manifest (device.json or inductor.json) or a map of SPICE cell names to manifests. "
    "Use X instances and the generated pin order. See docs/guides/components.md."
)
_PDK = S(
    "PDK variant or family: gf180mcuD (default), gf180, sky130A, sky130, ihp-sg13g2 (sg13g2), ihp-sg13cmos5l (sg13cmos). "
    "Use explicit selection for shared IHP models. See pdk info for the routed device list."
)
_PDK_PATH = S(
    "Explicit local PDK overlay: a directory named for the variant (e.g. "
    "<dir>/gf180mcuD) or a root that contains exactly it (<root>/gf180mcuD, no other "
    "PDK tree), laid out like the installed PDK. Must match --pdk. It is "
    "used unchanged for every stage of the call and never falls back to the "
    "installed PDK; the installed tree is never modified."
)
_HINTS_DOC = (
    "Placement hints (JSON). Accepts reusable interactive revisions from layout.edit. "
    "Conventional flat layout defaults to DesignContext. With top and no overrides the default is Unified hybrid. "
    "routing_style=hybrid accepts manual_row_width_nm and unit_centers_nm with explicit placement_order, target_aspect_ratio, passive_placement.allowed_regions and groups "
    "(members, region, matching, and optional rows and cols for a capacitor centroid). Set resistor_matching to auto (default), series (require a "
    "compatible tapped resistor string), matched (replace resistors with two parallel two-unit branches) or off. On GF180MCU-D, composition_pins maps every signal name to "
    "input, output or inout for explicit supply ports and Metal4 power landings. "
    "RF macro planning uses rf_macros with layout.plan only. "
    "routing_style=unified accepts pitch_delta_nm (0, 100, 200 or 300) and placement_order "
    "(source, connectivity or an ordered list of leaf names). See docs/guides/multi-pdk.md. "
    "IHP locked, common_centroid, shared_diffusion, shared_drain or explicit routing_style (compact, reference, analog) select the SG13 backend. Use analog_dense, analog_wide or analog_close for a fixed alternative pitch. "
    "IHP automatically matches even MOS unit counts. Explicit common_centroid=true permits splitting. "
    "See docs/guides/ihp.md. DesignContext floorplan keys (switch the automatic symmetric "
    "floorplan, matched arrays and shared islands off): rows {dev: row}, "
    "order {row: [devs]}, groups [{kind, devices, name?}], array [{devices, cols, gap}], "
    "fixed {dev: {x, y}}, wrap {row: sub-row count}, "
    "align [{devices|group, ref, side: left|right|above|below, gap?, align: min|center|max}], "
    "row_pattern [{row, pattern: [dev per finger, e.g. M1 M2 M2 M1], dummies?}]. "
    "Intent keys (automatic symmetry, arrays and islands stay on): "
    "orient {dev: R0|R180|MX|MY} (plain MOS only), "
    "symmetry {axis: y, pairs: [[A, B]], self: [devs]} (declared pairs win over extracted), "
    "guard [{devices, kind: nfet|pfet, margin?, width?}] (one shared tie ring per entry). "
    "Routing intent (does not affect placement): nets {NET: {width: um (clamped up to the "
    "layer minimum, with a warning), via_cuts: n (n-cut array from PDK cut rules), "
    "layers: [met2, met3] (allowed routing layers), priority: n, spacing: extra um keep-out "
    "from other nets, waypoints: [[x, y, layer?], ...] the net passes through in order, "
    "lock_path: true to require straight grid segments and explicit via transitions between vertices}}; "
    "diff_pairs: [{p, n, axis: \"auto\"|{x: um}}] inside nets (reserved sub-key, not a net name; "
    "both nets route first, n mirrors p about the axis, falling back to independent routing with "
    "DIFF_PAIR_ASYMMETRIC; DIFF_PAIR_NOT_MIRRORED when the terminals are not mirror images; "
    "metrics.diff_pairs, metrics.diff_pair_length_mismatch_um), "
    "shield: [{net, with: ground|power net, width?, gap?, layers?}] inside nets (reserved sub-key: "
    "grounded parallel wires on the adjacent routing track either side of straight runs of net, each "
    "stitched to the `with` net or discarded; SHIELD_PARTIAL with metrics.shields coverage); "
    "power {rail_width, margin, drop_pitch (um), layer, ring: {sides: 2|4, width, layer}} "
    "(sides 4 = closed VDD/VSS rings around the core, sides 2 = the edge bus). Codes: "
    "HINT_NET_UNKNOWN, HINT_NET_RULE_INVALID, HINT_POWER_INVALID, HINT_DIFF_PAIR_INVALID, HINT_SHIELD_INVALID; an unreachable waypoint "
    "is the routing issue ROUTE_WAYPOINT with ref nets.<NET>.waypoints[i]. Results appear in "
    "metrics.net_rules_applied and metrics.power. W/L/nf/m/model/terminals "
    "come from the netlist and are rejected (HINT_SPEC_OVERRIDE). A rejected hint is an issue "
    "with code HINT_* and ref, a path into this file."
)


_HIERARCHY = {
    "top": S(
        "Select a top subcircuit (auto for one root). Expand local .include files, subcircuits and numeric parameters before checking, simulation or layout. Unconstrained layout uses Unified connectivity placement."
    ),
    "model_map": O("Explicit leaf model aliases to selected PDK devices or @nmos / @pmos. Requires top."),
    "spice_units": S(
        "Input W/L units with top. native follows the selected PDK, si accepts suffixes, um reads microns.",
        enum=["native", "si", "um"],
    ),
}
_NETLIST = S(
    "SPICE file with one .subckt unless selecting a hierarchy with top on a supported command. Omit when --design "
    "names a workspace that has one."
)
_DESIGN = S(
    "Design workspace name (from `mg design init`). Artifacts then go "
    "to outputs/<design>/<stage>/ instead of outputs/runs/."
)
_WAIT = N(
    "Seconds to wait for a long tool before returning a job id "
    "(default 540 on the CLI, 50 over MCP). The work continues in the "
    "background; collect it with `mg job wait <id>`."
)
_CORNER = S(
    "Process corner, e.g. typical/ff/ss/fs/sf (gf180) or tt/ff/ss/sf/fs "
    "(sky130). 'typical' and 'tt' are accepted for both."
)


# ── the tools ─────────────────────────────────────────────────────────

_DEVICE = {
    "kind": S("Device kind from device list"),
    "name": S("Cell name (default mg_<kind>)"),
    "pdk": S("Technology (gf180mcuD or sky130A, plus sg13g2 and sg13cmos for MOS and planar devices)"),
    "width_um": N("Device width or trace width in um"),
    "length_um": N("Device, finger or transmission line length in um"),
    "spacing_um": N("Gap between fingers, windings or coupled lines in um"),
    "fingers": I("Even MOM finger count (default 12)"),
    "turns": I("Turns per winding (default 3)"),
    "outer_um": N("Outer width of each coil or loop, excluding leads (default 160 um)"),
    "shape": S("Winding outline", enum=["square", "octagon"]),
    "wait_s": _WAIT,
}

TOOLS: List[Tool] = [
    Tool(
        "doctor",
        "Check the environment: Python stack, Magic/netgen/KLayout/ngspice "
        "versions, installed PDKs. Run first; tells you which stages can run.",
        _obj({"pdk": _PDK}),
        "mg.agent.handlers.core:doctor",
        examples=("mg doctor",),
    ),
    Tool(
        "pdk.list",
        "List supported PDK variants and whether each is installed.",
        _obj({}),
        "mg.agent.handlers.core:pdk_list",
        mcp="pdk:action=list",
        examples=("mg pdk list",),
    ),
    Tool(
        "pdk.info",
        "What is legal in a PDK: supply, device models with terminal order and "
        "size limits, which devices the layout engine supports, simulation "
        "corners, sign-off decks, the tested complexity ceiling.",
        _obj(
            {
                "pdk": _PDK,
                "section": S(
                    "Only one section",
                    enum=["devices", "sim", "verification", "supply", "conventions", "tested_ceiling"],
                ),
                "model": S("Only this device model"),
            }
        ),
        "mg.agent.handlers.core:pdk_info",
        mcp="pdk:action=info",
        examples=("mg pdk info --pdk gf180mcuD --section devices", "mg pdk info --model pnp_10p00x10p00"),
    ),
    Tool(
        "project.templates",
        "List editable SPICE templates, ports and example bias conditions.",
        _obj({}),
        "mg.agent.handlers.project:templates",
        examples=("mg project templates",),
    ),
    Tool(
        "project.init",
        "Create a SPICE project under the current directory. Successful runs publish files to result/ "
        "and keep logs in the MG output tree. Existing projects are never replaced.",
        _obj(
            {
                "name": S("Workspace name of 3-120 lowercase letters, digits and hyphens"),
                "template": S("Choose " + ", ".join(TEMPLATES) + " (default inverter)", enum=list(TEMPLATES)),
                "cell": S("SPICE subcircuit identifier (default derived from the workspace name)"),
                "pdk": _PDK,
                "description": S("Optional project description for experiment.json"),
            },
            required=["name"],
            positional=["name"],
        ),
        "mg.agent.handlers.project:init",
        examples=(
            "mg project init my-amp --template ota --pdk gf180mcuD",
            "mg project init my-cell --template blank",
        ),
    ),
    Tool(
        "design.init",
        "Create a design workspace ~/mg/<name>/ (AGENTS.md artifact layout + "
        "experiment.json). Later calls take --design <name>.",
        _obj(
            {
                "name": S(
                    "Workspace name: 3-128 lowercase letters, digits and '-' (it is the experiment id)"
                ),
                "config": FILE_OR_OBJ("Initial design routing JSON; saved to editable workspace design.json"),
                "router": ROUTER("Initial RouterConfig overrides; overlay --config"),
                "pdk": _PDK,
                "netlist": S(
                    "SPICE file to copy in as generated_netlist.spice. With top, save the original sources and import the flattened design."
                ),
                **_HIERARCHY,
                "components": _COMPONENTS,
                "spec": FILE_OR_OBJ("Specification: {metric: {op, target, unit, tol}}"),
                "prompt": S(
                    "Optional experiment metadata saved as prompt.txt. Circuit input comes from a supplied netlist."
                ),
                "model": S(
                    "Identifier of the AI model driving this experiment (recorded in experiment.json)"
                ),
                "prompt_level": S("Prompt detail level", enum=["minimal", "constraint-based", "detailed"]),
                "description": S("One-line description"),
            },
            required=["name"],
            positional=["name"],
        ),
        "mg.agent.handlers.design:init",
        mcp="design:action=init",
        examples=("mg design init bgr1 --pdk gf180mcuD --netlist bgr.spice",),
    ),
    Tool(
        "design.status",
        "Summarise a workspace: which stages ran, their status, key metrics and artifacts.",
        _obj({"name": S("Workspace name")}, required=["name"], positional=["name"]),
        "mg.agent.handlers.design:status",
        mcp="design:action=status",
        examples=("mg design status bgr1",),
    ),
    Tool(
        "netlist.check",
        "Static checks before simulating or laying out: syntax, models vs the "
        "PDK catalogue, terminal counts, W/L limits and units, body ties, "
        "instance prefixes, floating nets, layout support per device, and "
        "complexity against the tested ceiling. No EDA tools needed.",
        _obj(
            {
                **_HIERARCHY,
                "resistor_alternative": B(
                    "Write a separate SKY130A parallel precision-resistor candidate and DC estimate "
                    "when eligible. The original remains the reference."
                ),
                "components": _COMPONENTS,
                "netlist": _NETLIST,
                "pdk": _PDK,
                "pdk_path": _PDK_PATH,
                "design": _DESIGN,
            },
            positional=["netlist"],
        ),
        "mg.agent.handlers.netlist:check",
        stage="netlist_check",
        light=True,
        examples=("mg netlist check ota.spice",),
    ),
    Tool(
        "sim.run",
        "Simulate the subcircuit with ngspice in a generated testbench: op, dc "
        "(source, supply or temp sweep), ac or tran. Returns per-probe "
        "summaries; full data goes to CSV in the run directory.",
        _obj(
            {
                **_HIERARCHY,
                "components": _COMPONENTS,
                "netlist": _NETLIST,
                "pdk": _PDK,
                "pdk_path": _PDK_PATH,
                "design": _DESIGN,
                "analysis": S("Analysis", enum=["op", "dc", "ac", "tran"]),
                "corner": _CORNER,
                "temp": N("Temperature in C (default 27)"),
                "supplies": O("DC supplies {node: volts}, e.g. {\"VDD\": 3.3, \"VSS\": 0}"),
                "sources": O("Other DC sources {node: volts or ngspice source spec}"),
                "isources": O(
                    "Current sources {node: amps} pushing current INTO "
                    "the node from ground; {node: [from_node, amps]} "
                    "from another node"
                ),
                "loads": O("Load capacitors {node: value}, e.g. {\"VREF\": \"1p\"}"),
                "probes": A("Nodes or expressions to record, e.g. VREF i(Vsupply0)"),
                "sweep": O("dc: {source, start, stop, step}; source may be a supply node or 'temp'"),
                "ac": O("ac: {fstart, fstop, points, node}"),
                "tran": O("tran: {step, stop}"),
                "timeout_s": N(
                    "ngspice time limit per simulation in seconds, > 0 (default: "
                    "MG_NGSPICE_TIMEOUT, else 600 s)",
                    exclusiveMinimum=0,
                ),
                "post_layout": B("Simulating an extracted (PEX) netlist"),
                "confirm_op": B(
                    "op only: confirm the operating point against a supply-ramp "
                    "transient (default true; false skips it and says so). "
                    "Disagreement -> FAIL OP_UNCONFIRMED with the ramp values in "
                    "metrics.ramp; an unsettled ramp -> PARTIAL OP_RAMP_UNSETTLED"
                ),
            },
            required=["analysis"],
            positional=["netlist"],
        ),
        "mg.agent.handlers.sim:run",
        stage="pre_simulation",
        examples=(
            "mg sim run ota.spice --analysis op --supplies '{\"VDD\":3.3,\"VSS\":0}' "
            "--sources '{\"INP\":1.65,\"INN\":1.65}' --probes OUT",
        ),
    ),
    Tool(
        "measure.vref",
        "Characterise a voltage reference: VREF at 27 C, temperature coefficient "
        "(box method), line regulation, supply current, IBIAS sensitivity, "
        "PSRR, startup, across corners; evaluates a spec. Works on schematic "
        "and PEX netlists.",
        _obj(
            {
                "netlist": _NETLIST,
                "pdk": _PDK,
                "pdk_path": _PDK_PATH,
                "design": _DESIGN,
                "ports": O(
                    "Port roles {vdd, vss, vref, ibias}; default: the ports named VDD, VSS, VREF, IBIAS"
                ),
                "vdd": N("Nominal supply (default: the PDK nominal)"),
                "vdd_range": A("Line-regulation window [lo, hi] in V", "number"),
                "temp_range": A("Temperature sweep [lo, hi, step] in C", "number"),
                "ibias": N("Bias current into IBIAS in A (default 20e-6; 0 = none)"),
                "ibias_dir": S(
                    "'source' pushes IBIAS into the pin, 'sink' pulls it out", enum=["source", "sink"]
                ),
                "ibias_sweep": A("IBIAS values for the sensitivity check, A", "number"),
                "cl": S("Load capacitance on VREF (default 1p)"),
                "corners": A("Corners to run (default: the nominal corner only; 'all' for every corner)"),
                "quick": B("Skip PSRR, startup and IBIAS sensitivity"),
                "timeout_s": N(
                    "ngspice time limit per simulation in seconds, > 0 (default: "
                    "MG_NGSPICE_TIMEOUT, else 600 s)",
                    exclusiveMinimum=0,
                ),
                "spec": FILE_OR_OBJ(
                    "Specification, or 'vref_md' for "
                    "experiments/prompts/VREF.md, or 'bandgap' for the "
                    "stretch targets"
                ),
                "post_layout": B("Simulating an extracted (PEX) netlist"),
            },
            positional=["netlist"],
        ),
        "mg.agent.handlers.measure:vref",
        stage="pre_simulation",
        examples=("mg measure vref vref.spice --spec vref_md --corners all",),
    ),
    Tool(
        "measure.ota",
        "Characterise an amplifier: DC gain, -3 dB bandwidth, unity-gain "
        "frequency, phase margin and supply current.",
        _obj(
            {
                "netlist": _NETLIST,
                "pdk": _PDK,
                "pdk_path": _PDK_PATH,
                "design": _DESIGN,
                "out": S("Output node"),
                "inp": S("Non-inverting input node"),
                "inn": S("Inverting input node (biased at the common mode)"),
                "temp": N("Simulation temperature in degrees Celsius (default simulator temperature)"),
                "target_vout": N("Optional output DC target in V, within 1 mV using explicit differential input trim"),
                "trim_limit_uv": N("Maximum absolute INP minus INN offset in uV, required with target_vout"),
                "finger_control": B("Also measure a separate GF180 schematic with W/nf and m*nf for comparison with PEX"),
                "supplies": O("{node: volts}"),
                "bias": O("Other DC nodes {node: volts}"),
                "vcm": N("Input common mode (default VDD/2)"),
                "cl": S("Load capacitance on the output (default 1p)"),
                "corner": _CORNER,
                "spec": FILE_OR_OBJ("Specification"),
                "timeout_s": N(
                    "ngspice time limit per simulation in seconds, > 0 (default: "
                    "MG_NGSPICE_TIMEOUT, else 600 s)",
                    exclusiveMinimum=0,
                ),
                "post_layout": B("Simulating an extracted (PEX) netlist"),
            },
            required=["out", "inp"],
            positional=["netlist"],
        ),
        "mg.agent.handlers.measure:ota",
        stage="pre_simulation",
        examples=("mg measure ota ota.spice --out OUT --inp INP --inn INN",),
    ),
    Tool(
        "measure.ldo",
        "Screen a regulator (LDO) over corners x supplies x temperatures x loads: VOUT, "
        "dropout, quiescent current, line and load regulation, loop gain and phase margin "
        "(Tian two-injection break at the feedback resistor), load-step over/undershoot and "
        "settling. Terminals are bound by name from ports, never by position, so a PEX "
        "netlist in another port order measures the same circuit. Every DC point is "
        "confirmed against a supply ramp; unconfirmed points are reported and excluded. "
        "A spec is judged on every condition and the worst failing sample is named.",
        _obj(
            {
                "netlist": _NETLIST,
                "pdk": _PDK,
                "pdk_path": _PDK_PATH,
                "design": _DESIGN,
                "ports": O(
                    "Port roles {vdd, vss, vref, vout, enable?, bias?, sense?, vbias?} -> subcircuit port "
                    "name; defaults VDD, VSS, VREF, VOUT. A name that is not a port is a "
                    "usage error"
                ),
                "vref": N("Reference voltage applied to the VREF port (default 1.2 V)"),
                "corners": A("Corners to run (default: the nominal corner only; 'all' for every corner)"),
                "supplies": A("VDD values in V (default: the PDK's low, nominal, high)", "number"),
                "temps": A("Temperatures in C (default -40 27 125)", "number"),
                "loads": A(
                    "DC load currents in A (default 0 and 1e-3); line/load regulation "
                    "and the step use the extremes",
                    "number",
                ),
                "cl": S("External load capacitance on VOUT (default none)"),
                "vbias_drop": N(
                    "Voltage below VDD for the vbias pin, clamped at ground. Connect optional sense to VOUT."
                ),
                "enable_v": N("Fixed voltage for the enable port (default: tracks VDD)"),
                "ibias": N("Current into the bias port in A (default 10e-6)"),
                "dynamic": S(
                    "Where loop gain and the load step run: nominal (nominal supply and "
                    "27 C, every corner; default), all (every condition) or none",
                    enum=["nominal", "all", "none"],
                ),
                "loop": B("Measure loop gain / phase margin (default true)"),
                "step": B("Measure the lightest -> heaviest load step (default true)"),
                "loop_break": O(
                    "Loop break {element, net}: the feedback-sense resistor and the "
                    "VOUT-side net it hangs on; default: auto-detected"
                ),
                "step_tr": N("Load-step rise/fall time in s (default 1e-7)"),
                "step_window": N("Time held at each load in s (default 150e-6)"),
                "settle_tol": N("Settling band as a fraction of VOUT (default 0.01)"),
                "confirm_op": B(
                    "Confirm each DC point against a supply ramp (default true; false skips it and says so)"
                ),
                "ramp_fallback": B(
                    "A DC point whose plain op disagrees with a settled supply ramp "
                    "is taken from the ramp and listed as recovered (default "
                    "true); false excludes it as unconfirmed"
                ),
                "workers": I("Parallel ngspice runs for the confirmations (default 4)", minimum=1),
                "timeout_s": N(
                    "ngspice time limit per simulation in seconds, > 0 (default: "
                    "MG_NGSPICE_TIMEOUT, else 600 s)",
                    exclusiveMinimum=0,
                ),
                "spec": FILE_OR_OBJ(
                    "Specification {metric: '<= value'}; metrics vout_v, "
                    "dropout_v, iq_ua, line_reg_mv_v, load_reg_mv_ma, "
                    "loop_gain_db, ugf_hz, pm_deg, undershoot_mv, overshoot_mv, "
                    "settle_us"
                ),
                "post_layout": B("Simulating an extracted (PEX) netlist"),
            },
            positional=["netlist"],
        ),
        "mg.agent.handlers.measure:ldo",
        stage="pre_simulation",
        examples=(
            "mg measure ldo ldo.spice --pdk sky130A --supplies 1.62 1.8 1.98 "
            "--temps -40 27 125 --loads 0 1e-3 --vref 1.2",
        ),
    ),
    Tool(
        "spec.check",
        "Evaluate metrics against a specification; PASS only if every required spec is met.",
        _obj(
            {
                "metrics": FILE_OR_OBJ("Measured metrics {name: value}"),
                "spec": FILE_OR_OBJ(
                    "Specification {name: {op, target, unit, tol, required}}, or 'vref_md' / 'bandgap'"
                ),
            },
            required=["metrics", "spec"],
        ),
        "mg.agent.handlers.spec:check",
        examples=("mg spec check --metrics m.json --spec spec.json",),
    ),
    Tool(
        "layout.generate",
        "SPICE -> GDS with the analog placer and DRC-aware router, then Magic + "
        "KLayout DRC, netgen LVS and PEX. IHP supports flat MOS, passive and bipolar layouts with placement hints and full RC by default. "
        "metrics.layout_quality = {active_density, area_ratio, aspect_ratio, row_count, strip, "
        "low_density, thresholds from the PDK profile}; metrics.constraints = {symmetry_max_err_um, "
        "guards_present k/n, diff_pair_max_mismatch_um} from constraint_report.json (read back from "
        "the GDS). Warnings only, never the verdict: LAYOUT_STRIP, LOW_DENSITY, CONSTRAINT_UNMET.",
        _obj(
            {
                **_HIERARCHY,
                "resistor_alternative": B(
                    "Build and verify a separate SKY130A 5p73 resistor bank alternative. Requires an "
                    "explicit flat netlist. Successful checks apply only to the revised circuit."
                ),
                "components": _COMPONENTS,
                "component_slots": FILE_OR_OBJ(
                    "Fixed RF assembly origins by instance including Xmg_core and clamps: [x_nm, y_nm, R0 or MX]"
                ),
                "optimize_area": B("Compare verified full RC layouts including horizontal resistor banks"),
                "wide_rf_bus": B("SKY130A components only. Use 3 um M2 buses on spans of at least 50 um"),
                "antenna_diodes": B(
                    "GF180 with components: when a Metal5 winding violates the antenna rule at a gate, add the smallest "
                    "sufficient N+/substrate diode to the schematic and layout. Off by default, since it loads the net."
                ),
                "physical_hierarchy": B(
                    "Build and reuse physical subcircuits. Requires top and full RC extraction."
                ),
                "em_ports": O(
                    "With physical_hierarchy, map openEMS port names to pairs of adjacent external terminals on a metal-only assembly."
                ),
                "netlist": _NETLIST,
                "pdk": _PDK,
                "pdk_path": _PDK_PATH,
                "design": _DESIGN,
                "config": FILE_OR_OBJ(
                    "Design JSON: {router:{device_connection_layers:[met1,met2], routing_layers:[met2,met3,met4,met5], supply_rail_layer:met5}}; CLI --router wins"
                ),
                "hints": FILE_OR_OBJ(_HINTS_DOC),
                "placement": O("PlacementConfig overrides, e.g. {channel_x: 3}"),
                "isolation": _isolation_option(),
                "macro_config": FILE_OR_OBJ(
                    "Macro rings, supplies, outline and configurable pins; {enabled:false} reproduces the pre-macro flow"
                ),
                "router": ROUTER("RouterConfig overrides"),
                "forbid_metal5": B(
                    "Scan the final GDS for the PDK's Metal5 and fail with NO_METAL5 if any is drawn (always on with router=tinytapeout)"
                ),
                "fixed_geometry": FILE_OR_OBJ(
                    "Fixed template/stripe manifest mg.fixed/1: {entries:[{class: template_pin|project_stripe, name, layer: physical name or [gds,dt], rect:[x0,y0,x1,y1] um, net?}], span_y?}. Shapes are routed around as obstacles of their net, drawn exactly, and XORed against the final GDS: FIXED_GEOMETRY_CHANGED fails a moved/missing/extra shape"
                ),
                "tt_power_pins": B(
                    "Check supply entries of fixed_geometry against the TinyTapeout power-pin rule (vertical physical met4, >= 1.2 um, spanning span_y); TT_POWER_PIN fails. Always on with router=tinytapeout"
                ),
                "drc_detail_limit": I(
                    "Max per-violation entries in drc_violations (default 20; all go to drc_violations.json)",
                    minimum=0,
                ),
                "pex_mode": I("Extraction mode: 1 decoupled C, 2 coupled C, 3 full RC", enum=[1, 2, 3]),
                "layout_profile": S(
                    "Professional requires full RC and matching checks. GF180 and SKY130 enable automatic mirror routing.",
                    enum=["standard", "professional"],
                ),
                "rc_candidates": I(
                    "Professional macro search on all four PDKs, including baseline, ranked by full RC",
                    enum=[2, 3, 4],
                ),
                "verify": B("Run DRC/LVS/PEX after layout (default true)"),
                "wait_s": _WAIT,
            },
            positional=["netlist"],
        ),
        "mg.agent.handlers.layout:generate",
        long=True,
        stage="layout",
        examples=("mg layout generate ota.spice", "mg layout generate --design bgr1 --hints hints.json"),
    ),
    Tool(
        "layout.optimize",
        "RC-first placement search with rerouting, verified full RC feedback, "
        "or verified area optimization. On IHP, area search compares rigid passive orientations.",
        _obj(
            {
                "netlist": _NETLIST,
                "pdk": _PDK,
                "pdk_path": _PDK_PATH,
                "design": _DESIGN,
                "config": FILE_OR_OBJ(
                    "Design JSON: {router:{device_connection_layers:[met1,met2], routing_layers:[met2,met3,met4,met5], supply_rail_layer:met5}}; CLI --router wins"
                ),
                "hints": FILE_OR_OBJ(
                    "Baseline placement hints; fixed positions remain locked. Keys as for layout.generate: "
                    + _HINTS_DOC
                ),
                "placement": O("Baseline PlacementConfig overrides"),
                "router": ROUTER("RouterConfig overrides, unchanged throughout search"),
                "forbid_metal5": B(
                    "Scan the final GDS for the PDK's Metal5 and fail with NO_METAL5 if any is drawn (always on with router=tinytapeout)"
                ),
                "macro_config": FILE_OR_OBJ("Macro interface, rings and pins (as for layout.generate)"),
                "isolation": _isolation_option(),
                "objective": S(
                    "Search objective (default rc_first); minimize normalized R/C within smaller-than-baseline area",
                    enum=["rc_first", "area", "area_rc"],
                    default="rc_first",
                ),
                "balance_limits": O("Explicit net-pair capacitance imbalance limits, keyed a:b"),
                "resistance_limit_ohm": {"type": "number", "minimum": 0},
                "capacitance_limit_f": {"type": "number", "minimum": 0},
                "max_candidates": I("Maximum evaluated trials after baseline (default 40)", minimum=1),
                "initial_pool_size": I(
                    "Initial diverse placement pool (default 16), capped by evaluation budget",
                    minimum=1,
                    default=16,
                ),
                "device_clustering": B(
                    "Cluster physical units by device family and signal connectivity (default true)",
                    default=True,
                ),
                "cluster_mode": S(
                    "Device-family clustering: soft orders families first (default); strict keeps every family contiguous in all proposals and rejects plans whose single-family cluster boxes overlap. Only used with objective rc_first and device_clustering",
                    enum=["soft", "strict"],
                    default="soft",
                ),
                "workers": I(
                    "Parallel EDA processes for the initial placement pool (default 1, max 16); results equal workers=1, needs 2 GiB RAM per worker",
                    minimum=1,
                    maximum=16,
                    default=1,
                ),
                "rotate_resistors": B(
                    "Explore legal resistor group quarter-turn rotations under every objective (default true; false keeps every device unrotated)",
                    default=True,
                ),
                "aspect_ratio_min": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "description": "Optional minimum candidate width/height (no default limit)",
                },
                "aspect_ratio_max": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "description": "Optional maximum candidate width/height (no default limit)",
                },
                "quality_weight": {
                    "type": "number",
                    "minimum": 0,
                    "default": 0,
                    "description": "Weight of a layout-quality penalty (relative active-density shortfall below the PDK threshold, plus 1 for a LAYOUT_STRIP) in candidate ranking: added to the rc_first score and to the annealing energy of every objective. 0 (default) leaves the selection exactly unchanged.",
                },
                "max_proposals": I("Maximum proposed moves including duplicates (default 400)", minimum=1),
                "seed": I("Reproducible stochastic search seed (default 0)"),
                "recipe": S(
                    "Optional extracted measurement recipe; requires spec", enum=["none", "ota", "vref"]
                ),
                "recipe_args": O("Arguments for measure.<recipe>, unchanged for each candidate"),
                "spec": FILE_OR_OBJ("Electrical specification; requires an ota/vref recipe"),
                "wait_s": _WAIT,
            },
            positional=["netlist"],
        ),
        "mg.agent.handlers.optimize:run",
        long=True,
        stage="layout",
        examples=("mg layout optimize --design ota1 --max-candidates 40 --seed 0",),
    ),
    Tool(
        "layout.edit",
        "Edit placement slots in um without reflow. Writes reusable hints.json, SVG with pin access "
        "and a pre-route estimate. No routing or verification.",
        _obj(
            {
                **_HIERARCHY,
                "netlist": _NETLIST,
                "pdk": _PDK,
                "pdk_path": _PDK_PATH,
                "design": _DESIGN,
                "hints": FILE_OR_OBJ(
                    "Initial hints or hints.json from a previous layout.edit for this circuit"
                ),
                "edits": O(
                    "Atomic {unlock: [names], move: {device: {dx, dy} or {x, y}}, lock: [names]}. "
                    "Moves translate rigid groups. Omit to inspect the initial slots."
                ),
                "placement": O("PlacementConfig overrides, repeat unchanged on replay"),
                "isolation": S("GF180 isolation, repeat on replay", enum=["dnwell", "auto"]),
                "macro_config": FILE_OR_OBJ("Macro configuration as for layout.plan"),
                "router": ROUTER("RouterConfig overrides as for layout.plan"),
            },
            positional=["netlist"],
        ),
        "mg.agent.handlers.layout:edit",
        stage="layout_edit",
        examples=("mg layout edit inverter.spice",),
    ),
    Tool(
        "layout.plan",
        "Compile-only placement: validate the hints, generate devices and place "
        "them (no routing, no DRC/LVS/PEX). Writes layout.json and layout.txt "
        "and reports size, overlaps and any rejected hint with its ref, in seconds. "
        "Also metrics.layout_quality (device boxes only; LAYOUT_STRIP / LOW_DENSITY warnings) and "
        "metrics.pin_access {ok, lower_only, blocked, terminals} with the per-terminal report in "
        "pin_access.json (one PIN_BLOCKED warning per blocked terminal, ref = the hints entry "
        "that placed the device, derived from placement geometry, not from a router probe).",
        _obj(
            {
                **_HIERARCHY,
                "netlist": _NETLIST,
                "pdk": _PDK,
                "pdk_path": _PDK_PATH,
                "design": _DESIGN,
                "config": FILE_OR_OBJ("Design JSON: {router:{...}}; CLI --router wins"),
                "hints": FILE_OR_OBJ(_HINTS_DOC),
                "placement": O("PlacementConfig overrides, e.g. {channel_x: 3}; unknown keys are rejected"),
                "isolation": _isolation_option(),
                "macro_config": FILE_OR_OBJ(
                    "Macro configuration (placement only; rings and pins are not drawn)"
                ),
                "router": ROUTER("RouterConfig overrides (read for the pitch; nothing is routed)"),
                "fixed_geometry": FILE_OR_OBJ("Fixed template/stripe manifest (as for layout.generate)"),
            },
            positional=["netlist"],
        ),
        "mg.agent.handlers.layout:plan",
        stage="layout_plan",
        examples=("mg layout plan ota.spice --hints hints.json",),
    ),
    Tool(
        "layout.view",
        "Text view of a generated layout: ASCII floorplan, device boxes, rows, "
        "per-device nets and routing failures, in the coordinates hints use. "
        "--format json also returns the additive keys quality, pin_access, symmetry and guards.",
        _obj(
            {
                "run": S("Run directory of a layout.generate call, or a layout.json file"),
                "design": _DESIGN,
                "format": S("ascii (default) or json", enum=["ascii", "json"]),
                "width": I("ASCII width in characters (default 72)"),
            },
            positional=["run"],
        ),
        "mg.agent.handlers.layout:view",
        examples=("mg layout view outputs/runs/<id>",),
    ),
    Tool(
        "verify.drc",
        "Magic DRC plus the PDK's KLayout deck on a GDS (dual-engine sign-off).",
        _obj(
            {
                "gds": S("GDS file"),
                "cell": S("Top cell (default: the GDS top cell)"),
                "pdk": _PDK,
                "pdk_path": _PDK_PATH,
                "design": _DESIGN,
                "drc_detail_limit": I(
                    "Max per-violation entries in drc_violations (default 20; all go to drc_violations.json)",
                    minimum=0,
                ),
                "layout": S(
                    "layout.json (or its run directory) with the router's segment records, to name the nets at each violation (default: layout.json beside the GDS)"
                ),
                "wait_s": _WAIT,
            },
            required=["gds"],
            positional=["gds"],
        ),
        "mg.agent.handlers.verify:drc",
        long=True,
        stage="drc",
        mcp="verify:check=drc",
        examples=("mg verify drc cell.gds",),
    ),
    Tool(
        "verify.lvs",
        "netgen LVS of a GDS against its schematic netlist.",
        _obj(
            {
                "gds": S("GDS file"),
                "netlist": S("Schematic SPICE"),
                "cell": S("Top cell"),
                "pdk": _PDK,
                "pdk_path": _PDK_PATH,
                "design": _DESIGN,
                "wait_s": _WAIT,
            },
            required=["gds", "netlist"],
            positional=["gds"],
        ),
        "mg.agent.handlers.verify:lvs",
        long=True,
        stage="lvs",
        mcp="verify:check=lvs",
        examples=("mg verify lvs cell.gds --netlist cell.spice",),
    ),
    Tool(
        "verify.pex",
        "Magic parasitic extraction to a SPICE netlist for post-layout simulation.",
        _obj(
            {
                "gds": S("GDS file"),
                "cell": S("Top cell"),
                "pdk": _PDK,
                "pdk_path": _PDK_PATH,
                "design": _DESIGN,
                "mode": I("Magic PEX mode: 1 decoupled C, 2 coupled C (default), 3 full RC"),
                "wait_s": _WAIT,
            },
            required=["gds"],
            positional=["gds"],
        ),
        "mg.agent.handlers.verify:pex",
        long=True,
        stage="pex",
        mcp="verify:check=pex",
        examples=("mg verify pex cell.gds",),
    ),
    Tool(
        "flow.run",
        "One call from netlist to sign-off: netlist check, pre-layout "
        "measurement, layout + DRC/LVS/PEX, post-layout measurement on the "
        "extracted netlist, spec evaluation pre vs post.",
        _obj(
            {
                "netlist": _NETLIST,
                "pdk": _PDK,
                "pdk_path": _PDK_PATH,
                "design": _DESIGN,
                "pex_mode": I("Extraction mode: 1 decoupled C, 2 coupled C, 3 full RC", enum=[1, 2, 3]),
                "layout_profile": S(
                    "Professional requires full RC and matching checks. GF180 and SKY130 enable automatic mirror routing.",
                    enum=["standard", "professional"],
                ),
                "rc_candidates": I(
                    "Professional macro search on all four PDKs, including baseline, ranked by full RC",
                    enum=[2, 3, 4],
                ),
                "router": ROUTER("RouterConfig overrides; overlay design JSON routing policy"),
                "forbid_metal5": B(
                    "Scan the final GDS for the PDK's Metal5 and fail with NO_METAL5 if any is drawn (always on with router=tinytapeout)"
                ),
                "fixed_geometry": FILE_OR_OBJ(
                    "Fixed template/stripe manifest mg.fixed/1 (as for layout.generate); not with placement_optimization"
                ),
                "tt_power_pins": B(
                    "TinyTapeout power-pin rule on fixed_geometry supply entries (as for layout.generate)"
                ),
                "config": FILE_OR_OBJ(
                    "Design JSON: {router:{device_connection_layers:[met1,met2], routing_layers:[met2,met3,met4,met5], supply_rail_layer:met5}}; CLI --router wins"
                ),
                "recipe": S("Measurement recipe", enum=["vref", "ota", "ldo", "adc", "dac", "none"]),
                "recipe_args": O("Arguments for the recipe (as for measure.<recipe>)"),
                "spec": FILE_OR_OBJ("Specification"),
                "hints": FILE_OR_OBJ(_HINTS_DOC),
                "isolation": _isolation_option(),
                "macro_config": FILE_OR_OBJ("Macro interface configuration (as for layout.generate)"),
                "drc_detail_limit": I(
                    "Max per-violation entries in drc_violations (default 20; all go to drc_violations.json)",
                    minimum=0,
                ),
                "placement_optimization": O(
                    "Opt-in placement search: {objective:rc_first|area|area_rc, initial_pool_size:16, device_clustering:true, rotate_resistors:true, max_candidates:40, seed:0, max_proposals:400}"
                ),
                "wait_s": _WAIT,
            },
            positional=["netlist"],
        ),
        "mg.agent.handlers.flow:run",
        long=True,
        stage="flow",
        examples=("mg flow run --design bgr1 --recipe vref --spec vref_md",),
    ),
    Tool(
        "measure.adc",
        "Measure ADC transitions, missing codes and unfitted INL/DNL from a source-bound conversion sweep.",
        _obj(
            {
                "data": S("Repository-relative CSV with vin,code columns"),
                "vref": N("Actual loaded reference in volts"),
                "bits": I("Converter bits (default 4)"),
                "netlist": _NETLIST,
                "design": _DESIGN,
                "post_layout": B("Require extracted-netlist measurement provenance"),
                "spec": FILE_OR_OBJ("Additional metric specifications"),
            },
            required=["data", "vref"],
        ),
        "mg.agent.handlers.converters:adc",
        stage="pre_simulation",
    ),
    Tool(
        "measure.dac",
        "Measure all DAC codes, monotonicity and unfitted INL/DNL from source-bound voltage data.",
        _obj(
            {
                "data": S("Repository-relative CSV with code,voltage columns"),
                "vref": N("Actual loaded reference in volts"),
                "bits": I("Converter bits (default 4)"),
                "netlist": _NETLIST,
                "design": _DESIGN,
                "post_layout": B("Require extracted-netlist measurement provenance"),
                "spec": FILE_OR_OBJ("Additional metric specifications"),
            },
            required=["data", "vref"],
        ),
        "mg.agent.handlers.converters:dac",
        stage="pre_simulation",
    ),
    Tool(
        "netlist.elaborate",
        "Flatten parameterized X hierarchy and map MOS leaves for the selected PDK, preserving device origins.",
        _obj(
            {**_HIERARCHY, "components": _COMPONENTS, "netlist": S("Local SPICE source"), "pdk": _PDK},
            required=["netlist", "top"],
            positional=["netlist"],
        ),
        "mg.agent.handlers.netlist:elaborate",
        stage="netlist",
    ),
    Tool(
        "audit.run",
        "Grade tool observations by evidence dimension. Incomplete coverage stays ungraded.",
        _obj(
            {
                "observations": {
                    "type": "array",
                    "description": "Distinct result.json paths and their audit dimensions",
                    "items": _obj(
                        {
                            "result": S("MG result.json"),
                            "axis": S(
                                "Evidence dimension",
                                enum=[
                                    "function",
                                    "verification",
                                    "robustness",
                                    "reproducibility",
                                    "errors",
                                    "performance",
                                    "regression",
                                    "documentation",
                                ],
                            ),
                            "critical": B("Cap grade at D on failure"),
                        },
                        required=["result", "axis"],
                    ),
                }
            },
            required=["observations"],
        ),
        "mg.agent.handlers.audit:run",
        stage="audit",
    ),
    Tool(
        "device.list",
        "List standalone PDK cells and planar device generators separately from routed layout support.",
        _obj(
            {
                "pdk": S(
                    "Technology (gf180mcuD or sky130A, plus sg13g2 and sg13cmos for MOS and planar devices)"
                )
            }
        ),
        "mg.agent.handlers.device:catalog",
    ),
    Tool(
        "device.centroid",
        "Route a common-centroid MOS, resistor or capacitor bundle with physical checks and full RC. Passive units default to parallel. Series resistor mode creates a tapped second-order common-centroid divider and measures its unloaded DC response at 1 V before and after extraction.",
        _obj(
            {
                "pdk": _PDK,
                "kind": S("Unit kind", enum=["nmos", "pmos", "res", "cap"]),
                "model": S("Routed PDK model, default selected by adapter"),
                "counts": A("Unit counts per device, default 4 4", items="integer"),
                "rows": I("Capacitor matrix rows, excluding edge dummies. Set together with cols."),
                "cols": I("Capacitor matrix columns, excluding edge dummies. Set together with rows."),
                "connection": S(
                    "Use matched for independent resistors with four cells per resistor, series for N equal segments with a multiple of 2N units each, or parallel for parallel units",
                    enum=["parallel", "series", "matched"],
                ),
                "width_um": N("Single-finger or passive unit width in um"),
                "length_um": N("Single-finger or passive unit length in um"),
                "wait_s": _WAIT,
            },
            required=["kind"],
        ),
        "mg.agent.handlers.device:centroid",
        long=True,
        stage="device",
        examples=(
            "mg device centroid --pdk gf180mcuD --kind nmos --counts 4 4 --wait-s 300",
            "mg device centroid --pdk gf180mcuD --kind res --connection matched --counts 4 4 --wait-s 300",
            "mg device centroid --pdk gf180mcuD --kind res --connection series --model ppolyf_u_1k --counts 8 8 8 8 --width-um 2 --length-um 2 --wait-s 300",
        ),
    ),
    Tool(
        "device.generate",
        "Generate GDS, LEF and reusable SPICE with dual DRC and ngspice. PDK cells include LVS. Use all-planar to build a single SPICE library.",
        _obj(
            {
                **_DEVICE,
                "kind": S("Device kind or all-planar for the default planar library"),
                "preview_only": B("Skip DRC, LVS, extraction and simulation (NOT RUN)"),
            },
            required=["kind"],
        ),
        "mg.agent.handlers.device:generate",
        long=True,
        stage="device",
        examples=("mg device generate --kind diode_n --wait-s 180",),
    ),
    Tool(
        "device.characterize",
        "Generate a standalone device, verify dual DRC and LVS (terminal nets for planar), extract RC and sweep with ngspice at 27 C.",
        _obj(
            {**_DEVICE, "kind": S("Device kind or all for this PDK at default dimensions")}, required=["kind"]
        ),
        "mg.agent.handlers.device:characterize",
        long=True,
        stage="device",
        examples=("mg device characterize --kind diode_n --wait-s 300",),
    ),
    Tool(
        "device.functional",
        "Test planar devices with openEMS or MOM AC. Export a separate SPICE equivalent for passing EM measurements.",
        _obj(
            {
                **_DEVICE,
                "kind": S("Planar kind or all to run the nine benchmark presets"),
                "benchmark": B("Use the documented geometry and EM settings for this kind"),
                "receiver": S(
                    "Loop RX placement, coplanar at 10 um edge gap or coaxial at 25 um above",
                    enum=["coplanar", "coaxial"],
                ),
                "target_nh": N(
                    "GF180 spiral sizing target, require EM inductance within 10% at the operating point"
                ),
                "frequency_ghz": N("EM operating point, default 1 GHz", minimum=0.01, maximum=50),
                "em_grid_um": N("Maximum in-plane mesh step in um"),
                "em_steps": I("Maximum FDTD iterations per port"),
                "em_fixed_window": B(
                    "Run the full requested steps and check sustained decay from the recorded energy history"
                ),
                "em_port_ohm": N(
                    "Numerical port termination before renormalization to 50 ohms", minimum=25, maximum=500
                ),
                "em_end_db": N("Energy decay criterion in dB"),
                "em_start_ghz": N("Start of EM sweep"),
                "em_stop_ghz": N("End of EM sweep"),
                "em_points": I("EM samples, plus operating point if needed"),
                "em_excitation_ghz": N("Gaussian excitation cutoff"),
                "em_pulse": S(
                    "Gaussian center at 0, 50 or 55 percent of cutoff",
                    enum=["baseband", "modulated", "offset"],
                ),
                "substrate_s_m": N("Silicon conductivity in S/m"),
            },
            required=["kind"],
        ),
        "mg.agent.handlers.device:functional",
        long=True,
        stage="device",
        examples=("mg device functional --kind transformer --wait-s 900",),
    ),
    Tool(
        "inductor.generate",
        "Generate a GF180 spiral with GDS, LEF, SVG, dual DRC, analytical RL, GDS sheet and Magic RC extraction, ngspice and openEMS FDTD.",
        _obj(
            {
                "name": S("Cell name (default spiral_inductor)"),
                "pdk": S("Five-metal PDK", enum=["gf180mcuD"]),
                "shape": S("Spiral outline (default octagon)", enum=["octagon", "square"]),
                "turns": I("Whole turns (default 3)", minimum=1, maximum=20),
                "width_um": N("Winding width in um (default 6)", minimum=2, maximum=10),
                "spacing_um": N("Turn gap in um (default 2)", minimum=0.6, maximum=50),
                "outer_um": N("Outer flat-to-flat size in um, excluding leads (default 160)", maximum=1000),
                "target_nh": N("Solve for outer size at this estimated nH instead of setting outer_um"),
                "frequency_ghz": N("AC model check frequency in GHz (default 1)"),
                "em_start_ghz": N("openEMS sweep start (default frequency/10, minimum 0.001 GHz)"),
                "em_stop_ghz": N("openEMS sweep stop (default frequency*10, maximum 100 GHz)"),
                "em_points": I(
                    "Log sweep samples plus operating point if needed (default 21)", minimum=2, maximum=401
                ),
                "em_steps": I("Maximum openEMS timesteps (default 90000)", minimum=1000, maximum=1000000),
                "em_end_db": N(
                    "openEMS energy decay criterion in dB (default -36)", minimum=-80, maximum=-30
                ),
                "em_excitation_ghz": N(
                    "Gaussian pulse cutoff in GHz, at least twice sweep stop (default 200)",
                    minimum=20,
                    maximum=500,
                ),
                "em_grid_um": N("Maximum in-plane mesh pitch in um (default min(width/3, gap/1.6))"),
                "substrate_s_m": N(
                    "Silicon substrate conductivity in S/m (default 10)", minimum=0, maximum=10000
                ),
                "skip_em": B("Skip openEMS and mark EM NOT RUN"),
                "skip_pex": B("Skip RC extraction and mark PEX NOT RUN"),
                "preview_only": B("Write views without DRC, ngspice, PEX or EM (NOT RUN)"),
                "wait_s": _WAIT,
            }
        ),
        "mg.agent.handlers.inductor:generate",
        long=True,
        stage="inductor",
        examples=("mg inductor generate --shape octagon --turns 4 --target-nh 3 --wait-s 180",),
    ),
    Tool(
        "rtl.generate",
        "Implement clocked RTL with native LibreLane standard cells on all four PDKs. Export versioned digital or mixed IP with verified GDS and digital STA.",
        _obj(
            {
                "ip_version": S("IP release MAJOR.MINOR.PATCH (default 1.0.0)"),
                "config": S("Repository-relative mg.rtl/1 JSON"),
                "prepare_only": B("Snapshot RTL and emit recipe only (NOT RUN)"),
                "timeout": I("Per-phase timeout in seconds (default 7200)"),
                "wait_s": _WAIT,
            },
            required=["config"],
        ),
        "mg.agent.handlers.rtl:generate",
        long=True,
        stage="rtl",
    ),
    Tool(
        "ip.generate",
        "Create a versioned analog, digital or composite IP package with the recorded PDK revision.",
        _obj(
            {
                "pdk": _PDK,
                "ip_version": S("IP release MAJOR.MINOR.PATCH (default 1.0.0)"),
                "manifest": S("Verified .views.json or existing IP manifest.json"),
                "netlist": S("Repository-relative SPICE source instead of manifest"),
                "rtl_config": S("Repository-relative mg.rtl/1 design instead of analog input"),
                "composition": S("Repository-relative mg.composition/1 or mixed mg.rtl/1 design"),
                "hints": FILE_OR_OBJ(_HINTS_DOC),
                "isolation": S(
                    "Hybrid SPICE IP only. Use dnwell on complementary GF180MCU-D, SKY130A or SG13G2 cores, auto for ordinary wells.",
                    enum=["dnwell", "unified_dnwell", "auto"],
                ),
                "rc_candidates": I("Bounded full-RC search including baseline", enum=[2, 3, 4]),
                "macro_config": FILE_OR_OBJ("Physical pins and guard ring for GF180 or SKY130 SPICE input"),
                "wait_s": _WAIT,
            }
        ),
        "mg.agent.handlers.ip:generate",
        long=True,
        stage="ip",
    ),
    Tool(
        "ip.characterize",
        "Measure PDK-specific combinational timing arcs and input charge on full-RC IP at nominal or across PVT.",
        _obj(
            {
                "package": S("IP manifest.json"),
                "input": S("Switching input"),
                "output": S("Observed output"),
                "pvt": B("Run 45 MOS PVT points plus TT at 25 C for STA"),
                "bias": O("DC bias in volts for every other input"),
                "negative": B("Negative-unate arc (default true)"),
                "wait_s": _WAIT,
            },
            required=["package", "input", "output"],
        ),
        "mg.agent.handlers.ip:characterize",
        long=True,
        stage="ip",
    ),
    Tool(
        "ip.catalog",
        "List local IP indexes and recorded PDK and IP versions without re-running verification.",
        _obj({"cell": S("Filter by exact cell name"), "pdk": S("Filter by PDK variant")}),
        "mg.agent.handlers.ip:catalog",
        light=True,
    ),
    Tool(
        "ip.check",
        "Check package completeness, hashes and physical provenance.",
        _obj({"package": S("IP manifest.json")}, required=["package"]),
        "mg.agent.handlers.ip:check",
        light=True,
    ),
    Tool(
        "ip.qualify",
        "Execute native LibreLane physical qualification with RTL and the specified IP.",
        _obj(
            {
                "package": S("IP manifest.json"),
                "config": S("Repository-relative composition JSON"),
                "timeout": I("LibreLane phase timeout in seconds"),
                "wait_s": _WAIT,
            },
            required=["package", "config"],
        ),
        "mg.agent.handlers.ip:qualify",
        long=True,
        stage="ip",
    ),
    Tool(
        "benchmark.run",
        "Screen a GF180 fixture electrically, optionally comparing full RC extraction. This does not qualify a design.",
        _obj(
            {
                "case": S("GF180 benchmark cell"),
                "manifest": S("Source-bound mg.views/2 .views.json for post-layout simulation"),
                "pvt": B("Run every supported process, supply and temperature combination"),
                "wait_s": _WAIT,
            },
            required=["case"],
        ),
        "mg.agent.handlers.benchmark:run",
        long=True,
        stage="benchmark",
    ),
    Tool(
        "macro.harden",
        "Harden a GF180 or SKY130 composition, or a mixed mg.rtl/1 design on any of the four PDKs.",
        _obj(
            {
                "config": S("Repository-relative mg.composition/1 or mixed mg.rtl/1 JSON"),
                "prepare_only": B("Emit recipe only; result remains NOT RUN"),
                "timeout": I("LibreLane phase timeout in seconds (default 7200)"),
                "fixed_geometry": FILE_OR_OBJ(
                    "Fixed template/stripe manifest mg.fixed/1: the final GDS is XORed against it after the flow (FIXED_GEOMETRY_CHANGED on any moved/missing/extra shape). Preservation only: shapes that carry a supply net are refused (use layout.generate, which joins and verifies them). Build one from a reference GDS with `python -m mg.fixed_geometry gds`"
                ),
                "tt_power_pins": B(
                    "Refused here (usage error): the power-pin rule needs net-carrying supply shapes, which macro.harden does not accept; use layout.generate or flow.run"
                ),
                "wait_s": _WAIT,
            },
            required=["config"],
        ),
        "mg.agent.handlers.ams:harden",
        long=True,
        stage="macro",
    ),
    Tool(
        "ams.check",
        "Validate an AMS project or composition; configuration validity does not imply physical qualification.",
        _obj({"config": S("Repository-relative AMS project/composition JSON")}, required=["config"]),
        "mg.agent.handlers.ams:check",
        light=True,
        mcp="ams:action=check",
    ),
    Tool(
        "ams.audit",
        "Audit the analog/power-edge policy (no digital cell or buffer interposed) on a composition before LibreLane, or on a published composite bundle; logical connectivity only.",
        _obj(
            {
                "config": S("Repository-relative mg.composition/1 JSON (audits its prepared logical top)"),
                "rtl": S(
                    "Repository-relative connected Verilog top to audit instead of the prepared one (with config)"
                ),
                "bundle": S("Published composite .views.json (repository or output root)"),
            }
        ),
        "mg.agent.handlers.ams:audit",
        light=True,
        mcp="ams:action=audit",
    ),
    Tool(
        "ams.run",
        "Execute GF180 AMS projects or four-PDK RTL plus SPICE designs. Report functional, physical and digital timing evidence separately.",
        _obj(
            {
                "config": S("Repository-relative AMS project JSON"),
                "stage": S(
                    "Gate to run; default all",
                    enum=["leaves", "electrical", "compose", "mcu", "firmware", "all"],
                ),
                "wait_s": _WAIT,
            },
            required=["config"],
        ),
        "mg.agent.handlers.ams:run",
        long=True,
        stage="ams",
        mcp="ams:action=run",
    ),
    Tool(
        "job.status",
        "State of a background job; its result when finished.",
        _obj({"id": S("Job id from a long tool's envelope")}, required=["id"], positional=["id"]),
        "mg.agent.handlers.job:status",
        mcp="job:action=status",
        examples=("mg job status <id>",),
    ),
    Tool(
        "job.wait",
        "Wait for a background job and return its result.",
        _obj({"id": S("Job id"), "wait_s": _WAIT}, required=["id"], positional=["id"]),
        "mg.agent.handlers.job:wait",
        mcp="job:action=wait",
        examples=("mg job wait <id> --wait-s 300",),
    ),
    Tool(
        "job.cancel",
        "Stop a background job.",
        _obj({"id": S("Job id")}, required=["id"], positional=["id"]),
        "mg.agent.handlers.job:cancel",
        mcp="job:action=cancel",
    ),
]

_BY_ID = {t.id: t for t in TOOLS}


def get(tool_id: str) -> Optional[Tool]:
    return _BY_ID.get(tool_id)


def groups() -> Dict[str, List[Tool]]:
    out: Dict[str, List[Tool]] = {}
    for t in TOOLS:
        out.setdefault(t.group, []).append(t)
    return out


def load_handler(tool: Tool):
    import importlib

    mod, func = tool.handler.split(":")
    return getattr(importlib.import_module(mod), func)


# ── MCP view ──────────────────────────────────────────────────────────


def mcp_tools() -> List[Dict[str, Any]]:
    """MCP tool definitions: name, description, inputSchema, and dispatch."""
    merged: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for t in TOOLS:
        if t.mcp is None:
            continue
        if t.mcp == "":
            name = t.id.replace(".", "_")
            schema = _mcp_schema(t.schema, long=t.long)
            merged[name] = {
                "name": name,
                "description": t.summary,
                "inputSchema": schema,
                "dispatch": {None: t.id},
            }
            order.append(name)
            continue
        group, sel = t.mcp.split(":")
        key, value = sel.split("=")
        if group not in merged:
            merged[group] = {
                "name": group,
                "description": "",
                "inputSchema": {
                    "type": "object",
                    "properties": {key: {"type": "string", "enum": [], "description": ""}},
                    "required": [key],
                    "additionalProperties": False,
                },
                "dispatch": {},
                "key": key,
                "_desc": [],
            }
            order.append(group)
        m = merged[group]
        m["inputSchema"]["properties"][key]["enum"].append(value)
        m["dispatch"][value] = t.id
        m["_desc"].append(f"{key}={value}: {t.summary}")
        for pname, pschema in _mcp_schema(t.schema, long=t.long)["properties"].items():
            m["inputSchema"]["properties"].setdefault(pname, pschema)
    out = []
    for name in order:
        m = merged[name]
        if "_desc" in m:
            m["description"] = " | ".join(m.pop("_desc"))
            m["inputSchema"]["properties"][m["key"]]["description"] = "Which operation: " + ", ".join(
                m["inputSchema"]["properties"][m["key"]]["enum"]
            )
        out.append(m)
    return out


def _mcp_schema(schema: Dict[str, Any], long: bool) -> Dict[str, Any]:
    s = {k: v for k, v in schema.items() if not k.startswith("x-")}
    s["properties"] = dict(s.get("properties", {}))
    return s
