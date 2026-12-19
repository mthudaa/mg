#!/usr/bin/env bash
# Complete runtime profiles. install.sh owns the version pins and legacy stages.
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd -P)
cd "$root"
profile=$1
shift
home=${MG_HOME:-"$HOME/.mg"}
venv=${MG_VENV:-"$root/.venv"}
tools=${MG_TOOLS_ROOT:-"$HOME/.local/mg-tools"}
launcher="$home/docker/bin/mg"
marker='# MG Docker launcher'
open_pdks=2fdf40d5736413bb321c31418462aefc17b919b8
mode=install
yes=()
die() { echo "MG: $*" >&2; exit 1; }
for flag in "$@"; do
    case "$flag" in
        --check|--uninstall)
            [[ $mode == install ]] || die 'Choose one mode'
            mode=${flag#--} ;;
        --yes) yes=(--yes) ;;
        -h|--help)
            echo 'Usage: ./install.sh docker [--check|--uninstall]   (recommended)'
            echo '       ./install.sh native [--check|--yes]'
            echo 'gLayout by the OpenFASOC Team. Four PDKs, physical tools, EM and LibreLane.'
            echo 'Both full profiles require a local Docker Engine. --yes allows native OS packages.'
            exit 0 ;;
        *) die "Unknown option $flag" ;;
    esac
