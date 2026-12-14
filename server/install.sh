#!/usr/bin/env bash
# Install the runtime overlay from a checked-out production revision. No credentials are copied.
set -euo pipefail
cd "$(dirname "$0")/.."
mode=${1:-install}
[[ $mode == install || $mode == --check ]]
# systemd mounts these two sources read-only. Never grant the service user
# traversal of the parent containing provider and notification credentials.
for input in terminal reviewed-feed; do
    directory=/etc/quant-cb/$input
    [[ ! -L "$directory" ]] || { echo "Unexpected symlink: $directory" >&2; exit 1; }
    if [[ $mode == install && ! -e $directory ]]; then
        install -d -o root -g quant-cb -m 0750 "$directory"
    fi
    [[ -d "$directory" && $(stat -c '%U:%G:%a' "$directory") == 'root:quant-cb:750' ]] ||
        { echo "Expected root:quant-cb 0750: $directory" >&2; exit 1; }
done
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
if [[ -f /etc/quant-cb/board.env ]]; then
    test -s /etc/nginx/quant-cb.htpasswd
    if [[ $mode == install ]]; then
        install -d -m 2750 -o quant-cb -g www-data /var/lib/quant-cb-board
    fi
    test "$(stat -c '%U:%G:%a' /var/lib/quant-cb-board)" = 'quant-cb:www-data:2750'
    test "$(stat -c '%U:%G:%a' /etc/nginx/quant-cb.htpasswd)" = 'root:www-data:640'
    for file in index.html mark.svg board.css board.js; do
        publish_file "server/board/site/$file" "/opt/quant-cb/board/$file" 0644
    done
    publish_file server/board/limits.conf /etc/nginx/conf.d/quant-cb-limits.conf 0644
    for file in access routes; do
        publish_file "server/board/$file.conf" "/etc/nginx/snippets/quant-cb-$file.conf" 0644
    done
    nginx -t
    if [[ $mode == install ]]; then
        systemctl reload nginx
    else
        systemctl is-active --quiet nginx
        nginx -T 2>/dev/null | grep -F 'include /etc/nginx/snippets/quant-cb-routes.conf;' >/dev/null
    fi
fi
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
    systemd-analyze verify "${units[@]}" quant-cb@daily.service quant-cb@weekly.service quant-cb@monthly.service quant-cb-feishu@dispatch.service quant-cb-observations.service quant-cb-board.service quant-cb-board-health.service quant-cb-reserve.service
    systemctl enable --now "${units[@]}"
else
    for unit in "${units[@]}"; do
        systemctl is-enabled --quiet "$unit" && systemctl is-active --quiet "$unit" ||
            { echo "Inactive or disabled: $unit" >&2; exit 1; }
    done
    for unit in quant-cb@daily.service quant-cb-valuation-ready.service; do
        mounts=$(systemctl show "$unit" -p BindReadOnlyPaths --value)
        paths=$(systemctl show "$unit" -p Environment --value)
        for input in terminal reviewed-feed; do
            if [[ $input == terminal ]]; then
                [[ $unit == quant-cb@daily.service ]] || continue
                var=QUANT_CB_TERMINALS
            else
                var=QUANT_CB_REVIEWED_FEED
            fi
            dest=/run/quant-cb-inputs/$input
            [[ "$mounts" == *"/etc/quant-cb/$input:$dest"* && " $paths " == *" $var=$dest "* ]] ||
                { echo "Missing read-only input mapping for $unit: $input" >&2; exit 1; }
        done
    done
fi
echo "Verified quant-cb runtime files and ${#units[@]} scheduled units/socket."
