#!/usr/bin/bash
# dx4homelab: bake Anthropic's official Claude desktop app into the image.
#
# Anthropic publishes the Linux build (beta) only as a .deb in its apt repo, and
# documents Debian/Ubuntu as the supported targets. The package is a self-contained
# Electron app under /usr with no compiled-in Debian assumptions, so it is unpacked
# straight into the image here. Every build installs the newest version in the repo;
# /usr is read-only at runtime, so the image is the only update channel.
#
#   - Trust : Anthropic's signing key is committed at mods/claude-desktop/key.asc
#             (fingerprint 31DD DE24 DDFA B679 F42D 7BD2 BAA9 29FF 1A7E CACE) and used
#             from /ctx, never fetched from the host that serves the packages. The chain
#             is the one apt uses: signed (In)Release -> SHA256 of Packages -> SHA256 of
#             the .deb. Packages is fetched by hash so a repo publish mid-build cannot
#             mismatch. If upstream rotates the key the build fails: verify the new key
#             out of band before replacing the file.
#   - Script: the .deb's postinst is NOT run. Its useful parts (GNOME search provider,
#             MIME types, `ccd` link) are replicated below; the AppArmor profile and apt
#             repo/keyring registration do not apply to Fedora.
#   - RPM   : the files are untracked by rpm. When Anthropic ships an RPM (its
#             maintainer scripts already reference rpm-post/rpm-postun), replace this
#             with a dnf install.
#   - Cowork: needs the kvm group; privileged-setup hook installed below adds the
#             logging-in user. qemu-system-x86-core, edk2-ovmf, virtiofsd come from
#             the base image (gated below).
#
# Source of truth: mods/05-claude-desktop.sh + mods/claude-desktop/ — copied to
# build_files/dx/ and chained after 04-eclipse-ide.sh in build-dx.sh (both wired via
# customize-build.py).
set -xeuo pipefail

echo "::group:: ===$(basename "$0")=== Claude desktop (official .deb)"

PKG="claude-desktop"
SRC="${CLAUDE_DESKTOP_SRC:-/ctx/build_files/dx/claude-desktop}"
REPO="https://downloads.claude.ai/claude-desktop/apt/stable"
APPROOT="/usr/lib/$PKG"
case "$(uname -m)" in
  x86_64) ARCH=amd64 ;;
  aarch64) ARCH=arm64 ;;
  *) echo "ERROR: no $PKG build for $(uname -m)" >&2; exit 1 ;;
esac

test -s "$SRC/key.asc"
command -v ar gpgv
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
fetch() { curl -fsSL --retry 3 --retry-all-errors -o "$2" "$1"; }

# --- Verify: InRelease signature -> Packages hash -> .deb hash ---
gpg --batch --dearmor <"$SRC/key.asc" >"$WORK/keyring.gpg"
# Accept either signing form. The repo dropped InRelease on 2026-12-02; the one it
# brought back on 2026-12-18 carries a binary (sigclass 0x00) signature that no
# clearsign check can verify, while Release + Release.gpg verify. Either way the
# same pinned key must sign what is used.
# --output keeps only the signed body, so nothing outside the signature is parsed.
if fetch "$REPO/dists/stable/InRelease" "$WORK/InRelease" &&
  gpgv --keyring "$WORK/keyring.gpg" --output "$WORK/Release" "$WORK/InRelease"; then
  :
else
  echo "::warning::$PKG: InRelease missing or not verifiable, using Release + Release.gpg"
  rm -f "$WORK/Release"
  fetch "$REPO/dists/stable/Release" "$WORK/Release"
  fetch "$REPO/dists/stable/Release.gpg" "$WORK/Release.gpg"
  gpgv --keyring "$WORK/keyring.gpg" "$WORK/Release.gpg" "$WORK/Release"
fi
valid_until="$(sed -n 's/^Valid-Until: //p' "$WORK/Release")"
if (($(date -d "$valid_until" +%s) < $(date +%s))); then
  echo "ERROR: repo metadata expired at $valid_until (stale or replayed)" >&2
  exit 1
fi

INDEX="main/binary-$ARCH/Packages"
index_sha="$(awk -v f="$INDEX" '/^SHA256:/{s=1;next} /^[^ ]/{s=0} s && $3==f {print $1}' "$WORK/Release")"
[[ $index_sha =~ ^[0-9a-f]{64}$ ]]
fetch "$REPO/dists/stable/main/binary-$ARCH/by-hash/SHA256/$index_sha" "$WORK/Packages"
echo "$index_sha  $WORK/Packages" | sha256sum -c -

