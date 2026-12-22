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
| DT07 | drilled, or in the begin baseline | a started marker since begin gives the slice 2 or more starts, a begin lane counting as one | any | any | doubled | 43739dd:553 |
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

1) lost > 0 or doubled > 0 -> FAIL
2) else any row NOT_YET -> NOT_YET
3) else PASS

empty outcomes -> NOT_YET (F9)

Every row a slice matches adds its outcome; the catch-all DT21 applies only
when no row matches. No counted slice gives NOT_YET. Source tags K260-2a to
K260-2n name the K260-2 bullets: a end done, b end FAIL or BLOCKED, c absent at
end, d pending stays pending, e more than one claimant or epoch, f started
marker name, g empty claim_result, h contradiction, i JSON, j finished before
begin, k catch-all, l begin baseline, m finished type, n started stays started.

A FAIL fact wins over a NOT_YET fact in the same snapshot, a contradiction
(DT11) included: NOT_YET would let a later end judge again, after the traces of
the FAIL are gone. An absence is a fact only in a record that was read: DT03
does not match with deps.json or lanes.json unreadable, or lanes.json torn. DT02
counts deps blocked without lanes.json, and a bad finish seen in lanes.json (the
first of its two reads) only when deps.json was read. A directory in
inbox/started is no start.

DT01: N6 is not ticked after the flip (43739dd:546-548), so the drilled slice
stays deps started; its done record is its lane finished true with a GOOD
status. A slice with deps done and no lane was finished by N6. A slice that is no
longer in deps.json at end, or a GOOD finish on a lane without an id, proves
nothing (DT21).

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
nothing outside the baseline. A restart of such a slice is DT09 too, never DT07.
A begin marker that is gone at end is NOT_YET too:
the conveyor deletes no marker, so the end list is not the whole list.

DT13: a slice finished before begin is not counted; it adds neither lost nor
doubled. A new start, claim or epoch after begin falls to DT06 or DT07.
A pending or started slice whose lane had already finished at begin proves
nothing either: DT01 and DT02 count only a finish that is new since begin (the
begin lane was still running, or the end lane has another id), otherwise DT21.
A begin lane whose finished is neither true nor false counts as finished here.

DT14, DT15: an empty baseline hides every loss (F9); finished "true" or 1 is
not True (F11).

## Receipt build/n6/fallback_drill.json (one begin, one verdict)

A begin record is judged once. Its name in build/n6/drill_live says where it is:
<slice>.begin.json (open), <slice>.judging.json (an end has reserved it),
<slice>.judged.json (closed: verdict, counts and rows). <slice>.flipped.json is
written once, by --flipped, and stays beside each of them: it repeats the id of
its begin record, and only with it can end say PASS.

end works in this order, under the lock:

1. It renames begin to judging before it reads any live state. When that cannot
   be done, end refuses: no verdict, nothing changed.
2. It moves an older receipt to <slice>.superseded.json, so a judged FAIL never
   stands beside an older PASS. When that cannot be done, end refuses: no
   verdict, and the begin record gets its name back.
3. It takes the snapshot, judges and publishes:

- end PASS: only with the flipped record of this begin; the judged record, then
  the receipt, which names the time of the flipped record (flipped_at).
- end FAIL: the judged record first. When there was an older receipt, a PASS
  too, the FAIL record (kind live_failed) then takes its place, so
  n6_phase_exit.drill no longer reads PASS. Without an older receipt nothing is
  created there. The FAIL is also kept as <slice>.failed.json.
- end without a valid flipped record: a PASS becomes NOT_YET with the reason "no
  proof that the switch was off while the slice was open"; a FAIL stands.
- end NOT_YET: proves nothing in either direction; the older receipt and the
  begin record get their names back, and end may run again as often as needed.
  The last one is kept as <slice>.not_yet.json. When the receipt's rename fails,
  the message names the file: rename it by hand before the next --end, never
  after one, which may have judged FAIL.

A later end of the same slice refuses "already judged <verdict>", or "was being
judged; run a new drill" after a run that died, or whose rename back failed.
Only the names decide that; no other record is read for it. A new drill needs
another slice, because begin refuses a slice that has any of the four records.

end repeats the id check of begin (below), unless the verdict is FAIL, which
stands whatever the rows say. A second row of an id, or no row of the drilled
slice in backlog.json, refuses and closes the drill, because that state can go
away again; the older receipt is put back. backlog.json is checked first, so
what it shows closes the drill also when autopilot.json is unreadable. Only when
backlog.json is in order does an unreadable autopilot.json just refuse: both
names are put back.

A write that fails is named on stderr and the others are still tried: the exit
code is 1 for a FAIL or NOT_YET, and 2 for a PASS without its receipt (run a new
drill). A begin record nested deeper than any that begin writes (20 levels) is
refused before anything changes, exit code 2. A run that died leaves the judging
or the judged name and no new receipt, which is the safe side: an older receipt is
still in place or in `<slice>.superseded.json`, and no later run puts that file
back.

