-- WeatherPi: list stored temperatures that look like an 85 °C or -127 °C DS18B20 poll was
-- averaged into them (D30). READ-ONLY: it changes nothing.
--
-- Before 2.1.0 the logger averaged every poll in a write window, sentinel values included.
-- One 85 °C poll among ~10 shifts that row up by several degrees; one -127 °C poll pulls it
-- down by ~15 °C. Such a row disagrees with both neighbours while they agree with each other.
--
-- Run on the Pi (as root; the database is only readable by the weatherpi user and root):
--   sudo sqlite3 -readonly -header -column /var/lib/weatherpi/db/weatherpi.db \
--       < find-temp-spikes.sql
--
-- Thresholds (edit the `p` line): off_c = how far a row must be from BOTH neighbours,
-- agree_c = how close the neighbours must be to each other, max_gap_min = neighbours further
-- apart than this are skipped (a logging gap, nothing to compare against).
WITH p(off_c, agree_c, max_gap_min) AS (VALUES (4.0, 1.5, 130)),
n AS (
    SELECT id, timestamp, temp_c,
           LAG(temp_c)     OVER w AS prev_c,
           LEAD(temp_c)    OVER w AS next_c,
           LAG(timestamp)  OVER w AS prev_ts,
           LEAD(timestamp) OVER w AS next_ts
    FROM temperature_readings
    WINDOW w AS (ORDER BY timestamp, id)
)
SELECT n.id,
       n.timestamp,
       round(n.temp_c, 2)                              AS temp_c,
       round(n.prev_c, 2)                              AS prev_c,
       round(n.next_c, 2)                              AS next_c,
       round(n.temp_c - (n.prev_c + n.next_c) / 2, 2)  AS off_by_c,
       CASE WHEN n.temp_c > (n.prev_c + n.next_c) / 2
            THEN 'high: 85 C poll?' ELSE 'low: -127 C poll?' END AS looks_like
FROM n, p
WHERE n.prev_c IS NOT NULL AND n.next_c IS NOT NULL
  AND abs(n.temp_c - n.prev_c) > p.off_c
  AND abs(n.temp_c - n.next_c) > p.off_c
  AND abs(n.prev_c - n.next_c) <= p.agree_c
  AND (julianday(n.next_ts) - julianday(n.prev_ts)) * 1440 <= p.max_gap_min
ORDER BY n.timestamp;
