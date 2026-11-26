# Scoring module plan (Phase 3)

Status: **plan only, module not written yet.**
Part A is the plan as written on 2026-11-17, before any data could be profiled.
Part B lists changes made after the first profiling run on 2026-11-25. **Part B was approved on 2026-11-25** and overrides Part A where they differ.

### Order of work
1. **Collector first, before any scoring code.**
   - Store `schedule_relationship` (CANCELED vs DELETED) in `trip_cancellations`: schema migration, parse/store changes, tests (B6).
   - Archive static GTFS by version under `data/gtfs/<agency>/<feed_version>.zip`, with a weekly fetch that keeps old versions (B1).
   - Deploy both to the VM. Rows recorded before the deploy have `schedule_relationship = NULL`.
2. Then the scoring module, following Parts A + B.

Profiling tools: `scoring/tools/q.py` (read-only runner) and `scoring/sql/profile.sql`.
Agency codes in the DB: `SC` = VTA, `BA` = BART.

---

## Part A: Original plan (2026-11-17)

### 1. Delay per observation
- **Main case:** use `arrival_delay` when it's present. For a trip's first stop, where there's no arrival, use `departure_delay`.
- **Scheduled time:** for rows with a delay it's `arrival_time - arrival_delay`. That covers them without static GTFS.
- **Rows with a time but no delay:** delay = `arrival_time` minus the scheduled time from `stop_times`, matched on `(trip_id, stop_sequence)`, or on `stop_id` when the sequence is -1. GTFS times are offsets from local noon minus 12h on the service date, which handles times past 24:00 and daylight-saving changes. This step needs the static zips.
- **Rows that are only a prediction:** the stored value is just the last forecast we saw. Label each row by how far ahead of the arrival that forecast was made: `arrival_time - epoch(last_seen_at)`.
  - Up to about one poll interval (≤ ~240 s): treat it as observed.
  - More than that: treat it as unconfirmed and leave it out of the distributions.
  - Check unconfirmed rows against the gaps in `feed_polls`. An unconfirmed row caused by our collector being down is missing data. One caused by the bus dropping out of the feed may itself be a sign of trouble, so count those separately.
- **Rows that look like schedule placeholders:** some feeds fill in `delay = 0` for trips with no live tracking. If profiling shows many `delay = 0`, single-update rows with no vehicle ID, drop trips whose delays are all 0 and that never had a vehicle.
- **Days still in progress:** only score service dates before today.
- **Cancellations and skipped stops:** count them as outcomes, not as missing data. A cancelled trip adds one "missed" outcome at each of its stops, using the stop list from static `stop_times`, since we store no stop rows for it.
  - v1 stores this as an infinite delay, so it counts toward P(late) at every threshold.
  - v2 could swap in the actual wait for the next trip, which is closer to what a rider experiences.
  - Cancelled trips that later reappear with stop updates count as not cancelled.

### 2. Buckets
- **Bucket key:** `(agency, route_id, direction_id, stop_id, scheduled hour in local time, day_type)`.
  - Bucket by the **scheduled** hour, not the actual one. Otherwise late buses slide into the next hour's bucket and skew both.
  - `day_type` is weekday or weekend. Store Saturday and Sunday separately anyway, because their service differs, and merge them only if the data turns out too thin.
- **What each bucket stores:** a histogram, not a fitted curve. That's 30-second bins from −10 to +60 min, plus counts for "over 60 min" and "cancelled or skipped", plus `n_trip_days`. P(late) is then a cumulative sum, and transfers can later be handled by combining histograms.

### 3. Sparse buckets
- **Sample size:** rows from the same bus at consecutive stops are correlated, so count **distinct trip-days**, not rows.
- **Fallback chain:**
  1. stop × hour ± 1
  2. route + direction × nearby stops (same fifth of the route by stop sequence) × hour
  3. route + direction × day_type
  4. agency
- **Blending:** mix each level with the next as `w = n/(n+k)`, starting with k ≈ 20 trip-days. Return the level used and the sample size with every estimate, so the explanation can say things like "based on 14 trips".

### 4. Holidays
- **Where flags live:** a `scoring/calendar.py` module plus a versioned `scoring/data/special_dates.csv` (`date, kind, note`). Scoring only reads from the database and never writes to it.
- **Holiday:** a date where GTFS `calendar_dates.txt` drops the weekday service. It goes into the Sunday bucket, since agencies typically run Sunday service on those days.
- **Atypical:** a weekday that runs the normal schedule but with unusual demand or traffic. These stay in the raw data but are left out of the default buckets.
  - Thanksgiving week: Mon 2026-11-23 to Fri 11-27, with Thanksgiving itself on Thu 11-26. Thursday and probably Friday should come out as holidays from GTFS.
  - SJSU recess days and winter break, from the academic calendar.
