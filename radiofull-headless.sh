#!/usr/bin/env bash

set -u

DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
cd "$DIR" || exit 1

# Independent streams on one machine: "--instance NAME" before the command
# runs the stream configured in config.NAME.json (its "instance" must be NAME),
# with its own MediaMTX, ports, cache, logs, PID files and systemd units.
# "--all" runs the command for the main stream and every config.*.json.
INSTANCE=""
ALL=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        -i|--instance)
            INSTANCE="${2:-}"
            shift 2 || { echo "Usage: $0 --instance NAME COMMAND"; exit 1; }
            ;;
        --all)
            ALL=1
            shift
            ;;
        *)
            break
            ;;
    esac
done

if [[ -n "$INSTANCE" && ! "$INSTANCE" =~ ^[a-z0-9][a-z0-9_-]{0,30}$ ]]; then
    echo "Instance names use lowercase letters, digits, - and _: $INSTANCE"
    exit 1
fi

# The named instances: one config.NAME.json each.
list_instances() {
    local file name
    for file in "$DIR"/config.*.json; do
        [[ -f "$file" ]] || continue
        name="$(basename "$file" .json)"
        name="${name#config.}"
        [[ "$name" == "example" ]] && continue  # config.example.json is a template
        [[ "$name" =~ ^[a-z0-9][a-z0-9_-]{0,30}$ ]] && echo "$name"
    done
}

if [[ "$ALL" == 1 ]]; then
    case "${1:-}" in
        start|stop|restart|status|install-systemd|uninstall-systemd) ;;
        *) echo "--all works with start, stop, restart, status, install-systemd and uninstall-systemd"; exit 1 ;;
    esac
    rc=0
    echo "=== main stream (config.json) ==="
    "$0" "$@" || rc=1
    for name in $(list_instances); do
        echo
        echo "=== instance $name (config.$name.json) ==="
        "$0" --instance "$name" "$@" || rc=1
    done
    exit "$rc"
fi

if [[ -z "$INSTANCE" ]]; then
    CONFIG="$DIR/config.json"
    RUNDIR="$DIR/.radiofull"
    LOGDIR="$DIR/logs"
    UNIT_PREFIX="radio"
else
    CONFIG="$DIR/config.$INSTANCE.json"
    RUNDIR="$DIR/.radiofull/$INSTANCE"
    LOGDIR="$DIR/logs/$INSTANCE"
    UNIT_PREFIX="radio-$INSTANCE"
fi
LOGROOT="$DIR/logs"  # log rotation covers every instance

mkdir -p "$RUNDIR" "$LOGDIR"

# Ports and paths of this instance (writes a named instance's MediaMTX config).
load_instance() {
    if [[ ! -f "$CONFIG" ]]; then
        echo "Config not found: $CONFIG"
        return 1
    fi
    local values
    values="$(python3 -m livestream.instance --config "$CONFIG" shell)" || return 1
    local INSTANCE_LABEL="" MODE="" MEDIAMTX_DIR="" MEDIAMTX_CONFIG="" RTMP_PORT="" RADIO_URL="" CACHE_DIR=""
    eval "$(sed 's/^INSTANCE=/INSTANCE_LABEL=/' <<< "$values")"
    if [[ "$INSTANCE_LABEL" != "${INSTANCE:-main}" ]]; then
        echo "$CONFIG sets instance '${INSTANCE_LABEL}', expected '${INSTANCE:-main}'"
        [[ -z "$INSTANCE" ]] && echo "  (the main config.json must not set \"instance\")"
        [[ -n "$INSTANCE" ]] && echo "  (set \"instance\": \"$INSTANCE\" and a free \"mediamtx_port_offset\" in it)"
        return 1
    fi
    I_MODE="$MODE"  # radio | playlist
    I_MEDIAMTX_DIR="$MEDIAMTX_DIR"
    I_MEDIAMTX_CONFIG="$MEDIAMTX_CONFIG"
    I_RTMP_PORT="$RTMP_PORT"
    I_RADIO_URL="$RADIO_URL"
}

