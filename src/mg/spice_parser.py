"""
@Owner: Huda (Lead Analog / Mixed-Signal Designer)
@Role: Analog Layout Strategist
@Responsibility: Parsing SPICE netlists into a data structure understood by the layout generator.
"""

import re
from collections import defaultdict
from decimal import Decimal


def _first(params, *keys, default="-"):
    """First key in `params` that carries a real value, not the "-" placeholder."""
    for k in keys:
        v = params.get(k, "-")
        if v not in ("-", "", None):
            return v
    return default


def _logical_lines(text):
    """SPICE physical lines joined into logical ones, comments removed.

    Three things every SPICE reader does and this parser did not:

    * A leading ``+`` continues the previous line.  Long device lines wrap as
      a matter of course in generated and hand-written netlists alike, and
      without this the wrapped remainder was read as a *new device* named
      ``+`` while the real device lost its model and its W/L — a silent
      corruption of the circuit, with no exception raised.
    * ``$`` and ``;`` start an end-of-line comment.  Parameters are found by
      regex over the rest of the line, so a comment mentioning an old value
      could be picked up in place of the real one.
    * ``*`` comments and blank lines are dropped here rather than in the main
      loop, so a continuation is never attached to a comment.
    """
    out = []
    for raw in text.replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        line = raw.strip()
        if not line or line.startswith('*'):
            continue
        for marker in ('$', ';'):
            cut = line.find(marker)
            if cut >= 0:
                line = line[:cut].rstrip()
        if not line:
            continue
        if line.startswith('+'):
            body = line[1:].strip()
            if out:
                out[-1] = f"{out[-1]} {body}".strip()
            elif body:
                out.append(body)
            continue
        out.append(line)
    return out


def _instance_fields(tokens):
    """Split positional X/Q fields from parameters without losing their values.

    Accept assignments with spaces and PARAMS:, after continuation/comment
    handling. Quoted/braced values remain unevaluated for explicit validation.
    """
    text = " ".join(tokens)
    start = re.search(r"\bparams\s*:|[a-z_]\w*\s*=", text, re.I)
    if start is None:
        return text.split(), {}
    positional = text[: start.start()].split()
    params = {
        match[1].lower(): match[2]
        for match in re.finditer(
            r'''([a-z_]\w*)\s*=\s*(\{[^}]*\}|'[^']*'|"[^"]*"|[^\s]+)''', text[start.start() :], re.I
        )
    }
    return positional, params


def _bjt_multiplicity_error(params):
    """Fixed native BJTs support one literal instance, without silent scaling."""
    params = {str(k).lower(): v for k, v in params.items()}
    for key in ("par", "m", "nf"):
        if key not in params:
            continue
        value = str(params[key]).strip()
        if (
            not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?", value, re.I)
            or Decimal(value) != 1
        ):
            return (
                f"fixed BJT layout requires {key}=1; received {key}={value!r}. "
                "Nonunit or unresolved multiplicity is unsupported; "
                "use explicit, separately connected unit instances."
            )
    return None


def _pdk_from_models(components):
    """Infer the PDK from the device models when no .lib/.inc said so.

    Detection used to key only off a ``.LIB``/``.INC`` path containing
    "GF180" or "SKY130", so a netlist without one — which every hand-written
    subcircuit and most LLM output is — failed downstream with
    ``Unknown PDK: Tidak Terdeteksi``, even though ``nfet_03v3`` names its
    process unambiguously.  Nothing here overrides an explicit .lib.
    """
    for comp in components:
        model = str(comp.get("model", "")).lower()
        if not model or model == "-":
            continue
        if model.startswith(("sg13_", "npn13g2", "cap_cmom", "cap_cmim", "cap_rfcmim")) or model in (
            "pnpmpa",
            "rsil",
            "rhigh",
            "rppd",
        ):
            return "ihp"
        if model.startswith("sky130_fd_pr__") or model.startswith("sky130_"):
            return "sky130"
        if model.startswith("gf180mcu"):
            return "gf180"
        # Native GF180 BJTs use short model names, without a family prefix.
        # Consult the approved catalogue so BJT-only sources infer a PDK,
        # without treating arbitrary pnp_/npn_ names as foundry devices.
        if model.startswith(("pnp_", "npn_")):
            from mg.pdk_profile import family_default

            if family_default("gf180").kind_of(model) == "bjt":
                return "gf180"
        # GF180 primitives: nfet_03v3 / pfet_06v0 / ppolyf_u / cap_mim_*
        if re.match(r"^[np]fet_\d+v\d+", model) or model.startswith(
            ("ppolyf", "npolyf", "cap_mim_", "rm1", "rm2", "rm3")
        ):
            return "gf180"
    return None


