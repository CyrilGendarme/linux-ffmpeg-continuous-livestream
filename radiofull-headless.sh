#!/usr/bin/env bash

set -u

DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
cd "$DIR" || exit 1

RUNDIR="$DIR/.radiofull"
LOGDIR="$DIR/logs"

mkdir -p "$RUNDIR" "$LOGDIR"

# Priority of the pipeline over everything else on the machine (apt, backups,
# a shell session...), and protection from the out-of-memory killer, which
# would otherwise pick the biggest process: the radio. Children (encoders,
# decoders) inherit both. Background work inside the radio (loudness scan,
# overlay pre-rendering) lowers its own priority from there.
PIPELINE_NICE=-10
PIPELINE_OOM_SCORE_ADJ=-900
SYSTEMD_DIR=/etc/systemd/system
SYSTEMD_UNITS=(radio-mediamtx.service radio-radio.service radio-switcher.service)

# Best effort for the nohup launcher: needs passwordless sudo (the systemd
# units installed by "install-systemd" set this up without it).
prioritize() {
    local name="$1" pid="$2"

    if ! sudo -n true 2>/dev/null; then
        echo "  $name keeps the default priority (no passwordless sudo; '$0 install-systemd' sets it up)"
        return 0
    fi

    # The restart loop leads its own process group: renice all of it.
    sudo -n renice -n "$PIPELINE_NICE" -g "$pid" >/dev/null 2>&1 || true
    local member
    for member in $(pgrep -g "$pid" 2>/dev/null); do
        echo "$PIPELINE_OOM_SCORE_ADJ" | sudo -n tee "/proc/$member/oom_score_adj" >/dev/null 2>&1 || true
    done
    echo "  $name: nice $PIPELINE_NICE, oom_score_adj $PIPELINE_OOM_SCORE_ADJ"
}

systemd_active() {
    systemctl is-active --quiet radio.target 2>/dev/null
}

write_unit() {
    local file="$1"
    shift
    printf '%s\n' "$@" | sudo tee "$SYSTEMD_DIR/$file" >/dev/null
}

install_systemd() {
    local user python
    user="$(id -un)"
    python="$(command -v python3)"

    echo "Stopping the nohup pipeline (if running)..."
    "$0" stop >/dev/null

    local common=(
        "User=$user"
        "WorkingDirectory=$DIR"
        "Restart=always"
        "RestartSec=3"
        "Nice=$PIPELINE_NICE"
        "OOMScoreAdjust=$PIPELINE_OOM_SCORE_ADJ"
        "IOSchedulingClass=best-effort"
        "IOSchedulingPriority=0"
        "Environment=PYTHONUNBUFFERED=1"
        "TimeoutStopSec=20"
        "StandardError=inherit"
    )

    write_unit radio.target \
        "[Unit]" \
        "Description=Radio livestream pipeline (MediaMTX, radio, switcher)" \
        "Wants=${SYSTEMD_UNITS[*]}" \
        "" \
        "[Install]" \
        "WantedBy=multi-user.target"

    write_unit radio-mediamtx.service \
        "[Unit]" \
        "Description=Radio livestream: MediaMTX" \
        "PartOf=radio.target" \
        "Wants=network-online.target wg-quick@wg0.service" \
        "After=network-online.target wg-quick@wg0.service" \
        "StartLimitIntervalSec=0" \
        "" \
        "[Service]" \
        "${common[@]}" \
        "WorkingDirectory=$DIR/mediamtx" \
        "ExecStart=$DIR/mediamtx/mediamtx $DIR/mediamtx/mediamtx.yml" \
        "StandardOutput=append:$LOGDIR/mediamtx.log"

    write_unit radio-radio.service \
        "[Unit]" \
        "Description=Radio livestream: radio encoder" \
        "PartOf=radio.target" \
        "Wants=radio-mediamtx.service" \
        "After=radio-mediamtx.service" \
        "StartLimitIntervalSec=0" \
        "" \
        "[Service]" \
        "${common[@]}" \
        "ExecStart=$python -u -m livestream.runner --config $DIR/config.json --rtmp-url rtmp://127.0.0.1:1935/radio" \
        "StandardOutput=append:$LOGDIR/radio.log"

    write_unit radio-switcher.service \
        "[Unit]" \
        "Description=Radio livestream: source switcher" \
        "PartOf=radio.target" \
        "Wants=radio-mediamtx.service" \
        "After=radio-mediamtx.service radio-radio.service" \
        "StartLimitIntervalSec=0" \
        "" \
        "[Service]" \
        "${common[@]}" \
        "ExecStartPre=$python -m livestream.switcher --config $DIR/config.json --prepare-offline-clip" \
        "ExecStart=$python -u -m livestream.switcher --config $DIR/config.json" \
        "StandardOutput=append:$LOGDIR/switcher.log"

    sudo systemctl daemon-reload || return 1
    sudo systemctl enable radio.target || return 1  # it pulls in the three services
    sudo systemctl restart radio.target || return 1
    echo
    echo "Installed: the pipeline now runs under systemd and starts at boot."
    echo "  sudo systemctl restart radio.target   # or stop / status"
    echo "  $0 logs radio                         # logs stay in $LOGDIR/"
}