- **If those weeks are queried directly:** the scorer falls back to normal weekday data and lowers its confidence label.

---

## Part B: Changes after profiling (2026-11-25, approved)

Data as of 2026-11-25 ~18:00 PT: 2.94 M stop rows (1.3 GB), service dates 11-05 (partial) to 11-25 (in progress), 18.6 k polls, 9.1 k cancellation rows.

1. **VTA delay always comes from static GTFS.** VTA never fills `arrival_delay` or `departure_delay` (0 of 2.70 M rows), so every VTA row is a time-only row. Every observed and cancelled VTA trip_id checked matched the 20261103 static feed, so the join works today. When 511 publishes a new feed, trip_ids can change. Proposed:
   - Archive each static zip under `data/gtfs/<agency>/<feed_version>.zip`.
   - Pick the version whose `feed_start_date..feed_end_date` covers the service date.
   - Report rows that fail to match a scheduled stop instead of dropping them silently.
2. **BART joins on `stop_id` only.** `stop_sequence` is −1 on every BART row. BART delays are never negative (min 0, 11.6 % exactly 0), so the feed rounds early arrivals up to on time. That's harmless for P(late) but worth one line in the explanation text. Also, 5–25 % of BART RT trip_ids aren't in static GTFS. This doesn't matter for delay, because BART reports delay directly, but it does for the cancellation stop lists.
3. **Keep the 240 s confirmed cutoff.** Polls come about every 3 min (~470 per day per agency). The lead-time distribution shows a natural break at 240 s: the 240–300 s bin holds 0.2 % of rows. Unconfirmed rows (lead > 300 s) are 3.4 % for VTA and 2.3 % for BART. There were **no collector gaps over 10 min**, so essentially all unconfirmed rows are vehicles dropping out of the feed, not our downtime. Proposal: exclude them from the delay histogram, but count them in a `dropped` bin per bucket, so a route that often vanishes is visible.
4. **Coverage from observations, not poll status.** On Sat 11-14 BART polls returned `ok` with ~9 observations each (57 stop rows for the day, vs ~10 k on a normal Saturday), and 11-15 was partial. Status `ok` doesn't mean data. Proposal: a per-agency, per-service-date coverage check (rows vs the median for that day type). Exclude low-coverage days entirely rather than letting them thin out buckets.
5. **Drop the zero-delay placeholder rule.** No trip has all-zero delay with no vehicle, and every row has a vehicle_id.
6. **Cancellations need stricter handling before they drive P(late).** On weekdays VTA lists 350–660 trips per service date as cancelled, which is 9–17 % of the 3,887 trips in its main weekday service. That's high enough to dominate P(late) for VTA. Issues:
   - ~25 % of cancelled trips get stop updates after the cancellation (un-cancelled), and ~40 % have stop rows at some point.
   - The collector stores CANCELED and DELETED the same way. DELETED usually means a trip was replaced, not that it didn't run.

   Proposed:
   - A trip counts as cancelled only if its last cancellation sighting is after its last stop-row sighting.
   - Stops confirmed before a mid-trip cancellation count as observed, and only the remaining stops count as cancelled.
   - Report cancellation probability as its own number in the explanation ("1 in 7 trips at this hour was cancelled") alongside delay.
   - Validate a sample of "cancelled" trips against later stop rows before v1 treats cancellation as infinite delay.
   - Collector change (moved to step 1 of the order of work): store `schedule_relationship` in `trip_cancellations`.
7. **Holidays come from GTFS service, not the weekday name.** The static feed already encodes Thanksgiving week:
   - **Thu 11-26:** VTA runs only service 72916 "Sunday/Holiday" (2,173 trips). BART swaps weekday service 72953 for 75396.
   - **Wed 11-25 and Fri 11-27:** VTA drops about 30 school/partial-week services and adds others (3,913 scheduled trips vs 3,955 last Wednesday). BART runs its normal schedule.

   Proposal: derive `day_type` from the set of active service_ids (holiday = the main weekday service removed and Sunday service added). Mark days like 11-25 and 11-27 as "modified weekday" through `special_dates.csv`, plus the SJSU calendar for recess days.