def parse_netlist_with_pdk(
    file_content, manual_pdk="Tidak Terdeteksi", mode="analog", *, assign_placement=True
):
    """Parse devices and PDK metadata, optionally assigning legacy layout coordinates.

    Metadata-only callers must not pay for placement of extracted RC networks.
    Device parsing and family inference are identical in either mode.
    """
    if file_content is None:
        raise ValueError("file_content is None — no SPICE netlist provided")
    parsed_components = []
    lines = _logical_lines(file_content)

    # Variabel untuk menyimpan nama PDK
    detected_pdk = manual_pdk
    explicit_pdk = False

    for line_str in lines:
        line_upper = line_str.upper()

        # --- DETEKSI PDK OTOMATIS ---
        if line_upper.startswith('.LIB') or line_upper.startswith('.INC'):
            if 'SKY130' in line_upper:
                detected_pdk, explicit_pdk = 'sky130', True
            elif 'GF180' in line_upper:
                detected_pdk, explicit_pdk = 'gf180', True
            continue

        # Tangani perintah SPICE (.SUBCKT)
        if line_upper.startswith('.'):
            parts = line_str.split()
            command = parts[0].upper()

            if command == '.SUBCKT':
                subckt_name = parts[1]
                ports = parts[2:]
                parsed_components.append({"type": "subcircuit", "subcir": subckt_name, "port": ports})
            continue

        # --- LOGIKA KOMPONEN ---
        parts = line_str.split()
        device_name = parts[0]
        device_type = device_name[0].upper()
        device_type_linear_dev = device_name.upper()[
            :2
        ]  # Untuk menangani XC and XR (MIM Capacitor dan Resistor)

        params = {
            "w": "-",
            "l": "-",
            "m": "-",
            "nf": "-",
            "c_width": "-",
            "c_length": "-",
            "r_width": "-",
            "r_length": "-",
        }
        param_dict = None
        model_name = "-"
        nodes_dict = {}

        # MOSFET (supports standard SPICE names M1/M2... and XM1/XM2...)
        # SPICE X names are arbitrary. Prefer the four-terminal MOS model
        # over prefixes such as XR (e.g. XRESET) in elaborated netlists.
        named_mos = (
            device_type == 'X'
            and len(parts) > 5
            and '=' not in parts[5]
            and _device_kind(parts[5]) in ('nmos', 'pmos')
        )
        if device_type == 'M' or device_type_linear_dev == 'XM' or named_mos:
            nodes_dict = {
                "drain": parts[1] if len(parts) > 1 else "-",
                "gate": parts[2] if len(parts) > 2 else "-",
                "source": parts[3] if len(parts) > 3 else "-",
                "body": parts[4] if len(parts) > 4 else "-",
            }
            if len(parts) > 5:
                model_name = parts[5]
            remaining = " ".join(parts[6:])

        # CAPACITOR MIM (XC)
        elif device_type_linear_dev == 'XC':
            pre_params = []
            param_start_idx = len(parts)
            for i, p in enumerate(parts[1:], 1):
                if '=' in p:
                    param_start_idx = i
                    break
                pre_params.append(p)

            remaining = " ".join(parts[param_start_idx:])

            if len(pre_params) > 0:
                model_name = pre_params[-1]
                raw_nodes = pre_params[:-1]
            else:
                raw_nodes = []

            nodes_dict = {
                "p": raw_nodes[0] if len(raw_nodes) > 0 else "-",
                "n": raw_nodes[1] if len(raw_nodes) > 1 else "-",
                "body": raw_nodes[2] if len(raw_nodes) > 2 else "-",
            }

        # RESISTOR (XR)
        elif device_type_linear_dev == 'XR':
            pre_params = []
            param_start_idx = len(parts)
            for i, p in enumerate(parts[1:], 1):
                if '=' in p:
                    param_start_idx = i
                    break
                pre_params.append(p)

            remaining = " ".join(parts[param_start_idx:])

            if len(pre_params) > 0:
                model_name = pre_params[-1]
                raw_nodes = pre_params[:-1]
            else:
                raw_nodes = []

            nodes_dict = {
                "p": raw_nodes[0] if len(raw_nodes) > 0 else "-",
                "n": raw_nodes[1] if len(raw_nodes) > 1 else "-",
                "body": raw_nodes[2] if len(raw_nodes) > 2 else "-",
            }

        # BIPOLAR (Q c b e [s] model) — kept whole; the old fallback below
        # read only two nodes and took the emitter for the model name.
        elif device_type == 'Q':
            nodes_and_name, param_dict = _instance_fields(parts[1:])
            model_name = nodes_and_name[-1] if nodes_and_name else "-"
            raw_nodes = nodes_and_name[:-1]
            nodes_dict = {t: n for t, n in zip(("c", "b", "e", "s"), raw_nodes)}
            remaining = ""

        # SUBCIRCUIT (X)
        elif device_type == 'X':
            nodes_and_name, param_dict = _instance_fields(parts[1:])
            if len(nodes_and_name) > 0:
                model_name = nodes_and_name[-1]
                raw_nodes = nodes_and_name[:-1]
                nodes_dict = {f"pin{i + 1}": node for i, node in enumerate(raw_nodes)}
            remaining = ""

        else:
            raw_nodes = [parts[1], parts[2]] if len(parts) > 2 else [parts[1]]
            nodes_dict = {f"pin{i + 1}": node for i, node in enumerate(raw_nodes)}
            if len(parts) > len(raw_nodes) + 1:
                model_name = parts[len(raw_nodes) + 1]
            remaining = " ".join(parts[len(raw_nodes) + 2 :])

        # Ekstrak Parameter menggunakan Regex
        if param_dict is None:
            for p in params.keys():
                match = re.search(rf'{p}=(\S+)', remaining, re.IGNORECASE)
                if match:
                    params[p] = match.group(1)

            if device_type_linear_dev == 'XM':
                param_dict = {"w": params['w'], "l": params['l'], "m": params['m'], "nf": params['nf']}
            elif device_type_linear_dev == 'XC':
                # A subcircuit capacitor may be sized either the PDK way
                # (c_width/c_length) or the way everyone actually writes it,
                # and the way the LLM emits it (W=/L=). Accepting only the
                # former silently dropped the size and fell back to a default.
                param_dict = {
                    "c_width": _first(params, 'c_width', 'w'),
                    "c_length": _first(params, 'c_length', 'l'),
                    "m": params['m'],
                }
            elif device_type_linear_dev == 'XR':
                param_dict = {
                    "r_width": _first(params, 'r_width', 'w'),
                    "r_length": _first(params, 'r_length', 'l'),
                    "m": params['m'],
                }
            elif device_type == 'R':
                param_dict = {
                    "r_width": params.get('w', params.get('r_width', '-')),
                    "r_length": params.get('l', params.get('r_length', '-')),
                    "m": params['m'],
                }
            elif device_type == 'C':
                param_dict = {
                    "c_width": params.get('w', params.get('c_width', '-')),
                    "c_length": params.get('l', params.get('c_length', '-')),
                    "m": params['m'],
                }
            else:
                param_dict = {"w": params['w'], "l": params['l'], "m": params['m']}

        parsed_components.append(
            {
                "type": "device",
                "name": device_name,
                "parameters": param_dict,
                "nodes": nodes_dict,
                "model": model_name,
            }
        )

    # An explicit .lib/.inc always wins; otherwise let the device models say
    # which process this is, rather than failing on a netlist that names its
    # primitives perfectly clearly.
    if not explicit_pdk:
        inferred = _pdk_from_models(parsed_components)
        if inferred:
            detected_pdk = inferred

    # --- BUNGKUS KE DALAM STRUKTUR FINAL ---
    final_output = {"metadata": {"pdk": detected_pdk}, "components": parsed_components}

    if assign_placement:
        _assign_initial_placement(final_output)

    return final_output


