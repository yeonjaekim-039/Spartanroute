# scoring (Phase 3)

Pure Python, no web framework. Input: candidate itineraries + user weights + arrival deadline.
Output: ranked itineraries with P(late), expected arrival, leave-by time, and a short explanation.
Reads delay history from the collector's `stop_observations` table.

## Delay computation (step 1)

Standard library only, plus psycopg for `extract.py` (the read-only pull from the VM).

| Module | Does |
|---|---|
| `gtfs.py` | Archive index (`data/gtfs/<agency>/<feed_version>.zip`), version choice (newest published on or before the service date, among versions whose feed dates cover it), calendars, stop_times |
| `delays.py` | Per stop row: scheduled time, delay (VTA from stop_times, BART as reported), observed vs unconfirmed (240 s rule) |
| `cancellations.py` | Cancelled only if the last cancellation sighting is after the last stop-row sighting; relabels a cancelled trip's unconfirmed and missing stops |
| `daytype.py` | day_type from the main active service; holiday / modified / normal; low-coverage flag |
| `cache.py` | Local SQLite cache, `data/scoring/cache.sqlite` (raw snapshots + results) |
| `run_day.py` | CLI |

```bash
# needs the SSH tunnel on 127.0.0.1:5434 only for days not cached yet
python -m scoring.run_day 20261117        # compute one completed service date, print sanity numbers
python -m scoring.run_day --days          # day_type + coverage for every collected date
python -m pytest scoring                  # tests (no DB needed)
```

## Delay distributions (step 2)

| Module | Does |
|---|---|
| `outcomes.py` | One outcome per trip × day × stop; next-bus wait for cancelled trips |
| `histograms.py` | 30 s bins, −10 to +60 min, under/over; probabilities, quantiles, blending |
| `distributions.py` | L0–L4 buckets, `w = n/(n+k)` blending, `estimate(...)` with level, trip-days and n_days |
| `build_dist.py` | Builds `stop_outcome` and every level into the cache |

```bash
python -m scoring.build_dist                 # after run_day; cache only, ~3 min
python scoring/tools/fixture_check.py        # estimates for the OTP fixture's legs
python scoring/tools/departure_check.py      # are VTA timepoint departures missing at random?
```
