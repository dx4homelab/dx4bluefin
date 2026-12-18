# dx4homelab/bluefin readme

## this repo used to maintain all my desktops

## How changes are made here (the MODS pattern)

Everything outside `mods/` and `.github/` is **generated**. On any push touching
`mods/**` (and every Friday 07:00 UTC), `.github/workflows/mods.yml`:

1. wipes the tree and clones upstream `ublue-os/bluefin` `main` HEAD over it,
2. copies `mods/customize-build.py` to `build_files/mods/` and runs it with
   `--apply-defaults --write` (applies `ADDITION_LIST`, `REMOVAL_LIST`,
   `LINE_MODS`, `EXTRA_FILE_COPIES`, DNF exclusions),
3. commits the result and dispatches the `stable` and `latest` image builds —
   unless the push only touched files that cannot change the image
   (`mods/build-disk.yml`, `mods/disk_config/`, `mods/README.md`, `mods/aws/`,
   `mods/mods.yml`, `mods/legacy-scripts/`). Then no image is rebuilt; if ISO
   files were among them, `build-disk.yml` is dispatched instead and rebuilds
   all four ISOs from the images already published. Scheduled and manual runs
   always rebuild both images.

> **Never fix only `build_files/`** — the next sync overwrites it. Make the
> change in `mods/customize-build.py`, `cp` it to `build_files/mods/`, and
> optionally hand-apply the same change to `build_files/` for immediate
> consistency. Note `reusable-build.yml` has `cancel-in-progress: true`: a
> push to `mods/**` cancels any in-flight image builds.

Verify a mods change before pushing by simulating CI locally:

```bash
git clone --depth 1 https://github.com/ublue-os/bluefin.git /tmp/sim && cd /tmp/sim
rm -rf mods && cp -r ~/workspaces/homelab/dx4bluefin/mods ./mods
mkdir -p build_files/mods && cp mods/customize-build.py build_files/mods/
python3 build_files/mods/customize-build.py --apply-defaults --write
find build_files -name '*.sh' -exec bash -n {} \;
diff -rq build_files ~/workspaces/homelab/dx4bluefin/build_files  # identical, modulo upstream drift
```

`apply_line_mods` is drift-hardened (since 2026-06-12): deletions are
all-or-nothing (each delete line must match exactly once, or none at all for
idempotent re-runs), and a missing anchor with pending insertions raises
instead of silently dropping the customization. A failed MODS run is the
signal that upstream changed and a `LINE_MODS` entry needs updating.

### Fedora rollover: base image pins

`just build` refuses to run without a `silverblue-main-<fedora version>` entry
in `image-versions.yml`. When ublue's `base-main:latest` moves to a new Fedora
release before upstream Bluefin pins it, every `latest` build fails with
`No digest pinned for silverblue-main-<version>`. `EXTRA_BASE_IMAGE_PINS` in
`customize-build.py` lists versions to pin ourselves: at each sync the current
digest of `ghcr.io/ublue-os/silverblue-main:<version>` is resolved with
`skopeo` and added, unless upstream already ships the entry. Remove a version
from the list once upstream has it. This only unblocks the build — the rest of
upstream's scripts may still not be ready for the new release.

## ISO downloads (build-disk.yml)

ISOs are built for four images: `bluefin-dx` and `bluefin-dx-nvidia-open`,
each on the `stable` and `latest` streams. They are rebuilt automatically
whenever the **"Build dx4homelab/bluefin/dx Stable"** or **"... Latest"** image
workflow completes successfully on `main` (`workflow_run` trigger — so after
every Friday MODS run, which dispatches both, and after any push to `mods/**`).
The `select` job picks the two flavors of the stream that just finished, so a
stable image build never rebuilds the latest ISOs and vice versa; a
`workflow_dispatch` with "Upload to S3" builds the chosen `streams` input
(default: all four). Either way each ISO lands in the `dx4homelab` bucket under
`iso/bootiso/` as `<flavor>-<YYYYMMDD>-<short sha>.iso` plus a matching
`.sha256`, e.g.

    https://dx4homelab.s3.us-east-2.amazonaws.com/iso/bootiso/bluefin-dx-stable-20260914-c5860c9.iso
    https://dx4homelab.s3.us-east-2.amazonaws.com/iso/bootiso/bluefin-dx-nvidia-open-latest-20260914-c5860c9.iso