def _assign_initial_placement(final_output):
    """Give every device a first-pass (x, y) from a multi-row floorplan.

    Split out of ``parse_netlist_with_pdk`` unchanged: a netlist parser
    had no business also being a placer, and the two concerns together ran
    to 365 lines. This mutates ``final_output`` in place, exactly as the
    inlined version did, and the DesignContext flow later replaces these
    coordinates with analog-aware placement — they are a starting point,
    not the final floorplan.
    """
    # Ambil list device saja untuk kalkulasi matriks
    devices = [c for c in final_output["components"] if c["type"] == "device"]

    # --- Helper untuk mengubah nilai string '10u' menjadi float ---
    def parse_micrometer(val_str):
        val_str = val_str.replace('-', '0')
        if val_str.lower().endswith('u'):
            return float(val_str[:-1])
        try:
            return float(val_str)
        except ValueError:
            return 0.0

    # --- LOGIKA SCORES KONEKSI ---
    vdd_counts = defaultdict(int)
    vss_counts = defaultdict(int)
    net_to_devices = defaultdict(list)

    for dev in devices:
        name = dev["name"]
        for pin, net in dev["nodes"].items():
            if net == "-":
                continue
            if net.lower() == "vdd":
                vdd_counts[name] += 1
            elif net.lower() in ["vss", "gnd"]:
                vss_counts[name] += 1
            else:
                net_to_devices[net].append(name)

    device_connections = defaultdict(int)
    for net, dev_list in net_to_devices.items():
        if len(dev_list) > 1:
            for d in dev_list:
                device_connections[d] += len(dev_list) - 1

    # =========================================================
    # --- MULTI-ROW PLACEMENT (by connection rank) ---
    # =========================================================
    # Rank 0: PMOS, VDD-connected resistors
    # Rank 1: NMOS (non-VSS source), general resistors
    # Rank 2: NMOS (VSS source), VSS-connected resistors
    # Rank 3: Capacitors (MIM, large devices at bottom)

    def _dev_terminals(dev):
        """Return all terminal net names for a device."""
        nodes = dev.get("nodes", {})
        return [n.lower() for n in nodes.values() if n != "-"]

    def _dev_has_net(dev, net_name):
        """Check if device connects to a specific net (case-insensitive)."""
        return net_name.lower() in _dev_terminals(dev)

    def _dev_source_net(dev):
        """Return the source net of a MOSFET device."""
        nodes = dev.get("nodes", {})
        return nodes.get("source", "").lower()

    def _dev_rank(dev):
        model = dev.get("model", "").lower()
        dev_name = dev.get("name", "").upper()

        # --- Capacitors (XC) ---
        if dev_name.startswith("XC") or model.startswith("cap"):
            # Large devices — place at bottom row
            return 3

        # --- Resistors (XR) ---
        if dev_name.startswith("XR") or model.startswith("rm") or model.startswith("r"):
            # Place near their strongest supply connection
            if _dev_has_net(dev, "vdd") or _dev_has_net(dev, "vpwr"):
                return 0  # with PMOS row
            if _dev_has_net(dev, "vss") or _dev_has_net(dev, "gnd"):
                return 2  # with NMOS row
            return 1  # middle row

        # --- MOSFETs (M / XM) ---
        src = _dev_source_net(dev)
        if "p" in model[:2]:
            return 0  # PMOS row
        if src in ("vss", "gnd"):
            return 2  # NMOS row
        return 1  # NMOS with internal source

    rows = defaultdict(list)
    for dev in devices:
        rows[_dev_rank(dev)].append(dev)

    # Sort ranks ascending
    sorted_ranks = sorted(rows.keys())

    # --- UKURAN CELL PER DEVICE ---
    def cell_width(dev):
        params = dev.get("parameters", {})
        dev_name = dev.get("name", "").upper()
        model = dev.get("model", "").lower()

        # Capacitor: width from c_width or w parameter
        if dev_name.startswith("XC") or model.startswith("cap"):
            cl = parse_micrometer(params.get("c_length", params.get("l", "10u")))
            return max(cl + 4.0, 6.0)  # capacitor oriented: length = horizontal

        # Resistor: length = horizontal span
        if dev_name.startswith("XR") or model.startswith("rm"):
            rl = parse_micrometer(params.get("r_length", params.get("l", "10u")))
            return max(rl + 4.0, 6.0)

        # MOSFET
        length_um = parse_micrometer(params.get("l", "0u"))
        ng_raw = params.get("nf", "1")
        ng = int(parse_micrometer(ng_raw)) if ng_raw not in ("-", "", None) else 1
        return max(((length_um + 1.65) * ng) + (4 * (length_um + 1.65)), 3.0)

    def cell_height(dev):
        params = dev.get("parameters", {})
        dev_name = dev.get("name", "").upper()
        model = dev.get("model", "").lower()

        # Capacitor: height from c_length or l parameter
        if dev_name.startswith("XC") or model.startswith("cap"):
            cl = parse_micrometer(params.get("c_length", params.get("l", "10u")))
            return max(cl + 4.0, 6.0)

        # Resistor: height = width of resistor strip
        if dev_name.startswith("XR") or model.startswith("rm"):
            rw = parse_micrometer(params.get("r_width", params.get("w", "2u")))
            return max(rw + 4.0, 4.0)

        # MOSFET
        w = parse_micrometer(params.get("w", "0u"))
        return max(w + (4 * w), 3.0)

    # --- Connectivity ordering within each row ---
    # Build cross-row connection graph
    row_of = {}
    for rank, devlist in rows.items():
        for d in devlist:
            row_of[d["name"]] = rank

    # For each row, determine ideal X based on connections to adjacent rows
    for rank in sorted_ranks:
        devlist = rows[rank]
        # Find which rows are adjacent (connected nets)
        connected_ranks = set()
        for net, dev_names in net_to_devices.items():
            devs_in_this = [n for n in dev_names if n in {d["name"] for d in devlist}]
            if devs_in_this:
                for dn in dev_names:
                    if dn in row_of and row_of[dn] != rank:
                        connected_ranks.add(row_of[dn])

        if not devlist:
            continue

        # Place this row with center-alignment and connectivity ordering
        # Sort by connection score (higher = more connected)
        for d in devlist:
            d["_conn_score"] = device_connections.get(d["name"], 0)
        devlist.sort(key=lambda d: -d["_conn_score"])

    # Calculate row widths and max width
    row_widths = {rank: sum(cell_width(d) for d in devlist) for rank, devlist in rows.items()}
    max_row_w = max(row_widths.values()) if row_widths else 0.0

    # Calculate row heights and cumulative Y positions
    row_heights = {
        rank: max((cell_height(d) for d in devlist), default=3.0) for rank, devlist in rows.items()
    }

    # --- ASSIGN KOORDINAT ---
    # Rows stacked from Y=0 upward, centered
    def place_row(row_list, y_base, total_w):
        offset_x = (max_row_w - total_w) / 2.0
        x_cursor = offset_x
        for dev in row_list:
            cw = cell_width(dev)
            dev["position"] = {"x_um": f"{x_cursor}u", "y_um": f"{y_base}u"}
            x_cursor += cw

    total_height = sum(row_heights[r] for r in sorted_ranks)
    y_cursor = total_height  # start from top
    for rank in sorted_ranks:
        y_cursor -= row_heights[rank]
        devlist = rows[rank]
        place_row(devlist, y_cursor, row_widths[rank])


