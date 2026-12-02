#!/usr/bin/bash
# dx4homelab: Claude desktop's Cowork runs its tasks in a QEMU/KVM VM and needs
# /dev/kvm and /dev/vhost-vsock; Anthropic's docs require kvm group membership for the
# latter even where /dev/kvm is already usable. Runs as root at every login via
# ublue-privileged-setup (pkexec); idempotent, so it also covers users created later.
# Membership takes effect from the next login.
set -euo pipefail

user="$(getent passwd "${PKEXEC_UID:?}" | cut -d: -f1)"
[[ -n $user ]] || exit 0
id -nG "$user" | tr ' ' '\n' | grep -qx kvm && exit 0

# kvm is defined in /usr/lib/group (nss-altfiles); usermod only edits /etc/group.
grep -q '^kvm:' /etc/group || grep '^kvm:' /usr/lib/group >>/etc/group
usermod -aG kvm "$user"
echo "Added $user to kvm for Claude Cowork (effective at next login)"