# Priority of the pipeline over everything else on the machine (apt, backups,
# a shell session...), and protection from the out-of-memory killer, which
# would otherwise pick the biggest process: the radio. Children (encoders,
# decoders) inherit both. Background work inside the radio (loudness scan,
# overlay pre-rendering) drops to nice 19 on its own.
# -20, the highest nice: ~87 times the CPU share of a normal process (nice 0).
PIPELINE_NICE=-20
PIPELINE_OOM_SCORE_ADJ=-900
# systemd units only: share against the other services and login sessions
# (default 100), applied by the kernel before nice even comes into play.
PIPELINE_CPU_WEIGHT=10000  # the maximum
PIPELINE_IO_WEIGHT=1000
SYSTEMD_DIR=/etc/systemd/system
TARGET="$UNIT_PREFIX.target"
SYSTEMD_UNITS=("$UNIT_PREFIX-mediamtx.service" "$UNIT_PREFIX-radio.service" "$UNIT_PREFIX-switcher.service")

# Log rotation: its own logrotate config, run every hour by its own timer
# (the distribution's daily run would let a flood of errors fill the disk
# within a day). copytruncate: the components keep their log files open in
# append mode, so they are rotated without restarting anything.
LOGROTATE_CONF=/etc/radio-livestream.logrotate
LOGROTATE_STATE=/var/lib/logrotate/radio-livestream.status
LOGROTATE_UNITS=(radio-logrotate.service radio-logrotate.timer)
LOG_MAX_SIZE=20M  # rotated as soon as a log is bigger than this (checked hourly)
LOG_KEEP=14       # rotations kept, compressed: at most ~15 x 20 MB per log

# For the nohup launcher: raising a priority needs root, so this asks for the
# sudo password once if it is not cached (the systemd units installed by
# "install-systemd" set all of this up without asking).
prioritize() {
    local name="$1" pid="$2"

    if ! sudo -n true 2>/dev/null && ! { [[ -t 0 ]] && sudo -v; }; then
        echo "  $name keeps the default priority (no sudo; '$0 install-systemd' sets it up once and for all)"
        return 0
    fi

    # The restart loop leads its own process group: all of it, and everything
    # it starts later (restarts, encoders, decoders), inherits these settings.
    sudo -n renice -n "$PIPELINE_NICE" -g "$pid" >/dev/null 2>&1 || true
    sudo -n ionice -c 2 -n 0 -P "$pid" >/dev/null 2>&1 || true
    local member
    for member in $(pgrep -g "$pid" 2>/dev/null); do
        echo "$PIPELINE_OOM_SCORE_ADJ" | sudo -n tee "/proc/$member/oom_score_adj" >/dev/null 2>&1 || true
    done
    echo "  $name: nice $(ps -o ni= -p "$pid" | tr -d ' '), disk best-effort 0, oom_score_adj $PIPELINE_OOM_SCORE_ADJ"
}

systemd_active() {
    systemctl is-active --quiet "$TARGET" 2>/dev/null
}

write_unit() {
    local file="$1"
    shift
    printf '%s\n' "$@" | sudo tee "$SYSTEMD_DIR/$file" >/dev/null
}