def matrix_port_init(config):
    # gdsfactory is imported here, not at module level, so the parser itself
    # (and every agent tool built on it) loads without the layout stack.
    from gdsfactory import port

    port_matrix = {}
    arah_mata_angin = ["N", "S", "E", "W"]

    for comp in config.get('components', []):
        if comp['type'] == 'device':
            nama_device = comp['name']
            port_matrix[nama_device] = {}

            # Ambil terminal yang terhubung saja
            for terminal, net in comp.get('nodes', {}).items():
                if net != "-":  # Pastikan pin ini memang dipakai
                    port_matrix[nama_device][terminal] = {}

                    # Isi dengan nilai default 0.0 untuk semua arah
                    for arah in arah_mata_angin:
                        port_matrix[nama_device][terminal][arah] = {"param": port.Port, "layer": 0}

    return port_matrix


# ══════════════════════════════════════════════════════════════════════
#  Constraint extraction  →  DesignContext
#  (§11 parser responsibilities, §21 analog matching, §57 clusters)
#
#  This section *adds* to the parser above; the original ``config`` dict
#  and its row/position assignment are untouched so every existing caller
#  keeps working.
# ══════════════════════════════════════════════════════════════════════

_POWER_NAMES = {"vdd", "vpwr", "vcc", "vddio", "vdda", "avdd"}
_GROUND_NAMES = {"vss", "gnd", "vgnd", "vssio", "vssa", "agnd", "0"}


