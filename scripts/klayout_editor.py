"""Configure the current MG editor view without changing global settings."""

import pya


def show_instances(view):
    # At 0..1 a flat layout shows only the name and boundary of a newly
    # inserted child. Keep deeper views and the user's saved settings intact.
    if 0 <= view.max_hier_levels < 2:
        view.max_hier_levels = 2


def configure_choices(declaration):
    """Handle both omitted choices and explicit blanks from KLayout's editor."""
    defaults = {}
    for param in declaration.get_parameters():
        if param.name not in ("volt", "bulk", "gate_con_pos") or not param.choice_values():
            continue
        if param.default is None:
            # The PFET generator requires the literal string "None" for bulk.
            param.default = param.choice_values()[0]
        defaults[param.name] = param.default

    coerce = declaration.coerce_parameters_impl

    def coerce_choices():
        # A saved parameter vector can override the declaration defaults.
        # Fill only empty selections, before the PDK's sizing rules run.
        for name, default in defaults.items():
            if getattr(declaration, name) in (None, "", [], 0):
                setattr(declaration, name, default)
        coerce()

    declaration.coerce_parameters_impl = coerce_choices


def configure_mos():
    library = pya.Library.library_by_name("gf180mcu")
    if library is None:
        raise RuntimeError("GF180 PCells unavailable. Run the MG installer for this profile.")
    layout = library.layout()
    for kind in ("nfet", "pfet"):
        configure_choices(layout.pcell_declaration(kind))
    # -rr runs after the input file was read. Regenerate any empty MOS
    # variants already cached by KLayout, without saving the document.
    if any(
        cell.is_pcell_variant() and cell.is_empty() and cell.basic_name() in ("nfet", "pfet")
        for cell in layout.each_cell()
    ):
        library.refresh()


def check_mos(view):
    if view.max_hier_levels < 2:
        raise RuntimeError("KLayout hides child cell geometry")
    if not view.active_cellview().layout().is_editable():
        raise RuntimeError("KLayout is not in edit mode")
    # Keep probes out of the document, even when invoked from an editor.
    layout = pya.Layout(True)
    top = layout.create_cell("PCELL_TEST")
    for kind, implant in (("nfet", 32), ("pfet", 31)):
        cases = [{}, dict(bulk=None, volt=None, gate_con_pos=None), dict(bulk="")]
        cases.extend(
            dict(bulk=bulk, nf=2, w_gate=2.0, l_gate=0.6) for bulk in ("None", "Bulk Tie", "Guard Ring")
        )
        for params in cases:
            cell = layout.create_cell(kind, "gf180mcu", params)
            # KLayout can leave an error marker in place of a failed PCell.
            # Require active, poly, implant, contact, metal and the PMOS well.
            required = [22, 30, implant, 33, 34]
            if kind == "pfet":
                required.append(21)
            if not cell or any(cell.shapes(layout.layer(layer, 0)).is_empty() for layer in required):
                raise RuntimeError(f"Missing GF180 geometry for {kind} with {params!r}")
            top.insert(pya.CellInstArray(cell.cell_index(), pya.Trans(top.bbox().right + 6000, 0)))
    print("MG_GF180_PCELLS_OK", flush=True)


view = pya.Application.instance().main_window().current_view()
if view is not None:
    show_instances(view)
    if view.active_cellview().technology == "gf180mcu":
        configure_mos()
        if globals().get("mg_check_pcells") == "1":
            check_mos(view)
