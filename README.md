# SNMP Lab Dashboard

Turn a saved interface octet-counter CSV into a traffic dashboard. The project reads only the file you provide. It doesn't poll any device, need credentials, open sockets, or configure monitoring. The included data are synthetic.

## Run it

Python 3.10+, no third-party libraries:

```sh
python dashboard.py counters.example.csv
python dashboard.py counters.example.csv --format html > dashboard.html
python dashboard.py counters.example.csv --format json
python -m unittest -v
```

Open `dashboard.html` directly in a browser. It is a static, self-contained file. Text shows the latest observation per interface; HTML and JSON preserve the earlier observations as well. A timestamp is the time of the later sample in each interval, not the time of a measured peak. Exit code 2 means no report was produced due to an invalid argument, missing file, or malformed input; data-quality and utilization flags are represented in the output, not through exit codes.

## Input and calculations

| CSV column | Meaning |
|---|---|
| `timestamp` | ISO 8601 with seconds and an explicit UTC offset (e.g. `2026-12-15T10:01:00Z`) |
| `device`, `interface` | Stable, printable labels; the pair identifies one interface |
| `speed_bps` | Positive configured link speed in bits per second, applied separately to each direction |
| `counter_bits` | 32 or 64; both octet counters in the row must use this width |
| `uptime_ticks` | Agent uptime in hundredths of a second (32-bit `sysUpTime`) |
| `discontinuity_ticks` | Counter-discontinuity marker in uptime ticks (e.g. `ifCounterDiscontinuityTime`), 0 if observed and never reset since initialization |
| `in_octets`, `out_octets` | Unsigned cumulative byte counts (e.g. `ifInOctets` / `ifOutOctets` or their 64-bit high-capacity equivalents) |

Leave unknown numeric measurements blank instead of replacing them with zero. Timestamps are normalized to UTC, sorted within an interface, and duplicate instants are rejected. The dashboard uses successive observations; it does not fill missing values or bridge a blank reading. A gap over 180 seconds by default, a configuration change, missing continuity marker, lower uptime, or changed discontinuity marker prevents a rate. Lower uptime may also be an uptime counter rollover rather than a reboot; the tool doesn't guess which happened.

The rate is octet delta × 8 ÷ elapsed seconds. Utilization divides that by the configured link speed. Each direction at or above the default 80% threshold is marked HIGH. A decreasing counter with stable markers can be labeled a **wrap estimate** when its modulo delta fits the link's capacity for that interval; it is not proof there was no unrecorded reset. Any interval with enough capacity for a full counter cycle is marked `rollover_ambiguous`, even when the counter increased. A delta above the physical bound is marked `exceeds_link_speed`. These are average estimates, not live alerts; a report cannot tell if a device or port is still active now.

## Practice

1. In the sample, `Gi1/0/7` has 600,000,000 inbound octets over 60 s when corrected for a 32-bit wrap. Run the CLI and verify that it shows 80 Mb/s and flags the 80% threshold.
2. Try `--warn-pct 85 --max-gap 240`. The warning on `Gi1/0/7` clears. The newest `Gi1/0/9` interval now reports 333,333.33 bps inbound and 66,666.67 bps outbound. Its earlier missing outbound reading remains visible in the HTML and JSON.
3. Explain why the discontinuity marker on `Gi1/0/8` matters: the change makes the before/after pair useless for a rate. A new baseline is needed; if the next observation uses the same marker and configuration, it can be compared with the reset-era reading.