def _device_kind(model, name="", profile=None):
    """nmos | pmos | res | cap | bjt | other.

    The PDK profile's device catalogue is authoritative when one is given;
    the name heuristics below remain for netlists outside any catalogue.
    """
    if profile is not None:
        kind = profile.kind_of(model)
        if kind:
            return kind
    m = (model or "").lower()
    n = (name or "").upper()
    if m.startswith(("pnp", "npn")) or n.startswith(("XQ", "Q")):
        return "bjt"
    if "pfet" in m or "pmos" in m:
        return "pmos"
    if "nfet" in m or "nmos" in m:
        return "nmos"
    if n.startswith("XC") or "mimcap" in m or "cap" in m:
        return "cap"
    if n.startswith("XR") or "res" in m or m.startswith("rm") or "poly" in m:
        return "res"
    return "other"


def _num(val, default=None):
    """'4u' -> 4.0, '1e-6' -> 1e-6 (already um-normalised by caller)."""
    if val in (None, "-", ""):
        return default
    s = str(val).strip().lower()
    mult = 1.0
    for suf, f in (("u", 1.0), ("n", 1e-3), ("p", 1e-6), ("m", 1e3)):
        if s.endswith(suf):
            try:
                return float(s[:-1]) * f
            except ValueError:
                return default
    try:
        return float(s) * mult
    except ValueError:
        return default


def _validate_device(dev, comp):
    """Reject a device the layout stage cannot build, and say which one.

    A transistor with no W or no L used to pass straight through with
    ``width=None`` and only surface much later — as a crash inside gLayout, or
    worse as a default-sized device that nothing in the netlist asked for.
    A netlist is not validated by parsing without raising; the project rule is
    to check the SPICE *before* generating layout, and this is where enough is
    known to do it.

    Missing terminals are checked too: a MOSFET line short of its four nodes
    is a truncated or mis-wrapped line, not a device.
    """
    if not dev.is_mos:
        # An XM*/M* instance is a MOSFET by SPICE convention. Falling through
        # to kind "other" means the model was unrecognised or absent — most
        # often a truncated or mis-wrapped instance line — and "other" devices
        # are not checked below, so it would pass silently.
        name = (dev.name or "").upper()
        if name.startswith("XM") or (name.startswith("M") and not name.startswith("MIM")):
            raise ValueError(
                f"{dev.name} looks like a MOSFET instance but its model "
                f"{dev.model!r} is not a recognised transistor. Parsed nodes: "
                f"{comp.get('nodes')}. A MOSFET line is "
                f"'<name> <drain> <gate> <source> <body> <model> W=.. L=..'; "
                f"check for a truncated or wrapped line."
            )
        return
    missing = [t for t in ("drain", "gate", "source", "body") if not dev.terminals.get(t)]
    if missing:
        raise ValueError(
            f"{dev.name} ({dev.model}) is missing terminal(s) "
            f"{', '.join(missing)} — a MOSFET needs drain, gate, source and "
            f"body. Parsed nodes: {comp.get('nodes')}"
        )
    for label, value in (("W", dev.width), ("L", dev.length)):
        if value is None or value <= 0:
            raise ValueError(
                f"{dev.name} ({dev.model}) has no usable {label} "
                f"(parsed {label.lower()}={comp.get('parameters', {}).get(label.lower())!r}). "
                f"Every transistor needs a positive W and L before layout; "
                f"check for a wrapped line, an inline comment swallowing the "
                f"parameters, or an unexpanded .param."
            )


def _profile_ground_names(profile):
    """Ground names a non-GF180 profile declares beyond the generic set.

    Lower case, only the ones ``_GROUND_NAMES`` does not already cover. GF180
    returns nothing, so its net classification is exactly what it was
    (its ``AVSS`` stays an ordinary net).
    """
    if profile is None or getattr(profile, "family", "gf180") == "gf180":
        return frozenset()
    names = (getattr(profile, "conventions", None) or {}).get("ground_names", [])
    return frozenset(n.lower() for n in names) - _GROUND_NAMES


def _geom_key(d):
    return (d.kind, d.model.lower(), d.width, d.length, d.fingers, d.multipliers)