8. **Today's VTA cancellations are not holiday service.** All 519 trips cancelled for 11-25 belong to service 72914 (the regular "Weekday" service), and GTFS schedules all of them for today. They first appeared in the real-time feed between 4 and 7 am, so they were not posted in advance. The full-day total is on track with a normal weekday (529 last Wednesday, 663 yesterday). The per-poll count was higher than last Wednesday from 6 to 11 am (~300–335 vs ~190–215) and similar after noon. The likely cause is a same-day shortage of operators or vehicles. Keep 11-25 in the raw data, but mark it atypical as part of Thanksgiving week.
9. **Weekends will mostly fall back.** There are only 3 Saturdays and 3 Sundays (about 2 after the BART outage), against about 14 complete weekdays. Weekend cancellation rates also differ (VTA Sat ~40 per poll, Sun ~7–18). Keep Saturday and Sunday separate as planned, and expect weekend estimates to come from fallback levels 3–4 for now. Show that in the confidence label.
10. **Small things:**
    - Exclude the partial first day (11-05) and the current day.
    - Rows where `start_date` disagrees with the local arrival date are negligible (119 rows).
    - No duplicate stop rows.
    - BART average delay was elevated on 11-18 to 11-21 (3.2–4.2 min vs ~1.4 min typical), with an extra ~400 trips on 11-20. Treat it as a real disruption and keep it.

---

## Part C: Delay distributions (step 2, approved 2026-11-26)

### Evidence (20 usable service dates, 11-06 to 11-25)
- VTA sends `departure_time` only at timepoints (69% of timepoint rows, 0% elsewhere) and never a delay. BART sends departure delays but never a negative one, so BART shows no early departures by construction.
- Buses hold at VTA timepoints: 32.5% arrive > 1 min early, 2.9% depart that early.
- **Missing departures are not missing at random.** Intermediate timepoint rows without `departure_time` arrive early far more often (48.5% > 1 min early, median −0.90 min) than rows with one (27.9%, median +0.22 min); the late tail is the same (~10% > 5 min late). The gap is flat across hours. Last stops never have a departure (expected; nobody boards there).

### 1. Per-stop outcomes (`outcomes.py`, cache table `stop_outcome`)
One row per (trip, service date, stop) on every usable day (low-coverage days excluded; disruption, modified and holiday days kept, holidays under their GTFS day_type).
- `outcome`: ran | dropped (vanished from the feed; counts as ran for P(cancel)) | cancelled | deleted (counted separately, not in P(cancel)).
- **Departure delay (boarding risk), trips that ran:** BART reported delay; VTA timepoint with `departure_time`: departure − scheduled departure; VTA non-timepoint: arrival delay as proxy (no holding; dwell makes it slightly overstate earliness). **VTA timepoint without `departure_time`: left out** (`dep`). Because that's biased low (see evidence), a second histogram `dep_hi` fills those rows with the arrival delay as an upper bound; estimates report both until we decide.
- **Arrival delay (alighting risk), trips that ran:** as in step 1.
- **Effective delay** (`eff`, ran + cancelled): ran = arrival delay. Cancelled = time until the **next scheduled non-cancelled trip** on the same route and direction reaches that stop that service day: its observed time if its row is observed, otherwise its scheduled time (including trips never seen in the feed, from GTFS, and realtime-only extra trips), minus the cancelled trip's scheduled time. No later trip that day → over-60-min bin, counted as `no_next_bus`.
- **v2:** use the first bus to *physically* reach the stop after the cancelled trip's scheduled time (that can be the previous trip running late), instead of the next scheduled one.

### 2. Histograms, buckets, fallback (`histograms.py`, `distributions.py`)
- 30 s bins from −10 to +60 min plus under/over bins. Measures per bucket: `dep`, `dep_hi`, `arr`, `eff`.
- Counts per bucket: rows, trip-days, **n_days (distinct service dates; days, not trips, are the independent unit for the tails)**, ran, dropped, cancelled, deleted, no_next_bus.
- P(cancel) = cancelled / (ran + dropped + cancelled), reported on its own.
- Levels: L0 (agency, route, direction, stop, scheduled hour, day_type); L1 same stop, hour ±1; L2 route + direction, same fifth of the trip by stop position, same hour; L3 route + direction, all hours; L4 agency.
- Blending from L4 up with w = n/(n+k), k = 20 trip-days (n scaled by the share of rows that have the measure). Every estimate returns the blended distribution, P(cancel), and per level: n trip-days, n_days, weight; plus the level with the largest weight.
- All levels are precomputed into the cache by `python -m scoring.build_dist` (cached days only, no VM access).

### 3. Sanity check
Fixture `routing/tests/fixtures/plan_milpitas_to_sjsu.json` (its stop IDs are synthetic, so stops are matched by name and route, direction from GTFS). Each leg at its own scheduled hour, weekday: P(departs > 1 min early) at boarding (with the `dep_hi` bound), P(cancelled), P(arrives > 5 min late) at alighting, effective-delay p90, and the level used with trip-days and n_days.
