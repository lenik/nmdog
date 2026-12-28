FROM debian:trixie
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    systemd systemd-sysv udev dbus network-manager iproute2 iputils-ping python3 && rm -rf /var/lib/apt/lists/*
CMD ["/sbin/init"]
