-- SQLite. Compare temporary inputs for ONE fully expanded request in a local read transaction.
-- Load all three inputs first. On a partial or failed read, leave trace_snapshot empty.
-- They are verifier inputs, never product tables. Names ending in _id or _key are text.
--
-- trace_snapshot: exactly one row (request_id text, user_key text, target text, state text,
--   journal_seq INTEGER, journal_pos INTEGER, page_pos INTEGER). journal_seq is the last numbered
--   action boundary. journal_pos is the latest journal position including supporting rows;
--   page_pos is read from the frozen page. Discard stale results if the journal advances.
--   State comes from the stored request. Delivered or failed means the request is settled.
--
-- journal_edges: read the existing thread journal independently of the Profiler. Supply all
--   request action boundaries through journal_seq, with the original consecutive request-local
--   seq (INTEGER, starting at 1). Do not renumber after extraction. The start or point carries
--   the metadata; an end carries the matching action_id, time and outcome. Source refs locate
--   real journal rows. All boundaries carry request_id, user_key and target. Stream fragments
--   and supporting receipts attach to their action, rather than becoming extra actions.
--   Columns: seq, request_id, user_key, target, action_id, parent_id, actor_id, kind,
--   piece_id, attempt_id, job_run_id, loop_run_id, source_ref, phase, at_us, outcome.
--   at_us is INTEGER UTC microseconds. phase is 'start', 'end' or 'point'; outcome is text.
--
-- drawn_marks: enumerate the actual rendered bar/point elements by graphical role/class,
--   never by the presence of an ID. Retain one row per mark, also if an attribute is absent
--   or the mark belongs to another scope. No filtering on the frontend data or listed IDs.
--   Columns: request_id, user_key, target, action_id, parent_id, actor_id, kind, piece_id,
--   attempt_id, job_run_id, loop_run_id, source_ref, start_us, end_us, outcome.
--   source_ref identifies the start/point journal row. Nullable piece/attempt/run IDs apply
--   only to work with that assignment. NULL end_us means open; point duration is zero.
--   Treat a failed/partial read of either input as unavailable, never as an empty success.
WITH RECURSIVE
s AS (SELECT * FROM trace_snapshot),
edges AS (
  SELECT e.* FROM journal_edges e JOIN s
    ON (e.request_id, e.user_key, e.target) = (s.request_id, s.user_key, s.target)
),
heads AS (
  SELECT e.* FROM edges e WHERE phase IN ('start', 'point')
),
shapes AS (
  SELECT action_id, count(*) FILTER (WHERE phase = 'start') AS starts,
         count(*) FILTER (WHERE phase = 'end') AS ends,
         count(*) FILTER (WHERE phase = 'point') AS points
  FROM edges GROUP BY action_id
),
-- Include only unambiguous shapes in the tree; report all other shapes as defects below.
actions AS (
  SELECT h.request_id, h.user_key, h.target, h.action_id, h.parent_id, h.actor_id,
         h.kind, h.piece_id, h.attempt_id, h.job_run_id, h.loop_run_id, h.source_ref,
         h.seq AS first_seq, e.seq AS last_seq, h.at_us AS start_us,
         CASE WHEN h.phase = 'point' THEN h.at_us ELSE e.at_us END AS end_us,
         CASE WHEN h.phase = 'point' THEN h.outcome ELSE e.outcome END AS outcome
  FROM heads h JOIN shapes n USING (action_id)
  LEFT JOIN edges e ON e.action_id = h.action_id AND e.phase = 'end'
  WHERE (n.starts = 1 AND n.points = 0 AND n.ends <= 1)
     OR (n.starts = 0 AND n.points = 1 AND n.ends = 0)
),
-- Each valid action has exactly one identity and at most one parent. Under one root,
-- a cycle (including a self-loop) cannot be reached from that root. UNION also bounds
-- the walk on corrupt input. Every action must appear exactly once in this result.
tree(action_id) AS (
  SELECT action_id FROM actions WHERE parent_id IS NULL AND kind = 'request'
  UNION
  SELECT child.action_id FROM tree JOIN actions child ON child.parent_id = tree.action_id
),
local_marks AS (
  SELECT b.* FROM drawn_marks b JOIN s
    ON (b.request_id, b.user_key, b.target) = (s.request_id, s.user_key, s.target)
),
mark_counts AS (
  SELECT action_id, count(*) AS copies FROM local_marks GROUP BY action_id
),
faults(action_id, problem) AS (
  SELECT NULL, 'snapshot unavailable or changed'
  WHERE (SELECT count(*) FROM s) <> 1 OR EXISTS (
    SELECT 1 FROM s WHERE request_id IS NULL OR user_key IS NULL OR target IS NULL
       OR state IS NULL OR journal_seq IS NULL OR journal_pos IS NULL
       OR page_pos IS DISTINCT FROM journal_pos
  )
  UNION ALL
  SELECT NULL, 'journal row outside request scope'
  WHERE (SELECT count(*) FROM edges) <> (SELECT count(*) FROM journal_edges)
  UNION ALL
  SELECT NULL, 'missing or repeated journal sequence'
  FROM (SELECT min(seq) AS first, max(seq) AS last, count(*) AS total,
               count(DISTINCT seq) AS distinct_numbers FROM edges)
  WHERE first IS NOT 1 OR last IS NOT (SELECT max(journal_seq) FROM s)
     OR distinct_numbers <> total OR total IS NOT last
  UNION ALL
  SELECT NULL, 'invalid journal boundary' FROM edges
  WHERE NULLIF(trim(action_id),'') IS NULL OR phase IS NULL
     OR phase NOT IN ('start','end','point') OR at_us IS NULL
     OR NULLIF(trim(source_ref),'') IS NULL
     OR (phase IN ('end','point') AND NULLIF(trim(outcome),'') IS NULL)
  UNION ALL
  SELECT action_id, 'unpaired or repeated action boundary' FROM shapes
  WHERE NOT ((starts = 1 AND points = 0 AND ends <= 1)
          OR (starts = 0 AND points = 1 AND ends = 0))
  UNION ALL
  SELECT NULL, 'expected one request root and no other roots'
  FROM (SELECT count(*) FILTER (WHERE parent_id IS NULL) AS roots,
               count(*) FILTER (WHERE kind = 'request') AS requests,
               count(*) FILTER (WHERE parent_id IS NULL AND kind = 'request') AS request_roots
        FROM actions)
  WHERE roots <> 1 OR requests <> 1 OR request_roots <> 1
  UNION ALL
  SELECT a.action_id, 'unreachable from request root (missing parent or cycle)'
  FROM actions a LEFT JOIN tree t USING (action_id) WHERE t.action_id IS NULL
  UNION ALL
  SELECT action_id, 'invalid action identity or time' FROM actions
  WHERE NULLIF(trim(actor_id),'') IS NULL OR NULLIF(trim(kind),'') IS NULL
     OR start_us IS NULL OR end_us < start_us OR last_seq <= first_seq
     OR (attempt_id IS NOT NULL AND piece_id IS NULL)
     OR (kind IN ('piece','worker_attempt') AND piece_id IS NULL)
     OR (kind = 'worker_attempt' AND attempt_id IS NULL)
  UNION ALL
  SELECT a.action_id, 'open action on settled request'
  FROM actions a CROSS JOIN s WHERE s.state IN ('delivered','failed') AND a.end_us IS NULL
  UNION ALL
  SELECT a.action_id, 'request outcome disagrees with settled state'
  FROM actions a CROSS JOIN s WHERE a.kind = 'request' AND s.state IN ('delivered','failed')
    AND a.outcome IS DISTINCT FROM s.state
  UNION ALL
  SELECT c.action_id, 'child outside parent time'
  FROM actions c JOIN actions p ON c.parent_id = p.action_id
  WHERE c.start_us < p.start_us
     OR (p.end_us IS NOT NULL AND (c.end_us IS NULL OR c.end_us > p.end_us))
  UNION ALL
  SELECT NULL, 'mark outside request scope' FROM drawn_marks b
  WHERE NOT EXISTS (SELECT 1 FROM s WHERE
    (b.request_id,b.user_key,b.target) = (s.request_id,s.user_key,s.target))
  UNION ALL
  SELECT NULL, 'mark has no action ID' FROM drawn_marks WHERE NULLIF(trim(action_id),'') IS NULL
  UNION ALL
  SELECT a.action_id, 'recorded action has no mark'
  FROM actions a LEFT JOIN mark_counts m USING (action_id) WHERE m.copies IS NULL
  UNION ALL
  SELECT a.action_id, 'recorded action has repeated marks'
  FROM actions a JOIN mark_counts m USING (action_id) WHERE m.copies > 1
  UNION ALL
  -- Do not disclose unknown IDs, even if the untrusted mark claims to be in scope.
  SELECT NULL, 'mark has no corresponding action' FROM local_marks b
  WHERE NULLIF(trim(b.action_id),'') IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM actions a WHERE a.action_id = b.action_id)
  UNION ALL
  SELECT a.action_id, 'mark fields differ from journal' FROM actions a
  JOIN mark_counts m ON m.action_id = a.action_id AND m.copies = 1
  JOIN local_marks b ON b.action_id = a.action_id
  WHERE (a.parent_id,a.actor_id,a.kind,a.piece_id,a.attempt_id,a.job_run_id,
            a.loop_run_id,a.source_ref,a.start_us,a.end_us,a.outcome)
        IS DISTINCT FROM
        (b.parent_id,b.actor_id,b.kind,b.piece_id,b.attempt_id,b.job_run_id,
            b.loop_run_id,b.source_ref,b.start_us,b.end_us,b.outcome)
)
SELECT (SELECT count(*) FROM shapes) AS recorded, (SELECT count(*) FROM drawn_marks) AS bars,
       count(*) AS differences,
       count(*) = 0 AND EXISTS (SELECT 1 FROM s WHERE state IN ('delivered','failed')) AS verified,
       json_group_array(json_object('action_id', action_id, 'problem', problem)
                        ORDER BY action_id NULLS LAST, problem) AS mismatches
FROM faults;