install_logrotate() {
    local user group
    user="$(id -un)"
    group="$(id -gn)"

    if ! command -v logrotate >/dev/null; then
        echo "logrotate is not installed: sudo apt install logrotate, then run '$0 install-logrotate'."
        return 1
    fi
    printf '%s\n' \
        "# Installed by $DIR/radiofull-headless.sh install-logrotate" \
        "$LOGROOT/*.log $LOGROOT/*/*.log {" \
        "    su $user $group" \
        "    daily" \
        "    maxsize $LOG_MAX_SIZE" \
        "    rotate $LOG_KEEP" \
        "    compress" \
        "    delaycompress" \
        "    copytruncate" \
        "    dateext" \
        "    dateformat -%Y%m%d-%H%M%S" \
        "    missingok" \
        "    notifempty" \
        "}" | sudo tee "$LOGROTATE_CONF" >/dev/null || return 1
    sudo chmod 644 "$LOGROTATE_CONF"
    sudo logrotate -d -s "$LOGROTATE_STATE" "$LOGROTATE_CONF" >/dev/null 2>&1 || {
        echo "ERROR: logrotate rejects $LOGROTATE_CONF; check it with: sudo logrotate -d $LOGROTATE_CONF"
        return 1
    }

    write_unit radio-logrotate.service \
        "[Unit]" \
        "Description=Radio livestream: rotate the logs in $LOGROOT" \
        "" \
        "[Service]" \
        "Type=oneshot" \
        "Nice=19" \
        "IOSchedulingClass=idle" \
        "ExecStart=$(command -v logrotate) -s $LOGROTATE_STATE $LOGROTATE_CONF"

    write_unit radio-logrotate.timer \
        "[Unit]" \
        "Description=Radio livestream: rotate the logs every hour" \
        "" \
        "[Timer]" \
        "OnCalendar=hourly" \
        "RandomizedDelaySec=5min" \
        "Persistent=true" \
        "" \
        "[Install]" \
        "WantedBy=timers.target"

    sudo systemctl daemon-reload || return 1
    sudo systemctl enable --now radio-logrotate.timer || return 1
    echo "Log rotation installed: $LOGROOT/*.log and $LOGROOT/*/*.log, checked hourly, rotated daily or above $LOG_MAX_SIZE, $LOG_KEEP kept."
}

uninstall_logrotate() {
    sudo systemctl disable --now radio-logrotate.timer 2>/dev/null || true
    local unit
    for unit in "${LOGROTATE_UNITS[@]}"; do
        sudo rm -f "$SYSTEMD_DIR/$unit"
    done
    sudo rm -f "$LOGROTATE_CONF" "$LOGROTATE_STATE"
    sudo systemctl daemon-reload
    echo "Log rotation removed: the logs in $LOGROOT grow again without limit."
}

logrotate_installed() {
    systemctl is-enabled --quiet radio-logrotate.timer 2>/dev/null
}

