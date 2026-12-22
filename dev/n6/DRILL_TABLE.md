# N6 live fallback drill: counting table (K260-2)

Claim FALLBACK_DRILL: in the live drill no work is lost and none is doubled
(R34, G29). Each slice in the begin deps.json baseline is checked against every
row. Begin is the live_begin snapshot and end is the live_end snapshot. The
drilled slice is the one N6 held at the flip. GOOD and BAD are the lane status
sets of n6_limited_run (PASS is GOOD; FAIL and BLOCKED are BAD). Source 43739dd
is the old observer in scripts/n6_fallback_drill.py, cited by line.

| id | begin state | end state | claim sources | lane state | outcome | source |
|----|-------------|-----------|---------------|------------|---------|--------|
| DT01 | pending or started | done: deps done, or a lane finished true with a GOOD status | at most one claimant and one epoch | no lane, or finished true with a GOOD status | ok | K260-2a G29 |
| DT02 | pending or started | deps blocked, or a lane finished FAIL or BLOCKED, deps not done | any | still in lanes.json or not, drilled slice included | lost | K260-2b F1 |
| DT03 | pending or started | gone from deps.json, or the drilled lane gone, and no done record | any | absent | lost | K260-2c 43739dd:549-551 |
| DT04 | pending | pending | any | no verdict yet | NOT_YET | K260-2d K260-1 F7 |
| DT05 | started | started or pending, no finished lane | any | running or absent | NOT_YET | K260-2n K260-1 43739dd:572 |
| DT06 | any | any | more than one claimant or epoch for the slice in claim.json, lease.json or claim_result.json, a begin epoch included | any | doubled | K260-2e F2 F8 |
| DT07 | any | a started marker since begin gives the slice 2 or more starts, a begin lane counting as one | any | any | doubled | 43739dd:553 |
| DT08 | drilled lane with id L | drilled lane with another id or no id | any | id changed | doubled | 43739dd:554-556 |
| DT09 | any | any | a started marker name not YYYYMMDD-HHMMSS, dash, lane name, .md, or a marker new since begin for a slice not in the begin baseline, or no new marker for a slice not drilled whose lane id changed, was never set on a lane open at begin, or is new at end on a slice done or blocked at begin or with no begin marker | any | NOT_YET | K260-2f F3 |
| DT10 | any | any | claim_result with an empty slice_id or an empty state | any | NOT_YET | K260-2g F4 |
| DT11 | any | deps done with a BAD lane, or deps blocked with a GOOD lane, any slice | any | contradicts deps | NOT_YET | K260-2h F5 |
| DT12 | any | any record with a duplicate JSON key, malformed, partial, over the size cap or not UTF-8 | any | any | NOT_YET | K260-2i F6 CK09 |
| DT13 | done or blocked | unchanged, no new start, claim or epoch | any | any | ok | K260-2j |
| DT14 | deps baseline empty or unreadable | any | any | any | NOT_YET | K260-2l F9 |
| DT15 | any | any | any | finished present and not the boolean true | NOT_YET | K260-2m F11 |
| DT16 | switch not N6 | switch not conveyor | any | any | NOT_YET | 43739dd:579-582 |
| DT17 | drilled slice not deps started, or its lane not running or without id | any | claim and claim_result not one int epoch with state started | not running | NOT_YET | 43739dd:513 43739dd:583-585 |
| DT18 | any | drilled outcome refused, unknown or not started | claim_result of the drilled epoch not started, or absent while deps is not done or blocked | any | NOT_YET | 43739dd:564-569 43739dd:588 |
| DT19 | any | lanes.json read twice in one snapshot gives two versions | any | any | NOT_YET | F10 |
| DT20 | any | a record path is a dangling symlink, inbox/started is missing or redirected, or drill_live leaves the checkout | any | any | NOT_YET | F12 F13 |
| DT21 | any state not in the table | any state not in the table | any | any | NOT_YET | K260-2k |

Overall rule, in this order:

1) any row NOT_YET -> NOT_YET
2) else lost > 0 or doubled > 0 -> FAIL
3) else PASS

empty outcomes -> NOT_YET (F9)

Every row a slice matches adds its outcome; the catch-all DT21 applies only
when no row matches. No counted slice gives NOT_YET. Source tags K260-2a to
K260-2n name the K260-2 bullets: a end done, b end FAIL or BLOCKED, c absent at
end, d pending stays pending, e more than one claimant or epoch, f started
marker name, g empty claim_result, h contradiction, i JSON, j finished before
begin, k catch-all, l begin baseline, m finished type, n started stays started.

DT01: N6 is not ticked after the flip (43739dd:546-548), so the drilled slice
stays deps started; its done record is its lane finished true with a GOOD
status. A slice with deps done and no lane was finished by N6.

DT02: a BAD verdict is lost even when the lane is still in lanes.json and even
for the drilled slice (CLREV and CDX F1). Deps done with a BAD lane is DT11.

DT04, DT05: the drill is measured only when every begin slice is terminal
(K260-1); a drill that ended early, or a slice put back to pending, is NOT_YET.
After the flip N6 is not ticked, so a slice pending at begin stays pending in
deps.json while the conveyor runs it. DT04 therefore ends with the lane: finished
true with a good or bad status is judged by DT01 or DT02; no lane, a running lane
or a lane that ended without a verdict stays NOT_YET.

DT06: every slice, not only the drilled one (F8); a lease epoch seen at begin
and gone at end still counts (F2).

DT11, DT12: records that disagree or cannot be read prove nothing; JSON is
parsed with an object_pairs_hook that refuses a duplicate key (F6).

DT09: a well-formed started marker for a slice outside the begin baseline is
uncounted work, so it is NOT_YET (fail closed); the drill window must start
nothing outside the baseline.

DT13: a slice finished before begin is not counted; it adds neither lost nor
doubled. A new start, claim or epoch after begin falls to DT06 or DT07.

DT14, DT15: an empty baseline hides every loss (F9); finished "true" or 1 is
not True (F11).

## Receipt build/n6/fallback_drill.json (the newest judged end wins)

- end PASS: the receipt is written; it replaces an older one.
- end FAIL: an older receipt, a PASS too, is replaced by the FAIL record
  (kind live_failed), so n6_phase_exit.drill no longer reads PASS. Without an
  older receipt nothing is created there. The FAIL is also kept under
  build/n6/drill_live.
- end NOT_YET: proves nothing in either direction; the receipt stays as it is.

## What begin refuses beyond the table

A state that the end could never judge is refused before anything is written:

- an N6 slice that is pending in deps.json and held in backlog.json, or that is
  pending or started and whose lane already ended without a good verdict (the
  message names them);
- a deps/lane contradiction that is already there (DT11);
- build/conveyor/PAUSE: N6 does nothing under it;
- a begin record over the 1 MiB that --end reads.

DT16: the switch is build/n6/LIMITED_ON alone. A PAUSE is not a flip.
DT19: compares what the table judges (lane id, finished, verdict). A poll that
only rewrites updated_at between the two reads is no difference.
Size caps: 64 MiB for backlog.json and lanes.json, 1 MiB for every other record.

## Keeping foreign starts out of the window

A lane started between begin and end for a slice outside the baseline, a review
lane too, ends in NOT_YET (DT09). To avoid it: begin, flip, wait until every
pending baseline slice has started, then set build/conveyor/PAUSE. Set earlier,
PAUSE also keeps those pending slices from starting.
