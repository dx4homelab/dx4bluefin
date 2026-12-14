#!/usr/bin/bash
#
# 01-custom-dx4homelab.sh — dx4homelab custom image-build steps.
# Invoked from build-dx.sh right after 00-dx.sh (wired in by mods/customize-build.py).
#
# Currently installs: AWS WickrGov, natively, by extracting its snap — snapd is NOT
# used at runtime (snapd + ostree /var/home can't run confined app snaps). The Wickr
# client is a self-contained Qt 6 / QtWebEngine app with a bundled FIPS OpenSSL;
# we unpack it into /usr/lib (NOT /opt — the Containerfile relinks /opt -> /var/opt),
# supply the two libs Fedora can't (libapparmor from the core24 base; a libbz2 soname
# symlink), and ship a launcher that uses host Mesa with software rendering (hardware
# EGL is unreliable for the extracted app; software is fine for a messaging client).
#
set -ouex pipefail

ARCH="x86_64-linux-gnu"
APPROOT="/usr/lib/awswickrgov"          # baked, read-only at runtime; survives image rebases
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# Build-time tools (present in the image already; ensure regardless).
dnf -y install squashfs-tools jq

# Resolve a snap's stable amd64 download URL from the public store API (no snapd, no auth),
# then fetch it with retries (transient TLS/CDN drops happen) via a local cache keyed by the
# revisioned filename, so a flaky network or a re-run does not re-pull ~1 GB.
SNAP_CACHE="${SNAP_CACHE:-/var/tmp/dx4homelab-snapcache}"
CURL_RETRY=(--retry 5 --retry-delay 3 --retry-all-errors --connect-timeout 30)
snap_dl() {
  local name="$1" out="$2" url="" cache info="$WORK/$1.info.json" try
  # The store now and then answers with a body that is not JSON. curl's own retries
  # cannot cover that, and piping curl into jq made it worse: once jq died on the bad
  # body every curl retry failed writing to the closed pipe (exit 23). So fetch to a
  # file and retry fetch + parse together.
  for try in 1 2 3 4 5; do
    # first() inside jq, not `| head -1`: an early-exiting pipe reader SIGPIPEs the
    # writer, which pipefail turns into a build-killing 141.
    if curl -fsSL "${CURL_RETRY[@]}" -H 'Snap-Device-Series: 16' -o "$info" \
          "https://api.snapcraft.io/v2/snaps/info/${name}?fields=download" \
       && url="$(jq -r 'first(.["channel-map"][]
               | select(.channel.name=="stable" and .channel.architecture=="amd64")
               | .download.url) // empty' "$info")" \
       && [ -n "$url" ]; then
      break
    fi
    url=""
    echo "snap_dl: no usable store answer for ${name} (attempt ${try}/5)" >&2
    sleep $((try * 5))
  done
  test -n "$url"
  mkdir -p "$SNAP_CACHE"
  cache="$SNAP_CACHE/$(basename "$url")"
  if [ -s "$cache" ] && unsquashfs -s "$cache" >/dev/null 2>&1; then
    echo "snap_dl: using cached $(basename "$cache")"
  else
    curl -sSL "${CURL_RETRY[@]}" -o "$cache.part" "$url"
    unsquashfs -s "$cache.part" >/dev/null     # verify it is a valid squashfs before trusting it
    mv -f "$cache.part" "$cache"
  fi
  cp -f "$cache" "$out"
}

# --- 1. Fetch + unpack the WickrGov app ---
snap_dl awswickrgov "$WORK/wickr.snap"
rm -rf "$APPROOT"
unsquashfs -q -n -d "$APPROOT" "$WORK/wickr.snap"
# The bundled Qt dir is versioned (opt/Qtqt692 -> opt/Qtqt6111 ...) and moves with each
# Qt bump, so take it from the snap's own QT_BASE_DIR rather than hardcoding it.
QTREL="$(sed -n 's|^ *QT_BASE_DIR: *\$SNAP/||p;T;q' "$APPROOT/meta/snap.yaml")"
test -n "$QTREL"
test -d "$APPROOT/$QTREL/lib"