uninstall_systemd() {
    sudo systemctl disable --now radio.target "${SYSTEMD_UNITS[@]}" 2>/dev/null || true
    local unit
    for unit in radio.target "${SYSTEMD_UNITS[@]}"; do
        sudo rm -f "$SYSTEMD_DIR/$unit"
    done
    sudo systemctl daemon-reload
    echo "systemd units removed; '$0 start' runs the pipeline with nohup again."
}

# Run one component continuously, restarting it if it exits.
worker() {
    local name="$1"
    shift

    while true; do
        echo "[$(date -Is)] Starting $name"

        "$@"
        rc=$?

        echo "[$(date -Is)] $name exited with code $rc; restarting in 3 seconds"
        sleep 3
    done
}

start_one() {
    local name="$1"
    shift

    local pidfile="$RUNDIR/$name.pid"

    if [[ -f "$pidfile" ]]; then
        local oldpid
        oldpid="$(cat "$pidfile")"

        if kill -0 "$oldpid" 2>/dev/null; then
            echo "$name is already running (PID $oldpid)"
            return 0
        fi

        rm -f "$pidfile"
    fi

    echo "Starting $name..."

    nohup setsid bash -c '
        name="$1"
        shift
        while true; do
            echo "[$(date -Is)] Starting $name"
            "$@"
            rc=$?
            echo "[$(date -Is)] $name exited with code $rc; restarting in 3 seconds"
            sleep 3
        done
    ' _ "$name" "$@" >> "$LOGDIR/$name.log" 2>&1 \
        < /dev/null &

    local pid=$!
    echo "$pid" > "$pidfile"

    sleep 1

    if kill -0 "$pid" 2>/dev/null; then
        echo "$name started (PID $pid)"
        prioritize "$name" "$pid"
    else
        echo "ERROR: $name failed to start. Check $LOGDIR/$name.log"
        rm -f "$pidfile"
        return 1
    fi
}

