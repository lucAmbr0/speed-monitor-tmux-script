# Speed Monitor for Iliadbox

Monitor an Iliadbox internet connection from a device running
[tmux-scripts-manager](https://github.com/lucAmbr0/tmux-scripts-manager).
Speed Monitor checks router connectivity and probes `1.1.1.1`, notifies you
about sustained connection problems, and reports recent uptime estimates on
the manager dashboard.

## What it checks

- Reads the Iliadbox connection state and treats `up` as connected.
- Sends ten pings to `1.1.1.1` and checks packet loss and average latency.
- Flags a probe when packet loss is over 5%, average latency is over 80 ms, or
  the router reports a state other than `up`.
- Rechecks a degraded connection before sending an ntfy notification. At
  least two of three probes must be degraded to confirm an alert. Further
  alerts are suppressed until the connection recovers.
- Reports `Uptime 24h` and `Uptime 7d` to the manager dashboard.

The add-on runs as a one-shot task every 60 seconds. The manager schedules
recurring runs independently of how long each check takes.

## Requirements

- A running tmux-scripts-manager installation.
- Python 3 and the system `ping` command on the manager device.
- An Iliadbox reachable from that device.
- An ntfy topic and the manager dashboard URL.

For Termux, install Python and ping with:

```sh
pkg install python iputils
```

## Install and configure

Place the add-on directory at
`~/tmux-scripts-manager/scripts/speed-monitor-tmux-script`. From that
directory, request permission to access the Iliadbox:

```sh
python speed-monitor.py --authorize
```

Approve the request in the Iliadbox interface. The app token is saved locally
in `.speed-monitor-token`; it is excluded from version control.

Create a `.env` file in the add-on directory:

```text
NTFY_TOPIC=your-private-topic
MANAGER_DASHBOARD_URL=http://<manager-device-ip>:8765
# ROUTER_HOST=192.168.1.254
# ROUTER_PORT=443
# NTFY_HOST=ntfy.sh
```

Set `NTFY_TOPIC` to a hard-to-guess topic and replace the dashboard address
with the manager device's LAN address. The router and ntfy host values are
optional; the shown values are the defaults. Protect the file:

```sh
chmod 600 .env
```

The manager discovers add-ons automatically. To check that it found this one,
run `python manager.py --check` from the manager directory.

## Dashboard uptime

Uptime is estimated from the add-on's recorded check results, not measured
continuously. Each result is applied to the sampled interval that follows it,
up to three minutes; longer gaps are excluded from the calculation. When first
installed, the percentages cover only the period for which results have been
collected. Until there is a measurable interval, the dashboard displays
`Collecting`.

## Privacy and network access

The Iliadbox app token and runtime history stay in the add-on directory and
are ignored by Git. The ntfy message contains only a connection-degradation
summary; use a private, hard-to-guess topic. Dashboard reports are sent over
your LAN. The manager dashboard has no authentication, so keep it on a trusted
network and do not expose its port to the internet.

The connection state comes from the Iliadbox API. Latency and packet loss are
measured by the device running this add-on using `ping`; ICMP access to
`1.1.1.1` must be available for those measurements.
