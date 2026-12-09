# A machine with systemd as PID 1 and a normal user, for tools/test-install.sh's "systemd" case.
FROM ubuntu:24.04
RUN apt-get update \
    && apt-get install -y --no-install-recommends systemd systemd-sysv dbus dbus-user-session curl ca-certificates \
    && useradd -m tester
CMD ["/sbin/init"]
