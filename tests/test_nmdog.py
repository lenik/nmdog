from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

import nmdog_core as cl
import nmdog
from nmdog_pause import ALL, PauseStore
from nmdog_service import Services
from nmdog_watch import WatchConfig, Watchdog, validate_check


def esc(v: str) -> str:
    return v.replace("\\", "\\\\").replace(":", "\\:")


class FakeNM:
    def __init__(self):
        self.running = True
        self.networking = True
        self.wifi = True
        self.fail_up = False
        self.reachable = True
        self.calls: list[list[str]] = []
        self.conns = {
            "u-eth": dict(id="eth:main", type="802-3-ethernet", dev="eth0", up=True, auto=True),
            "u-wifi": dict(id="home wifi", type="802-11-wireless", dev="wlan0", up=True, auto=True),
            "u-dock": dict(id="docker0", type="bridge", dev="docker0", up=True, auto=False),
            "u-lo": dict(id="lo", type="loopback", dev="lo", up=True, auto=False),
            "u-old": dict(id="old", type="802-3-ethernet", dev="eth1", up=False, auto=False),
        }
        self.devstate = {"docker0": "connected (externally)", "lo": "connected (externally)"}

    def ups(self):
        return [c[c.index("uuid") + 1] for c in self.calls if "up" in c]

    def __call__(self, cmd, timeout):
        self.calls.append(cmd)
        if cmd[0] == "ping":
            return cl.Result(0 if self.reachable else 1)
        if cmd[0] == "systemctl":
            self.running = True
            return cl.Result(0)
        args = cmd[5:]
        if not self.running:
            return cl.Result(8, "", "Error: NetworkManager is not running.")
        if args[0] == "-g":
            return cl.Result(0, "10.0.0.1\n\n")
        if args[-1] == "general":
            on = lambda b: "enabled" if b else "disabled"
            return cl.Result(0, f"running:connected:{on(self.networking)}:{on(self.wifi)}:enabled:enabled\n")
        if args[:2] == ["networking", "on"]:
            self.networking = True
            return cl.Result(0)
        if args[:3] == ["radio", "wifi", "on"]:
            self.wifi = True
            return cl.Result(0)
        if args[:2] == ["connection", "up"]:
            if self.fail_up:
                return cl.Result(4, "", "Error: activation failed")
            self.conns[args[3]]["up"] = True
            return cl.Result(0)
        if args[:2] == ["device", "set"]:
            self.devstate.pop(args[2], None)
            return cl.Result(0)
        if args[0] == "-t" and args[3:5] == ["device", "status"]:
            lines = []
            for u, c in self.conns.items():
                st = self.devstate.get(c["dev"], "connected" if c["up"] else "disconnected")
                lines.append(f"{c['dev']}:x:{st}:{u if c['up'] else ''}")
            return cl.Result(0, "\n".join(lines) + "\n")
        if args[0] == "-t" and args[2].startswith("connection.uuid"):
            out = []
            for u in args[6::2]:
                out += [f"connection.uuid:{u}", f"connection.interface-name:{self.conns[u]['dev']}",
                        "connection.slave-type:", ""]
            return cl.Result(0, "\n".join(out) + "\n")
        if args[0] == "-t" and args[3:5] == ["connection", "show"]:
            lines = []
            for u, c in self.conns.items():
                lines.append(":".join([
                    esc(c["id"]), u, c["type"], c["dev"] if c["up"] else "",
                    "yes" if c["up"] else "no", "activated" if c["up"] else "",
                    "yes" if c["auto"] else "no"]))
            return cl.Result(0, "\n".join(lines) + "\n")
        return cl.Result(2, "", f"unexpected {args}")


class Base(unittest.TestCase):
    def setUp(self):
        self.fake = FakeNM()
        self.nm = cl.NetworkManager(runner=self.fake)
        self.out = io.StringIO()
        self.log = cl.Logger(cl.DEBUG, stream=self.out)
        self.log.journal = False

    def snapshot(self):
        return cl.Filter().select(self.nm.connections(), self.nm.devices())