def _context_device(comp, profile):
    """One DesignContext device from a parsed component."""
    from mg.design_context import Device

    p = comp.get("parameters", {}) or {}
    kind = _device_kind(comp.get("model"), comp.get("name"), profile)
    nodes = comp.get("nodes") or {}
    spec = profile.device(comp.get("model")) if profile is not None else None
    if spec is not None and kind == "bjt":
        if len(nodes) != len(spec.terminals) or any(n in (None, "", "-") for n in nodes.values()):
            raise ValueError(
                f"{comp['name']} ({spec.model}) requires {len(spec.terminals)} "
                f"terminals in order {' '.join(spec.terminals)}; "
                f"received {len(nodes)}. Write every terminal explicitly"
                + (", including the separate substrate s." if "s" in spec.terminals else ".")
            )
        if spec.fixed_cell:
            issue = _bjt_multiplicity_error(p)
            if issue:
                raise ValueError(f"{comp['name']} ({spec.model}): {issue}")
    if spec is not None and kind == "bjt" and all(k.startswith("pin") for k in nodes):
        # An X-instance reports pin1..pinN; name them by the model's
        # terminal order (gf180 pnp: c b e) so ports and LVS line up.
        ordered = [nodes[f"pin{i + 1}"] for i in range(len(nodes))]
        nodes = dict(zip(spec.terminals, ordered))
    nf = int(_num(p.get("nf"), 1) or 1)
    m = int(_num(p.get("m"), 1) or 1)
    w_total = _num(p.get("w") or p.get("r_width") or p.get("c_width"))
    l_val = _num(p.get("l") or p.get("r_length") or p.get("c_length"))
    dev = Device(
        name=comp["name"],
        model=comp.get("model", ""),
        kind=kind,
        terminals={t: n for t, n in nodes.items() if n != "-"},
        width=w_total,
        length=l_val,
        fingers=max(1, nf),
        multipliers=max(1, m),
        params=dict(p),
    )
    # SPICE W is the width of ONE instance summed over its nf fingers; m
    # is the number of parallel copies (netgen totals W*m). The finger
    # width is therefore W/nf. placement_engine.drawn_geometry decides
    # how the m copies are drawn.
    if dev.is_mos and w_total:
        dev.finger_width = w_total / float(max(1, nf))
    else:
        dev.finger_width = w_total
    _validate_device(dev, comp)
    return dev


def _add_nets(ctx, profile):
    """Create the net of every device terminal and classify the supplies."""
    from mg.design_context import Net

    extra_ground = _profile_ground_names(profile)
    for dev in ctx.devices.values():
        for term, net_name in dev.terminals.items():
            net = ctx.nets.get(net_name)
            if net is None:
                low = net_name.lower()
                net = Net(
                    name=net_name,
                    is_power=low in _POWER_NAMES,
                    is_ground=low in _GROUND_NAMES or low in extra_ground,
                )
                ctx.add_net(net)
            net.terminals.append((dev.name, term))
    if extra_ground:
        # VNB is the sky130 p-substrate. Beside another ground net it would be
        # a second rail on the one substrate: Magic merges them and LVS then
        # reports a short between two pins the schematic keeps apart.
        named = {n.name for n in ctx.nets.values() if n.is_ground}
        used = {n for n in named if n.lower() in extra_ground}
        if used and named - used:
            raise ValueError(
                f"ground net {sorted(used)} and {sorted(named - used)} are both "
                f"present; on {getattr(profile, 'name', 'this PDK')} they are the same "
                f"p-substrate. Use one ground net for the whole netlist."
            )

    for net in ctx.nets.values():
        if net.is_power:
            ctx.power_nets.add(net.name)
            net.weight = 1.5
        elif net.is_ground:
            ctx.ground_nets.add(net.name)
            net.weight = 1.5


def _mark_deep_wells(ctx, profile):
    """Flag NMOS whose body is not ground: they need a deep n-well."""
    # GF180MCU has no separate DNW transistor model, so isolation cannot be
    # requested by model name. It is visible in the connectivity instead: an
    # NMOS whose bulk sits on something other than the global ground can only
    # be built with a deep n-well, and that is exactly the case where someone
    # is using the body effect on purpose.
    ground_like = {g.lower() for g in ctx.ground_nets} | {"0", "gnd", "vss"}
    for dev in ctx.devices.values():
        if dev.kind != "nmos":
            continue
        body = (dev.terminals.get("body") or "").lower()
        if body and body not in ground_like:
            from mg.pdk_rules import pdk_constant

            if not pdk_constant(profile, "deep_nwell_isolation"):
                # Not silently: a deep n-well would change the process options,
                # the area and the bulk bias the netlist was simulated with.
                raise ValueError(
                    f"{dev.name} ({dev.model}) has its body on {body!r}, not on "
                    f"ground. That needs an isolated NMOS in a deep n-well, which "
                    f"MG cannot build on {getattr(profile, 'name', 'this PDK')}. "
                    f"Tie the body to the ground net (the one ground name used by "
                    f"the whole netlist, e.g. VSS), or use a GF180 PDK."
                )
            dev.needs_dnwell = True
            ctx.deep_nwell_flags[dev.name] = True


