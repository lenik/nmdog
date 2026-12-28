#!/usr/bin/env python3
# Copyright (C) 2026 Lenik <nmdog@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Callable, Optional

from nmdog_core import Logger, NmdogError, Result, Runner, _, read_snapshot, run_command, write_file_atomic


# ---------------------------------------------------------------------------
# systemd services
# ---------------------------------------------------------------------------

SERVICE_TEMPLATE = """[Unit]
Description=nmdog NetworkManager connection watchdog (%i)
Documentation=man:nmdog(1)
Wants=NetworkManager.service
After=NetworkManager.service dbus.service

[Service]
Type=simple
Environment=NMDOG_OPTS=
EnvironmentFile=-{sysconfdir}/default/nmdog
EnvironmentFile=-{confdir}/%i.conf
ExecStart={exe} watch $NMDOG_OPTS {confdir}/%i.json
ExecReload=/bin/kill -HUP $MAINPID
Restart=on-failure
RestartSec=10s
KillMode=mixed
TimeoutStopSec=60s
NoNewPrivileges=yes
ProtectHome=read-only
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
"""


def instance_name(path: str) -> str:
    name = os.path.basename(path.rstrip("/"))
    if name.endswith(".json"):
        name = name[:-5]
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", name).lstrip(".")
    if not name:
        raise NmdogError(_("cannot derive a service name from {path}").format(path=path))
    return name


def unit_name(instance: str) -> str:
    return f"nmdog@{instance}.service"


class Services:
    def __init__(self, log: Logger, confdir: str = "/etc/nmdog", sysconfdir: str = "/etc",
                 exe: str = "nmdog", runner: Runner = run_command,
                 unitdir: Optional[str] = None):
        self.log = log
        self.confdir = Path(os.environ.get("NMDOG_CONFDIR", confdir))
        self.sysconfdir = Path(sysconfdir)
        self.unitdir = Path(os.environ.get("NMDOG_UNITDIR") or unitdir or "/etc/systemd/system")
        self.exe = exe
        self.runner = runner
        self.systemctl = os.environ.get("NMDOG_SYSTEMCTL", "systemctl")

    def _ctl(self, *args: str) -> Result:
        return self.runner([self.systemctl, *args], 120)

    def _must(self, *args: str) -> None:
        r = self._ctl(*args)
        if not r.ok:
            raise NmdogError(_("systemctl {args} failed: {error}").format(args=" ".join(args), error=r.message))

    def snapshot_path(self, instance: str) -> Path:
        return self.confdir / f"{instance}.json"

    def available(self) -> list[str]:
        if not self.confdir.is_dir():
            return []
        found = []
        for p in sorted(self.confdir.glob("*.json")):
            if not p.is_file():
                continue
            stem = p.name[:-5]
            if re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", stem):
                found.append(stem)
            else:
                self.log.warning(_("skipping {path}: unsupported service name").format(path=p))
        return found

    def installed(self) -> list[str]:
        found = set()
        for link in self.unitdir.glob("*.wants/nmdog@*.service"):
            found.add(link.name[len("nmdog@"):-len(".service")])
        return sorted(found)

    def active(self) -> list[str]:
        r = self._ctl("list-units", "--all", "--plain", "--no-legend", "--no-pager", "nmdog@*.service")
        if not r.ok:
            raise NmdogError(_("systemctl {args} failed: {error}").format(args="list-units", error=r.message))
        found = set()
        for line in r.out.splitlines():
            parts = line.split()
            if len(parts) < 3 or not parts[0].startswith("nmdog@"):
                continue
            if parts[2] not in ("inactive",):
                found.add(parts[0][len("nmdog@"):-len(".service")])
        return sorted(found)

    def ensure_template(self) -> None:
        r = self._ctl("cat", "--no-pager", "nmdog@.service")
        if r.ok:
            return
        target = self.unitdir / "nmdog@.service"
        text = SERVICE_TEMPLATE.format(sysconfdir=self.sysconfdir, confdir=self.confdir, exe=self.exe)
        try:
            self.unitdir.mkdir(parents=True, exist_ok=True)
            write_file_atomic(str(target), text)
        except OSError as e:
            raise NmdogError(str(e))
        self._must("daemon-reload")
        self.log.info(_("installed {path}").format(path=target))

    def _lookup(self, path: str) -> str:
        inst = instance_name(path)
        if not self.snapshot_path(inst).is_file():
            raise NmdogError(_("no nmdog service for {path}; run `nmdog install {path}` first").format(path=path))
        return inst

    def _stage(self, path: str, force: bool) -> str:
        inst = instance_name(path)
        dest = self.snapshot_path(inst)
        src = Path(path)
        if not src.exists() and os.sep not in path and dest.is_file():
            src = dest
        read_snapshot(str(src))
        if dest.exists() and src.resolve() == dest.resolve():
            return inst
        text = src.read_text(encoding="utf-8")
        if dest.exists() and not force and dest.read_text(encoding="utf-8") != text:
            raise NmdogError(_("{path} already exists; use --force to replace it").format(path=dest))
        try:
            self.confdir.mkdir(parents=True, exist_ok=True)
            write_file_atomic(str(dest), text)
        except OSError as e:
            raise NmdogError(str(e))
        self.log.info(_("copied {src} to {dest}").format(src=src, dest=dest))
        return inst

    def _each(self, instances: list[str], verb: str, action: Callable[[str], None]) -> int:
        failed = 0
        for inst in instances:
            unit = unit_name(inst)
            try:
                action(unit)
                self.log.info(f"{verb} {unit}")
            except NmdogError as e:
                self.log.error(str(e))
                failed += 1
        return 1 if failed else 0

    def install(self, files: list[str], force: bool = False, now: bool = False) -> int:
        if files:
            instances = [self._stage(f, force) for f in files]
        else:
            instances = self.available()
            if not instances:
                raise NmdogError(_("no snapshots found in {dir}; pass a FILE to install").format(dir=self.confdir))
            for inst in instances:
                read_snapshot(str(self.snapshot_path(inst)))
        self.ensure_template()
        args = ["enable", "--now"] if now else ["enable"]
        return self._each(instances, _("installed"), lambda u: self._must(*args, u))

    def remove(self, files: list[str]) -> int:
        if files:
            instances = [instance_name(f) for f in files]
            known = set(self.installed()) | set(self.active())
            for f, inst in zip(files, instances):
                if inst not in known:
                    raise NmdogError(_("no installed nmdog service for {path}").format(path=f))
        else:
            instances = sorted(set(self.installed()) | set(self.active()))
            if not instances:
                self.log.info(_("no nmdog services installed"))
                return 0
        return self._each(instances, _("removed"), lambda u: self._must("disable", "--now", u))

    def up(self, files: list[str]) -> int:
        if files:
            instances = [self._lookup(f) for f in files]
            self.ensure_template()
        else:
            instances = self.installed()
            if not instances:
                raise NmdogError(_("no nmdog services installed; run `nmdog install [FILE]` first"))
        return self._each(instances, _("started"), lambda u: self._must("start", u))

    def down(self, files: list[str]) -> int:
        if files:
            instances = [instance_name(f) for f in files]
            known = set(self.available()) | set(self.installed()) | set(self.active())
            for f, inst in zip(files, instances):
                if inst not in known:
                    raise NmdogError(_("no nmdog service for {path}").format(path=f))
        else:
            instances = self.active()
            if not instances:
                self.log.info(_("no nmdog services running"))
                return 0
        return self._each(instances, _("stopped"), lambda u: self._must("stop", u))