class HelperTests(Base):
    def test_split_terse(self):
        self.assertEqual(cl.split_terse(r"a\:b:c\\d:"), ["a:b", "c\\d", ""])

    def test_duration(self):
        self.assertEqual(cl.parse_duration("10"), 10)
        self.assertEqual(cl.parse_duration("2m"), 120)
        self.assertEqual(cl.parse_duration("500ms"), 0.5)
        with self.assertRaises(ValueError):
            cl.parse_duration("soon")

    def test_snapshot_roundtrip(self):
        conns = self.snapshot()
        back = cl.parse_snapshot(cl.dump_snapshot(cl.make_snapshot(conns)))
        self.assertEqual([c.to_dict() for c in back], [c.to_dict() for c in conns])
        self.assertEqual(back[0].id, "eth:main")

    def test_bad_snapshot(self):
        for text in ("nope", "{}", '{"connections": []}', '{"version": 9, "connections": []}'):
            with self.assertRaises(cl.NmdogError):
                cl.parse_snapshot(text)

    def test_order(self):
        cs = [cl.Connection("v", "1", "vpn"), cl.Connection("p", "2", "802-3-ethernet", port=True),
              cl.Connection("b", "3", "bridge"), cl.Connection("e", "4", "802-3-ethernet")]
        self.assertEqual([c.id for c in cl.restore_order(cs)], ["b", "e", "p", "v"])


class FilterTests(Base):
    def ids(self, **kw):
        return [c.uuid for c in cl.Filter(**kw).select(self.nm.connections(), self.nm.devices())]

    def test_default(self):
        self.assertEqual(self.ids(), ["u-eth", "u-wifi"])

    def test_filters(self):
        self.assertEqual(self.ids(types=["wifi"]), ["u-wifi"])
        self.assertEqual(self.ids(names=["eth*"]), ["u-eth"])
        self.assertEqual(self.ids(excludes=["home*"]), ["u-eth"])
        self.assertEqual(self.ids(devices=["wlan?"]), ["u-wifi"])
        self.assertEqual(self.ids(include_inactive=True), ["u-eth", "u-wifi", "u-old"])
        self.assertEqual(self.ids(include_external=True), ["u-eth", "u-wifi", "u-dock", "u-lo"])
        self.assertEqual(self.ids(uuids=["u-old"]), ["u-old"])
        self.assertEqual(self.ids(selectors=["old"]), ["u-old"])
        self.assertEqual(self.ids(include_inactive=True, autoconnect=True), ["u-eth", "u-wifi"])

    def test_fill_details(self):
        conns = [c for c in self.nm.connections() if c.uuid == "u-old"]
        self.nm.fill_details(conns)
        self.assertEqual(conns[0].device, "eth1")


class LoadTests(Base):
    def test_load_restores_only_down(self):
        snap = self.snapshot()
        self.fake.conns["u-eth"]["up"] = False
        self.assertEqual(cl.load(self.nm, snap, self.log, cl.Policy()), 0)
        self.assertEqual(self.fake.ups(), ["u-eth"])
        up = [c for c in self.fake.calls if "up" in c][0]
        self.assertEqual(up[-2:], ["ifname", "eth0"])

    def test_load_failure(self):
        snap = self.snapshot()
        self.fake.conns["u-eth"]["up"] = False
        self.fake.fail_up = True
        self.assertEqual(cl.load(self.nm, snap, self.log, cl.Policy()), 1)

    def test_dry_run(self):
        snap = self.snapshot()
        self.fake.conns["u-eth"]["up"] = False
        cl.load(self.nm, snap, self.log, cl.Policy(dry_run=True))
        self.assertEqual(self.fake.ups(), [])

    def test_fallback_to_name(self):
        snap = [cl.Connection("eth:main", "gone", "802-3-ethernet", "eth0")]
        self.fake.conns["u-eth"]["up"] = False
        self.assertEqual(cl.load(self.nm, snap, self.log, cl.Policy()), 0)
        self.assertEqual(self.fake.ups(), ["u-eth"])


