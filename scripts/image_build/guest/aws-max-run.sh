#!/bin/sh
# Ends an EC2 build VM at a fixed time, also when its builder is gone: a build
# instance is launched so that a shutdown terminates it.
#
#   arm <Unix time>  set the deadline and start the timer
#   check            fail unless the timer runs and the deadline is still to come
#   tick             what the timer runs every minute
#
# cloud-init runs `arm` with the deadline in the launch data. That never changes, so
# arming again sets the same deadline, also after a `cloud-init clean`.
# The guest's clock is never used, because a setup script or a time service may
# step it. Once in every boot the metadata service tells the time, and from then
# on the uptime counts.
set -eu

name=image-build-max-run
units=/etc/systemd/system
# The instance this was armed on, and its deadline as Unix time.
state="/var/lib/$name"
# The same deadline in seconds of uptime. Gone after a reboot.
uptime_deadline="/run/$name"

uptime_now() {
    read -r seconds _ < /proc/uptime
    echo "${seconds%%.*}"
}

# Set this boot's deadline from $state. In any other VM than the one it was armed
# on, such as one made from an image of a build VM that was kept, do nothing at all.
start_count() {
    token="$(curl --fail --silent --show-error --max-time 5 --request PUT \
        --header 'X-aws-ec2-metadata-token-ttl-seconds: 60' \
        http://169.254.169.254/latest/api/token)"
    answer="$(curl --fail --silent --show-error --max-time 5 --include \
        --header "X-aws-ec2-metadata-token: $token" \
        http://169.254.169.254/latest/meta-data/instance-id)"
    instance="$(printf '%s\n' "$answer" | sed -n '$p')"
    told="$(printf '%s\n' "$answer" | tr -d '\r' | sed -n 's/^[Dd]ate: //p')"
    # `date -d ''` is midnight, not an error.
    test -n "$told"
    now="$(date -u -d "$told" +%s)"
    if [ "${1:-}" ]; then
        printf '%s %s\n' "$instance" "$1" > "$state.new"
        mv "$state.new" "$state"
    fi
    read -r owner deadline < "$state"
    if [ "$instance" != "$owner" ]; then
        exit 0
    fi
    echo "$((deadline - now + $(uptime_now)))" > "$uptime_deadline"
}

case "${1:-}" in
    arm)
        start_count "$2"
        cat > "$units/$name.service" <<EOF
[Unit]
Description=Shut down this image build VM once it has run too long
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/$name tick
EOF
        cat > "$units/$name.timer" <<EOF
[Unit]
Description=Check how long this image build VM has run

[Timer]
OnBootSec=1min
OnUnitActiveSec=1min

[Install]
WantedBy=timers.target
EOF
        systemctl daemon-reload
        systemctl enable --now "$name.timer"
        ;;
    check)
        test -s "$uptime_deadline"
        test "$(uptime_now)" -lt "$(cat "$uptime_deadline")"
        systemctl is-enabled --quiet "$name.timer"
        systemctl is-active --quiet "$name.timer"
        ;;
    tick)
        if [ ! -s "$uptime_deadline" ]; then
            start_count
        fi
        if [ "$(uptime_now)" -ge "$(cat "$uptime_deadline")" ]; then
            shutdown -h now
        fi
        ;;
    *)
        echo "$name: expected arm <Unix time>, check or tick" >&2
        exit 2
        ;;
esac