done
[[ $home == /* && $home != / ]] || die 'Use an absolute MG_HOME'
echo "MG $profile | gLayout by the OpenFASOC Team | https://pypi.org/project/glayout/"
if [[ $profile == docker ]]; then
    [[ ! -L $launcher && ( ! -e $launcher || -f $launcher ) ]] || die "Unsafe launcher $launcher"
    if [[ -e $launcher ]]; then
        grep -Fxq "$marker" "$launcher" || die "Refusing to replace $launcher"
    fi
    if [[ $mode == uninstall ]]; then
        [[ ! -f $launcher ]] || unlink "$launcher"
        echo 'Docker launcher removed. PDKs, images and projects retained.'
        exit 0
    fi
elif [[ $mode == uninstall ]]; then
    die 'Use ./install.sh --uninstall to remove native shell integrations'
fi

source scripts/container/local-engine.sh
check_local_engine || die 'Start a local Docker Engine before running the full installer'
osic=$(awk '/^FROM /{print $2;exit}' scripts/container/Dockerfile)
ensure_image() {
    docker image inspect "$1" >/dev/null 2>&1 && return
    [[ $mode == install ]] || die "Missing image $1"
    docker pull "$1"
}
# Both full profiles use an immutable LibreLane image with a Magic build
# new enough for all four tech files. The public base alone is too old.
run=(docker run --rm --network none --pull=never --security-opt=no-new-privileges --entrypoint bash)
lane_recipe=scripts/container/LibreLane.Dockerfile
lane_key=$( { printf '%s' "$LIBRELANE_IMAGE"; cat "$lane_recipe"; } | sha256sum)
lane_tag="mg-local:librelane-${lane_key:0:16}"
if [[ $mode == install ]]; then
    [[ $(docker context show) == default ]] || die 'Select the local default Docker context for the build'
    [[ $(docker buildx inspect default | awk '$1 == "Driver:" {print $2}') == docker ]] || die 'Use the local Docker buildx driver'
    ensure_image "$LIBRELANE_IMAGE"
    docker buildx build --builder default --load --provenance=false --tag "$lane_tag" \
        --build-arg "LANE=$LIBRELANE_IMAGE" - < "$lane_recipe"
fi
digital=$(docker image inspect --format '{{.Id}}' "$lane_tag") || die "Run ./install.sh $profile first"
"${run[@]}" "$digital" -ec '
    for tool in librelane yosys openroad iverilog vvp; do command -v "$tool"; done
    test "$(magic --version)" = 8.3.709'
echo '  PASS  LibreLane digital toolchain + Magic 8.3.709'

# The older PDKs bundled with IIC omit the metal heights needed for EM.
# Use an exact local Ciel release when present, otherwise provision it
# with a public dependency download in an isolated, empty directory.
install_open_pdks() {
    local dest=$1 image=$2 family variant cached
    local missing=()
    for family in gf180mcu sky130; do
        if [[ $family == gf180mcu ]]; then variant=gf180mcuD; else variant=sky130A; fi
        cached="${PDK_ROOT:-$HOME/.volare}/ciel/$family/versions/$open_pdks/$variant"
        if [[ -f "$cached/SOURCES" ]] && grep -Fxq "open_pdks $open_pdks" "$cached/SOURCES" &&
            [[ -s "$cached/libs.tech/magic/$variant-extract.tech" ]]; then
            cp -a "$cached" "$dest/$variant"
        else
            missing+=("$family")
        fi
    done
    if (( ${#missing[@]} )); then
        docker run --rm --pull=never --security-opt label=disable --user "$(id -u):$(id -g)" \
            --mount "type=bind,src=$dest,dst=/output" -e HOME=/tmp --entrypoint bash "$image" -ec '
            python3 -m venv /tmp/ciel
            /tmp/ciel/bin/pip install -q ciel==3.3.0
            pin=$1
            shift
            for family in "$@"; do
                /tmp/ciel/bin/python -m ciel enable --pdk-family "$family" --pdk-root /output "$pin"
            done' mg "$open_pdks" "${missing[@]}"
    fi
}

install_docker() {
    # No workspace, user designs, or Git metadata are sent to the builder.
    local id pdks pending wrapper
    mkdir -p "$home/docker/bin"
    # Buildx --iidfile can contain a config digest that the local engine
    # cannot resolve. Load by tag, then pin the launcher's ID via the engine.
    local inputs=(scripts/container/{Dockerfile,requirements-pcells.txt} requirements-lock.txt
                  scripts/{install_ihp,build_ihp_magic}.py)
    local runtime_key runtime_tag
    runtime_key=$(sha256sum "${inputs[@]}" | sha256sum)
    runtime_tag="mg-local:runtime-${runtime_key:0:16}"
    tar -cf - "${inputs[@]}" |
        docker buildx build --builder default --load --provenance=false --tag "$runtime_tag" \
            -f scripts/container/Dockerfile -
    id=$(docker image inspect --format '{{.Id}}' "$runtime_tag") ||
        die "Docker could not resolve the local image ID for $runtime_tag"
    [[ $id =~ ^sha256:[0-9a-f]{64}$ ]] || die "Invalid Docker image ID for $runtime_tag"
    pdks="$home/docker/pdks-$open_pdks-${id:7:16}"
    # Sibling LibreLane containers need paths visible to the host daemon.
    if [[ ! -d $pdks ]]; then
        pending=$(mktemp -d "$home/docker/pdk.XXXXXXXX")
        install_open_pdks "$pending" "$id"
        "${run[@]}" --user "$(id -u):$(id -g)" --security-opt label=disable \
            --mount "type=bind,src=$pending,dst=/output" "$id" -ec \
            'cp -a "$MG_VENV/share/mg/ihp/." /output/'
        mv -T "$pending" "$pdks"
    fi
    wrapper=$(mktemp "$home/docker/bin/mg.XXXXXXXX")
    {
        echo '#!/usr/bin/env bash'
        echo "$marker"
        printf 'export MG_DOCKER_ID=%q MG_DOCKER_PDK=%q MG_DIGITAL_ID=%q\n' "$id" "$pdks" "$digital"
        printf 'exec %q "$@"\n' "$root/scripts/container/mg-docker"
    } >"$wrapper"
    chmod 755 "$wrapper"
    "$wrapper" --check-runtime
    mv -T "$wrapper" "$launcher"
}

install_native() {
    local stage src tcl=() dir="$venv/share/mg"
    if (( ${#yes[@]} )); then
        ./install.sh --deps --yes
    fi
    export MG_PDK_VERSION=${MG_PDK_VERSION:-$open_pdks}
    export MG_SKY130_VERSION=${MG_SKY130_VERSION:-$open_pdks}
    for stage in python pdk sky130 eda shell librelane; do
        MG_FULL_INSTALL=1 ./install.sh --stage "$stage" "${yes[@]}"
    done
    source "$home/activate.sh"
    "$venv/bin/python" scripts/install_klayout_pcells.py
    mkdir -p "$dir"
    if [[ ! -e "$dir/ihp" ]]; then
        if command -v openvaf-r >/dev/null || command -v openvaf >/dev/null; then
            "$venv/bin/python" scripts/install_ihp.py
        else
            # Compile only public PDK models in the pinned OpenVAF environment.
            docker run --pull=never --rm --security-opt label=disable --user "$(id -u):$(id -g)" \
                --mount "type=bind,src=$dir,dst=/models" \
                --mount "type=bind,src=$root/scripts/install_ihp.py,dst=/install.py,readonly" \
                --entrypoint bash "$osic" -lc 'python3 /install.py --dest /models/ihp'
        fi
    fi
    if [[ ! -d $dir/ihp-magic || ! -d $dir/sky130-pnp-magic ]]; then
        src="${MG_MAGIC_SOURCE:-$tools/src/magic-8.3.709}"
        if [[ ! -d $src ]]; then
            git clone --depth 1 --branch 8.3.709 https://github.com/RTimothyEdwards/magic.git "$src"
        fi
        [[ ! -f "$tools/tcl86/lib/tclConfig.sh" ]] || tcl=(--tcl-lib "$tools/tcl86/lib")
        [[ -d $dir/ihp-magic ]] || "$venv/bin/python" scripts/build_ihp_magic.py "$src" "${tcl[@]}"
        [[ -d $dir/sky130-pnp-magic ]] || "$venv/bin/python" scripts/build_ihp_magic.py "$src" --sky130-pnp "${tcl[@]}"
    fi
    printf 'export MG_OPENEMS_IMAGE=%q MG_LIBRELANE_IMAGE_ID=%q\n' "$osic" "$digital" > "$home/full.sh"
}

if [[ $profile == docker ]]; then
    if [[ $mode == install ]]; then
        install_docker
    else
        [[ -x $launcher ]] || die 'Run ./install.sh docker first'
        grep -Fq "MG_DIGITAL_ID=$digital" "$launcher" || die 'Refresh the Docker installation'
        "$launcher" --check-runtime
    fi
    printf 'Use this shell command to select Docker\nexport PATH=%q:"$PATH"\n' "$home/docker/bin"
else
    ensure_image "$osic"
    "${run[@]}" "$osic" -lc 'python3 -c "from openEMS import openEMS; from CSXCAD import ContinuousStructure" && command -v openvaf-r'
    if [[ $mode == install ]]; then install_native; fi
    [[ -f "$home/activate.sh" ]] || die 'Native activation missing'
    source "$home/activate.sh"
    [[ ${MG_LIBRELANE_IMAGE_ID:-} == "$digital" && ${MG_OPENEMS_IMAGE:-} == "$osic" ]] || die 'Refresh the native installation'
    "$venv/bin/python" scripts/check_install.py
    [[ -x "$home/bin/mg" && -f "$home/full.sh" ]] || die 'Run ./install.sh native first'
    printf 'Select native MG with\nsource %q\n' "$home/activate.sh"
fi
echo 'PASS  Complete MG runtime dependencies'
