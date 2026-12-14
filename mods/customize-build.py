"""Utility for discovering and editing bash-style array definitions in scripts.

Provides a small class that can:
- declare inline static lists to be used later (class attributes)
- search the workspace for script files containing bash array definitions
- add or remove entries from those array definitions while preserving style
- modify DNF install commands to add --exclude flags for unwanted packages

Usage examples:
 from mods.customize_build import BuildCustomizer
 bc = BuildCustomizer(repo_root='.')
 files = bc.find_files_with_array('FEDORA_PACKAGES')
 bc.add_entries_to_array(files[0], 'FEDORA_PACKAGES', ['firefox', 'chromium'])
 bc.remove_entries_from_array(files[0], 'FEDORA_PACKAGES', ['firefox'])
 bc.add_exclusions_to_dnf_install('script.sh', ['unwanted1', 'unwanted2'])

This is safe for CI usage: files are updated via an atomic replace and a backup is kept.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
import time
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

LOG = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)


@dataclass
class ArrayEditResult:
    path: Path
    changed: bool
    before_count: int
    after_count: int


class BuildCustomizer:
    """Find and modify bash array definitions in repository files.

    Behaviors & guarantees:
    - Edits are atomic: write to a temp file then os.replace
    - Tries to preserve indentation and quoting style of entries
    - Matching of entries is done on the unquoted token string
    """


    # Inline static defaults for convenience (can be overridden or extended).
    # Map array name -> list of default entries to add (ADDITION_LIST) or
    # remove (REMOVAL_LIST).
    ADDITION_LIST = {
        "FEDORA_PACKAGES": [
            "firefox",
            "firefox-langpacks",
            "fedora-chromium-config",
            "gnome-terminal",
            "gdk-pixbuf2-modules-extra",
            "chromium",
            "gstreamer1-plugin-openh264",
            "mozilla-openh264",
            "nmstate",
            "openh264",
            "remmina",
            "solaar",
            "subversion",
            "subversion-gnome",
            "subversion-javahl",
            "unclutter",
            "xdotool",
            "openssl-pkcs11"
        ],
    }
    
    REMOVAL_LIST = {
        "EXCLUDED_PACKAGES": [
            "fedora-bookmarks",
            "fedora-chromium-config",
            "fedora-chromium-config-gnome",
            "firefox",
            "firefox-langpacks"
        ],
        "UNWANTED_PACKAGES": [
            "firefox",
            "firefox-langpacks",
        ],
        "WEAK_PACKAGES_TO_EXCLUDE": [
            "fedora-logos"
        ]
    }

    # Line-level modifications: add or delete specific lines in files.
    # Keys are file paths relative to repo root.
    #   "add_after": { "anchor line": ["line to insert", ...], ... }
    #       Inserts lines immediately after the first line matching the anchor.
    #   "delete": ["line to remove", ...]
    #       Removes lines whose stripped content matches exactly.
    LINE_MODS = {
        # NOTE: the former "Fix for ID in fwupd" patch on 04-packages.sh was retired
        # 2026-06-19. It rewrote upstream's hard-failing ublue-os/staging fwupd swap
        # into a best-effort one-liner, anchored on "dnf -y copr disable
        # ublue-os/staging". Upstream has since removed that whole section (the
        # `dnf -y copr enable/disable ublue-os/staging` lines and the `dnf -y swap
        # ... fwupd fwupd`) and now ships stock Fedora fwupd by default. With the
        # anchor gone the LINE_MODS could only fail ("anchor not found"), and its
        # goal — keep stock Fedora fwupd when the COPR swap can't resolve — is now
        # the upstream default, so no mod is needed.
        # NOTE: the former VS Code Wayland screen-capture pre-warm patch (sed on
        # main.js after the `code` install) was retired 2026-06-12: VS Code 1.123
        # removed the eager warmUpScreenSources() launch call upstream; sources are
        # now enumerated lazily inside the on-demand screen-share handler, so the
        # Share-Screen popup no longer occurs and the sed had become a no-op.
        # Wire our custom dx4homelab build script into the (cloned) build-dx.sh so it
        # runs immediately after 00-dx.sh. The script itself is copied in via
        # EXTRA_FILE_COPIES below (the upstream clone doesn't ship it).
        "build_files/shared/build-dx.sh": {
            "add_after": {
                "/ctx/build_files/dx/00-dx.sh": [
                    "/ctx/build_files/dx/01-custom-dx4homelab.sh",
                ],
                # Chain 02 on 01 (not on 00) so the run order stays 00 -> 01 -> 02
                # even when build-dx.sh already contains 01 (partial re-apply against a
                # non-pristine tree); anchoring both on 00 would insert 02 right after
                # 00 and reverse the order.
                "/ctx/build_files/dx/01-custom-dx4homelab.sh": [
                    "/ctx/build_files/dx/02-dod-ca-trust.sh",
                ],
                # Chain 03 (awsgov-wickr dock-badge fix) on 02 so the run order stays
                # 02 -> 03 even on a partial re-apply (same rationale as 01 -> 02).
                "/ctx/build_files/dx/02-dod-ca-trust.sh": [
                    "/ctx/build_files/dx/03-awsgov-wickr-badge.sh",
                ],
                # Chain 04 (Eclipse IDE + Subclipse + EGit) on 03, same rationale.
                "/ctx/build_files/dx/03-awsgov-wickr-badge.sh": [
                    "/ctx/build_files/dx/04-eclipse-ide.sh",
                ],
                # Chain 05 (Claude desktop, official .deb) on 04, same rationale.
                "/ctx/build_files/dx/04-eclipse-ide.sh": [
                    "/ctx/build_files/dx/05-claude-desktop.sh",
                ],
            },
            "delete": [],
        },
    }

    # Files copied verbatim into the (cloned) build tree, made executable.
    # (src, dest) are relative to repo_root. Used to add build scripts that upstream
    # does not ship; build-dx.sh is patched (LINE_MODS above) to invoke them.
    #
    # An optional third element overrides the destination mode for entries that are
    # data rather than scripts (udev rules, unit files). Omit it to get 0755.
    EXTRA_FILE_COPIES = [
        ("mods/01-custom-dx4homelab.sh", "build_files/dx/01-custom-dx4homelab.sh"),
        # Custom ujust recipe + Brewfile baked into the dx image so a freshly
        # installed instance can reproduce the workstation's manually-installed
        # Homebrew tools with `ujust install-dx4homelab-brews`. 60-custom.just is
        # auto-imported by the base image's /usr/share/ublue-os/just/00-entry.just.
        ("mods/just/60-dx4homelab.just", "system_files/dx/usr/share/ublue-os/just/60-custom.just"),
        ("mods/homebrew/dx4homelab.Brewfile", "system_files/dx/usr/share/ublue-os/homebrew/dx4homelab.Brewfile"),
        # DoD PKI: build script downloads the latest DISA bundle and bakes it into
        # the system trust store; the committed zip is its offline fallback. Invoked
        # from build-dx.sh after 01-custom (LINE_MODS above).
        ("mods/02-dod-ca-trust.sh", "build_files/dx/02-dod-ca-trust.sh"),
        ("mods/dod-pki/unclass-certificates_pkcs7_DoD.zip", "build_files/dx/dod-pki-fallback.zip"),
        # awsgov-wickr AWS WickrGov dock-badge fix: the dx build step (chained after 02 via
        # LINE_MODS) plus its payload — daemon, two closers, keybinder, the systemd --user
        # unit, and the per-user first-login hook. 03 installs these into the image with the
        # correct modes and enables the user service image-wide.
        ("mods/03-awsgov-wickr-badge.sh", "build_files/dx/03-awsgov-wickr-badge.sh"),
        ("mods/awsgov-wickr/wickr-notify-daemon.py", "build_files/dx/awsgov-wickr/wickr-notify-daemon.py"),
        ("mods/awsgov-wickr/clear-wickr.sh", "build_files/dx/awsgov-wickr/clear-wickr.sh"),
        ("mods/awsgov-wickr/clear-notifications.py", "build_files/dx/awsgov-wickr/clear-notifications.py"),
        ("mods/awsgov-wickr/bind-hotkey.py", "build_files/dx/awsgov-wickr/bind-hotkey.py"),
        ("mods/awsgov-wickr/awsgov-wickr-notify.service", "build_files/dx/awsgov-wickr/awsgov-wickr-notify.service"),
        ("mods/awsgov-wickr/30-awsgov-wickr.sh", "build_files/dx/awsgov-wickr/30-awsgov-wickr.sh"),
        ("mods/awsgov-wickr/wickr-compose.py", "build_files/dx/awsgov-wickr/wickr-compose.py"),
        ("mods/awsgov-wickr/io.github.dx4homelab.WickrCompose.desktop",
         "build_files/dx/awsgov-wickr/io.github.dx4homelab.WickrCompose.desktop"),
        # Eclipse IDE (current EPP jee release) with Subclipse + EGit, installed to
        # /usr/lib/eclipse by the dx build step chained after 03 via LINE_MODS. Relies on
        # subversion-javahl from ADDITION_LIST for Subclipse's JavaHL adapter.
        ("mods/04-eclipse-ide.sh", "build_files/dx/04-eclipse-ide.sh"),
        # Anthropic's official Claude desktop app, unpacked from its signed apt repo by the
        # dx build step chained after 04 via LINE_MODS. The repo's signing key is committed
        # and read from /ctx, so the build never trusts a key fetched alongside the package.
        # 05 also installs the two login hooks: kvm group for Cowork (privileged) and a
        # one-time dock-pin move off the old community package (user).
        ("mods/05-claude-desktop.sh", "build_files/dx/05-claude-desktop.sh"),
        ("mods/claude-desktop/key.asc", "build_files/dx/claude-desktop/key.asc", 0o644),
        ("mods/claude-desktop/50-claude-desktop-kvm.sh", "build_files/dx/claude-desktop/50-claude-desktop-kvm.sh"),
        ("mods/claude-desktop/50-claude-desktop-dock.sh", "build_files/dx/claude-desktop/50-claude-desktop-dock.sh"),
        # INNOGRIT IG5236 NVMe APST workaround. A system-setup hook rather than a build
        # script: it has to inspect the running machine's PCI devices, so it cannot be
        # decided at build time. Lands in system_files/shared (not dx) because the quirk
        # is hardware-level and applies to every variant, and sits next to upstream's
        # 10-framework.sh, which uses the same hardware-conditional karg pattern.
        ("mods/20-nvme-apst.sh", "system_files/shared/usr/share/ublue-os/system-setup.hooks.d/20-nvme-apst.sh"),
        # INNOGRIT IG5236 suspend/resume workaround, companion to 20-nvme-apst.sh above.
        # The APST karg only covers *idle* dropouts; resume from S3 is a separate path
        # (full controller shutdown + PCIe link retrain out of D3) that the same silicon
        # also fails, taking root read-only. Disabling ASPM L1 + the PCI-PM L1 substates
        # removes the link power-state transitions from that path.
        #
        # Static files, not a system-setup hook: udev matches the PCI ID natively, so
        # there is nothing to decide at first boot, and unlike a karg this needs no
        # reboot to take effect. Both land in system_files/shared for the same reason as
        # 20-nvme-apst.sh — the quirk is hardware-level and applies to every variant.
        # The .rules file is data, so it gets 0644 rather than the default 0755.
        (
            "mods/udev/99-nvme-ig5236-aspm.rules",
            "system_files/shared/usr/lib/udev/rules.d/99-nvme-ig5236-aspm.rules",
            0o644,
        ),
        (
            "mods/system-sleep/50-nvme-ig5236-aspm",
            "system_files/shared/usr/lib/systemd/system-sleep/50-nvme-ig5236-aspm",
        ),
        # Fleet monitoring kit (2026-08): every machine ships wired to the homelab
        # alerting stack (ntfy.dx4homelab.net/homelab-alerts) so closet nodes are
        # monitored from first boot — a hard precondition for powering them on.
        # Three layers, each catching what the others cannot:
        #   - nvme-watch: kernel-log watcher for PCIe/controller dropouts, the
        #     IG5236 failure class that SMART provably never reports (see
        #     20-nvme-apst.sh above for the underlying defect);
        #   - smartd: media/wear/temperature with scheduled self-tests, alerts
        #     via -M exec to ntfy (smartmontools is already in the base image);
        #   - beszel-agent quadlet: dashboard metrics, inert until the per-host
        #     /etc/beszel/agent.env is provisioned (no secret in the image).
        # Units are enabled at build time in 01-custom-dx4homelab.sh (section 8).
        # All land in system_files/shared: hardware/fleet-level, not dx-specific.
        ("mods/monitoring/nvme-watch.sh", "system_files/shared/usr/libexec/nvme-watch.sh"),
        (
            "mods/monitoring/nvme-watch.service",
            "system_files/shared/usr/lib/systemd/system/nvme-watch.service",
            0o644,
        ),
        ("mods/monitoring/smartd-ntfy.sh", "system_files/shared/usr/libexec/smartd-ntfy.sh"),
        (
            "mods/monitoring/smartd.conf",
            "system_files/shared/etc/smartd.conf",
            0o644,
        ),
        (
            "mods/monitoring/beszel-agent.container",
            "system_files/shared/etc/containers/systemd/beszel-agent.container",
            0o644,
        ),
        (
            "mods/monitoring/agent.env.example",
            "system_files/shared/etc/beszel/agent.env.example",
            0o644,
        ),
        # Signed updates: the public half of SIGNING_SECRET (mods/cosign.pub, also the
        # repo-root cosign.pub) and the registries.d file that tells containers/image to
        # read our sha256-<digest>.sig tags. 01-custom-dx4homelab.sh (section 10) adds
        # the matching policy.json entries, so hosts can follow the image as
        # ostree-image-signed.
        ("mods/cosign.pub", "system_files/shared/usr/lib/pki/containers/dx4homelab.pub", 0o644),
        (
            "mods/signing/dx4homelab.yaml",
            "system_files/shared/etc/containers/registries.d/dx4homelab.yaml",
            0o644,
        ),
    ]

    # Fedora major versions whose base-image pin is added to image-versions.yml when
    # upstream has not pinned one yet. `just build` refuses to build without a
    # `silverblue-main-<version>` entry, so at a Fedora rollover the `latest` stream
    # fails until upstream adds it (F45: ublue's base-main:latest moved on 2026-11-10).
    # The digest is resolved at sync time, and the entry is skipped as soon as
    # upstream ships its own — drop a version from this list once that has happened.
    EXTRA_BASE_IMAGE_PINS: List[int] = [45]

    # Default array names to look for when scanning files (derived from the
    # per-array ADDITION_LIST and REMOVAL_LIST mappings). This keeps any
    # per-array defaults in one place and avoids duplication.
    DEFAULT_ARRAY_NAMES: List[str] = list(
        dict.fromkeys(list(ADDITION_LIST.keys()) + list(REMOVAL_LIST.keys()))
    )


    # Default glob patterns used by find_files_with_array when no patterns are supplied
    DEFAULT_SEARCH_PATTERNS: List[str] = ["build_files/**/*.sh"]


    ARRAY_START_RE = re.compile(r"^\s*([A-Za-z0-9_]+)\s*=\s*\(")

    def __init__(self, repo_root: Optional[str] = None, backup_dir: Optional[str] = None):
        self.repo_root = Path(repo_root or os.getcwd()).resolve()
        self.backup_dir = Path(backup_dir).resolve() if backup_dir else None

    def find_files_with_array(self, array_name: Optional[str] = None, patterns: Optional[List[str]] = None) -> List[Path]:
        """Search repository for files containing a bash array definition.

        If array_name is provided, only files that declare that array are returned.
        `patterns` is a list of glob patterns (relative to repo root) to search;
        defaults to common script locations.
        """
        patterns = patterns or self.DEFAULT_SEARCH_PATTERNS
        matches: List[Path] = []

        for pattern in patterns:
            for p in self.repo_root.glob(pattern):
                if not p.is_file():
                    continue
                try:
                    text = p.read_text(encoding="utf-8")
                except Exception:
                    continue
                if array_name:
                    if re.search(rf"^\s*{re.escape(array_name)}\s*=\s*\(", text, flags=re.M):
                        matches.append(p)
                else:
                    if self.ARRAY_START_RE.search(text):
                        matches.append(p)
        LOG.info("Found %d files matching array=%s", len(matches), array_name)
        return matches

    def find_files_for_default_arrays(self, patterns: Optional[List[str]] = None) -> dict:
        """Scan repository and return a mapping of default array name -> list[Path].

        Uses `DEFAULT_ARRAY_NAMES` to look for specific array declarations. This is
        more precise than scanning for any array and is useful when you only care
        about known arrays used by the build scripts.
        """
        patterns = patterns or self.DEFAULT_SEARCH_PATTERNS
        result = {name: [] for name in self.DEFAULT_ARRAY_NAMES}
        for pattern in patterns:
            for p in self.repo_root.glob(pattern):
                if not p.is_file():
                    continue
                try:
                    text = p.read_text(encoding="utf-8")
                except Exception:
                    continue
                for name in self.DEFAULT_ARRAY_NAMES:
                    if re.search(rf"^\s*{re.escape(name)}\s*=\s*\(", text, flags=re.M):
                        result[name].append(p)
        LOG.info("Scanned defaults, found arrays: %s", {k: len(v) for k, v in result.items()})
        return result

    def find_files_with_any_default(self, patterns: Optional[List[str]] = None) -> List[Path]:
        """Return a deduplicated list of files that contain any of DEFAULT_ARRAY_NAMES."""
        mapping = self.find_files_for_default_arrays(patterns=patterns)
        files = []
        seen = set()
        for lst in mapping.values():
            for p in lst:
                if p not in seen:
                    files.append(p)
                    seen.add(p)
        LOG.info("Found %d files containing any default arrays", len(files))
        for f in files:
            LOG.info(" - %s", f)
        return files

    def _parse_array_block(self, lines: List[str], start_idx: int) -> Tuple[int, List[str], str]:
        """Given file lines and index of array start (line with NAME=( ), return:
        - end index (index of line containing closing ')')
        - list of entries as raw lines (preserve comments on those lines)
        - indentation (leading whitespace) used for entries
        """
        entries: List[str] = []
        indent = ""

        # Handle single-line forms like NAME=() or NAME=(a b "c d") or
        # NAME=("${new_array[@]}") by detecting a closing paren on the same
        # line as the opening. In such cases we parse the inner tokens (if any)
        # and return immediately without scanning subsequent lines.
        start_line = lines[start_idx]
        m_inline = re.search(r"\((.*)\)", start_line)
        if m_inline:
            inner = m_inline.group(1).strip()
            if inner:
                # find tokens: quoted or unquoted
                token_re = re.compile(r'"[^"]*"|\'[^\']*\'|[^\s]+')
                tokens = token_re.findall(inner)
                # preserve raw token text as array entry lines
                entries = [t for t in (tok.strip() for tok in tokens) if t]
            return start_idx, entries, indent

        # Multi-line array: entries start on the following lines until a line
        # containing only a closing paren is found.
        i = start_idx + 1
        while i < len(lines):
            line = lines[i]
            if re.match(r"^\s*\)", line):
                return i, entries, indent
            # capture indentation from first non-empty line
            if indent == "":
                m = re.match(r"^(\s*)", line)
                indent = m.group(1) if m else ""
            entries.append(line.rstrip('\n'))
            i += 1
        raise RuntimeError("Array block not closed with )")

    @staticmethod
    def _normalize_entry(line: str) -> Optional[str]:
        """Return the core token for comparison, or None for comments/empty.

        Strips surrounding quotes and trailing comments.
        """
        s = line.strip()
        if not s:
            return None
        if s.lstrip().startswith('#'):
            return None
        # remove trailing inline comment
        s = re.sub(r"\s+#.*$", "", s)
        # remove trailing backslash continuation markers
        s = s.rstrip(' \\')
        # strip quotes
        if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
            s = s[1:-1]
        return s.strip()

    def _write_atomic(self, path: Path, content: str, backup: bool = True) -> None:
        tmp = Path(tempfile.mktemp(dir=str(path.parent)))
        tmp.write_text(content, encoding="utf-8")
        # preserve mode
        try:
            st = path.stat()
            os.chmod(tmp, st.st_mode)
        except Exception:
            # ignore
            pass
        # Optionally write a backup copy into self.backup_dir if configured.
        if self.backup_dir and path.exists():
            try:
                self.backup_dir.mkdir(parents=True, exist_ok=True)
                ts = int(time.time())
                bak_name = f"{path.name}.{ts}.bak"
                bak_path = self.backup_dir / bak_name
                shutil.copy2(path, bak_path)
                LOG.info("Wrote backup %s", bak_path)
            except Exception:
                LOG.exception("Failed to write backup to %s", self.backup_dir)
        os.replace(str(tmp), str(path))

    def add_entries_to_array(self, file_path: Path, array_name: str, entries: List[str], write: bool = True) -> ArrayEditResult:
        """Add entries to the named array in file_path.

        If `write` is False the function performs a dry-run and does not
        modify the file; it still returns an ArrayEditResult reporting what
        would have changed.

        Returns ArrayEditResult.
        """
        file_path = Path(file_path)
        text = file_path.read_text(encoding="utf-8")
        lines = text.splitlines()

        # find start
        start_idx = None
        for idx, line in enumerate(lines):
            if re.match(rf"^\s*{re.escape(array_name)}\s*=\s*\(", line):
                start_idx = idx
                break
        if start_idx is None:
            raise ValueError(f"Array {array_name} not found in {file_path}")

        end_idx, current_lines, indent = self._parse_array_block(lines, start_idx)
        current_entries = [self._normalize_entry(l) for l in current_lines]
        current_entries_clean = [e for e in current_entries if e]
        before_count = len(current_entries_clean)

        # prepare additions, avoid duplicates
        additions = []
        for ent in entries:
            if ent not in current_entries_clean:
                additions.append(ent)

        if not additions:
            LOG.info("No entries to add for %s in %s", array_name, file_path)
            return ArrayEditResult(file_path, changed=False, before_count=before_count, after_count=before_count)

        # Construct new block
        new_block_lines = list(current_lines)
        # Append additions before the closing paren
        for ent in additions:
            # preserve simple quoting style: use unquoted token if original entries unquoted, else use double quotes
            new_block_lines.append(f"{indent}{ent}")

        # rebuild file content
        new_lines = lines[: start_idx + 1] + new_block_lines + lines[end_idx:]
        new_text = "\n".join(new_lines) + "\n"

        if write:
            self._write_atomic(file_path, new_text)
        else:
            LOG.info("Dry-run: would add %d entries to %s:%s", len(additions), file_path, array_name)
        after_count = before_count + len(additions)
        LOG.info("Added %d entries to %s:%s", len(additions), file_path, array_name)
        return ArrayEditResult(file_path, changed=True, before_count=before_count, after_count=after_count)

    def remove_entries_from_array(self, file_path: Path, array_name: str, entries: List[str], write: bool = True) -> ArrayEditResult:
        """Remove entries from the named array in file_path.

        If `write` is False the function performs a dry-run and does not
        modify the file; it still returns an ArrayEditResult reporting what
        would have changed.

        Returns ArrayEditResult.
        """
        file_path = Path(file_path)
        text = file_path.read_text(encoding="utf-8")
        lines = text.splitlines()

        # find start
        start_idx = None
        for idx, line in enumerate(lines):
            if re.match(rf"^\s*{re.escape(array_name)}\s*=\s*\(", line):
                start_idx = idx
                break
        if start_idx is None:
            raise ValueError(f"Array {array_name} not found in {file_path}")

        end_idx, current_lines, indent = self._parse_array_block(lines, start_idx)
        current_entries = [self._normalize_entry(l) for l in current_lines]
        current_entries_clean = [e for e in current_entries if e]
        before_count = len(current_entries_clean)

        to_remove = set(entries)
        new_block_lines: List[str] = []
        removed = 0
        for raw in current_lines:
            norm = self._normalize_entry(raw)
            if norm and norm in to_remove:
                removed += 1
                continue
            new_block_lines.append(raw)

        if removed == 0:
            LOG.info("No matching entries to remove for %s in %s", array_name, file_path)
            return ArrayEditResult(file_path, changed=False, before_count=before_count, after_count=before_count)

        new_lines = lines[: start_idx + 1] + new_block_lines + lines[end_idx:]
        new_text = "\n".join(new_lines) + "\n"
        if write:
            self._write_atomic(file_path, new_text)
        else:
            LOG.info("Dry-run: would remove %d entries from %s:%s", removed, file_path, array_name)
        after_count = before_count - removed
        LOG.info("Removed %d entries from %s:%s", removed, file_path, array_name)
        return ArrayEditResult(file_path, changed=True, before_count=before_count, after_count=after_count)

    def apply_defaults(self, patterns: Optional[List[str]] = None, dry_run: bool = True) -> dict:
        """Find files containing the default arrays and apply additions/removals.

        - `patterns` restricts the glob search (defaults to DEFAULT_SEARCH_PATTERNS)
        - `dry_run` when True will not write changes, only report what would happen

        Returns a mapping: { Path(str): [ArrayEditResult, ...], ... }
        """
        patterns = patterns or self.DEFAULT_SEARCH_PATTERNS
        mapping = self.find_files_for_default_arrays(patterns=patterns)
        results: dict = {}

        # For each array name, process its list of files
        for array_name, files in mapping.items():
            for fp in files:
                results.setdefault(str(fp), [])
                # removals first (if any)
                if array_name in self.REMOVAL_LIST:
                    try:
                        res = self.remove_entries_from_array(fp, array_name, list(self.REMOVAL_LIST[array_name]), write=not dry_run)
                        results[str(fp)].append(res)
                    except Exception as e:
                        LOG.exception("Error removing entries for %s in %s: %s", array_name, fp, e)
                # additions next (if any)
                if array_name in self.ADDITION_LIST:
                    try:
                        res = self.add_entries_to_array(fp, array_name, list(self.ADDITION_LIST[array_name]), write=not dry_run)
                        results[str(fp)].append(res)
                    except Exception as e:
                        LOG.exception("Error adding entries for %s in %s: %s", array_name, fp, e)

        LOG.info("apply_defaults completed (dry_run=%s). Processed %d files.", dry_run, len(results))
        return results

    def apply_dnf_exclusions(self, patterns: Optional[List[str]] = None, dry_run: bool = True) -> dict:
        """Apply DNF install exclusions to all script files with FEDORA_PACKAGES context.

        Scans repository for files containing 'dnf install' commands with FEDORA_PACKAGES
        and adds --exclude flags for WEAK_PACKAGES_TO_EXCLUDE to each occurrence.

        Args:
            patterns: Glob patterns to search (defaults to DEFAULT_SEARCH_PATTERNS)
            dry_run: If True, report what would be changed without writing

        Returns:
            A mapping: { file_path: (modified_count, message), ... }
        """
        patterns = patterns or self.DEFAULT_SEARCH_PATTERNS
        results: dict = {}
        exclude_packages = self.get_weak_packages()
        
        if not exclude_packages:
            LOG.warning("No weak packages defined in REMOVAL_LIST")
            return results
        
        # Find all files with DNF install commands
        files_with_dnf = set()
        for pattern in patterns:
            for file_path in self.repo_root.glob(pattern):
                if not file_path.is_file():
                    continue
                matches = self.find_dnf_install_commands(file_path)
                if matches:
                    files_with_dnf.add(file_path)
        
        LOG.info("Found %d files with DNF install commands to modify", len(files_with_dnf))
        
        # Apply exclusions to each file using WEAK_PACKAGES_TO_EXCLUDE
        for file_path in files_with_dnf:
            modified_count, message = self.add_exclusions_to_dnf_install(
                file_path,
                exclude_packages=exclude_packages,
                write=not dry_run
            )
            results[str(file_path)] = (modified_count, message)
            LOG.info("%s: %s", file_path, message)
        
        return results

    def apply_line_mods(self, dry_run: bool = True) -> dict:
        """Apply LINE_MODS to target files: insert and delete lines.

        Returns a mapping: { file_path: { "added": int, "deleted": int }, ... }
        """
        results: dict = {}

        for rel_path, mods in self.LINE_MODS.items():
            file_path = self.repo_root / rel_path
            if not file_path.is_file():
                LOG.warning("LINE_MODS target not found: %s", file_path)
                continue

            text = file_path.read_text(encoding="utf-8")
            lines = text.splitlines()
            added = 0
            deleted = 0

            # --- deletions first ---
            delete_list = mods.get("delete", [])
            if delete_list:
                counts = {entry: 0 for entry in delete_list}
                new_lines: List[str] = []
                for line in lines:
                    stripped = line.strip()
                    if stripped in counts:
                        counts[stripped] += 1
                        deleted += 1
                        LOG.info("DELETE %s: %s", rel_path, stripped)
                    else:
                        new_lines.append(line)
                # All-or-nothing guard: deleting only part of a block (upstream
                # drift) or more lines than expected (a second matching block)
                # would silently emit a corrupted script. Each delete line must
                # match exactly once, or none at all (idempotent re-run).
                if any(counts.values()) and not all(c == 1 for c in counts.values()):
                    raise RuntimeError(
                        f"LINE_MODS delete mismatch in {rel_path}: expected each "
                        f"line exactly once or none at all, got {counts} — "
                        f"upstream likely changed; update LINE_MODS in mods/customize-build.py"
                    )
                lines = new_lines

            # --- additions (insert after anchor) ---
            for anchor, new_entries in mods.get("add_after", {}).items():
                idx = None
                for i, line in enumerate(lines):
                    if line.strip() == anchor:
                        idx = i
                        break
                # filter out lines already present
                existing = {l.strip() for l in lines}
                to_insert = [e for e in new_entries if e.strip() not in existing]
                if idx is None:
                    # Missing anchor with nothing left to insert is fine (already
                    # applied); missing anchor with pending lines means upstream
                    # drifted and the customization would be silently lost.
                    if to_insert:
                        raise RuntimeError(
                            f"LINE_MODS anchor not found in {rel_path}: '{anchor}' — "
                            f"upstream likely changed; update LINE_MODS in mods/customize-build.py"
                        )
                    continue
                if to_insert:
                    # match indentation of anchor line
                    indent = re.match(r"^(\s*)", lines[idx]).group(1)
                    insert_lines = [f"{indent}{e}" for e in to_insert]
                    lines[idx + 1:idx + 1] = insert_lines
                    added += len(to_insert)
                    for e in to_insert:
                        LOG.info("ADD %s after '%s': %s", rel_path, anchor, e)

            if added or deleted:
                new_text = "\n".join(lines) + "\n"
                if not dry_run:
                    self._write_atomic(file_path, new_text)
                    LOG.info("Wrote line mods to %s (added=%d, deleted=%d)", rel_path, added, deleted)
                else:
                    LOG.info("Dry-run: would apply line mods to %s (added=%d, deleted=%d)", rel_path, added, deleted)

            results[str(file_path)] = {"added": added, "deleted": deleted}

        return results

    def apply_file_copies(self, dry_run: bool = True) -> dict:
        """Copy EXTRA_FILE_COPIES into the build tree, atomically.

        Entries are (src, dest) or (src, dest, mode); mode defaults to 0o755 since
        most copies are build scripts. Data files (udev rules, unit files) pass an
        explicit mode so they do not ship needlessly executable.

        Returns a mapping: { dest_path: "copied" | "missing-source" | "dry-run" }.
        """
        results: dict = {}
        for entry in self.EXTRA_FILE_COPIES:
            rel_src, rel_dest = entry[0], entry[1]
            mode = entry[2] if len(entry) > 2 else 0o755
            src = self.repo_root / rel_src
            dest = self.repo_root / rel_dest
            if not src.is_file():
                LOG.warning("EXTRA_FILE_COPIES source not found: %s", src)
                results[str(dest)] = "missing-source"
                continue
            if dry_run:
                LOG.info("Dry-run: would copy %s -> %s (mode %o)", src, dest, mode)
                results[str(dest)] = "dry-run"
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            content = src.read_bytes()
            tmp = Path(tempfile.mktemp(dir=str(dest.parent)))
            tmp.write_bytes(content)
            os.chmod(tmp, mode)
            os.replace(str(tmp), str(dest))
            LOG.info("Copied %s -> %s (mode %o)", src, dest, mode)
            results[str(dest)] = "copied"
        return results

    def find_dnf_install_commands(self, file_path: Path, patterns: Optional[List[str]] = None) -> List[Tuple[int, str]]:
        """Find all lines containing DNF install commands with FEDORA_PACKAGES context.

        Returns a list of tuples: (line_index, line_content)
        """
        file_path = Path(file_path)
        try:
            text = file_path.read_text(encoding="utf-8")
        except Exception as e:
            LOG.error("Failed to read file %s: %s", file_path, e)
            return []

        lines = text.splitlines()
        matches: List[Tuple[int, str]] = []
        
        # Pattern to match: dnf install with FEDORA_PACKAGES context
        # Matches: dnf -y install ... FEDORA_PACKAGES ... or variations
        dnf_pattern = re.compile(r'dnf\s+(?:-y\s+)?install.*FEDORA_PACKAGES')
        
        for idx, line in enumerate(lines):
            if dnf_pattern.search(line):
                matches.append((idx, line))
        
        LOG.info("Found %d DNF install commands with FEDORA_PACKAGES in %s", len(matches), file_path)
        return matches

    def get_unwanted_packages(self) -> List[str]:
        """Get the list of unwanted packages from REMOVAL_LIST.
        
        Returns:
            List of package names to be excluded from DNF install
        """
        return list(self.REMOVAL_LIST.get("UNWANTED_PACKAGES", []))

    def get_weak_packages(self) -> List[str]:
        """Get the list of weak packages from REMOVAL_LIST.
        
        Returns:
            List of weak package names to be excluded from DNF install
        """
        return list(self.REMOVAL_LIST.get("WEAK_PACKAGES_TO_EXCLUDE", []))

    def add_exclusions_to_dnf_install(self, file_path: Path, exclude_packages: Optional[List[str]] = None, write: bool = True) -> Tuple[int, str]:
        """Modify DNF install commands in a file to add --exclude flags.

        For each line containing 'dnf -y install ${FEDORA_PACKAGES[@]}' or similar patterns,
        insert --exclude flags for the provided packages or UNWANTED_PACKAGES if not specified.

        Args:
            file_path: Path to the bash script to modify
            exclude_packages: List of package names to exclude. If None, uses UNWANTED_PACKAGES
            write: If True, write changes to file; else perform dry-run

        Returns:
            Tuple of (modified_count: int, result_message: str)
        """
        file_path = Path(file_path)
        
        # Use provided packages or fall back to UNWANTED_PACKAGES
        if exclude_packages is None:
            exclude_packages = self.get_unwanted_packages()
        
        if not exclude_packages:
            LOG.warning("No packages to exclude provided")
            return 0, "No packages to exclude"
        
        try:
            text = file_path.read_text(encoding="utf-8")
        except Exception as e:
            return 0, f"Failed to read file: {e}"
        
        lines = text.splitlines()
        modified_count = 0
        
        # Pattern to match dnf install commands with FEDORA_PACKAGES context
        # Matches: dnf -y install ... FEDORA_PACKAGES ...
        dnf_pattern = re.compile(r'^(\s*)(dnf\s+(?:-y\s+)?install.*FEDORA_PACKAGES.*)$')
        
        for idx, line in enumerate(lines):
            match = dnf_pattern.match(line)
            if match:
                indent = match.group(1)
                dnf_full_cmd = match.group(2)
                
                # Build exclude flags
                exclude_flags = " ".join([f"--exclude={pkg}" for pkg in exclude_packages])
                
                # Insert exclusions after 'install' keyword
                # Replace 'install' with 'install --exclude=pkg1 --exclude=pkg2'
                new_full_cmd = dnf_full_cmd.replace('install', f'install {exclude_flags}', 1)
                new_line = f"{indent}{new_full_cmd}"
                
                LOG.info("Modified line %d: %s", idx + 1, line)
                LOG.info("          to: %s", new_line)
                
                lines[idx] = new_line
                modified_count += 1
        
        if modified_count == 0:
            return 0, "No DNF install commands found to modify"
        
        # Rebuild content
        new_text = "\n".join(lines)
        if not new_text.endswith("\n"):
            new_text += "\n"
        
        if write:
            self._write_atomic(file_path, new_text)
            LOG.info("Modified %d DNF install commands in %s", modified_count, file_path)
            return modified_count, f"Successfully modified {modified_count} DNF install command(s)"
        else:
            LOG.info("Dry-run: would modify %d DNF install commands in %s", modified_count, file_path)
            return modified_count, f"Dry-run: would modify {modified_count} DNF install command(s)"


    def apply_base_image_pins(self, dry_run: bool = True) -> dict:
        """Add a base-image pin for each EXTRA_BASE_IMAGE_PINS version upstream lacks.

        Returns a mapping: { entry_name: "present" | "dry-run" | "added <digest>" }.
        Raises if the digest cannot be resolved or the insertion anchor is gone, so a
        sync never commits a tree whose `latest` build is known to fail.
        """
        results: dict = {}
        path = self.repo_root / "image-versions.yml"
        text = path.read_text()
        anchor = "  - name: common\n"
        for version in self.EXTRA_BASE_IMAGE_PINS:
            name = f"silverblue-main-{version}"
            if re.search(rf"^\s*- name: {name}\s*$", text, re.M):
                results[name] = "present"
                continue
            if dry_run:
                results[name] = "dry-run"
                continue
            image = "ghcr.io/ublue-os/silverblue-main"
            digest = subprocess.run(
                ["skopeo", "inspect", "--retry-times", "3", "--format", "{{.Digest}}",
                 f"docker://{image}:{version}"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                raise RuntimeError(f"unexpected digest for {image}:{version}: {digest!r}")
            if text.count(anchor) != 1:
                raise RuntimeError(f"anchor {anchor!r} not found exactly once in {path}")
            entry = (f"  - name: {name}\n    image: {image}\n"
                     f"    tag: {version}\n    digest: {digest}\n")
            text = text.replace(anchor, entry + anchor)
            results[name] = f"added {digest}"
        if any(v.startswith("added") for v in results.values()):
            self._write_atomic(path, text, backup=False)
        return results

def _cli():
    p = argparse.ArgumentParser(description="Script array editing helper")
    p.add_argument(
        "repo_root",
        nargs='?',
        default=os.environ.get('GITHUB_WORKSPACE', '.'),
        help="Path to repository root (defaults to $GITHUB_WORKSPACE or current dir)",
    )
    p.add_argument(
        "--apply-defaults",
        action="store_true",
        help="Apply configured additions/removals to files containing the default arrays (dry-run by default)",
    )
    p.add_argument(
        "--write",
        action="store_true",
        help="If set with --apply-defaults, write changes to files. Otherwise perform a dry-run.",
    )
    p.add_argument(
        "--patterns",
        help="Optional comma-separated glob patterns to limit files (e.g. 'build_files/**/*.sh,mods/**/*.sh')",
        default=None,
    )
    p.add_argument(
        "--backup-dir",
        help="Optional directory where timestamped backups will be written before changes are applied",
        default=None,
    )
    p.add_argument(
        "--skip-dnf-exclusions",
        action="store_true",
        help="Skip DNF install exclusion modifications (enabled by default)",
    )
    p.add_argument(
        "--skip-line-mods",
        action="store_true",
        help="Skip line-level modifications defined in LINE_MODS",
    )

    args = p.parse_args()

    bc = BuildCustomizer(repo_root=args.repo_root, backup_dir=args.backup_dir)

    # Apply DNF exclusions by default (unless skipped)
    if not args.skip_dnf_exclusions:
        patterns = None
        if args.patterns:
            patterns = [x.strip() for x in args.patterns.split(',') if x.strip()]
        results = bc.apply_dnf_exclusions(patterns=patterns, dry_run=not args.write)
        
        if results:
            print(f"Applied DNF exclusions to {len(results)} file(s):")
            for file_path, (modified_count, message) in results.items():
                print(f"  {file_path}: {message}")
            if args.write:
                print("\nDNF exclusion changes written to files.")
            else:
                print("\nDry-run mode: no DNF exclusion changes written (use --write to apply).")
        else:
            LOG.info("No files found with DNF install commands to modify.")

    # Apply line-level mods (unless skipped)
    if not args.skip_line_mods:
        line_results = bc.apply_line_mods(dry_run=not args.write)
        if line_results:
            print(f"\nLine modifications across {len(line_results)} file(s):")
            for file_path, counts in line_results.items():
                print(f"  {file_path}: added={counts['added']}, deleted={counts['deleted']}")
            if not args.write:
                print("Dry-run mode: no line changes written (use --write to apply).")

    # Copy extra build scripts into the tree (unless line-mods are skipped).
    if not args.skip_line_mods:
        copy_results = bc.apply_file_copies(dry_run=not args.write)
        if copy_results:
            print(f"\nExtra file copies ({len(copy_results)}):")
            for dest, status in copy_results.items():
                print(f"  {dest}: {status}")

    # Pin base images for Fedora versions upstream has not pinned yet.
    if not args.skip_line_mods:
        for name, status in bc.apply_base_image_pins(dry_run=not args.write).items():
            print(f"\nBase image pin {name}: {status}")

    # If requested, apply the configured defaults (removals then additions).
    if args.apply_defaults:
        patterns = None
        if args.patterns:
            patterns = [x.strip() for x in args.patterns.split(',') if x.strip()]
        results = bc.apply_defaults(patterns=patterns, dry_run=not args.write)

        # Print a concise summary to stdout
        for path, edits in results.items():
            print(path)
            for e in edits:
                # e is an ArrayEditResult
                print(f"  - changed={e.changed} before={e.before_count} after={e.after_count}")
        return

    # Default interactive action: list files containing any default arrays
    bc.find_files_with_any_default()


if __name__ == '__main__':
    _cli()
