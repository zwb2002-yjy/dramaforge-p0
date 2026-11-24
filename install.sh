#!/bin/sh
set -eu

invocation_dir=$(pwd)
root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$root"

offline=false
upgrade_config=${DRAMAFORGE_UPGRADE_CONFIG:-}
open_normal=false
while [ "$#" -gt 0 ]; do
    case "$1" in
        --offline) offline=true ;;
        --upgrade-config) shift; upgrade_config=${1:?Missing upgrade configuration path} ;;
        --open-normal) open_normal=true ;;
        *) echo "Unknown installer option: $1" >&2; exit 2 ;;
    esac
    shift
done
command -v docker >/dev/null 2>&1 || { echo "Docker with Compose v2 is required." >&2; exit 2; }
docker compose version >/dev/null
[ -f BUNDLE_SHA256SUMS ] || { echo "Missing release bundle checksums." >&2; exit 2; }
LC_ALL=C awk '
    length($1)!=64 || $1 ~ /[^0-9a-f]/ || NF!=2 || $2 !~ /^\.\/[A-Za-z0-9_.\/-]+$/ ||
    $2 ~ /\/\.\.(\/|$)/ || seen[$2]++ {exit 1}
' BUNDLE_SHA256SUMS || { echo "Invalid release bundle checksum entries." >&2; exit 2; }
required='release.env release-manifest.json .env.example docker-compose.yml scripts/maintenance_cold_backup.py scripts/upgrade_release.py scripts/p0_backup_restore.py scripts/evidence_context.py infra/litellm/config.yaml infra/litellm/proxy_policy.py infra/litellm/transport_policy.py infra/litellm/bootstrap_keys.py'
if [ "$offline" = true ]; then required="$required images.tar.gz docker-compose.offline.yml"; fi
for file in $required; do
    awk -v member="./$file" '$2==member {found=1} END {exit !found}' BUNDLE_SHA256SUMS ||
        { echo "Missing release checksum: $file" >&2; exit 2; }
done
if command -v sha256sum >/dev/null 2>&1; then
    sha256sum -c --status BUNDLE_SHA256SUMS
else
    shasum -a 256 -c --status BUNDLE_SHA256SUMS
fi || { echo "Release bundle checksum mismatch." >&2; exit 2; }
[ -f release.env ] || { echo "release.env is missing. Use a complete DramaForge release bundle." >&2; exit 2; }

release_value() {
    sed -n "s/^$1=//p" release.env | tail -n 1
}
version=$(release_value DRAMAFORGE_VERSION)
source_commit=$(release_value DRAMAFORGE_SOURCE_COMMIT)
backend_image=$(release_value DRAMAFORGE_BACKEND_IMAGE)
frontend_image=$(release_value DRAMAFORGE_FRONTEND_IMAGE)
[ -n "$version" ] && [ -n "$backend_image" ] && [ -n "$frontend_image" ] || {
    echo "release.env is incomplete." >&2; exit 2;
}
case "$source_commit" in
    *[!0-9a-f]*|'') echo "release.env has an invalid source commit." >&2; exit 2 ;;
esac
[ "${#source_commit}" -eq 40 ] || { echo "release.env has an invalid source commit." >&2; exit 2; }


changed=false
preconfigured=false
file_project=
pending=false
if [ -f .dramaforge-upgrade.json ]; then
    phase=$(python3 -c 'import json; print(json.load(open(".dramaforge-upgrade.json"))["phase"])')
    [ "$phase" = normal ] || pending=true
fi
if [ -f .env ]; then
    for name in DRAMAFORGE_VERSION DRAMAFORGE_SOURCE_COMMIT DRAMAFORGE_BACKEND_IMAGE DRAMAFORGE_FRONTEND_IMAGE; do
        installed=$(sed -n "s/^$name=//p" .env | tail -n 1)
        [ "$installed" = "$(release_value "$name")" ] || changed=true
    done
    mode=$(sed -n 's/^RUNTIME_ADMISSION_MODE=//p' .env | tail -n 1)
    [ "${mode:-normal}" = normal ] || pending=true
    file_project=$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' .env | tail -n 1)
    if [ -z "$(sed -n 's/^DRAMAFORGE_SOURCE_COMMIT=//p' .env | tail -n 1)" ]; then
        preconfigured=true
        changed=false
    fi