# Newest stanza for the package: "<version> <pool path> <sha256>".
read -r VERSION DEB_PATH DEB_SHA < <(
  awk -v RS= -v pkg="$PKG" '
    {
      split("", f); n = split($0, l, "\n")
      for (i = 1; i <= n; i++) { p = index(l[i], ": "); if (p) f[substr(l[i], 1, p - 1)] = substr(l[i], p + 2) }
      if (f["Package"] == pkg) print f["Version"], f["Filename"], f["SHA256"]
    }' "$WORK/Packages" | sort -V -k1,1 | tail -n1
)
[[ $DEB_PATH =~ ^pool/[A-Za-z0-9/._+~-]+\.deb$ && $DEB_SHA =~ ^[0-9a-f]{64}$ ]]
fetch "$REPO/$DEB_PATH" "$WORK/pkg.deb"
echo "$DEB_SHA  $WORK/pkg.deb" | sha256sum -c -

# --- Unpack data.tar into / ---
mkdir "$WORK/deb"
(cd "$WORK/deb" && ar x "$WORK/pkg.deb")
DATA="$(echo "$WORK"/deb/data.tar.*)"
test -f "$DATA"
tar -tf "$DATA" >"$WORK/files"
# Nothing may land outside /usr (or in /usr/local), where it would not survive into
# the deployed system, and nothing may replace a file the image already ships.
if grep -vE '^\./(usr/)?$' "$WORK/files" | grep -vE '^\./usr/(bin|lib|share)/'; then
  echo "ERROR: $PKG $VERSION installs outside /usr/{bin,lib,share} (see above)" >&2
  exit 1
fi
clobber=0
{ set +x; } 2>/dev/null   # one trace line per file otherwise
while IFS= read -r f; do
  [[ $f == */ ]] && continue
  if [[ -e /${f#./} || -L /${f#./} ]]; then
    echo "ERROR: $PKG would overwrite /${f#./}" >&2
    clobber=1
  fi
done <"$WORK/files"
set -x
((clobber == 0))
# Run as root, tar keeps owners and modes, including chrome-sandbox's setuid bit.
tar -xf "$DATA" -C / --no-overwrite-dir --keep-directory-symlink

# --- The parts of the .deb postinst that apply here ---
RES="$APPROOT/resources"
install -Dm0644 "$RES/gnome-search-provider/com.anthropic.Claude.search-provider.ini" \
  /usr/share/gnome-shell/search-providers/com.anthropic.Claude.search-provider.ini
install -Dm0644 "$RES/gnome-search-provider/com.anthropic.Claude.SearchProvider.service" \
  /usr/share/dbus-1/services/com.anthropic.Claude.SearchProvider.service
install -Dm0644 "$RES/linux-mime/com.anthropic.Claude.xml" \
  /usr/share/mime/packages/com.anthropic.Claude.xml
if [[ -x $RES/bin/ccd && ! -e /usr/bin/ccd ]]; then
  ln -s ../lib/claude-desktop/resources/bin/ccd /usr/bin/ccd
fi
# dnf's file triggers do this for RPM installs; files unpacked by hand need it done
# explicitly, or claude:// (sign-in callback) and the icon do not resolve.
update-mime-database /usr/share/mime
update-desktop-database /usr/share/applications
gtk-update-icon-cache -qf /usr/share/icons/hicolor

# Cowork: add the logging-in user to kvm (runs as root via ublue-privileged-setup).
install -Dm0755 "$SRC/50-claude-desktop-kvm.sh" \
  /usr/share/ublue-os/privileged-setup.hooks.d/50-claude-desktop-kvm.sh
# One-time move of an existing dock pin from the community package's desktop file.
install -Dm0755 "$SRC/50-claude-desktop-dock.sh" \
  /usr/share/ublue-os/user-setup.hooks.d/50-claude-desktop-dock.sh

# --- Build-time gates ---
test -x "/usr/bin/$PKG"
test -x "$APPROOT/claude-desktop"
test -u "$APPROOT/chrome-sandbox"       # setuid helper for Chromium's sandbox
desktop-file-validate /usr/share/applications/com.anthropic.Claude.desktop
# The .deb's Depends name Debian packages, so check the image provides the libraries.
if ldd "$APPROOT/claude-desktop" | grep 'not found'; then
  echo "ERROR: $PKG needs libraries the image does not ship (see above)" >&2
  exit 1
fi
# Cowork's VM backend (the .deb only Recommends these).
rpm -q qemu-system-x86-core edk2-ovmf virtiofsd

echo "Claude desktop $VERSION installed to $APPROOT ($(du -sh "$APPROOT" | cut -f1))"
echo "::endgroup::"
