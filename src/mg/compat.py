"""Read legacy MG project inputs without rewriting archived files or hashes."""

import os


def schema_id(value):
    """Map only the old namespace. Callers still enforce type and version."""
    if isinstance(value, str) and value.startswith("mbg."):
        return "mg." + value[4:]
    return value


def ihp_revision(directory):
    current = directory / "MG_IHP_REVISION"
    return current if current.exists() else directory / "MBG_IHP_REVISION"


def inherit_environment():
    """Accept existing shell pins. An explicit MG_* setting always wins."""
    names = (
        "ROOT HOME VENV PYTHON OUT CACHE TOOLS_ROOT TOOL_TIMEOUT QUIET_TOOLS "
        "KLAYOUT KLAYOUT_ROOT KLAYOUT_THREADS KLAYOUT_TIMEOUT KLAYOUT_DECK KLAYOUT_DECKS "
        "MAGIC MAGIC_ROOT MAGIC_RCFILE NETGEN NETGEN_ROOT NGSPICE NGSPICE_THREADS "
        "NGSPICE_TIMEOUT MCP_WAIT_S OPENEMS_PYTHON OPENEMS_IMAGE HEAVY_LOCK "
        "IHP_HBT_MAGIC LIBRELANE_IMAGE_ID LIBRELANE_TRANSPORT LIBRELANE_VENV "
        "AMS_PDK_VOLUME CONTAINER_TRANSPORT EXPERIMENT_INPUT_DIR EXPERIMENT_OUTPUT_DIR "
        "EXPERIMENT_RUN_ID SCRIPTS_DIR"
    )
    for name in names.split():
        previous = os.environ.get("MBG_" + name)
        if previous is not None:
            os.environ.setdefault("MG_" + name, previous)
