#!/bin/bash
# docker-entrypoint.sh
# Entrypoint script for ECS Fargate containers
#
# Service modes:
#   web          -- Run Uvicorn Django application (default)
#   worker       -- Run Celery worker
#   versioncheck -- Run VersionCheck with Uvicorn
#   scheduler    -- Run Celery beat scheduler
#   shell        -- Drop into bash shell
#   manage       -- Run Django management command
#
# Usage examples:
#   docker run image web
#   docker run image worker --queues default,priority
#   docker run image manage migrate
#
set -e

# Colour codes for logging (disabled if not a TTY)
if [ -t 1 ]; then
    RED='\033[0;31m'
    GREEN='\033[0;32m'
    YELLOW='\033[1;33m'
    NC='\033[0m'
else
    RED=''
    GREEN=''
    YELLOW=''
    NC=''
fi

log_info() {
    echo -e "${GREEN}[INFO]${NC} $1"
}

log_warn() {
    echo -e "${YELLOW}[WARN]${NC} $1"
}

log_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

# Default values (can be overridden by environment variables)
: "${WEB_CONCURRENCY:=4}"
: "${PORT:=8000}"
: "${CELERY_CONCURRENCY:=4}"
: "${CELERY_QUEUES:=default,devhub,images,limited,priority,reviews}"
: "${CELERY_LOGLEVEL:=info}"
: "${DJANGO_SETTINGS_MODULE:=settings}"

export DJANGO_SETTINGS_MODULE

# Working directory
cd /data/olympia

# Function to run Django management commands
run_manage() {
    log_info "Running management command: $*"
    exec python3 manage.py "$@"
}

# Web and VersionCheck both run bounded WSGI thread pools under Uvicorn.
start_uvicorn() {
    log_info "Starting $1 on port ${PORT} with ${WEB_CONCURRENCY} workers"
    # Keep backend connections alive beyond the stage ALBs' 60-second idle timeout.
    exec uvicorn "$1" --host 0.0.0.0 --port "${PORT}" \
        --workers "${WEB_CONCURRENCY}" --http h11 --interface asgi3 \
        --timeout-keep-alive 65 --lifespan off "${@:2}"
}

start_web() {
    python3 manage.py update_product_details || log_warn "Failed to update product details"
    start_uvicorn olympia.asgi:application --h11-max-incomplete-event-size 32768 "$@"
}

start_versioncheck() {
    start_uvicorn services.wsgi.versioncheck:asgi_application "$@"
}

# Function to start Celery worker
start_worker() {
    log_info "Starting Celery worker..."
    log_info "Concurrency: ${CELERY_CONCURRENCY}, Queues: ${CELERY_QUEUES}, Loglevel: ${CELERY_LOGLEVEL}"

    exec celery \
        -A olympia.amo.celery \
        worker \
        --loglevel=${CELERY_LOGLEVEL} \
        --concurrency=${CELERY_CONCURRENCY} \
        -Q "${CELERY_QUEUES}" \
        "$@"
}

# Function to start Celery beat scheduler
start_scheduler() {
    log_info "Starting Celery beat scheduler..."

    exec celery \
        -A olympia.amo.celery \
        beat \
        --loglevel=${CELERY_LOGLEVEL} \
        "$@"
}

# Main entrypoint logic
main() {
    SERVICE_MODE="${1:-web}"

    log_info "Service mode: ${SERVICE_MODE}"
    log_info "Django settings: ${DJANGO_SETTINGS_MODULE}"

    case "${SERVICE_MODE}" in
        web)
            shift || true
            start_web "$@"
            ;;
        versioncheck)
            shift || true
            start_versioncheck "$@"
            ;;
        worker)
            shift || true
            start_worker "$@"
            ;;
        scheduler|beat)
            shift || true
            start_scheduler "$@"
            ;;
        shell)
            log_info "Starting shell..."
            exec /bin/bash
            ;;
        manage)
            shift
            run_manage "$@"
            ;;
        *)
            # If the command doesn't match a known service, run it directly
            log_info "Running command: $*"
            exec "$@"
            ;;
    esac
}

main "$@"
