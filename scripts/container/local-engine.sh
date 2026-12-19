# Shared by the full installer and the Docker launcher.
check_local_engine() {
    local endpoint
    endpoint=$(docker context inspect --format '{{.Endpoints.docker.Host}}') || return 1
    if [[ $endpoint != unix:///* || -n ${DOCKER_HOST:-} && "$DOCKER_HOST" != "$endpoint" ]]; then
        echo 'MG requires a local Docker Engine on a Unix socket.' >&2
        return 1
    fi
    engine_socket=${endpoint#unix://}
    [[ -S "$engine_socket" ]] || { echo 'Docker socket unavailable' >&2; return 1; }
    docker info --format '{{.ServerVersion}}' >/dev/null
}