class WatchTests(Base):
    def dog(self, policy=None, **kw):
        self.now = 0.0
        cfg = WatchConfig(**kw)
        return Watchdog(self.nm, self.snapshot(), self.log, policy or cl.Policy(), cfg,
                           clock=lambda: self.now)

    def test_threshold_and_recovery(self):
        d = self.dog(fault_threshold=2)
        self.assertTrue(d.tick())
        self.fake.conns["u-eth"]["up"] = False
        self.assertFalse(d.tick())
        self.assertEqual(self.fake.ups(), [])
        d.tick()
        self.assertEqual(self.fake.ups(), ["u-eth"])
        self.assertTrue(d.tick())
        self.assertEqual(d.tracks["u-eth"].tries, 0)

    def test_max_tries_and_cooldown(self):
        d = self.dog(fault_threshold=1, max_tries=2, cooldown=60)
        self.fake.conns["u-eth"]["up"] = False
        self.fake.fail_up = True
        for _ in range(5):
            d.tick()
        self.assertEqual(len(self.fake.ups()), 2)
        self.now = 61
        self.fake.fail_up = False
        d.tick()
        self.assertEqual(len(self.fake.ups()), 3)
        self.assertTrue(d.tick())

    def test_unavailable_device_waits(self):
        d = self.dog(fault_threshold=1)
        self.fake.conns["u-eth"]["up"] = False
        self.fake.devstate["eth0"] = "unavailable"
        d.tick()
        self.assertEqual(self.fake.ups(), [])

    def test_wifi_radio(self):
        d = self.dog(fault_threshold=1)
        self.fake.conns["u-wifi"]["up"] = False
        self.fake.wifi = False
        self.fake.devstate["wlan0"] = "unavailable"
        d.tick()
        self.assertTrue(self.fake.wifi)
        self.assertEqual(self.fake.ups(), ["u-wifi"])

    def test_nm_down(self):
        d = self.dog(fault_threshold=1)
        self.fake.running = False
        self.fake.networking = False
        self.assertTrue(d.tick())
        self.assertTrue(self.fake.running and self.fake.networking)

    def test_no_restart_nm(self):
        d = self.dog(policy=cl.Policy(restart_nm=False), fault_threshold=1)
        self.fake.running = False
        self.assertFalse(d.tick())
        self.assertFalse(self.fake.running)

    def test_skip_busy(self):
        d = self.dog(policy=cl.Policy(skip_busy=True), fault_threshold=1)
        self.fake.conns["u-eth"]["up"] = False
        self.fake.conns["u-other"] = dict(id="other", type="802-3-ethernet", dev="eth0", up=True, auto=False)
        d.tick()
        self.assertEqual(self.fake.ups(), [])


