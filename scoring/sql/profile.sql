-- SpartanRoute profiling. Read-only. Run with:
--   python scoring/tools/q.py scoring/sql/profile.sql
-- Statements are separated by a doubled semicolon for q.py (psql users: use a single one).
-- Don't put a doubled semicolon inside comments: q.py splits on it blindly.
-- Each statement does at most one sequential scan of a table.

-- 0. identity + sizes (confirm we're on the VM DB, not another local Postgres)
select current_database(), inet_server_addr(), current_setting('transaction_read_only') ro,
       (select n_live_tup from pg_stat_user_tables where relname='stop_observations') obs_rows,
       pg_size_pretty(pg_total_relation_size('stop_observations')) obs_size,
       (select n_live_tup from pg_stat_user_tables where relname='trip_cancellations') cancel_rows,
       (select n_live_tup from pg_stat_user_tables where relname='feed_polls') poll_rows;;

-- 1. column breakdown per agency
select agency,
       count(*)                                                            n,
       count(*) filter (where arrival_delay  is not null)                  arr_delay,
       count(*) filter (where arrival_time   is not null)                  arr_time,
       count(*) filter (where arrival_time is not null and arrival_delay is null)     time_only,
       count(*) filter (where arrival_time is null and arrival_delay is not null)     delay_only,
       count(*) filter (where arrival_time is null and arrival_delay is null)         dep_only_or_skip,
       count(*) filter (where departure_delay is not null)                 dep_delay,
       count(*) filter (where stop_relationship = 'SKIPPED')               skipped,
       count(*) filter (where stop_sequence = -1)                          no_seq,
       count(*) filter (where stop_id = '')                                no_stop_id,
       count(*) filter (where route_id is null)                            no_route,
       count(*) filter (where direction_id is null)                        no_dir,
       count(*) filter (where vehicle_id is null)                          no_vehicle,
       count(*) filter (where n_updates = 1)                               one_update,
       count(*) filter (where arrival_delay = 0)                           delay_eq_0,
       count(*) filter (where abs(arrival_delay) > 3600)                   delay_gt_1h,
       -- last poll that saw this row was >5 min before the (predicted) arrival:
       -- the value is a forecast, not an observation
       count(*) filter (where arrival_time - extract(epoch from last_seen_at) > 300) unconfirmed_5m,
       count(*) filter (where arrival_time - extract(epoch from last_seen_at) > 1800) unconfirmed_30m
from stop_observations group by agency;;

-- 1b. delay distribution per agency (seconds)
select agency, count(*) n,
       round(min(arrival_delay)/60.0,1) min_m,
       (percentile_cont(array[0.01,0.1,0.5,0.9,0.99]) within group (order by arrival_delay))::int[] p01_10_50_90_99_sec,
       round(max(arrival_delay)/60.0,1) max_m
from stop_observations where arrival_delay is not null group by agency;;

-- 1c. how far ahead of arrival was the last sighting? (lead = arrival - last_seen, seconds)
select agency,
       width_bucket(arrival_time - extract(epoch from last_seen_at), array[-600,0,60,120,240,300,600,1800,3600]) b,
       min((arrival_time - extract(epoch from last_seen_at))::int) lo,
       max((arrival_time - extract(epoch from last_seen_at))::int) hi,
       count(*) n
from stop_observations where arrival_time is not null group by 1,2 order by 1,2;;

-- 1d. does start_date agree with the local date of the arrival (3h rollover)?
select agency,
       count(*) filter (where to_char((to_timestamp(arrival_time) at time zone 'America/Los_Angeles') - interval '3 hours','YYYYMMDD') <> start_date) date_mismatch,
       count(*) n
from stop_observations where arrival_time is not null group by agency;;

-- 1e. same trip/day/stop stored twice (once with seq, once with -1)?
select agency, count(*) dup_groups from (
  select agency, trip_id, start_date, stop_id from stop_observations
  group by 1,2,3,4 having count(*) > 1 and bool_or(stop_sequence = -1)) d group by agency;;

-- 1f. zero-delay placeholder trips: every row delay=0 and no vehicle ever
select agency, count(*) trips, sum(n) rows from (
  select agency, trip_id, start_date, count(*) n
  from stop_observations group by 1,2,3
  having bool_and(coalesce(arrival_delay, departure_delay, 0) = 0) and bool_and(vehicle_id is null)) t
group by agency;;

-- 2. rows per service day (+ day of week, trips, skipped)
select agency, start_date, to_char(to_date(start_date,'YYYYMMDD'),'Dy') dow,
       count(*) rows, count(distinct trip_id) trips, count(distinct route_id) routes,
       count(*) filter (where stop_relationship='SKIPPED') skipped,
       round(avg(arrival_delay)/60.0,2) avg_delay_m
from stop_observations group by 1,2 order by 2,1;;

-- 3. cancellations per service day, and how many "cancelled" trips also have stop rows
select c.agency, c.start_date, to_char(to_date(c.start_date,'YYYYMMDD'),'Dy') dow,
       count(*) cancels, count(distinct c.route_id) routes,
       count(*) filter (where exists (select 1 from stop_observations o
            where o.agency=c.agency and o.trip_id=c.trip_id and o.start_date=c.start_date
              and o.last_seen_at > c.last_seen_at)) uncancelled_later,
       count(*) filter (where exists (select 1 from stop_observations o
            where o.agency=c.agency and o.trip_id=c.trip_id and o.start_date=c.start_date)) has_stop_rows
from trip_cancellations c group by 1,2 order by 2,1;;

-- 3b. top cancelled routes
select agency, route_id, count(*) cancels, count(distinct start_date) days
from trip_cancellations group by 1,2 order by 3 desc limit 15;;

-- 4. poll status per agency per day
select agency, (polled_at at time zone 'America/Los_Angeles')::date d, status, count(*),
       round(avg(n_observations)) avg_obs, round(avg(duration_ms)) avg_ms
from feed_polls group by 1,2,3 order by 2,1,3;;

-- 4b. collection gaps > 10 min between consecutive polls (any status)
with p as (select agency, polled_at, lag(polled_at) over (partition by agency order by polled_at) prev
           from feed_polls)
select agency, prev at time zone 'America/Los_Angeles' gap_start_pt,
       polled_at at time zone 'America/Los_Angeles' gap_end_pt, polled_at - prev gap
from p where polled_at - prev > interval '10 minutes' order by gap desc limit 30;;

-- 4c. gaps in *useful* data: > 10 min between consecutive status='ok' polls
with p as (select agency, polled_at, lag(polled_at) over (partition by agency order by polled_at) prev
           from feed_polls where status = 'ok')
select agency, count(*) n_gaps, sum(polled_at - prev) total_gap, max(polled_at - prev) worst
from p where polled_at - prev > interval '10 minutes' group by 1;;

-- 4d. feed staleness: ok polls whose feed_timestamp lags the poll by > 5 min
select agency, count(*) stale_polls,
       max(extract(epoch from polled_at) - feed_timestamp)::int worst_lag_s
from feed_polls where status='ok' and extract(epoch from polled_at) - feed_timestamp > 300 group by 1;;

-- 4e. error messages
select agency, left(error, 120) err, count(*), max(polled_at) last
from feed_polls where error is not null group by 1,2 order by 3 desc limit 15;;

-- 5. cancellations per poll by local day (n_cancellations = CANCELED/DELETED trip
--    entities present in that poll's feed, i.e. a snapshot, not new cancels)
select agency, (polled_at at time zone 'America/Los_Angeles')::date d,
       to_char((polled_at at time zone 'America/Los_Angeles')::date,'Dy') dow,
       count(*) ok_polls, min(n_cancellations) min_c, round(avg(n_cancellations),1) avg_c,
       max(n_cancellations) max_c, round(avg(n_observations)) avg_obs
from feed_polls where status='ok' group by 1,2 order by 1,2;;

-- 5b. VTA (agency code SC) cancellations per poll by hour, today vs. same weekday last week
select (polled_at at time zone 'America/Los_Angeles')::date d,
       extract(hour from polled_at at time zone 'America/Los_Angeles')::int h,
       round(avg(n_cancellations)) avg_c, round(avg(n_observations)) avg_obs
from feed_polls
where status='ok' and agency='SC'
  and (polled_at at time zone 'America/Los_Angeles')::date in
      ((now() at time zone 'America/Los_Angeles')::date,
       (now() at time zone 'America/Los_Angeles')::date - 7)
group by 1,2 order by 2,1;;

-- 5c. VTA: which routes are cancelled on today's service date vs. the last 14 days
select route_id,
       count(*) filter (where start_date = to_char(now() at time zone 'America/Los_Angeles','YYYYMMDD')) today,
       count(*) filter (where start_date <> to_char(now() at time zone 'America/Los_Angeles','YYYYMMDD')) prior_days,
       count(distinct start_date) filter (where start_date <> to_char(now() at time zone 'America/Los_Angeles','YYYYMMDD')) prior_n_days
from trip_cancellations
where agency='SC' and start_date >= to_char(now() at time zone 'America/Los_Angeles' - interval '14 days','YYYYMMDD')
group by 1 order by 2 desc, 3 desc limit 30;;

-- 5d. VTA: when did today's cancellations first appear? (posted in advance vs. in real time)
select date_trunc('hour', first_seen_at at time zone 'America/Los_Angeles') first_seen_hour_pt, count(*) n
from trip_cancellations
where agency='SC' and start_date = to_char(now() at time zone 'America/Los_Angeles','YYYYMMDD')
group by 1 order by 1