# --- 2. libapparmor.so.1: Fedora ships none; take it from the core24 base.
# Selective extraction following the symlink to its versioned target. A FULL core24
# extraction would try to mknod /dev/* nodes, which the unprivileged image-build
# container cannot do (it fails the build); -follow-symlinks also avoids hardcoding
# the lib version (it differs per core24 revision, e.g. .1.17.1 vs .1.17.2).
snap_dl core24 "$WORK/core24.snap"
unsquashfs -q -n -follow-symlinks -d "$WORK/core24" "$WORK/core24.snap" "/usr/lib/$ARCH/libapparmor.so.1"
cp -a "$WORK/core24/usr/lib/$ARCH/"libapparmor.so.1* "$APPROOT/usr/lib/$ARCH/"

# --- 3. libbz2.so.1.0 (Debian soname) -> Fedora's libbz2.so.1 ---
# awk must consume ALL of ldconfig's output: an early `exit` SIGPIPEs ldconfig
# (~100s of KB > the 64K pipe buffer) and pipefail kills the build with 141 —
# racy, so it only bites on some runs.
host_bz2="$(ldconfig -p | awk '!v && /libbz2.so.1 /{v=$NF} END{print v}')"
ln -sf "${host_bz2:-/lib64/libbz2.so.1}" "$APPROOT/usr/lib/$ARCH/libbz2.so.1.0"

# --- 4. Remove the bundled Mesa/GL stack so host GL (software) is used ---
GLD="$APPROOT/usr/lib/$ARCH"
for pat in 'libEGL*' 'libGLX*' 'libGL.so*' 'libGLdispatch*' 'libOpenGL*' \
           'libgbm*' 'libglapi*' 'libgallium*' 'libdrm*' 'libvulkan*'; do
  for f in $GLD/$pat; do [ -e "$f" ] && rm -f "$f"; done
done
rm -rf "$GLD/dri"

# --- 4b. Spell check: WickrClientSdk::configureWEB() unconditionally sets
# QTWEBENGINE_DICTIONARIES_PATH=applicationDirPath()+"/qtwebengine_dictionaries", but calls
# it before QApplication exists, so the path is "/qtwebengine_dictionaries" (an env override
# in the wrapper gets clobbered). Point that root path at the bundled .bdic files.
ln -sfn "$APPROOT/usr/bin/qtwebengine_dictionaries" /qtwebengine_dictionaries
[ -d /qtwebengine_dictionaries ] || echo "WARNING: WickrGov dictionaries moved; spell check will be off" >&2

# --- 5. Launcher wrapper (the recipe validated on the workstation) ---
cat > /usr/bin/awswickrgov <<'WRAP'
#!/usr/bin/bash
SNAP=/usr/lib/awswickrgov
ARCH=x86_64-linux-gnu
export QT_BASE_DIR="$SNAP/@QTREL@" QTDIR="$SNAP/@QTREL@"
export QT_PLUGIN_PATH="$QT_BASE_DIR/plugins" QML2_IMPORT_PATH="$QT_BASE_DIR/qml"
export LD_LIBRARY_PATH="$QT_BASE_DIR/lib:$SNAP/usr/lib/$ARCH:$SNAP/usr/lib/$ARCH/pulseaudio:$SNAP/usr/lib/$ARCH/libproxy:$SNAP/lib/$ARCH:$SNAP/usr/lib"
export OPENSSL_MODULES="$SNAP/fips" OPENSSL_CONF="$SNAP/fips/openssl.cnf"
export QTWEBENGINE_DISABLE_SANDBOX=1 ALWAYS_USE_PULSEAUDIO=1
# Host Mesa, software rendering (hardware EGL is unreliable for the extracted app).
export __EGL_VENDOR_LIBRARY_DIRS=/usr/share/glvnd/egl_vendor.d
export LIBGL_DRIVERS_PATH=/usr/lib64/dri
export QT_QUICK_BACKEND=software QMLSCENE_DEVICE=softwarecontext LIBGL_ALWAYS_SOFTWARE=1
export QTWEBENGINE_CHROMIUM_FLAGS="--disable-gpu --disable-gpu-compositing ${QTWEBENGINE_CHROMIUM_FLAGS:-}"
export XDG_DATA_DIRS="$SNAP/usr/share:$SNAP/share:${XDG_DATA_DIRS:-/usr/share}"
export PATH="$QT_BASE_DIR/bin:$SNAP/usr/bin:$PATH"
exec "$SNAP/usr/bin/AWSWickrGov" "$@"
WRAP
sed -i "s|@QTREL@|$QTREL|g" /usr/bin/awswickrgov
chmod +x /usr/bin/awswickrgov

