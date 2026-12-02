#!/usr/bin/bash
# dx4homelab: the image used to ship the community claude-desktop-unofficial package.
# Point an existing dock pin at the official app's desktop file instead of leaving
# a dead favorite. Runs once per user via ublue-user-setup.
source /usr/lib/ublue/setup-services/libsetup.sh

version-script claude-desktop-dock user 1 || exit 0

set -euo pipefail

old="'claude-desktop-unofficial.desktop'"
new="'com.anthropic.Claude.desktop'"
fav="$(gsettings get org.gnome.shell favorite-apps)"
[[ $fav == *"$old"* && $fav != *"$new"* ]] || exit 0
gsettings set org.gnome.shell favorite-apps "${fav//"$old"/"$new"}"
