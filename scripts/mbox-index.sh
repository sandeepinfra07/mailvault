#!/bin/bash

# MBOX Index Wrapper — robust indexing with logging, PID tracking, and retry
# Usage: mbox-index.sh <username> [--check|--status] [--retries N]

set -e

SCRIPT_NAME=$(basename "$0")
USERNAME=$1
if [ -z "$1" ]; then echo "Usage: mbox-index.sh <username> [--check|--status] [--retries N]"; exit 1; fi
ACTION=${2:-index}
MAX_RETRIES=${3:-3}

PID_DIR="/var/run"
LOG_DIR="/var/log"
LOG_FILE="$LOG_DIR/mbox-index-$USERNAME.log"
PID_FILE="$PID_DIR/mbox-index-$USERNAME.pid"
DONE_FILE="$PID_DIR/mbox-index-$USERNAME.done"
FAIL_FILE="$PID_DIR/mbox-index-$USERNAME.fail"

XAPIAN_BASE="/home/vmail/$USERNAME/mail/indexes/.imap/xapian-indexes"

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >> "$LOG_FILE"
}

check_user() {
    if ! id "$USERNAME" &>/dev/null; then
        if ! grep -q "^${USERNAME}:" /etc/dovecot/users-local 2>/dev/null; then
            echo "Error: User $USERNAME not found in system or dovecot"
            exit 1
        fi
    fi
}

clean_stale_xapian() {
    if [ -d "$XAPIAN_BASE" ]; then
        for db_dir in "$XAPIAN_BASE"/db_*/; do
            [ -d "$db_dir" ] || continue
            glass_count=$(find "$db_dir" -maxdepth 1 -name "*.glass" -type f 2>/dev/null | wc -l)
            if [ "$glass_count" -eq 0 ]; then
                log "Cleaning stale empty Xapian DB: $(basename "$db_dir")"
                rm -rf "$db_dir"
            fi
        done

        for exp_file in "$XAPIAN_BASE"/*_exp.db; do
            [ -f "$exp_file" ] || continue
            log "Removing stale _exp.db: $(basename "$exp_file")"
            rm -f "$exp_file"
        done
    fi
}

run_index() {
    local attempt=$1
    log "=== Index attempt $attempt/$MAX_RETRIES started ==="

    SECONDS=0
    doveadm index -u "$USERNAME" INBOX >> "$LOG_FILE" 2>&1
    EXIT_CODE=$?
    DURATION=$SECONDS

    log "=== Attempt $attempt finished ==="
    log "Duration: $((DURATION / 3600))h $((DURATION % 3600 / 60))m $((DURATION % 60))s"
    log "Exit code: $EXIT_CODE"

    if [ "$EXIT_CODE" -eq 0 ]; then
        log "Indexing completed successfully"
        return 0
    fi

    log "Indexing FAILED (exit code: $EXIT_CODE)"
    return "$EXIT_CODE"
}

get_status() {
    local status="unknown"
    local size=""
    local glass=""

    if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
        status="RUNNING (PID $(cat "$PID_FILE"))"
    elif [ -f "$DONE_FILE" ]; then
        size=$(du -sh "$XAPIAN_BASE" 2>/dev/null | cut -f1 || echo "?")
        status="INDEXED (${size})"
    elif [ -f "$FAIL_FILE" ]; then
        status="FAILED (see $LOG_FILE)"
    elif [ -d "$XAPIAN_BASE" ]; then
        size=$(du -sh "$XAPIAN_BASE" 2>/dev/null | cut -f1 || echo "?")
        glass=$(find "$XAPIAN_BASE" -name "*.glass" -type f 2>/dev/null | wc -l)
        if [ "$glass" -ge 5 ]; then
            if ps aux | grep -q "[d]oveadm.*index.*$USERNAME"; then
                status="INDEXING ($size)"
            else
                status="INDEXED ($size)"
            fi
        elif [ "$glass" -gt 0 ]; then
            status="PARTIAL ($size, $glass files)"
        else
            status="STUB (not indexed)"
        fi
    else
        status="NO INDEX DIR"
    fi
    echo "$status"
}

case "$ACTION" in
    --check|--status)
        get_status
        exit 0
        ;;
    index|*)
        check_user

        log "========================================"
        log "MBOX Index started for user: $USERNAME"
        log "Max retries: $MAX_RETRIES"

        clean_stale_xapian

        rm -f "$DONE_FILE" "$FAIL_FILE"
        echo $$ > "$PID_FILE"

        for attempt in $(seq 1 "$MAX_RETRIES"); do
            if run_index "$attempt"; then
                touch "$DONE_FILE"
                rm -f "$PID_FILE" "$FAIL_FILE"
                log "INDEXING COMPLETE for $USERNAME"
                echo "$(date) - INDEXING COMPLETE for $USERNAME"
                exit 0
            fi

            if [ "$attempt" -lt "$MAX_RETRIES" ]; then
                BACKOFF=$((attempt * 300))
                log "Retrying in ${BACKOFF}s..."
                sleep "$BACKOFF"
            fi
        done

        touch "$FAIL_FILE"
        rm -f "$PID_FILE"
        log "INDEXING FAILED after $MAX_RETRIES attempts for $USERNAME"
        echo "$(date) - INDEXING FAILED after $MAX_RETRIES attempts for $USERNAME (see $LOG_FILE)" >&2
        exit 1
        ;;
esac
