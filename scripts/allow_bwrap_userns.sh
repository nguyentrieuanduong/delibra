#!/usr/bin/env bash
# Ubuntu 24.04: let bubblewrap create the user namespaces its sandbox needs.
#
# Ubuntu 24.04 sets kernel.apparmor_restrict_unprivileged_userns=1, and no AppArmor
# profile allows /usr/bin/bwrap a user namespace, so every bwrap sandbox fails with
# "loopback: Failed RTM_NEWADDR: Operation not permitted". Codex sandboxes its turns
# with bwrap, so Delibra refuses Codex there until this runs. Claude's research turns
# do not need it.
#
# This adds one AppArmor profile, /etc/apparmor.d/bwrap, that allows user namespaces for
# /usr/bin/bwrap only; the system-wide restriction stays on for every other program.
# Once per machine (the profile loads again at boot). Delibra's setup never runs it:
#
#     sudo scripts/allow_bwrap_userns.sh
#
# Undo: sudo rm /etc/apparmor.d/bwrap, then sudo apparmor_parser -R /usr/bin/bwrap or reboot.
set -euo pipefail

PROFILE=/etc/apparmor.d/bwrap
BWRAP=/usr/bin/bwrap
CONTENT='abi <abi/4.0>,
include <tunables/global>

profile bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,
  include if exists <local/bwrap>
}'

fail() { printf 'allow_bwrap_userns: %s\n' "$1" >&2; exit 1; }

[ "$(uname -s)" = Linux ] || fail "only for Linux"
[ "$(id -u)" -eq 0 ] || fail "run it with sudo: sudo scripts/allow_bwrap_userns.sh"
[ -x "$BWRAP" ] || fail "$BWRAP is missing: sudo apt-get install bubblewrap"
command -v apparmor_parser >/dev/null || fail "apparmor_parser is missing (AppArmor is not installed)"
[ -d /etc/apparmor.d ] || fail "/etc/apparmor.d is missing"

probe() {
    # As the user who ran sudo: that is who Delibra runs as.
    local user="${SUDO_USER:-root}"
    sudo -u "$user" "$BWRAP" --ro-bind / / --unshare-user --unshare-net -- /bin/true 2>/dev/null
}

if [ -e "$PROFILE" ]; then
    # Leading spaces do not matter to apparmor_parser; anything else is someone else's profile.
    same() { sed 's/^[[:space:]]*//'; }
    [ "$(same < "$PROFILE")" = "$(printf '%s\n' "$CONTENT" | same)" ] \
        || fail "$PROFILE exists with other content; not changed"
    printf 'The profile is already in %s.\n' "$PROFILE"
else
    printf '%s\n' "$CONTENT" > "$PROFILE"
    chmod 644 "$PROFILE"
    printf 'Wrote %s.\n' "$PROFILE"
fi
apparmor_parser -r "$PROFILE"
if probe; then
    printf 'bubblewrap can create a sandbox now.\n'
else
    fail "bubblewrap still cannot create a sandbox; see README, Platforms"
fi
