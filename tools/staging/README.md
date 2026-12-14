# Dashboard staging on the homelab (dev only)

**Internal staging, not part of the product (D27).** Nothing here goes into the SD card image,
the Pi's `install.sh` or the app installer. It runs the real WeatherPi dashboard on sample
data in Docker on `homelab-1`, so dashboard changes can be looked at before they reach a Pi.

- The real `weatherpi.web` app and the real `weatherpi.logger.Logger` loop, run by
  [`tools/sample-dashboard.py`](../sample-dashboard.py), on Debian trixie with the Pi's apt
  Python packages (D10).
- Sample history: 14 days at 5-minute intervals, including rows the pre-2.1.0 logger would have
  stored with an 85 °C or −127 °C poll averaged in, a few exact 85.0/−127.0 rows, and one day
  with no data.
- Live: a new reading every minute from a fake probe that sometimes returns 85 °C, −127 °C or
  nothing (the 2.1.0 logger drops those), and random rain. The Today row and the stepped
  lines move as readings arrive; the "clock not set" notice switches on and off every 20 min.

**URL:** <http://weatherpi.home> (LAN and tailnet only: Caddy answers `403` to anyone else, and
no port is published on the host).

## Set up (once)

On `homelab-1`, as `main`:

```bash
sudo new-stack weatherpi      # user + group 'weatherpi', /opt/stacks/weatherpi (2770), main in the group
exit                          # log out and back in so the new group is active
```

Then from the repo on the PC (Git Bash):

```bash
STAGING_HOST=main@homelab-1 tools/staging/deploy.sh
```

and add this site to `/opt/stacks/caddy/Caddyfile` (then `docker exec caddy caddy reload --config /etc/caddy/Caddyfile`):

```caddy
http://weatherpi.home, http://weatherpi.internal {
	# Staging only: LAN and tailnet clients, nobody else
	@outside not remote_ip private_ranges 100.64.0.0/10 fd7a:115c:a1e0::/48
	respond @outside "Not available" 403
	reverse_proxy weatherpi-staging:8080
}
```

The container joins Caddy's `proxy` network, so Caddy reaches it by name.

## Day to day

| What | How |
|---|---|
| Update after a code change | `tools/staging/deploy.sh` from the PC (keeps the sample data) |
| **Reset the sample data** | On homelab-1: `cd /opt/stacks/weatherpi && ./reset-sample-data.sh` (new history is seeded on start) |
| Show / hide the clock notice now | `rm` / `touch /opt/stacks/weatherpi/data/run/systemd/timesync/synchronized` |
| Logs | `cd /opt/stacks/weatherpi && docker compose logs -f` |
| A range directly | `http://weatherpi.home/?range=7d` (`24h`, `7d`, `30d`, `all`) |
| Stop it | `cd /opt/stacks/weatherpi && docker compose down` |

Settings are the `SAMPLE_*` variables in `docker-compose.yml` (see `python tools/sample-dashboard.py --help`).
