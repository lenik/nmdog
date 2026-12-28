# nmdog

`nmdog` is a NetworkManager connection watchdog. It records the connections
that should stay online and brings them back up when they are dropped, for
example by an operations script that takes a connection down by mistake.

## Usage

```bash
# Save the currently active connections
nmdog save > connections.json
nmdog save -o connections.json --type ethernet --device 'eth*'

# Bring the saved connections back up once
cat connections.json | sudo nmdog load
sudo nmdog load connections.json

# Watch them continuously
sudo nmdog watch --interval 10s --max-tries 5 connections.json
```

### save

By default `save` records the active connections managed by NetworkManager,
skipping loopback and externally managed ones.

- `-o, --output FILE` write to FILE instead of stdout
- `-c, --name PATTERN` / `-x, --exclude PATTERN` include or exclude by name glob
- `-u, --uuid UUID` select by UUID
- `-t, --type TYPE` filter by type (`ethernet`, `wifi`, `bridge`, ...)
- `-d, --device PATTERN` filter by device glob
- `-a, --all` include inactive connections
- `--external` include loopback and externally managed connections
- `--autoconnect` only connections with autoconnect enabled

### load

Reads a snapshot from FILE or stdin and brings up any connection that is down.
`--force` reactivates connections that are already up.

### watch

- `-i, --interval TIME` time between checks (default `10s`)
- `-m, --max-tries N` recovery attempts per outage, `0` = unlimited (default `5`)
- `-F, --fault-threshold N` consecutive failed checks before recovering (default `2`)
- `-c, --cooldown TIME` wait after giving up before retrying (default `5m`)
- `--once` run one check cycle and exit

`load` and `watch` also accept `--dry-run`, `--timeout`, `--skip-busy`,
`--no-restart-nm` and `--no-enable-networking`.

## systemd services

Each snapshot gets its own `nmdog@NAME.service` instance, which watches
`/etc/nmdog/NAME.json`.

```bash
nmdog save > office.json
sudo nmdog install office.json   # enable the service (copies the snapshot to /etc/nmdog)
sudo nmdog up office.json        # start it
sudo nmdog down office.json      # stop it
sudo nmdog remove office.json    # stop and disable it
```

Leave out `FILE` to act on all nmdog services:

- `nmdog install` installs every snapshot in `/etc/nmdog`
- `nmdog up` starts all installed services
- `nmdog down` stops all running services
- `nmdog remove` removes all services

`nmdog install --now FILE` also starts the service, and `--force` replaces an
existing snapshot with the same name. `remove` keeps the snapshot files.

Shared options live in `/etc/default/nmdog` (`NMDOG_OPTS`); per-service options
go in `/etc/nmdog/NAME.conf`. A service reloads its snapshot automatically when
it changes. Logs: `journalctl -u 'nmdog@*' -f`.

## Repository layout

- `src/` - Python sources (`nmdog.py` CLI and `nmdog_core.py` core logic, `nmdog_service.py` systemd control)
- `data/` - systemd unit and default service configuration
- `tests/` - Python unit tests (`unittest`)
- `debian/` - Debian packaging metadata
- `po/` - gettext message catalogs
- `man/` - AsciiDoc man page sources (`man/*.adoc`)
- `meson.build` - install rules, tests, and helper targets

## Build and test

### Build dependencies (Debian example)

```bash
sudo apt install meson ninja-build python3 gettext asciidoctor
```

### Configure and build

Use the absolute build directory `/build`:

```bash
meson setup /build
ninja -C /build
```

### Run tests

```bash
meson test -C /build
```

Meson runs `python3 -m unittest discover` against `tests/test_*.py`.

## i18n (gettext)

`nmdog` uses gettext translations under `po/` (`*.po` + generated `.mo` files).

- Installed runtime loads translations from system locale dir.
- Dev runtime (`/build/nmdog`) prefers project-local translations from `/build/po` if present.

### Sync translation catalogs

Use `posync` to update catalogs from current source strings:

```bash
ninja -C /build posync
```

`posync` will:

- add missing messages into each language from `po/LINGUAS`
- remove obsolete messages no longer used in source

### Build translation files

```bash
ninja -C /build
```

### Quick locale testing

Prefer `LANGUAGE=<lang>` for predictable gettext selection in dev shells:

```bash
LANGUAGE=ja /build/nmdog -h
LANGUAGE=zh_CN /build/nmdog -h
```

`LANG=<lang>.<encoding>` may depend on whether that locale is generated on your system.

## Install / symlink helpers

Normal install:

```bash
meson install -C /build
```

Debug symlink workflow (under configured prefix):

```bash
ninja -C /build install-symlinks
ninja -C /build uninstall-symlinks
```

## Debian package

```bash
dpkg-buildpackage -us -uc
```

## License

Copyright (C) 2026 Lenik <nmdog@bodz.net>

Licensed under **AGPL-3.0-or-later**.  
This project explicitly opposes AI exploitation and AI hegemony, and rejects
mindless MIT-style licensing and politically naive BSD-style licensing.  
See `LICENSE` for the full text and supplemental project terms.
