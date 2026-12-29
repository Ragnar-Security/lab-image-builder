#!/bin/sh
# Keep an EC2 build's shutdown deadline across create-image's forced reboot.
set -eu

state=/var/lib/image-build-expiry
service=/etc/systemd/system/image-build-expiry.service
timer=/etc/systemd/system/image-build-expiry.timer

instance_id() {
    token="$(curl --fail --silent --show-error --max-time 5 --request PUT \
        --header 'X-aws-ec2-metadata-token-ttl-seconds: 60' \
        http://169.254.169.254/latest/api/token)"
    curl --fail --silent --show-error --max-time 5 \
        --header "X-aws-ec2-metadata-token: $token" \
        http://169.254.169.254/latest/meta-data/instance-id
}

case "${1:-}" in
    arm)
        install -d -m 0700 "$state"
        instance_id > "$state/owner"
        date -u -d '+75 minutes' +%s > "$state/deadline"
        chmod 0600 "$state/owner" "$state/deadline"
        cat > "$service" <<'EOF'
[Unit]
Description=Shut down an expired image build VM
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/image-build-expiry tick
EOF
        cat > "$timer" <<'EOF'
[Unit]
Description=Check the image build VM deadline after every boot

[Timer]
OnBootSec=1min
OnUnitActiveSec=1min

[Install]
WantedBy=timers.target
EOF
        systemctl daemon-reload
        systemctl enable --now image-build-expiry.timer
        "$0" check
        ;;
    check)
        test -s "$state/owner"
        test -s "$state/deadline"
        test "$(instance_id)" = "$(cat "$state/owner")"
        test "$(date -u +%s)" -lt "$(cat "$state/deadline")"
        systemctl is-enabled --quiet image-build-expiry.timer
        systemctl is-active --quiet image-build-expiry.timer
        ;;
    tick)
        current="$(instance_id)" || exit 0
        if [ "$current" != "$(cat "$state/owner")" ]; then
            # A clone has a different instance ID. It must never inherit the
            # build VM's shutdown; remove the one-use timer on its first boot.
            systemctl disable --now image-build-expiry.timer
            rm -f "$timer" "$service" "$state/owner" "$state/deadline" "$0"
            systemctl daemon-reload
            exit 0
        fi
        if [ "$(date -u +%s)" -ge "$(cat "$state/deadline")" ]; then
            shutdown -h now
        fi
        ;;
    *)
        echo 'image-build-expiry: expected arm, check or tick' >&2
        exit 2
        ;;
esac
