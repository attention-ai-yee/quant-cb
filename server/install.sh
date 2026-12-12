#!/usr/bin/env bash
# Install the runtime overlay from a checked-out production revision. No credentials are copied.
set -euo pipefail
cd "$(dirname "$0")/.."
mode=${1:-install}
[[ $mode == install || $mode == --check ]]
publish_file() {
    local src=$1 dst=$2 perm=$3
    if [[ $mode == install ]]; then
        install -D -o root -g root -m "$perm" "$src" "$dst"
    else
        cmp -s "$src" "$dst" && [[ $(stat -c '%U:%G:%a' "$dst") == "root:root:${perm#0}" ]] ||
            { echo "Deployment mismatch: $dst" >&2; exit 1; }
    fi
}
for folder in alerts continuity public_backup; do
    for file in server/"$folder"/*.py; do
        publish_file "$file" "/opt/quant-cb/${folder/_/-}/${file##*/}" 0644
    done
done
publish_file server/alerts/dispatch-feishu /opt/quant-cb/alerts/dispatch-feishu 0755
publish_file ops/publish_relay.py /opt/quant-cb/publisher/publish_relay.py 0644
for tree in ops/systemd server/systemd; do
    while IFS= read -r file; do
        publish_file "$file" "/etc/systemd/system/${file#"$tree"/}" 0644
    done < <(find "$tree" -type f | sort)
done
timers=(daily weekly monthly registration valuation-ready result-notify provider-health notice-backup public-quotes public-compare incident-retry)
units=(quant-cb-publish.socket)
for timer in "${timers[@]}"; do units+=("quant-cb-$timer.timer"); done
if [[ $mode == install ]]; then
    install -d -m 0700 -o quant-cb -g quant-cb /var/lib/quant-cb-incidents
    systemctl daemon-reload
    systemd-analyze verify "${units[@]}" quant-cb@daily.service quant-cb@weekly.service quant-cb@monthly.service quant-cb-feishu@dispatch.service quant-cb-observations.service
    systemctl enable --now "${units[@]}"
else
    for unit in "${units[@]}"; do
        systemctl is-enabled --quiet "$unit" && systemctl is-active --quiet "$unit" ||
            { echo "Inactive or disabled: $unit" >&2; exit 1; }
    done
fi
echo "Verified quant-cb runtime files and ${#units[@]} scheduled units/socket."