Objects under `iso/*` are **publicly readable by exact key** (bucket policy
grants anonymous `s3:GetObject`); listing is not public, so the bucket root
shows AccessDenied in a browser and unknown keys return 403. Only the
`bootiso/` directory is uploaded — the bootc-image-builder manifest JSON is
never published. After each upload the workflow prunes to the newest
`ISO_KEEP` (4) revisions **per flavor** (the listing is narrowed to the
`<flavor>-` key prefix, so one flavor's build never prunes another's); this
needs `s3:DeleteObject` on `iso/bootiso/*`, which is the
`PruneOldIsoRevisions` statement in
`mods/aws/github-upload-iso-policy.json` (apply with
`aws iam create-policy-version --policy-arn arn:aws:iam::199715917706:policy/github-upload-iso-policy --policy-document file://mods/aws/github-upload-iso-policy.json --set-as-default`).
At ~8.5 GiB per ISO that is up to 16 ISOs (~140 GB) in the bucket.

Every run posts the link, size, checksum and image digest of each ISO it built
to the rolling **"ISO downloads (weekly build)"** issue (label `iso-download`).
The body holds the newest ISO of **every** flavor, one
`<!-- iso:<flavor> -->` section each, in fixed order (stable main, stable
nvidia-open, latest main, latest nvidia-open); the `publish` job replaces only
the sections it rebuilt and keeps the rest, and is serialized by a concurrency
group because the stable- and latest-triggered runs finish minutes apart.
Every run also adds a comment (linking the image build that triggered it) with
an `@dx4homelab` mention so GitHub emails the notification. If the issue is
closed, the next build opens a fresh one. Pre-signed URLs were deliberately not
used: URLs signed with the OIDC role's temporary credentials die with the 1 h
session.

## Eclipse IDE (04-eclipse-ide.sh)

The dx image bakes Eclipse IDE (EPP **jee** package) with **Subclipse 4.3.4**
(JavaHL adapter, Revision Graph) and **EGit** into `/usr/lib/eclipse`, launched as
`/usr/bin/eclipse`. It runs as a read-only *shared install*: per-user config
and any plugins a user adds live in `~/.eclipse`.

- **Updates come with the image only.** Every build takes the current EPP
  release from `release.xml` (quarterly: Mar/Jun/Sep/Dec), so a new release
  lands with the next Friday build. If `release.xml` names a release whose
  files are not published yet (it flips a few days early), the build uses
  the newest published one and logs a warning. Eclipse's own weekly update check is
  disabled (`org.eclipse.equinox.p2.ui.sdk.scheduler/enabled=false`):
  updates it installed would land in `~/.eclipse`, drift from the image and
  trigger the "shared installation has changed" migration on every upgrade.
  If a new release breaks Subclipse, `bootc rollback`; to hold a release,
  set `EPP_RELEASE=2026-09/R` in the script.
