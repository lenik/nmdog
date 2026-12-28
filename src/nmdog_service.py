#!/usr/bin/env python3
# Copyright (C) 2026 Lenik <nmdog@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Callable, Optional

from nmdog_core import (
    Logger,
    NetworkManager,
    NmdogError,
    Result,
    Runner,
    _,
    read_snapshot,
    resolve,
    run_command,
    write_file_atomic,
)
from nmdog_pause import ALL, PauseStore

SERVICE_TEMPLATE = """[Unit]
Description=nmdog NetworkManager connection watchdog (%i)
Documentation=man:nmdog(1)
Wants=NetworkManager.service
After=NetworkManager.service dbus.service

[Service]
Type=simple
Environment=NMDOG_OPTS=
Environment=NMDOG_FILE={confdir}/%i.json
Environment=NMDOG_INSTANCE=%i
EnvironmentFile=-{sysconfdir}/default/nmdog
EnvironmentFile=-{confdir}/%i.conf
EnvironmentFile=-{confdir}/%i.env
ExecStart={exe} watch $NMDOG_OPTS ${{NMDOG_FILE}}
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

_NAME_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*")
_HIDDEN_DIRS = ("/tmp/", "/var/tmp/")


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


def _env_quote(value: str) -> str:
    return '"' + re.sub(r'([\\"$`])', r"\\\1", value) + '"'


def _env_unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return re.sub(r'\\([\\"$`])', r"\1", value[1:-1])
    return value


class Services:
    def __init__(self, log: Logger, confdir: str = "/etc/nmdog", sysconfdir: str = "/etc",
                 exe: str = "nmdog", runner: Runner = run_command,
                 unitdir: Optional[str] = None, pauses: Optional[PauseStore] = None):
        self.log = log
        self.confdir = Path(os.environ.get("NMDOG_CONFDIR", confdir))
        self.sysconfdir = Path(sysconfdir)
        self.unitdir = Path(os.environ.get("NMDOG_UNITDIR") or unitdir or "/etc/systemd/system")
        self.exe = exe
        self.runner = runner
        self.systemctl = os.environ.get("NMDOG_SYSTEMCTL", "systemctl")
        self.pauses = pauses or PauseStore()
        self.hidden_dirs = _HIDDEN_DIRS

    def _ctl(self, *args: str) -> Result:
        return self.runner([self.systemctl, *args], 120)

    def _must(self, *args: str) -> None:
        r = self._ctl(*args)
        if not r.ok:
            raise NmdogError(_("systemctl {args} failed: {error}").format(args=" ".join(args), error=r.message))

    def _write(self, path: Path, text: str) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            write_file_atomic(str(path), text)
        except OSError as e:
            raise NmdogError(str(e))

    def env_path(self, instance: str) -> Path:
        return self.confdir / f"{instance}.env"

    def local_path(self, instance: str) -> Path:
        return self.confdir / f"{instance}.json"

    def snapshot_path(self, instance: str) -> Path:
        try:
            for line in self.env_path(instance).read_text(encoding="utf-8").splitlines():
                key, sep, value = line.partition("=")
                if sep and key.strip() == "NMDOG_FILE":
                    return Path(_env_unquote(value))
        except OSError:
            pass
        return self.local_path(instance)

    def registered(self, instance: str) -> bool:
        return self.env_path(instance).is_file() or self.local_path(instance).is_file()

    def available(self) -> list[str]:
        if not self.confdir.is_dir():
            return []
        found = set()
        for p in sorted(self.confdir.iterdir()):
            if p.suffix not in (".json", ".env") or not p.is_file():
                continue
            stem = p.name[:-len(p.suffix)]
            if _NAME_RE.fullmatch(stem):
                found.add(stem)
            else:
                self.log.warning(_("skipping {path}: unsupported service name").format(path=p))
        return sorted(found)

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
            if "NMDOG_FILE" in r.out or not r.out:
                return
            dropin = self.unitdir / "nmdog@.service.d" / "nmdog-file.conf"
            self._write(dropin, (
                "[Service]\n"
                f"Environment=NMDOG_FILE={self.confdir}/%i.json\n"
                "Environment=NMDOG_INSTANCE=%i\n"
                f"EnvironmentFile=-{self.confdir}/%i.env\n"
                "ExecStart=\n"
                f"ExecStart={self.exe} watch $NMDOG_OPTS ${{NMDOG_FILE}}\n"))
            self._must("daemon-reload")
            self.log.info(_("installed {path}").format(path=dropin))
            return
        target = self.unitdir / "nmdog@.service"
        self._write(target, SERVICE_TEMPLATE.format(sysconfdir=self.sysconfdir, confdir=self.confdir, exe=self.exe))
        self._must("daemon-reload")
        self.log.info(_("installed {path}").format(path=target))

    def _resolve(self, path: str) -> str:
        inst = instance_name(path)
        if self.registered(inst) and os.path.exists(path):
            given = os.path.realpath(path)
            known = os.path.realpath(self.snapshot_path(inst))
            if given != known and given != os.path.realpath(self.local_path(inst)):
                raise NmdogError(_("{unit} watches {known}, not {path}").format(
                    unit=unit_name(inst), known=known, path=given))
        return inst

    def _lookup(self, path: str) -> str:
        inst = self._resolve(path)
        if not self.registered(inst):
            raise NmdogError(_("no nmdog service for {path}; run `nmdog install {path}` first").format(path=path))
        return inst

    def _stage(self, path: str, force: bool, copy: bool) -> str:
        inst = instance_name(path)
        src = Path(path)
        if not src.exists() and os.sep not in path and self.registered(inst):
            read_snapshot(str(self.snapshot_path(inst)))
            return inst
        read_snapshot(str(src))
        target = Path(os.path.abspath(src))
        local = self.local_path(inst)
        env = self.env_path(inst)

        if self.registered(inst) and not force:
            current = os.path.realpath(self.snapshot_path(inst))
            if current != os.path.realpath(target):
                raise NmdogError(_("{unit} already watches {path}; use --force to replace it").format(
                    unit=unit_name(inst), path=current))

        if copy or os.path.realpath(target) == os.path.realpath(local):
            if os.path.realpath(target) != os.path.realpath(local):
                self._write(local, src.read_text(encoding="utf-8"))
                self.log.info(_("copied {src} to {dest}").format(src=src, dest=local))
            if env.exists():
                env.unlink()
            return inst

        if self.hidden_dirs and str(target).startswith(tuple(self.hidden_dirs)):
            raise NmdogError(_("{path} is in a temporary directory; move it or use --copy").format(path=target))
        if "\n" in str(target):
            raise NmdogError(_("cannot derive a service name from {path}").format(path=path))
        self._write(env, f"NMDOG_FILE={_env_quote(str(target))}\n")
        self.log.info(_("{unit} will watch {path}").format(unit=unit_name(inst), path=target))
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

    def install(self, files: list[str], force: bool = False, now: bool = False, copy: bool = False) -> int:
        if files:
            instances = [self._stage(f, force, copy) for f in files]
        else:
            instances = self.available()
            if not instances:
                raise NmdogError(_("no snapshots found in {dir}; pass a FILE to install").format(dir=self.confdir))
            for inst in instances:
                read_snapshot(str(self.snapshot_path(inst)))
        self.ensure_template()
        running = set(self.active()) if force else set()

        def enable(unit: str) -> None:
            self._must("enable", unit)
            inst = unit[len("nmdog@"):-len(".service")]
            if inst in running:
                self._must("restart", unit)
            elif now:
                self._must("start", unit)

        return self._each(instances, _("installed"), enable)

    def remove(self, files: list[str]) -> int:
        known = set(self.installed()) | set(self.active())
        if files:
            instances = [self._resolve(f) for f in files]
            for f, inst in zip(files, instances):
                if inst not in known:
                    raise NmdogError(_("no installed nmdog service for {path}").format(path=f))
        else:
            instances = sorted(known)
            if not instances:
                self.log.info(_("no nmdog services installed"))
                return 0

        def disable(unit: str) -> None:
            self._must("disable", "--now", unit)
            env = self.env_path(unit[len("nmdog@"):-len(".service")])
            try:
                env.unlink()
            except FileNotFoundError:
                pass
            except OSError as e:
                raise NmdogError(str(e))

        return self._each(instances, _("removed"), disable)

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
            instances = [self._resolve(f) for f in files]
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

    def pause(self, files: list[str], duration: Optional[float] = None, reason: str = "") -> int:
        scopes = [instance_name(f) for f in files] or [ALL]
        for scope in scopes:
            p = self.pauses.set(scope, duration, reason)
            who = _("all nmdog watchers") if scope == ALL else unit_name(scope)
            self.log.info(f"{who}: {p.describe(self.pauses.clock())}")
        return 0

    def resume(self, files: list[str]) -> int:
        if files:
            scopes = [instance_name(f) for f in files]
        else:
            scopes = self.pauses.scopes()
        cleared = 0
        for scope in scopes:
            if self.pauses.clear(scope):
                cleared += 1
                who = _("all nmdog watchers") if scope == ALL else unit_name(scope)
                self.log.info(_("{who}: resumed").format(who=who))
            elif files:
                self.log.info(_("{who} is not paused").format(who=unit_name(scope)))
        if not files and not cleared:
            self.log.info(_("no nmdog watchers are paused"))
        if files and self.pauses.get(ALL):
            self.log.warning(_("all nmdog watchers are still paused; run `nmdog resume` to resume them"))
        return 0

    def _unit_state(self, unit: str) -> dict:
        r = self._ctl("show", "-p", "ActiveState,SubState,UnitFileState", unit)
        props = {}
        for line in r.out.splitlines():
            k, sep, v = line.partition("=")
            if sep:
                props[k] = v
        return props

    def status(self, files: list[str], nm: NetworkManager, as_json: bool = False, out=None) -> int:
        out = out or sys.stdout
        installed = set(self.installed())
        if files:
            entries = []
            for f in files:
                inst = instance_name(f)
                if self.registered(inst) or inst in installed:
                    inst = self._resolve(f)
                    entries.append((inst, self.snapshot_path(inst), True))
                elif os.path.isfile(f):
                    entries.append((inst, Path(os.path.abspath(f)), False))
                else:
                    raise NmdogError(_("no nmdog service for {path}").format(path=f))
        else:
            names = sorted(set(self.available()) | installed | set(self.active()))
            entries = [(n, self.snapshot_path(n), True) for n in names]

        g = nm.general()
        current = nm.connections() if g.running else []
        report = []
        healthy = g.running and g.networking
        for inst, path, is_service in entries:
            item = {"name": inst, "snapshot": str(path), "connections": []}
            if is_service:
                unit = unit_name(inst)
                st = self._unit_state(unit)
                item.update(unit=unit, enabled=inst in installed,
                            active=st.get("ActiveState", "unknown"), sub=st.get("SubState", ""))
                if item["enabled"] and item["active"] != "active":
                    healthy = False
            pause = self.pauses.active(inst)
            item["paused"] = None if pause is None else {"until": pause.until, "reason": pause.reason,
                                                          "global": pause.scope == ALL}
            try:
                conns = read_snapshot(str(path))
            except NmdogError as e:
                item["error"] = str(e)
                healthy = False
                conns = []
            for c in conns:
                cur = resolve(c, current)
                if not g.running:
                    state = "unknown"
                elif cur is None:
                    state = "missing"
                elif cur.up:
                    state = "up"
                else:
                    state = cur.state or "down"
                if state != "up":
                    healthy = False
                item["connections"].append({"id": c.id, "uuid": c.uuid,
                                            "device": (cur.device if cur and cur.device else c.device),
                                            "state": state})
            report.append(item)

        if as_json:
            glob = self.pauses.get(ALL)
            json.dump({"networkmanager": {"running": g.running, "networking": g.networking},
                       "paused": None if glob is None else {"until": glob.until, "reason": glob.reason},
                       "services": report}, out, ensure_ascii=False, indent=2)
            out.write("\n")
            return 0 if healthy else 1

        nm_state = _("running") if g.running else _("not running")
        if g.running and not g.networking:
            nm_state = _("networking disabled")
        out.write(f"NetworkManager: {nm_state}\n")
        glob = self.pauses.get(ALL)
        if glob:
            out.write(f"{_('all nmdog watchers')}: {glob.describe(self.pauses.clock())}\n")
        if not report:
            out.write(_("no nmdog services installed") + "\n")
        for item in report:
            out.write("\n")
            if "unit" in item:
                enabled = _("enabled") if item["enabled"] else _("disabled")
                out.write(f"{item['unit']}: {item['active']} ({item['sub']}), {enabled}\n")
            else:
                out.write(f"{item['name']}: {_('not installed')}\n")
            out.write(f"  {_('snapshot')}: {item['snapshot']}\n")
            pause = self.pauses.get(item["name"])
            if pause:
                out.write(f"  {pause.describe(self.pauses.clock())}\n")
            if "error" in item:
                out.write(f"  {item['error']}\n")
            labels = [f"{c['id']} ({c['device']})" if c["device"] else c["id"] for c in item["connections"]]
            width = max((len(l) for l in labels), default=0)
            for label, c in zip(labels, item["connections"]):
                out.write(f"  {label.ljust(width)}  {c['state']}\n")
        return 0 if healthy else 1