# --- 6. Desktop entry + icon ---
icon_src="$APPROOT/meta/gui/awswickrgov.png"
[ -f "$icon_src" ] || icon_src="$APPROOT/meta/gui/icon.png"
install -Dm644 "$icon_src" /usr/share/pixmaps/awswickrgov.png
cat > /usr/share/applications/awswickrgov.desktop <<'DESK'
[Desktop Entry]
Version=1.0
Type=Application
Name=AWS WickrGov
GenericName=Secure Messenger
Comment=Secure messaging for teams (AWS WickrGov)
Exec=/usr/bin/awswickrgov %u
Icon=awswickrgov
Terminal=false
Categories=Network;InstantMessaging;
MimeType=x-scheme-handler/awswickrgov;
StartupWMClass=AWSWickrGov
DESK

# --- 7. Assert every library the app links is satisfied; fail the build loudly if not ---
APP_LD="$APPROOT/$QTREL/lib:$APPROOT/usr/lib/$ARCH:$APPROOT/usr/lib/$ARCH/pulseaudio:$APPROOT/usr/lib/$ARCH/libproxy:$APPROOT/lib/$ARCH:$APPROOT/usr/lib"
missing="$(LD_LIBRARY_PATH="$APP_LD" ldd "$APPROOT/usr/bin/AWSWickrGov" 2>/dev/null | awk '/not found/{print $1}' | sort -u | tr '\n' ' ')"
if [ -n "$missing" ]; then
  echo "ERROR: AWS WickrGov has unmet libraries on this image: $missing" >&2
  exit 1
fi

echo "AWS WickrGov installed natively to $APPROOT ($(du -sh "$APPROOT" | cut -f1))"

# --- 8. Fleet monitoring kit: enable the units baked via EXTRA_FILE_COPIES ---
# nvme-watch (kernel-log PCIe/NVMe dropout watcher -> ntfy) and smartd
# (media/wear/temp -> ntfy) are unconditional. podman.socket is what the
# beszel-agent quadlet mounts for container metrics; the agent itself stays
# inert until /etc/beszel/agent.env is provisioned per host (see
# agent.env.example), so enabling the socket here costs nothing on
# un-provisioned machines.
systemctl enable nvme-watch.service smartd.service podman.socket

# --- 9. Installer ISO: keep Fedora's own repos visible in /etc/yum.repos.d ---
# Fedora 45+ ships fedora*.repo in /usr/share/dnf5/repos.d and leaves /etc/yum.repos.d
# to third-party repos, every one of which this build disables. bootc-image-builder
# depsolves the installer from <image>/etc/yum.repos.d alone, so the ISO build stopped
# with "NoReposError: There are no enabled repositories". Link the distro files back in.
# Relative links on purpose: the builder reads them through a mount of the image, where
# an absolute target would point into the builder's own root. dnf still lists each repo
# once. No-op on releases that keep the files in /etc/yum.repos.d.
for repo in fedora fedora-updates; do
  if [ -e "/usr/share/dnf5/repos.d/$repo.repo" ] && [ ! -e "/etc/yum.repos.d/$repo.repo" ]; then
    ln -s "../../usr/share/dnf5/repos.d/$repo.repo" "/etc/yum.repos.d/$repo.repo"
  fi
done

# --- 10. Signed updates: trust our own OS images in the container signing policy ---
# The build workflow signs every bluefin-dx* digest with SIGNING_SECRET (legacy .sig
# tags, which containers/image reads). Add policy.json entries for our two OS image
# repositories so a host can track them as ostree-image-signed, which image-info.json,
# `ujust rebase-helper` and ublue-rollback-helper already assume. The key and the
# registries.d file arrive via EXTRA_FILE_COPIES. Patched rather than replaced, because
# upstream vendors policy.json and changes it. Scoped per repository, not to
# ghcr.io/dx4homelab: other images there (eclipse-box) are unsigned and would be rejected.
DX_KEY=/usr/lib/pki/containers/dx4homelab.pub
test -s "$DX_KEY"
test -s /etc/containers/registries.d/dx4homelab.yaml
jq --arg key "$DX_KEY" '
  {type: "sigstoreSigned", keyPath: $key, signedIdentity: {type: "matchRepository"}} as $rule
  | .transports.docker["ghcr.io/dx4homelab/bluefin-dx"] = [$rule]
  | .transports.docker["ghcr.io/dx4homelab/bluefin-dx-nvidia-open"] = [$rule]
' /etc/containers/policy.json >"$WORK/policy.json"
install -m 0644 "$WORK/policy.json" /etc/containers/policy.json