fi
if [ "$changed" = true ] || [ "$pending" = true ] || [ -n "$upgrade_config" ] || [ "$open_normal" = true ]; then
    [ -n "$upgrade_config" ] || { echo "Supply --upgrade-config before changing this installation." >&2; exit 2; }
    case "$upgrade_config" in /*) ;; *) upgrade_config=$invocation_dir/$upgrade_config ;; esac
    set -- scripts/upgrade_release.py --root "$root" --config "$upgrade_config"
    if [ "$offline" = true ]; then set -- "$@" --offline; fi
    if [ "$open_normal" = true ]; then set -- "$@" --open-normal; fi
    exec python3 "$@"
fi
if [ ! -f .env ] || [ "$preconfigured" = true ]; then
    project=${COMPOSE_PROJECT_NAME:-${file_project:-$(sed -n 's/^name: \([a-z0-9][a-z0-9_-]*\)$/\1/p' docker-compose.yml)}}
    [ -n "$project" ] || { echo "Cannot identify the installation project." >&2; exit 2; }
    case "$project" in *[!a-z0-9_-]*|[-_]*) echo "Invalid Compose project name." >&2; exit 2 ;; esac
    label="label=com.docker.compose.project=$project"
    containers=$(docker ps --all --quiet --filter "$label")
    volumes=$(docker volume ls --quiet --filter "$label")
    if [ -n "$containers$volumes" ]; then
        echo "Existing deployment state requires its original .env before installation." >&2; exit 2
    fi
fi
export DRAMAFORGE_VERSION="$version" DRAMAFORGE_SOURCE_COMMIT="$source_commit"
export DRAMAFORGE_BACKEND_IMAGE="$backend_image" DRAMAFORGE_FRONTEND_IMAGE="$frontend_image"

if [ "$offline" = true ]; then
    [ -f images.tar.gz ] || {
        echo "images.tar.gz is missing. Use the complete offline release bundle." >&2; exit 2;
    }
    docker load --input images.tar.gz
fi
for image in "$backend_image" "$frontend_image"; do
    if [ "$offline" = false ]; then docker pull "$image"; fi
    artifact=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}} {{index .Config.Labels "org.opencontainers.image.version"}}' "$image")
    [ "$artifact" = "$source_commit $version" ] ||
        { echo "Application image identity does not match release.env." >&2; exit 2; }
done

if [ "$preconfigured" = true ]; then
    temp_env=$(mktemp .env.installing.XXXXXX)
    trap 'rm -f "$temp_env"' EXIT HUP INT TERM
    awk -F= '$1 !~ /^DRAMAFORGE_(VERSION|SOURCE_COMMIT|BACKEND_IMAGE|FRONTEND_IMAGE)$/' .env > "$temp_env"
    for name in DRAMAFORGE_VERSION DRAMAFORGE_SOURCE_COMMIT DRAMAFORGE_BACKEND_IMAGE DRAMAFORGE_FRONTEND_IMAGE; do
        printf '%s=%s\n' "$name" "$(release_value "$name")" >> "$temp_env"
    done
    mv "$temp_env" .env
    trap - EXIT HUP INT TERM
fi
if [ ! -f .env ]; then
    temp_env=$(mktemp .env.installing.XXXXXX)
    trap 'rm -f "$temp_env"' EXIT HUP INT TERM
    docker run --rm -i "$backend_image" python -m app.install_env \
        --version "$version" \
        --source-commit "$source_commit" \
        --backend-image "$backend_image" \
        --frontend-image "$frontend_image" \
        < .env.example > "$temp_env"
    chmod 600 "$temp_env"
    ln "$temp_env" .env
    rm -f "$temp_env"
    trap - EXIT HUP INT TERM
fi

set -- --env-file .env -f docker-compose.yml
if [ "$offline" = true ]; then
    set -- "$@" -f docker-compose.offline.yml
else
    docker compose "$@" pull
fi
docker compose "$@" up -d --no-build
# Bootstrap jobs exit successfully; Compose --wait must only watch daemons.
for init_service in migrate database-bootstrap litellm-bootstrap; do
    init_container=$(docker compose "$@" ps --all -q "$init_service")
    if [ -z "$init_container" ]; then
        echo "Could not identify initialization container: $init_service" >&2
        exit 1
    fi
    initialized=false
    attempt=0
    while [ "$attempt" -lt 180 ]; do
        init_state=$(docker inspect --format '{{.State.Status}}:{{.State.ExitCode}}' "$init_container")
        case "$init_state" in
            exited:0) initialized=true; break ;;
            exited:*|dead:*) echo "Initialization failed: $init_service ($init_state)" >&2; exit 1 ;;
        esac
        attempt=$((attempt + 1))
        sleep 1
    done
    if [ "$initialized" != true ]; then
        echo "Initialization timed out: $init_service" >&2
        exit 1
    fi
done
services=$(docker compose "$@" config --services)
daemon_services=$(printf '%s\n' "$services" | while IFS= read -r service; do
    case "$service" in
        migrate|database-bootstrap|litellm-bootstrap) ;;
        *) printf '%s\n' "$service" ;;
    esac
done)
if [ -z "$daemon_services" ]; then
    echo "Could not resolve DramaForge runtime services." >&2
    exit 1
fi
# Compose service names are whitespace-free; split this generated list into arguments.
docker compose "$@" up -d --no-build --no-deps --no-recreate --wait --wait-timeout 180 $daemon_services
port=$(sed -n 's/^DRAMAFORGE_PORT=//p' .env | tail -n 1)
echo "DramaForge is ready at http://localhost:${port:-8080}"
