#!/bin/bash

# Script to install pyenv dependencies
# Usage: scripts/container/install_pyenv_deps.sh

# Load env variables
_MG_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
export DESIGNS="${DESIGNS:-${_MG_ROOT}/projects/chipathon2026/designs}"
ENVFILE="${_MG_ROOT}/.env"

if [ -f "${ENVFILE}" ]; then
	source "${ENVFILE}"
fi

if [ -z ${CONTAINER_NAME+z} ]; then
	CONTAINER_NAME="iic-osic-tools_chipathon_xvnc_uid_"$(id -u)
fi

function docker_exec() {
    docker exec -it  --user root ${CONTAINER_NAME} "$@"
}

docker_exec sudo apt update
docker_exec sudo apt install -y libssl-dev libreadline-dev libbz2-dev libsqlite3-dev