class FeatureTests(Base):
    dog = WatchTests.dog

    def test_wifi_busy_default(self):
        d = self.dog(fault_threshold=1)
        self.fake.conns["u-wifi"]["up"] = False
        self.fake.conns["u-other"] = dict(id="other", type="802-11-wireless", dev="wlan0", up=True, auto=False)
        d.tick()
        self.assertEqual(self.fake.ups(), [])
        d.policy.skip_busy = False
        d.tick()
        self.assertEqual(self.fake.ups(), ["u-wifi"])

    def test_ethernet_busy_default_takes_over(self):
        d = self.dog(fault_threshold=1)
        self.fake.conns["u-eth"]["up"] = False
        self.fake.conns["u-other"] = dict(id="other", type="802-3-ethernet", dev="eth0", up=True, auto=False)
        d.tick()
        self.assertEqual(self.fake.ups(), ["u-eth"])

    def test_health_check(self):
        d = self.dog(fault_threshold=1, checks=["gateway"])
        self.assertTrue(d.tick())
        self.fake.reachable = False
        self.assertFalse(d.tick())
        self.assertEqual(self.fake.ups(), ["u-eth", "u-wifi"])
        ping = [c for c in self.fake.calls if c[0] == "ping"][0]
        self.assertEqual(ping[-1], "10.0.0.1")
        self.assertIn("eth0", ping)

    def test_snapshot_check(self):
        c = cl.Connection("a", "b", check=["1.1.1.1"])
        self.assertEqual(cl.Connection.from_dict(c.to_dict()).check, ["1.1.1.1"])
        validate_check("tcp://example.com:443")
        for bad in ("", "-x", "http://a", "tcp://a"):
            with self.assertRaises(ValueError):
                validate_check(bad)

    def test_pause(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = [100.0]
            store = PauseStore(tmp, clock=lambda: now[0])
            d = self.dog(fault_threshold=1)
            d.pauses, d.scope = store, "office"
            store.set("office", 60)
            self.fake.conns["u-eth"]["up"] = False
            d.tick()
            self.assertEqual(self.fake.ups(), [])
            now[0] = 161
            d.tick()
            self.assertEqual(self.fake.ups(), ["u-eth"])
            store.set(ALL)
            self.assertIsNotNone(store.active("other"))


class CliTests(Base):
    def run_cli(self, *argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        real = cl.NetworkManager
        with mock.patch.object(nmdog, "NetworkManager",
                               lambda timeout=30.0: real(runner=self.fake, timeout=timeout)), \
                mock.patch("sys.stdin", io.StringIO(stdin)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = nmdog.main(["nmdog", *argv])
        return code, out.getvalue(), err.getvalue()

    def test_save_load_watch(self):
        code, out, _ = self.run_cli("save", "-t", "ethernet")
        self.assertEqual(code, 0)
        self.assertEqual([c["uuid"] for c in json.loads(out)["connections"]], ["u-eth"])

        self.fake.conns["u-eth"]["up"] = False
        code, _, _ = self.run_cli("load", stdin=out)
        self.assertEqual(code, 0)
        self.assertTrue(self.fake.conns["u-eth"]["up"])

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "snap.json")
            self.assertEqual(self.run_cli("save", "-o", path)[0], 0)
            self.assertEqual(self.run_cli("watch", "--once", path)[0], 0)
            self.fake.conns["u-wifi"]["up"] = False
            self.assertEqual(self.run_cli("watch", "--once", "-i", "1s", "-m", "3", path)[0], 1)
            self.assertTrue(self.fake.conns["u-wifi"]["up"])

    def test_errors(self):
        self.assertEqual(self.run_cli()[0], 2)
        self.assertEqual(self.run_cli("watch", "--interval", "0", "x")[0], 2)
        self.assertEqual(self.run_cli("save", "-c", "nothing")[0], 1)
        self.assertEqual(self.run_cli("--version")[0], 0)


class FakeSystemd:
    def __init__(self, unitdir):
        self.unitdir = unitdir
        self.active = set()
        self.calls = []

    def __call__(self, cmd, timeout):
        args = cmd[1:]
        self.calls.append(args)
        verb, unit = args[0], args[-1]
        wants = os.path.join(self.unitdir, "multi-user.target.wants")
        if verb == "cat":
            return cl.Result(0 if os.path.exists(os.path.join(self.unitdir, unit)) else 1)
        if verb == "enable":
            os.makedirs(wants, exist_ok=True)
            open(os.path.join(wants, unit), "w").close()
            if "--now" in args:
                self.active.add(unit)
        elif verb == "disable":
            link = os.path.join(wants, unit)
            if os.path.exists(link):
                os.unlink(link)
            self.active.discard(unit)
        elif verb == "start":
            self.active.add(unit)
        elif verb == "stop":
            self.active.discard(unit)
        elif verb == "show":
            state = "active" if unit in self.active else "inactive"
            return cl.Result(0, f"ActiveState={state}\nSubState=x\nUnitFileState=\n")
        elif verb == "list-units":
            return cl.Result(0, "".join(f"{u} loaded active running x\n" for u in sorted(self.active)))
        return cl.Result(0)


class ServiceTests(Base):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = self.tmp.name
        self.conf = os.path.join(root, "conf")
        self.units = os.path.join(root, "units")
        self.sd = FakeSystemd(self.units)
        self.svc = Services(self.log, confdir=self.conf, sysconfdir=root, runner=self.sd, unitdir=self.units,
                            pauses=PauseStore(os.path.join(root, "run")))
        self.svc.hidden_dirs = ()
        self.snap = cl.dump_snapshot(cl.make_snapshot(self.snapshot()))

    def file(self, name, text=None):
        p = os.path.join(self.tmp.name, name)
        with open(p, "w") as fh:
            fh.write(text or self.snap)
        return p

    def test_lifecycle(self):
        a, b = self.file("office.json"), self.file("lab-1.json")
        with self.assertRaises(cl.NmdogError):
            self.svc.up([a])
        self.assertEqual(self.svc.install([a, b]), 0)
        self.assertTrue(os.path.exists(os.path.join(self.units, "nmdog@.service")))
        self.assertEqual(str(self.svc.snapshot_path("lab-1")), b)
        self.assertFalse(os.path.exists(os.path.join(self.conf, "lab-1.json")))
        self.assertEqual(self.svc.installed(), ["lab-1", "office"])
        self.assertEqual(self.sd.active, set())

        self.svc.up([])
        self.assertEqual(self.sd.active, {"nmdog@office.service", "nmdog@lab-1.service"})
        self.svc.down(["office"])
        self.assertEqual(self.sd.active, {"nmdog@lab-1.service"})
        self.svc.up([a])
        self.svc.down([])
        self.assertEqual(self.sd.active, set())

        self.svc.up([])
        self.svc.remove([a])
        self.assertEqual(self.svc.installed(), ["lab-1"])
        self.svc.remove([])
        self.assertEqual(self.svc.installed(), [])
        self.assertEqual(self.sd.active, set())
        self.assertTrue(os.path.exists(a))

        self.svc.install([a, b], now=True)
        self.assertEqual(len(self.sd.active), 2)

    def test_conflict_and_copy(self):
        a = self.file("x y.json")
        self.svc.install([a])
        self.assertEqual(str(self.svc.snapshot_path("x_y")), a)
        os.mkdir(os.path.join(self.tmp.name, "d"))
        b = self.file("d/x y.json")
        with self.assertRaises(cl.NmdogError):
            self.svc.install([b])
        with self.assertRaises(cl.NmdogError):
            self.svc.up([b])
        self.assertEqual(self.svc.install([b], force=True, copy=True), 0)
        self.assertEqual(str(self.svc.snapshot_path("x_y")), os.path.join(self.conf, "x_y.json"))

    def test_status_and_pause(self):
        a = self.file("office.json")
        self.svc.install([a], now=True)
        out = io.StringIO()
        self.assertEqual(self.svc.status([], self.nm, out=out), 0)
        self.assertIn("nmdog@office.service: active", out.getvalue())
        self.svc.pause(["office"], 60, "maintenance")
        self.fake.conns["u-eth"]["up"] = False
        out = io.StringIO()
        self.assertEqual(self.svc.status([a], self.nm, as_json=True, out=out), 1)
        svc = json.loads(out.getvalue())["services"][0]
        self.assertEqual(svc["paused"]["reason"], "maintenance")
        self.assertEqual(svc["connections"][0]["state"], "down")
        self.svc.resume([])
        self.assertIsNone(self.svc.pauses.active("office"))

    def test_empty(self):
        with self.assertRaises(cl.NmdogError):
            self.svc.install([])
        with self.assertRaises(cl.NmdogError):
            self.svc.up([])
        self.assertEqual(self.svc.down([]), 0)
        self.assertEqual(self.svc.remove([]), 0)


if __name__ == "__main__":
    unittest.main()