install_systemd() {
    local user python
    user="$(id -un)"
    python="$(command -v python3)"
    load_instance || return 1

    echo "Stopping the nohup pipeline (if running)..."
    if [[ -n "$INSTANCE" ]]; then "$0" --instance "$INSTANCE" stop >/dev/null; else "$0" stop >/dev/null; fi

    local common=(
        "User=$user"
        "WorkingDirectory=$DIR"
        "Restart=always"
        "RestartSec=3"
        "Nice=$PIPELINE_NICE"
        "OOMScoreAdjust=$PIPELINE_OOM_SCORE_ADJ"
        "IOSchedulingClass=best-effort"
        "IOSchedulingPriority=0"
        "CPUWeight=$PIPELINE_CPU_WEIGHT"
        "IOWeight=$PIPELINE_IO_WEIGHT"
        "Environment=PYTHONUNBUFFERED=1"
        "TimeoutStopSec=20"
        "StandardError=inherit"
    )

    # A playlist runs its player in the "radio" unit, and has no switcher.
    local wanted=("${SYSTEMD_UNITS[@]}") radio_exec prepare_exec parts="radio, switcher"
    if [[ "$I_MODE" == "playlist" ]]; then
        wanted=("${SYSTEMD_UNITS[0]}" "${SYSTEMD_UNITS[1]}")
        parts="playlist"
        radio_exec="$python -u -m livestream.playlist --config $CONFIG"
        # MediaMTX needs the playlist's black offline clip before it starts (from the repo folder).
        prepare_exec="ExecStartPre=/bin/sh -c 'cd \"$DIR\" && exec $python -m livestream.playlist --config \"$CONFIG\" --prepare-offline-clip'"
    else
        radio_exec="$python -u -m livestream.runner --config $CONFIG --rtmp-url $I_RADIO_URL"
        prepare_exec="# the switcher unit prepares the offline clip"
    fi

    write_unit "$TARGET" \
        "[Unit]" \
        "Description=Radio livestream pipeline ${INSTANCE:-main} (MediaMTX, $parts)" \
        "Wants=${wanted[*]}" \
        "" \
        "[Install]" \
        "WantedBy=multi-user.target"

    write_unit "${SYSTEMD_UNITS[0]}" \
        "[Unit]" \
        "Description=Radio livestream ${INSTANCE:-main}: MediaMTX" \
        "PartOf=$TARGET" \
        "Wants=network-online.target wg-quick@wg0.service" \
        "After=network-online.target wg-quick@wg0.service" \
        "StartLimitIntervalSec=0" \
        "" \
        "[Service]" \
        "${common[@]}" \
        "WorkingDirectory=$I_MEDIAMTX_DIR" \
        "$prepare_exec" \
        "ExecStart=$DIR/mediamtx/mediamtx $I_MEDIAMTX_CONFIG" \
        "StandardOutput=append:$LOGDIR/mediamtx.log"

    write_unit "${SYSTEMD_UNITS[1]}" \
        "[Unit]" \
        "Description=Radio livestream ${INSTANCE:-main}: $I_MODE" \
        "PartOf=$TARGET" \
        "Wants=${SYSTEMD_UNITS[0]}" \
        "After=${SYSTEMD_UNITS[0]}" \
        "StartLimitIntervalSec=0" \
        "" \
        "[Service]" \
        "${common[@]}" \
        "ExecStart=$radio_exec" \
        "StandardOutput=append:$LOGDIR/radio.log"

    if [[ "$I_MODE" == "playlist" ]]; then
        sudo systemctl disable --now "${SYSTEMD_UNITS[2]}" 2>/dev/null || true
        sudo rm -f "$SYSTEMD_DIR/${SYSTEMD_UNITS[2]}"
    else
    write_unit "${SYSTEMD_UNITS[2]}" \
        "[Unit]" \
        "Description=Radio livestream ${INSTANCE:-main}: source switcher" \
        "PartOf=$TARGET" \
        "Wants=${SYSTEMD_UNITS[0]}" \
        "After=${SYSTEMD_UNITS[0]} ${SYSTEMD_UNITS[1]}" \
        "StartLimitIntervalSec=0" \
        "" \
        "[Service]" \
        "${common[@]}" \
        "ExecStartPre=$python -m livestream.switcher --config $CONFIG --prepare-offline-clip" \
        "ExecStart=$python -u -m livestream.switcher --config $CONFIG" \
        "StandardOutput=append:$LOGDIR/switcher.log"
    fi

    sudo systemctl daemon-reload || return 1
    sudo systemctl enable "$TARGET" || return 1  # it pulls in the three services
    sudo systemctl restart "$TARGET" || return 1
    install_logrotate || echo "WARNING: the logs are not rotated (see above)."
    echo
    echo "Installed: the pipeline now runs under systemd and starts at boot."
    echo "  sudo systemctl restart $TARGET   # or stop / status"
    echo "  $0 ${INSTANCE:+--instance $INSTANCE }logs radio   # logs stay in $LOGDIR/"
}