- **JavaHL swap.** Subclipse is unmaintained; its newest adapter bundles
  JavaHL **1.14** Java classes, which crash the JVM against Fedora's native
  `libsvnjavahl` **1.15** (`terminate called after throwing an instance of
  'Java::SignalExceptionThrown'`). The script replaces
  `lib/javahl-*.jar` inside the adapter bundle with the image's
  `/usr/share/java/svn-javahl.jar`, so the Java and native halves always come
  from the same RPM. On a stock (unswapped) Subclipse the same mismatch also
  shows up without a crash: Revision Graph fails with "An internal error
  occurred during: Calculating graph information" / `NoSuchMethodError:
  <init>` at `SVNClient.info(Native Method)`.
- **X11 by default.** `/usr/bin/eclipse` is a wrapper that sets
  `GDK_BACKEND=x11` unless already set. On native Wayland, clicking a
  perspective or view tab can start a part drag whose button release SWT
  never receives, freezing the UI in `DnDManager.startDrag`. Try Wayland with
  `GDK_BACKEND=wayland eclipse`. NVIDIA PRIME variables are deliberately not
  set: they break GLX on machines without an NVIDIA GPU.
- **Fixed default workspace.** The wrapper also passes
  `-data ~/eclipse-workspace` unless `-data` is given. Each Eclipse release
  gets a new `~/.eclipse/org.eclipse.platform_<ver>_*` configuration, which
  forgets the remembered workspace and brings the chooser back; picking a
  folder with an old `.metadata` there (e.g. one pinned to the Light theme on
  a dark GTK theme: white tree text on a light background) looks like a broken
  upgrade. Use `eclipse -data <dir>` or File > Switch Workspace for another
  workspace.
- **Hash pins.** subclipse.github.io publishes no checksums or signatures.
  The six Subclipse jars are SHA-256 pinned (step 2b); each was committed
  once to `subclipse/updates` (2021/2023) and never changed, so the pins
  should never need a bump. A pin failure means the update site changed —
  investigate before re-pinning.
- **Alternative considered:** Subversive 5.1 (Eclipse, maintained, checksummed)
  + ArSysOp SVNKit connector (PGP-signed). Rejected for now: its pure-Java
  protocol stack bundles Apache SSHD 2.11 (Terrapin, CVE-2023-48795),
  BouncyCastle 1.77 and trilead-ssh2, whereas JavaHL uses Fedora's patched
  native Subversion/serf/OpenSSL. `git svn` + EGit is the leanest option
  where the SVN workflow allows it.

### Optional: a second Eclipse in a distrobox (not set up, not tested)

Only worth it to run a *different* Eclipse next to the baked one — e.g. a
pinned older release for a legacy project, or trying the next release before
it reaches the image. Flatpak is not an option: Flathub has no jee build, and
the sandbox can't reach the host's `libsvnjavahl` (Subclipse) or host
JDKs/Maven/podman.

The same build script works in a Fedora box (it only needs `dnf`, `curl`,
`python3`, `desktop-file-utils` and `subversion-javahl`; the box also needs
`gtk3` for SWT, and optionally `webkit2gtk4.1` for the internal browser and
Javadoc hovers):

```bash
distrobox create --name eclipse --image registry.fedoraproject.org/fedora-toolbox:44
distrobox enter eclipse -- sudo dnf -y install subversion-javahl desktop-file-utils \
  python3 gtk3 webkit2gtk4.1
# To pin a release or package, put e.g. EPP_RELEASE=2026-06/R EPP_PACKAGE=java after sudo.
distrobox enter eclipse -- sh -c 'curl -fsSLo /tmp/04-eclipse-ide.sh \
  https://raw.githubusercontent.com/dx4homelab/dx4bluefin/main/mods/04-eclipse-ide.sh \
  && sudo bash /tmp/04-eclipse-ide.sh'
# Own workspace: both installs default to ~/eclipse-workspace, and a workspace
# is locked while open and gets its metadata upgraded by newer releases.
distrobox enter eclipse -- distrobox-export --app eclipse \
  --extra-flags "-data $HOME/eclipse-workspace-box"