stop_one() {
    local name="$1"
    local pidfile="$RUNDIR/$name.pid"

    if [[ ! -f "$pidfile" ]]; then
        echo "$name: no PID file"
        return 0
    fi

    local pid
    pid="$(cat "$pidfile")"

    if [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null; then
        echo "Stopping $name (PID $pid)..."

        # Each component has its own process group.
        kill -TERM -- "-$pid" 2>/dev/null || kill "$pid" 2>/dev/null || true

        for _ in $(seq 1 10); do
            kill -0 "$pid" 2>/dev/null || break
            sleep 1
        done

        if kill -0 "$pid" 2>/dev/null; then
            kill -KILL -- "-$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
        fi
    fi

    rm -f "$pidfile"
    echo "$name stopped"
}

case "${1:-start}" in
    start)
        if systemd_active; then
            echo "The pipeline runs under systemd: use 'sudo systemctl restart radio.target'."
            exit 1
        fi

        echo "Enabling WireGuard..."
        sudo systemctl enable --now wg-quick@wg0 || exit 1

        echo "Preparing offline clip..."
        python3 -m livestream.switcher \
            --config "$DIR/config.json" \
            --prepare-offline-clip || exit 1

        # Avoid accidentally launching a second copy.
        for name in mediamtx radio switcher; do
            pidfile="$RUNDIR/$name.pid"

            if [[ -f "$pidfile" ]]; then
                pid="$(cat "$pidfile")"
                if [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null; then
                    echo "$name is already running (PID $pid)."
                    echo "Use '$0 status' or '$0 stop' first."
                    exit 1
                fi
                rm -f "$pidfile"
            fi
        done

        # Don't compete with an older runner from the RDP session.
        if pgrep -u "$USER" -f \
            '^/usr/bin/python3 -u -m livestream.runner --config .*/config.json --profile restream$' \
            >/dev/null; then
            echo "An older radio runner using --profile restream is still running."
            echo "Inspect it with: pgrep -af livestream.runner"
            echo "Stop that old process before starting this pipeline."
            exit 1
        fi

        # From its own folder: mediamtx.yml names offline.mp4 (and its log file)
        # relative to the working directory.
        start_one mediamtx \
            bash -c 'cd "$1" && exec ./mediamtx mediamtx.yml' _ "$DIR/mediamtx" || exit 1

        sleep 3

        start_one radio \
            /usr/bin/python3 -u -m livestream.runner \
            --config "$DIR/config.json" \
            --rtmp-url rtmp://127.0.0.1:1935/radio || exit 1

        sleep 2

        start_one switcher \
            /usr/bin/python3 -u -m livestream.switcher \
            --config "$DIR/config.json" || exit 1

        echo
        echo "All components launched in the background."
        echo "They will restart automatically if they exit."
        echo "Disconnecting from SSH or RDP will not stop them."
        echo "Logs: $LOGDIR/"
        ;;

    stop)
        stop_one switcher
        stop_one radio
        stop_one mediamtx
        echo "Headless pipeline stopped."
        ;;

    restart)
        "$0" stop
        sleep 2
        "$0" start
        ;;

    install-systemd)
        install_systemd
        ;;

    uninstall-systemd)
        uninstall_systemd
        ;;

    status)
        if systemd_active || systemctl is-enabled --quiet radio.target 2>/dev/null; then
            systemctl --no-pager status radio.target "${SYSTEMD_UNITS[@]}" | grep -E '^\S|Active:|Main PID:'
            echo
        fi
        for name in mediamtx radio switcher; do
            pidfile="$RUNDIR/$name.pid"

            if [[ -f "$pidfile" ]]; then
                pid="$(cat "$pidfile")"
                if [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null; then
                    echo "$name: RUNNING (PID $pid)"
                else
                    echo "$name: NOT RUNNING (stale PID file)"
                fi
            else
                echo "$name: NOT RUNNING"
            fi
        done

        echo
        echo "RTMP port:"
        ss -lnt 2>/dev/null | grep ':1935' || true

        echo
        echo "Other matching processes:"
        pgrep -af 'mediamtx|livestream.runner|livestream.switcher' || true
        ;;

    logs)
        name="${2:-}"
        if [[ "$name" != "mediamtx" && "$name" != "radio" && "$name" != "switcher" ]]; then
            echo "Usage: $0 logs mediamtx|radio|switcher"
            exit 1
        fi
        tail -n 100 -f "$LOGDIR/$name.log"
        ;;

    *)
        echo "Usage: $0 {start|stop|restart|status|logs|install-systemd|uninstall-systemd}"
        exit 1
        ;;
esac