## What begin refuses beyond the table

A state that the end could never judge is refused before the begin record is
written (only the lock file of the run comes and goes):

- an N6 slice that the end could never count (the message names them): pending
  in deps.json and held in backlog.json; pending or started with a lane that has
  already finished, or whose finished is neither true nor false; pending while scripts/conveyor.py has no N6_OFF_STARTS that
  is exactly True, because nothing starts it after the flip (a started slice
  needs no start path); named by lease.json but not in deps.json;
- a deps/lane contradiction that is already there (DT11);
- build/conveyor/PAUSE: N6 does nothing under it;
- a begin record over the 1 MiB that --end reads;
- an id whose judged row may not be the row that runs, because the conveyor
  takes the first valid row and autopilot rows first: the drilled id does not
  stand exactly once in backlog.json, or it, an open slice of the baseline or a
  lane in flight stands there more than once or also in autopilot.json (slices,
  chain_slices); an autopilot.json that is unreadable (absent is a fresh one).

DT16: the switch is build/n6/LIMITED_ON alone, and only a LIMITED_ON confirmed
absent is the flip. One that is still there with a refused or unreadable gate
reads as "unknown" and proves nothing. A PAUSE is not a flip.
DT19: compares what the table judges (lane id, finished, verdict). A poll that
only rewrites updated_at between the two reads is no difference.
Size caps: 64 MiB for backlog.json, lanes.json and autopilot.json, 1 MiB for
every other record.

## One snapshot, one run at a time

The live state that is judged, and that the begin checks read, comes from one
snapshot, taken once. PAUSE, N6_OFF_STARTS, autopilot.json and the begin and
flipped records are read beside it under the same lock. The switch is read before
and after the other files of the snapshot; two different answers are "unknown".
begin, flipped and end each hold build/n6/fallback_drill.lock (pid and time inside) over
snapshot, judge and publish; a second run is refused and names the holder. A
stale lock is never removed by itself: check that the pid is gone, then delete
the file by hand. Deleting the lock of a live run lets a second run in.

## What each fact proves

Only a proven fact counts; everything else is NOT_YET at end or a refusal at
begin. Invalid is broken JSON or a shape that the file's writer never writes.
Tests: DrillFactTests in tests/test_n6_fallback_drill.py, one per cell.

fact | absent | unreadable or invalid | names a slice outside the baseline
--- | --- | --- | ---
switch (LIMITED_ON) | end: the flip, its only proof; begin refuses | DT16 (refused or unreadable gate, signoff gone); begin refuses | names no slice
deps.json | DT12; begin refuses | DT12; begin refuses | own row, DT21
lanes.json | DT12; begin refuses | DT12, torn between the two reads DT19; begin refuses | own row, DT09
backlog.json | DT12; begin refuses | DT12; begin refuses | lists every slice, proves nothing about one
claim.json | end: settled, normal; begin refuses (DT17) | DT12; begin refuses | own row, DT21, or DT06 with two epochs (a proven double start, FAIL); begin refuses (DT17)
lease.json | DT12; begin refuses | DT12; begin refuses | own row as claim.json (the conveyor's own manager lease is no slice); begin refuses
claim_result.json | DT18 unless deps.json says done or blocked; begin refuses (DT17) | DT12; begin refuses | own row, DT21; begin refuses (DT17)
started markers | DT20; begin refuses | DT09 (malformed name, a begin marker gone), DT12 (an entry that is not a file); begin refuses | DT09
begin record | end and flipped refuse, also when it is already judged or being judged | end and flipped refuse, also when it is nested too deep; a malformed baseline inside it is DT21 | end and flipped refuse (another drill's record)
flipped record | end: NOT_YET instead of PASS; a FAIL stands | the same | the same (its begin_id is not the id of this begin)

## Keeping foreign starts out of the window

A lane started between begin and end for a slice outside the baseline, a review
lane too, ends in NOT_YET (DT09). To avoid it: begin, flip, --flipped, wait until every
pending baseline slice has started, then set build/conveyor/PAUSE. Set earlier,
PAUSE also keeps those pending slices from starting.

## What --flipped proves

The steps are: begin, the operator turns the switch off, --flipped, wait for the
finish, end.

  python scripts/n6_fallback_drill.py --live --flipped --slice <slice>

--flipped takes one snapshot and writes <slice>.flipped.json only when all of
this is true:

- the begin record is there and neither judged nor being judged;
- the switch is proven off (the rule of DT16);
- every live file could be read, and the slice is not finished by the facts of
  DT01 and DT02: it is pending or started in deps.json, and its lane is there
  without a finish.

Anything else refuses by name and writes nothing; run it again as often as
needed. Run it right after the switch goes off, while the lane still runs: a
slice that finished before it has no proof, and its drill can no longer PASS.
No time stamps are compared; the order of the three calls is the proof.

Known limit: the switch may go on and off again between the calls. end proves
only that it is off at the end.