```

Gotchas:

- **Updates are manual.** Re-run the script line to move to the current
  release (it wipes and reinstalls `/usr/lib/eclipse` in the box).
- **Re-run the script after any `dnf upgrade` that bumps `subversion`** in the
  box: the swapped JavaHL jar must match the box's native library, or the
  `Java::SignalExceptionThrown` JVM crash returns.
- Per-user state doesn't collide: `~/.eclipse/<product>_<version>_<hash>_…`
  is keyed by install path, and the exported launcher is suffixed
  "(on eclipse)".
- If this gets used regularly, promote it to a CI-built image instead
  (`FROM fedora-toolbox:44`, `COPY` + `RUN` the script, push to GHCR, then
  `distrobox create --image ghcr.io/dx4homelab/eclipse-box`). The keyring PAT
  lacks `workflow` scope; push the new workflow via `gh auth git-credential`.

## Claude desktop (05-claude-desktop.sh)

The dx image bakes Anthropic's official Claude desktop app (Linux beta), launched
as `/usr/bin/claude-desktop` ("Claude" in the app grid) from `/usr/lib/claude-desktop`.
Anthropic publishes it only as a `.deb` in its apt repo and lists Debian/Ubuntu as
the supported targets, so the build verifies the package the way apt would and
unpacks it into the image. It replaces the community `claude-desktop-unofficial`
RPM ([aaddrick/claude-desktop-debian](https://github.com/aaddrick/claude-desktop-debian)),
which was a repackaging of the same build; `~/.config/Claude` is shared, so sign-in
and settings carry over.

- **Updates come only from the image.** Each build installs the newest version
  in the repo, so a new release lands with the next image build. A bad release
  lands the same way: `bootc rollback` returns to the previous deployment.
- **Trust.** Anthropic's key is committed at `mods/claude-desktop/key.asc`
  (fingerprint `31DD DE24 DDFA B679 F42D 7BD2 BAA9 29FF 1A7E CACE`) rather than
  fetched at build time. Chain: signed `InRelease`, or `Release` + `Release.gpg` when `InRelease` is missing or does not verify (with its `Valid-Until`) →
  SHA256 of `Packages` (fetched by hash) → SHA256 of the `.deb`. A key rotation
  upstream fails the build: verify the new key out of band before replacing the file.
- **No maintainer scripts run.** The postinst's GNOME search provider, MIME types
  and `ccd` link are replicated in 05; its AppArmor profile and apt-repo
  registration do not apply. Files are not tracked by rpm. Switch to `dnf install`
  once Anthropic ships an RPM.
- **Build gates:** every path under `/usr/{bin,lib,share}`; nothing overwrites a
  file the image already ships; the setuid `chrome-sandbox` is intact; every shared
  library resolves (the `.deb` depends on Debian package names); Cowork's
  `qemu-system-x86-core`, `edk2-ovmf` and `virtiofsd` are in the image.
- **Cowork / kvm group.** Cowork runs tasks in a QEMU/KVM VM and needs the `kvm`
  group for `/dev/vhost-vsock`. The privileged-setup hook
  `50-claude-desktop-kvm.sh` adds the logging-in user at every login (no-op once
  done); the membership applies from the following login.
- **Dock pin.** `50-claude-desktop-dock.sh` (user-setup, runs once) moves a
  `claude-desktop-unofficial.desktop` favorite to `com.anthropic.Claude.desktop`.
- **Not on Linux yet:** Computer Use, dictation; the Quick Entry hotkey needs the
  GlobalShortcuts portal on Wayland.

## Signed updates (container signing policy)

Every published `bluefin-dx` and `bluefin-dx-nvidia-open` digest is signed with
`SIGNING_SECRET`. The image trusts that key for those two repositories:
`/usr/lib/pki/containers/dx4homelab.pub` (= `mods/cosign.pub`),
`/etc/containers/registries.d/dx4homelab.yaml`, and two entries that
`01-custom-dx4homelab.sh` (section 10) adds to `/etc/containers/policy.json`.
Other `ghcr.io/dx4homelab` images (`eclipse-box`) are not covered, because they are not signed.

Once a host runs an image that has the policy, move it to verified updates once:

```bash
sudo rpm-ostree rebase ostree-image-signed:docker://ghcr.io/dx4homelab/bluefin-dx-nvidia-open:latest
```

(use your own image and tag). From then on an update whose digest has no valid
signature fails with `Source image rejected` instead of installing. To go back,
rebase to `ostree-unverified-registry:` with the same image.

## Remote desktop (ujust setup-remote-desktop / rdp-add-host / rdp-connect)

Pixel-exact RDP between dx4bluefin machines, using the stock `gnome-remote-desktop`
(g-r-d) as server and the FreeRDP flatpak (`sdl-freerdp`) as client. Recipes live in
`mods/just/60-dx4homelab.just`.

| Recipe | Where | Does |
|---|---|---|
| `ujust setup-remote-desktop [enable\|disable\|status]` | host | 3389 = GDM remote login (own session, sized to the client window at its scale); 3390 = live session (mirror of the primary monitor, input enabled). Per-host self-signed TLS (SAN: host, host.lan, Tailscale name/IP), user `rdp` + password. |
| `ujust rdp-add-host HOST` | client | Stores the RDP password in the GNOME keyring, pins both TLS fingerprints in `~/.config/dx4homelab/rdp-hosts.conf` (fetched over ssh if possible), installs `com.freerdp.FreeRDP`. |
| `ujust rdp-connect HOST [login\|session]` | client | `/gfx:RFX`, 32 bpp, `/network:lan`, `/scale-desktop` = this display's scale, `/dynamic-resolution` for login. Arguments (incl. password) go via stdin, never argv. Env: `RDP_CODEC=AVC444`, `RDP_ADDR=<tailscale name>`, `RDP_SCALE`, `RDP_SIZE`. |

**Why RemoteFX, not H.264.** Measured 2026-11-08 on g-r-d 50.2 against the host's
pre-encode frame (Mutter ScreenCast), share of text-edge pixels off by >32 levels:
RemoteFX 0.00 % (minis4dx) / 0.03 % (fury4dx); AVC444 0.79 % / 3.86 %; AVC420 4.55 %.
Geometry is exact (0 px shift, client draws remote pixels 1:1 on a 2x monitor). Not
bit-exact: every codec shows a uniform ~1-level colour bias (AVC range signalling is
fixed upstream in g-r-d 51.0). Mirror mode is only 1:1 when the client screen is at
least as large as the host's primary monitor.

**g-r-d 50.2 workarounds baked into the recipe** (re-check on 51+):
`grdctl rdp set-credentials` segfaults in user mode, and `grdctl --system rdp
set-credentials` silently stores nothing when fed via stdin. The recipe writes the
same storage directly: a libsecret item (schema `org.gnome.RemoteDesktop.RdpCredentials`,
value `{'username': <'u'>, 'password': <'p'>}`) for the user daemon, and
`[RDP] credentials=...` in
`/var/lib/gnome-remote-desktop/.local/share/gnome-remote-desktop/credentials.ini`
(TPM unavailable -> GKeyFile fallback) for the system daemon. It then verifies both
with `grdctl status --show-credentials`.

## Runbook: VS Code Wayland "Share Screen" popup

**Symptom:** on VS Code launch — or when a display sleeps/wakes
(`display-metrics-changed`, e.g. a TV turning off) — the xdg-desktop-portal
"Share Screen" picker pops up with no user action.

**History:** VS Code ≤ 1.122 eagerly warmed up screen sources at startup:
`warmUpScreenSources()` in `src/vs/code/electron-main/app.ts` called
`desktopCapturer.getSources({types:['screen'], thumbnailSize:{width:0,height:0}}).then(...)`,
which on Wayland routes through the portal. We patched this at build time with
a sed on the minified `main.js` (commit `50f1c93`, 2026-05-31). **Microsoft
removed the eager call in 1.123.0** — sources are now enumerated lazily inside
the on-demand screen-share handler — so the patch became a no-op and was
retired (commit `c3e78e7`, 2026-06-12).

**If it reappears:**

1. **Map the call sites** in the installed binary:

   ```bash
   python3 -c "
   import re
   src = open('/usr/share/code/resources/app/out/main.js', errors='replace').read()
   for m in re.finditer(r'getSources', src):
       print(f'@{m.start()}: ...{src[m.start()-60:m.start()]}[getSources]{src[m.end():m.end()+110]}...')"
   ```

2. **Classify each site** against the source at the matching tag:
   `https://raw.githubusercontent.com/microsoft/vscode/<version>/src/vs/code/electron-main/app.ts`.
   The eager/pre-warm call is fire-and-forget (typically ends in `.then(`, not
   `await`ed); the legitimate calls are `await`ed inside the screen-share
   handler (recognizable by the `getDisplayNearestPoint` /
   `find(...display_id...)` context). **Patch only the eager call** — touching
   the awaited ones breaks real screen sharing.

3. **Add the patch** as a `LINE_MODS` `add_after` entry in
   `mods/customize-build.py` for `build_files/dx/00-dx.sh`, anchored at the
   `code` line of the `dnf install` (insertions land right after the install
   command). The sed should rewrite that call's `types:["screen"]` to
   `types:[]`, with enough surrounding minified context to be unique.

4. **Guard positively** — assert the *replacement* took effect:

   ```bash
   grep -qF '<the NEW types:[] string with its unique context>' /usr/share/code/resources/app/out/main.js \
     || { echo "ERROR: VS Code pre-warm patch did not apply" >&2; exit 1; }
   ```

   Do **not** assert absence of the old string: that guard passes both when
   the patch applied *and* when upstream rewrote the code — a tautology, and
   exactly how the original patch died silently.

5. **Verify before pushing:** download the rpm CI will install
   (`https://packages.microsoft.com/yumrepos/vscode/Packages/c/code-<ver>.el8.x86_64.rpm`),
   extract `main.js` (`rpm2cpio code.rpm | cpio -idmv './usr/share/code/resources/app/out/main.js'`),
   run the sed on it, and confirm: exactly one site changed, the awaited
   handler calls are untouched, and `node --check main.js` still parses. Then
   run the CI simulation above.
