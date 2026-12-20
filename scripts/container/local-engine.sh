# Shared by the installer and launcher. Keep compatibility with macOS Bash 3.2.
check_local_engine() {
    local endpoint server_os
    command -v docker >/dev/null || {
        echo 'Install Docker Engine or Docker Desktop with Linux containers and Buildx.' >&2
        return 1
    }
    endpoint=$(docker context inspect --format '{{.Endpoints.docker.Host}}') || return 1
    if [[ $endpoint != unix:///* || -n ${DOCKER_HOST:-} && "$DOCKER_HOST" != "$endpoint" ]]; then
        echo 'MG requires a local Docker Engine on a Unix socket.' >&2
        return 1
    fi
    engine_socket=${endpoint#unix://}
    [[ -S "$engine_socket" ]] || {
        echo 'Docker socket unavailable. Start Docker and enable WSL integration on Windows.' >&2
        return 1
    }
    engine_context=$(docker context show) || return 1
    case "$engine_context" in
        default|desktop-linux) ;;
        *) echo 'Select the default or desktop-linux local Docker context.' >&2; return 1 ;;
    esac
    server_os=$(docker info --format '{{.OSType}}') || return 1
    [[ $server_os == linux ]] || { echo 'Switch Docker to Linux containers.' >&2; return 1; }
    # Both pinned EDA images and the KLayout package target Linux x86-64.
    export DOCKER_DEFAULT_PLATFORM=linux/amd64
    host_os=$(uname -s)
    case "$host_os" in
        Darwin) desktop_engine=1 ;;
        Linux)
            desktop_engine=0
            if [[ $engine_context == desktop-linux || -n ${WSL_DISTRO_NAME:-} ]]; then
                desktop_engine=1
            fi ;;
        *) echo 'On Windows use install.ps1 or run install.sh inside WSL2.' >&2; return 1 ;;
    esac
    docker_client=$(command -v docker)
    needs_linux_client=0
    if [[ $desktop_engine == 1 || $(uname -m) != x86_64 ]]; then
        needs_linux_client=1
        docker_client="$1/docker-28.5.2-amd64"
    fi
}

mg_sha256() {
    if command -v sha256sum >/dev/null; then
        sha256sum "$@"
    else
        shasum -a 256 "$@"
    fi
}

# BSD realpath lacks GNU -m. Resolve paths before creating directories.
mg_output_path() {
    if [[ $host_os == Darwin ]]; then
        python3 -I -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1"
    else
        realpath -m -- "$1"
    fi
}

# Never move into an existing directory. The caller checks for collisions.
mg_publish_directory() {
    if [[ $host_os == Darwin ]]; then
        python3 -I - "$1" "$2" <<'PY'
import os
import sys

source, target = sys.argv[1:]
if not os.path.lexists(target):
    os.rename(source, target)
PY
    else
        mv -nT -- "$1" "$2" || [[ -e "$2" ]]
    fi
}
