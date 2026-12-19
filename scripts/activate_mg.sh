# MG environment activation — source this, do not execute it.
#
#   source scripts/activate_mg.sh
#
# Activates in one step:
#   * the Python virtual environment
#   * PDK_ROOT / PDK / PDKPATH / STD_CELL_LIBRARY
#   * PATH entries for the MG-local EDA tools
#
# Every path is derived from the location of this file or from $HOME, so the
# script works in any checkout, for any user, without editing.
#
# Existing settings win: if you already export PDK_ROOT or MG_TOOLS_ROOT,
# they are respected rather than overwritten.

# --- locate the repository without assuming the caller's cwd ----------
if [ -n "${BASH_SOURCE:-}" ]; then
    _mg_src="${BASH_SOURCE[0]}"
elif [ -n "${ZSH_VERSION:-}" ]; then
    _mg_src="${(%):-%N}"
else
    _mg_src="$0"
fi
_mg_dir="$(cd -- "$(dirname -- "${_mg_src}")" && pwd)"
MG_ROOT="$(cd -- "${_mg_dir}/.." && pwd)"
export MG_ROOT

# --- prefer the installed activation ----------------------------------
# install_shell.sh generates ~/.mg/activate.sh from what it actually found
# on this machine, including pinned MG_MAGIC / MG_NETGEN / MG_KLAYOUT
# paths. This file predates it and sets a strict subset, so if the generated
# one exists it wins — two activation scripts that drift apart is how you end
# up with DRC sign-off silently unavailable in one shell but not another.
if [ -f "${MG_HOME:-$HOME/.mg}/activate.sh" ] && [ -z "${MG_ACTIVATE_LEGACY:-}" ]; then
    # shellcheck disable=SC1091
    . "${MG_HOME:-$HOME/.mg}/activate.sh"
    [ -f "${MG_VENV:-$MG_ROOT/.venv}/bin/activate" ] && [ -z "${VIRTUAL_ENV:-}" ] \
        && . "${MG_VENV:-$MG_ROOT/.venv}/bin/activate"
    printf 'mg: %s (via ~/.mg/activate.sh)\n' "${MG_ROOT}"
    unset _mg_src _mg_dir
    return 0 2>/dev/null || true
fi

# --- Python virtual environment ---------------------------------------
_mg_venv="${MG_VENV:-${MG_ROOT}/.venv}"
if [ -x "${_mg_venv}/bin/activate" ] || [ -f "${_mg_venv}/bin/activate" ]; then
    # shellcheck disable=SC1091
    . "${_mg_venv}/bin/activate"
else
    printf 'mg: no virtual environment at %s\n' "${_mg_venv}" >&2
    printf 'mg: run ./install.sh --stage python first\n' >&2
fi

# --- PDK ---------------------------------------------------------------
# These must be exported before anything imports glayout, which reads them at
# import time and calls Path() on the result.
export PDK_ROOT="${PDK_ROOT:-${HOME}/.volare}"
export PDK="${PDK:-gf180mcuD}"
export PDKPATH="${PDKPATH:-${PDK_ROOT}/${PDK}}"
export STD_CELL_LIBRARY="${STD_CELL_LIBRARY:-gf180mcu_fd_sc_mcu7t5v0}"

# --- MG-local EDA tools ----------------------------------------------
export MG_TOOLS_ROOT="${MG_TOOLS_ROOT:-${HOME}/.local/mg-tools}"
if [ -d "${MG_TOOLS_ROOT}" ]; then
    for _mg_tool in "${MG_TOOLS_ROOT}"/magic-* "${MG_TOOLS_ROOT}"/netgen-*; do
        [ -d "${_mg_tool}/bin" ] || continue
        case ":${PATH}:" in
            *":${_mg_tool}/bin:"*) ;;
            *) PATH="${_mg_tool}/bin:${PATH}" ;;
        esac
        case "$(basename "${_mg_tool}")" in
            magic-*)  export MG_MAGIC_ROOT="${_mg_tool}" ;;
            netgen-*) export MG_NETGEN_ROOT="${_mg_tool}" ;;
        esac
    done
    export PATH
    unset _mg_tool
fi

printf 'mg: %s\n' "${MG_ROOT}"
printf 'mg: PDK %s at %s\n' "${PDK}" "${PDKPATH}"
if [ -n "${MG_MAGIC_ROOT:-}" ] || [ -n "${MG_NETGEN_ROOT:-}" ]; then
    printf 'mg: local EDA tools from %s\n' "${MG_TOOLS_ROOT}"
fi
printf 'mg: run ./install.sh --check to verify\n'

unset _mg_src _mg_dir _mg_venv