def _find_differential_pairs(ctx, mos):
    from mg.design_context import MatchingGroup, SymmetryConstraint

    # differential pairs: same type + geometry, shared SOURCE, distinct gates
    by_source = {}
    for d in mos:
        by_source.setdefault(d.terminals.get("source"), []).append(d)
    pair_id = 0
    paired = set()
    for src, devs in by_source.items():
        if not src or src.lower() in _POWER_NAMES | _GROUND_NAMES:
            continue  # a shared rail is not a tail node
        for i in range(len(devs)):
            for j in range(i + 1, len(devs)):
                a, b = devs[i], devs[j]
                if a.name in paired or b.name in paired:
                    continue
                if _geom_key(a) != _geom_key(b):
                    continue
                if a.terminals.get("gate") == b.terminals.get("gate"):
                    continue
                if a.terminals.get("drain") == b.terminals.get("drain"):
                    continue
                pair_id += 1
                gname = f"diffpair_{pair_id}"
                ctx.matching_groups[gname] = MatchingGroup(
                    gname, "diff_pair", [a.name, b.name], symmetric=True
                )
                ctx.symmetry_constraints.append(SymmetryConstraint(gname, a.name, b.name, "vertical"))
                ctx.clusters[gname] = [a.name, b.name]
                ctx.differential_pairs.append((a.terminals.get("gate"), b.terminals.get("gate")))
                paired.update({a.name, b.name})
                # gate nets of a diff pair are the sensitive inputs
                for g in (a.terminals.get("gate"), b.terminals.get("gate")):
                    if g and not ctx.is_power_or_ground(g):
                        ctx.sensitive_nets.add(g)
                        ctx.nets[g].is_sensitive = True
                        ctx.nets[g].weight = max(ctx.nets[g].weight, 2.0)


def _find_current_mirrors(ctx, by_gate):
    from mg.design_context import MatchingGroup

    # current mirrors: shared gate net where one device is diode-connected
    mir_id = 0
    for gate, devs in by_gate.items():
        if not gate or len(devs) < 2:
            continue
        diode = [d for d in devs if d.terminals.get("drain") == gate]
        if not diode:
            continue
        same_kind = [d for d in devs if d.kind == diode[0].kind]
        if len(same_kind) < 2:
            continue
        mir_id += 1
        gname = f"mirror_{mir_id}"
        names = [d.name for d in same_kind]
        ctx.matching_groups[gname] = MatchingGroup(
            gname, "current_mirror", names, symmetric=len({_geom_key(d) for d in same_kind}) == 1
        )
        ctx.clusters[gname] = names
        ctx.critical_nets.add(gate)
        ctx.nets[gate].is_critical = True
        ctx.nets[gate].weight = max(ctx.nets[gate].weight, 2.0)


def _find_latches(ctx, mos):
    from mg.design_context import MatchingGroup, SymmetryConstraint

    # cross-coupled latch pairs: same geometry, gates swapped with drains.
    # A regenerative latch (e.g. the cross-coupled pair of a comparator) has
    # two devices whose gate net is the other device's drain net:
    #     XA dA gA sA b,  XB dB gB sB b   with  gA == dB and gB == dA.
    # They share no source and no gate, so neither the diff-pair nor the
    # current-mirror detector sees them — but they are the most matching-
    # critical devices in a latch, so leaving them ungrouped lets the placer
    # break the very symmetry the layout needs.
    grouped = {n for g in ctx.matching_groups.values() for n in g.devices}
    cc_id = 0
    for i in range(len(mos)):
        for j in range(i + 1, len(mos)):
            a, b = mos[i], mos[j]
            if a.name in grouped or b.name in grouped:
                continue
            if a.kind != b.kind or _geom_key(a) != _geom_key(b):
                continue
            ga = a.terminals.get("gate")
            da = a.terminals.get("drain")
            gb = b.terminals.get("gate")
            db = b.terminals.get("drain")
            if not (ga and gb and da and db):
                continue
            if ga == db and gb == da:
                cc_id += 1
                gname = f"latch_{cc_id}"
                ctx.matching_groups[gname] = MatchingGroup(gname, "generic", [a.name, b.name], True)
                ctx.symmetry_constraints.append(SymmetryConstraint(gname, a.name, b.name, "vertical"))
                ctx.clusters[gname] = [a.name, b.name]
                grouped.update({a.name, b.name})
                # the output nets of a latch are sensitive
                for n in (da, db):
                    if n and not ctx.is_power_or_ground(n):
                        ctx.sensitive_nets.add(n)
                        ctx.nets[n].is_sensitive = True
                        ctx.nets[n].weight = max(ctx.nets[n].weight, 2.0)


def _find_matched_sets(ctx, by_gate):
    from mg.design_context import MatchingGroup

    # generic matched sets: identical devices sharing a gate, not yet grouped
    grouped = {n for g in ctx.matching_groups.values() for n in g.devices}
    gen_id = 0
    for gate, devs in by_gate.items():
        cand = [d for d in devs if d.name not in grouped]
        if len(cand) < 2:
            continue
        buckets = {}
        for d in cand:
            buckets.setdefault(_geom_key(d), []).append(d)
        for key, group in buckets.items():
            if len(group) < 2:
                continue
            gen_id += 1
            gname = f"matched_{gen_id}"
            names = [d.name for d in group]
            ctx.matching_groups[gname] = MatchingGroup(gname, "generic", names, True)
            ctx.clusters[gname] = names
            grouped.update(names)