uninstall_systemd() {
    sudo systemctl disable --now "$TARGET" "${SYSTEMD_UNITS[@]}" 2>/dev/null || true
    local unit
    for unit in "$TARGET" "${SYSTEMD_UNITS[@]}"; do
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
            echo "The pipeline runs under systemd: use 'sudo systemctl restart $TARGET'."
            exit 1
        fi

        load_instance || exit 1
        echo "Instance ${INSTANCE:-main} ($I_MODE): $CONFIG, MediaMTX on RTMP port $I_RTMP_PORT"

        echo "Enabling WireGuard..."
        sudo systemctl enable --now wg-quick@wg0 || exit 1

        echo "Preparing offline clip..."
        if [[ "$I_MODE" == "playlist" ]]; then
            python3 -m livestream.playlist --config "$CONFIG" --prepare-offline-clip || exit 1
        else
            python3 -m livestream.switcher --config "$CONFIG" --prepare-offline-clip || exit 1
        fi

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
        if [[ -z "$INSTANCE" ]] && pgrep -u "$USER" -f \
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
            bash -c 'cd "$1" && exec "$2" "$3"' _ "$I_MEDIAMTX_DIR" "$DIR/mediamtx/mediamtx" "$I_MEDIAMTX_CONFIG" || exit 1

        sleep 3

        if [[ "$I_MODE" == "playlist" ]]; then
            # Videos played one after the other, straight to the destinations: no switcher.
            start_one radio \
                /usr/bin/python3 -u -m livestream.playlist \
                --config "$CONFIG" || exit 1
        else
            start_one radio \
                /usr/bin/python3 -u -m livestream.runner \
                --config "$CONFIG" \
                --rtmp-url "$I_RADIO_URL" || exit 1

            sleep 2

            start_one switcher \
                /usr/bin/python3 -u -m livestream.switcher \
                --config "$CONFIG" || exit 1
        fi

        echo
        echo "All components launched in the background."
        echo "They will restart automatically if they exit."
        echo "Disconnecting from SSH or RDP will not stop them."
        echo "Logs: $LOGDIR/"
        if ! logrotate_installed; then
            echo "WARNING: the logs are not rotated and grow without limit: run '$0 install-logrotate' once."
        fi
        ;;

    stop)
        stop_one switcher
        stop_one radio
        stop_one mediamtx
        echo "Headless pipeline stopped (${INSTANCE:-main})."
        ;;

    restart)
        "$0" ${INSTANCE:+--instance "$INSTANCE"} stop
        sleep 2
        "$0" ${INSTANCE:+--instance "$INSTANCE"} start
        ;;

    instances)
        echo "main: config.json"
        for name in $(list_instances); do
            echo "$name: config.$name.json"
        done
        ;;

    install-systemd)
        install_systemd
        ;;

    uninstall-systemd)
        uninstall_systemd  # log rotation stays: the nohup pipeline writes the same logs
        ;;

    install-logrotate)
        install_logrotate
        ;;

    uninstall-logrotate)
        uninstall_logrotate
        ;;

    status)
        if systemd_active || systemctl is-enabled --quiet "$TARGET" 2>/dev/null; then
            systemctl --no-pager status "$TARGET" "${SYSTEMD_UNITS[@]}" | grep -E '^\S|Active:|Main PID:'
            echo
        fi
        for name in mediamtx radio switcher; do
            pidfile="$RUNDIR/$name.pid"

            if [[ -f "$pidfile" ]]; then
                pid="$(cat "$pidfile")"
                if [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null; then
                    echo "$name: RUNNING (PID $pid, nice $(ps -o ni= -p "$pid" | tr -d ' '))"
                else
                    echo "$name: NOT RUNNING (stale PID file)"
                fi
            else
                echo "$name: NOT RUNNING"
            fi
        done

        echo
        if logrotate_installed; then
            echo "Log rotation: installed (hourly check, $LOG_MAX_SIZE max, $LOG_KEEP kept); logs use $(du -sh "$LOGDIR" | cut -f1)"
        else
            echo "Log rotation: NOT installed ('$0 install-logrotate'); logs use $(du -sh "$LOGDIR" | cut -f1)"
        fi

        echo
        port=1935
        load_instance >/dev/null 2>&1 && port="$I_RTMP_PORT"
        echo "RTMP port ($port):"
        ss -lnt 2>/dev/null | grep ":$port " || true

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
        tail -n 100 -F "$LOGDIR/$name.log"
        ;;

    *)
        echo "Usage: $0 [--instance NAME | --all] {start|stop|restart|status|logs|instances|install-systemd|uninstall-systemd|install-logrotate|uninstall-logrotate}"
        exit 1
        ;;
esac