def build_design_context(config, pdk=None, name=None, profile=None):
    """Turn a parsed netlist ``config`` into a DesignContext (§11).

    Extracts, in addition to the plain device/net lists:
      * power / ground nets
      * differential pairs   (same type, shared source, matched geometry)
      * current mirrors      (shared gate, one device diode-connected)
      * generic matched sets (identical model + geometry on a shared gate)
      * critical / sensitive nets
      * placement clusters

    Nothing here invents geometry; it only reads what the netlist states.
    """
    from mg.design_context import DesignContext

    subckt = next((c for c in config.get("components", []) if c.get("type") == "subcircuit"), None)
    ctx = DesignContext(name=name or (subckt or {}).get("subcir", "top"))
    ctx.pdk = pdk
    if profile is None:
        try:
            from mg import pdk_profile

            profile = pdk_profile.resolve(config.get("metadata", {}).get("pdk"))
        except Exception:
            profile = None
    ctx.profile = profile
    if pdk is not None:
        from mg.pdk_rules import get_rules

        ctx.rules = get_rules(pdk)
    if subckt:
        ctx.top_ports = list(subckt.get("port", []))

    for comp in config.get("components", []):
        if comp.get("type") != "device":
            continue
        ctx.add_device(_context_device(comp, profile))

    _add_nets(ctx, profile)
    _mark_deep_wells(ctx, profile)

    mos = [d for d in ctx.devices.values() if d.is_mos]
    by_gate = {}
    for d in mos:
        by_gate.setdefault(d.terminals.get("gate"), []).append(d)
    _find_differential_pairs(ctx, mos)
    _find_current_mirrors(ctx, by_gate)
    _find_latches(ctx, mos)
    _find_matched_sets(ctx, by_gate)

    # critical nets: every internal (non-rail) net with fan-out >= 3
    for net in ctx.nets.values():
        if ctx.is_power_or_ground(net.name):
            continue
        if net.degree >= 3:
            ctx.critical_nets.add(net.name)
            net.is_critical = True

    return ctx


_DUMMY_PREFIX = "XDUMMY_"
_DUMMY_HEADER = "* MG layout dummy gates: D=G=S=B on the bulk net, no current"
_PASSIVE_DUMMY_HEADER = "* MG passive dummies: all terminals on substrate supply"


def _fmt_dummy_value(v: float, unit: str) -> str:
    return f"{float(v):g}{unit}"


def add_layout_dummies(text: str, dummies: list, source_devices: dict = None) -> str:
    """List the layout's dummy devices in a schematic netlist.

    Removes any earlier ``XDUMMY_*`` lines (with their ``+`` continuations),
    then inserts one fully shorted device per record before the ``.ends`` of the
    first ``.subckt`` (or at the end when there is none).  The W/L unit style
    (``2u`` or unitless) follows the parent device's instance line.
    ``source_devices`` is accepted for callers that already know the parents.
    """
    if not dummies:
        return text
    lines = text.splitlines()
    kept, skipping = [], False
    for ln in lines:
        st = ln.strip()
        if skipping and st.startswith("+"):
            continue
        skipping = False
        if st.upper().startswith(_DUMMY_PREFIX):
            skipping = True
            continue
        if st in (_DUMMY_HEADER, _PASSIVE_DUMMY_HEADER):
            continue
        kept.append(ln)
    lines = kept

    first_tok = {}
    for ln in lines:
        t = ln.split()
        if t and not ln.lstrip().startswith(("*", "+", ".")):
            first_tok.setdefault(t[0], ln)

    def unit_for(parent: str) -> str:
        import re

        ln = first_tok.get(parent)
        if ln is None:
            return "u"
        m = re.search(r"\b[wWlL]\s*=\s*([-+0-9.eE]+)([a-zA-Z]*)", ln)
        if m is None:
            return "u"
        return "u" if m.group(2).lower().startswith("u") else ""

    out = []
    if any(d.get("kind") not in ("res", "cap") for d in dummies):
        out.append(_DUMMY_HEADER)
    if any(d.get("kind") in ("res", "cap") for d in dummies):
        out.append(_PASSIVE_DUMMY_HEADER)
    for d in dummies:
        u = unit_for(d.get("for", ""))
        n = d["net"]
        if d.get("kind") in ("res", "cap"):
            count = 3 if d["kind"] == "res" else 2
            tokens = first_tok[d["for"]].split()
            if tokens[count + 1].lower() != d["model"].lower():
                raise ValueError("Inconsistent passive dummy model")
            out.append(" ".join([d["name"], *([n] * count), *tokens[count + 1 :]]))
            continue
        fingers = "ng" if d["model"].lower().startswith("sg13_") else "nf"
        out.append(
            f"{d['name']} {n} {n} {n} {n} {d['model']} "
            f"L={_fmt_dummy_value(d['l'], u)} W={_fmt_dummy_value(d['w'], u)} {fingers}=1"
        )
    idx = None
    for i, ln in enumerate(lines):
        if ln.strip().lower().startswith(".subckt"):
            for j in range(i + 1, len(lines)):
                if lines[j].strip().lower().startswith(".ends"):
                    idx = j
                    break
            break
    if idx is None:
        lines.extend(out)
    else:
        lines[idx:idx] = out
    return "\n".join(lines) + ("\n" if text.endswith("\n") or idx is None else "")
