"""p0view60: the P0 acceptance bundle for ``MP4_VIEW_ENABLED``, at the scale the defect was measured.

``test_join38_e2e_scale.py`` proves the mechanism works at index45 scale and
``test_serve38_view_binding.py`` proves the durable ledger at shape scale.  What was missing is the
pair of claims the ROADMAP P0 gate actually rests on:

* the binding survives a **process restart at that scale** — a viewer who pressed seek to 45 minutes
  before the resolver was recreated must land on the same representation, under the same validator,
  part way through a rollout;
* the **measurement an operator promotes on is the one the real path writes**.  ``mp4_view`` is
  emitted by the periodic log, read by ``tools/mp4_view_canary.py`` and folded into a GO.  Nothing
  had joined them: here the tool is handed the records the request path itself produced.

Plus both sides of the defect measured rather than derived — what the stored file costs a player
that wants both tracks of one instant (before), what the same instant costs through the view across
a walk of six seeks (after) — and the rule that nothing else is fetched while it happens.

Synthetic file, production request path: the scale suite's own fixture (3.6 GiB faststart, 3.2 MB
index, 100k chunks, ctts reorder, audio 163 MiB from the video of the same instant), the real
``resolver.mp4_layout``, the real proxy, provider, stream manager and metrics register.  Only what
lives outside the resolver is held locally: no network, no Telegram, no PostgreSQL, no real session.
"""
from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

_HERE = Path(__file__).parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE / "fixtures"))

import join38_scale_synth as synth
import test_join38_e2e_scale as scale
import test_serve38_e2e_range as e2e
from resolver import playback_view, transfer_metrics
from tools import mp4_view_canary as canary

SESSION = e2e.SESSION
DEEP_SECONDS = scale.DEEP_SECONDS
PROD_BLOCK = scale.PROD_BLOCK
MiB = 1 << 20

#: Where a viewer goes by pressing seek: the opening, three positions, 45 minutes, just past it.
WALK_SECONDS = (0.5, 300.0, 1200.0, DEEP_SECONDS, DEEP_SECONDS + 8.0, 3600.0)
#: Presentation instants (0.08 s each) one seek window must carry, both tracks.
STOP_PAIRS = 6


class _Thresholds:
    """The tool's own defaults, read the way ``parse_thresholds`` reads argparse's namespace."""

    max_retained_bytes = canary.MAX_RETAINED_BYTES
    max_file_views = canary.MAX_FILE_VIEWS
    max_pins = canary.MAX_PINS
    max_pressure_share = 0.25
    min_qualified = 1


class _Walk(scale._Scale):
    """The scale fixture plus the arithmetic of a walk: what each stop needs in both representations."""

    def _stop(self, seconds: float, pairs: int = STOP_PAIRS) -> dict:
        chunk = int(seconds / synth.CHUNK_SECONDS)
        begin, length = self._window_at(chunk, pairs)
        sizes = [int(self.file["sizes"][track][index])
                 for index in range(chunk, chunk + pairs)
                 for track in (synth.VIDEO, synth.AUDIO)]
        return {
            "at": seconds,
            "chunk": chunk, "begin": begin, "length": length,
            "samples": sum(sizes),
            "stored_hull": self._stored_hull(chunk, pairs),
            "planned": self._planned_reads(begin, length),
        }

    async def _fetch_stop(self, stop: dict, *, session_id: str = SESSION) -> dict:
        """One seek: the response, the provider reads it caused and the wall clock it took."""
        since = len(self.source.requests)
        started = time.monotonic()
        status, headers, body, _elapsed, _reads = await self._get(
            self._range(stop["begin"], stop["length"]), session_id=session_id)
        took = time.monotonic() - started
        self.assertEqual(status, 206, "a seek window was not served as a partial response")
        self.assertEqual(headers.get("content-range"),
                         f"bytes {stop['begin']}-{stop['begin'] + stop['length'] - 1}/{self.total}")
        self.assertEqual(body, self._view_bytes(stop["begin"], stop["length"]),
                         "a seek window was not the presentation order layout38 describes")
        return {"headers": headers, "reads": self.source.requests[since:], "seconds": took}

    async def _walk(self, *, session_id: str = SESSION) -> dict:
        """One viewer, six seeks, both tracks of six instants each: measured, not modelled."""
        stops = []
        for value in WALK_SECONDS:
            stop = self._stop(value)
            stop.update(await self._fetch_stop(stop, session_id=session_id))
            stops.append(stop)
        for stop in stops:
            unplanned = set(map(tuple, stop["reads"])) - set(stop["planned"])
            self.assertFalse(unplanned,
                             f"a seek pulled {len(unplanned)} read(s) the planner did not derive")
        return {
            "stops": stops,
            "fetched": sum(count for stop in stops for _off, count in stop["reads"]),
            "planned": sum(count for stop in stops for _off, count in stop["planned"]),
            "hull": sum(stop["stored_hull"] for stop in stops),
            "useful": sum(stop["length"] for stop in stops),
            "seconds": sum(stop["seconds"] for stop in stops),
        }


class TestSidStabilityAcrossRestart(_Walk):
    """The claim the durable ledger exists for: a restart re-binds, it does not re-decide differently."""

    async def test_a_restarted_process_serves_the_same_view_to_the_same_session(self):
        sid = "p0view60resume0001"
        first = await self._fetch_stop(self._stop(DEEP_SECONDS), session_id=sid)
        etag = first["headers"].get("etag")
        self.assertTrue(etag, "a view served at scale handed the player no validator")
        self.assertEqual(etag, playback_view.session_etag(ref=e2e.REF, total=self.total,
                                                          session_id=sid))

        playback_view.reset_state()  # the process is gone; the ledger file on disk is not
        self.assertEqual(self._stats()["file_views"], 0, "the in-memory view registry kept the view")

        before = len(self.source.requests)
        nxt = self._stop(DEEP_SECONDS + 8.0)
        second = await self._fetch_stop(nxt, session_id=sid)
        self.assertEqual(second["headers"].get("etag"), etag,
                         "the restarted process rebound this session to a different representation")
        # One view re-derived for the file rather than one per request, and the recovery is bounded by
        # the head budget: a restart may cost a re-read, never a re-fetch of the film.
        self.assertEqual(self._stats()["states"], {"layout": 1},
                         f"a restart left the registry holding {self._stats()['states']}")
        spent = sum(count for _off, count in self.source.requests[before:])
        self.assertLessEqual(spent, nxt["length"] + playback_view.prefix_budget_bytes()
                             + 2 * PROD_BLOCK,
                             f"the first read after a restart cost {spent} B of provider traffic")

    async def test_a_second_viewer_of_the_same_file_joins_the_same_representation(self):
        stop = self._stop(DEEP_SECONDS)
        first = await self._fetch_stop(stop, session_id=SESSION)
        etag = first["headers"].get("etag")
        self.assertTrue(etag, "the first viewer was served a view without a validator")
        second = await self._fetch_stop(stop, session_id=e2e.OTHER)
        self.assertEqual(second["headers"].get("etag"), etag,
                         "two viewers of one file were given two representations of it")
        paid_first = sum(count for _off, count in first["reads"])
        paid_second = sum(count for _off, count in second["reads"])
        self.assertLess(paid_second, paid_first,
                        f"the second viewer paid {paid_second} B for blocks the first had already "
                        f"bought at {paid_first} B: the representation was not shared")
        self.assertEqual(self._stats()["file_views"], 1, "one file produced two view records")

    async def test_a_reader_that_never_named_a_session_stays_on_the_stored_file(self):
        """ttl38 at scale: an unnamed read is the shipped path, and nothing is remembered about it."""
        stop = self._stop(DEEP_SECONDS)
        status, headers, body, _e, _r = await self._get(
            self._range(stop["begin"], stop["length"]), session_id=None)
        self.assertEqual(status, 206)
        self.assertEqual(body, self.file["bytes"][stop["begin"]:stop["begin"] + stop["length"]],
                         "a sessionless read was handed view bytes")
        self.assertIsNone(headers.get("etag"), "an unbound reader was given a view validator")
        self.assertEqual(self._stats()["pins"], 0, "a read that never qualified was pinned anyway")


class TestTallyDescribesTheRealPath(_Walk):
    """The canary instrument and the code it measures must agree on one run's own numbers."""

    async def test_the_served_path_produces_a_go_from_the_tool_that_measures_it(self):
        metrics = transfer_metrics.get_transfer_metrics()
        opened = metrics.period_log_record()          # seq N: the window's baseline
        await self._open_start()
        warmed = metrics.period_log_record()          # seq N+1
        walked = await self._walk()
        final = metrics.period_log_record()           # seq N+2
        self.assertEqual(len({opened["run_id"], warmed["run_id"], final["run_id"]}), 1,
                         "one process published two run_id values")
        self.assertEqual(final["seq"], opened["seq"] + 2, "the periodic sequence is not contiguous")

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "resolver.log"
            path.write_text("".join(
                f"resolver[123]: transfer_metrics {transfer_metrics.format_period_log_line(record)}\n"
                for record in (opened, warmed, final)), encoding="utf-8")
            records, stats = canary.iter_metric_lines([str(path)])
            self.assertEqual(stats["bad_lines"], 0, "the release wrote a line the reader cannot parse")
            verdict = canary.build_verdict(
                canary.tally(canary.fold_runs(records, None, None)),
                canary.parse_thresholds(_Thresholds()), None)
        self.assertTrue(verdict["ok"],
                        f"a window that served {walked['fetched']} B refused its own verdict: "
                        f"{verdict.get('refused') or verdict['checks']}")
        tally = verdict["tally"]
        self.assertGreater(tally["qualified"], 0)
        self.assertGreater(tally["viewed"], 0,
                           "the reads were booked, but none of them as served under a view")
        for reason in canary.SAFETY_REASONS:
            self.assertNotIn(reason, tally["raw"], f"the real path booked a safety-named reason: {reason}")
        self.assertIn("registry", final["mp4_view"],
                      "an on window published the tally without its gauges")
        self.assertGreaterEqual(final["mp4_view"]["registry"]["file_views"], 1)

    async def test_a_read_with_the_switch_off_books_nothing_at_all(self):
        metrics = transfer_metrics.get_transfer_metrics()
        before = metrics.mp4_view_record()
        stop = self._stop(DEEP_SECONDS)
        with patch.dict(os.environ, {playback_view.FLAG_ENABLED: "false"}):
            status, headers, body, _e, _r = await self._get(
                self._range(stop["begin"], stop["length"]), session_id="p0view60off0001")
        after = metrics.mp4_view_record()
        self.assertEqual(status, 206)
        self.assertEqual(body, self.file["bytes"][stop["begin"]:stop["begin"] + stop["length"]],
                         "with the switch off the file was not the shipped one")
        self.assertIsNone(headers.get("etag"), "an off window advertised a view validator")
        self.assertEqual(before, after,
                         "an off read moved the view tally: a null must stay a null, not an almost-null")

    async def test_the_served_read_is_booked_in_the_vocabulary_the_canary_folds(self):
        """A read the view served must appear by name, or the tool has nothing to count."""
        metrics = transfer_metrics.get_transfer_metrics()
        view = metrics.mp4_view_record() or {}
        before_qualify = dict(view.get("qualify", {}))
        before_raw = dict(view.get("raw", {}))
        stop = self._stop(DEEP_SECONDS)
        _s, _h, _b, _e, _r = await self._get(self._range(stop["begin"], stop["length"]),
                                             session_id="p0view60vocab001")
        after = metrics.mp4_view_record() or {}
        grew_qualify = {name: count - before_qualify.get(name, 0)
                        for name, count in after.get("qualify", {}).items()
                        if count > before_qualify.get(name, 0)}
        grew_raw = {name: count - before_raw.get(name, 0)
                    for name, count in after.get("raw", {}).items()
                    if count > before_raw.get(name, 0)}
        self.assertEqual(grew_qualify.get("qualifies"), 1,
                         f"a served read booked {grew_qualify} instead of one qualifies")
        self.assertEqual(grew_raw, {}, "a read served under a view also booked a stored reason")
        self.assertLessEqual(set(after.get("qualify", {})), set(playback_view.VIEW_QUALIFY_OUTCOMES))
        self.assertLessEqual(set(after.get("raw", {})), set(playback_view.VIEW_RAW_REASONS))


class TestOrdinaryMoovBooksItsRefusal(_Walk):
    """A file that cannot be viewed says so by name; an unexplained refusal is what a canary must not see."""

    shape = "ordinary"

    async def test_an_ordinary_moov_is_refused_by_name_and_costs_no_reorder(self):
        metrics = transfer_metrics.get_transfer_metrics()
        before = dict((metrics.mp4_view_record() or {}).get("raw", {}))
        status, headers, body, _e, _r = await self._get(self._range(0, PROD_BLOCK),
                                                        session_id="p0view60moov0001")
        after = dict((metrics.mp4_view_record() or {}).get("raw", {}))
        self.assertEqual(status, 206)
        self.assertEqual(body, self.file["bytes"][:PROD_BLOCK], "an ordinary movie was reordered")
        self.assertIsNone(headers.get("etag"), "a refused file advertised a view validator")
        self.assertEqual(self._stats()["states"], {"none": 1})
        grew = {name: count - before.get(name, 0) for name, count in after.items()
                if count > before.get(name, 0)}
        self.assertTrue(grew, "a file that got no view booked no reason at all")
        self.assertLessEqual(set(grew), set(playback_view.VIEW_RAW_REASONS))


class TestWideIndexBooksItsRefusal(_Walk):
    shape = "wide-index"

    async def test_an_index_beyond_the_budget_is_declined_by_name_not_silently(self):
        metrics = transfer_metrics.get_transfer_metrics()
        before = dict((metrics.mp4_view_record() or {}).get("raw", {}))
        status, headers, _b, _e, _r = await self._get(self._range(0, PROD_BLOCK),
                                                      session_id="p0view60wide0001")
        after = dict((metrics.mp4_view_record() or {}).get("raw", {}))
        self.assertEqual(status, 206)
        self.assertIsNone(headers.get("etag"), "an undecided file advertised a view validator")
        grew = {name: count - before.get(name, 0) for name, count in after.items()
                if count > before.get(name, 0)}
        self.assertTrue(grew, "the wide index was refused without naming the reason")
        self.assertLessEqual(set(grew), set(playback_view.VIEW_RAW_REASONS))


class TestSeekCostBeforeAndAfter(_Walk):
    """Before and after on one machine in one test: the defect is the distance between the tracks."""

    async def test_before_a_stored_seek_hands_one_track_and_the_whole_distance(self):
        _chunk, video_at, audio_at = self._instant(DEEP_SECONDS)
        separation = abs(audio_at - video_at)
        self.assertGreater(separation // MiB, 100,
                           f"the fixture stopped modelling the separation ({separation // MiB} MiB)")
        self.assertLess(separation // MiB, 400, "the fixture changed shape mid-suite")
        metrics = transfer_metrics.get_transfer_metrics()
        before = metrics.mp4_view_record()
        with patch.dict(os.environ, {playback_view.FLAG_ENABLED: "false"}):
            started = time.monotonic()
            status, headers, body, _e, reads = await self._get(
                self._range(video_at, PROD_BLOCK), session_id="p0view60before001")
            took = time.monotonic() - started
        self.assertEqual(status, 206)
        self.assertEqual(body, self.file["bytes"][video_at:video_at + PROD_BLOCK])
        self.assertFalse(video_at <= audio_at < video_at + PROD_BLOCK,
                         "the stored block already held both tracks, so there is no seek defect here")
        paid = sum(count for _off, count in reads)
        # The stored path pays whole blocks, and an unaligned seek spans one or two of them; what it
        # never pays is the distance, because the distance is not what it asked for.
        self.assertGreaterEqual(paid, PROD_BLOCK, f"a block-sized read cost {paid} B")
        self.assertLessEqual(paid, 2 * PROD_BLOCK, f"a block-sized read cost {paid} B")
        # The player's actual cost for the audio of the instant it asked for, in blocks of its own:
        self.assertGreater(separation // PROD_BLOCK, 100,
                           f"the audio of this instant sat {separation // PROD_BLOCK} blocks away")
        self.assertIsNone(headers.get("etag"))
        self.assertEqual(metrics.mp4_view_record(), before, "the off path booked a view read")
        self.assertLess(took, 10.0, f"one stored block took {took:.2f}s to serve")

    async def test_after_the_same_walk_buys_both_tracks_without_the_distance(self):
        await self._open_start()
        walked = await self._walk()
        self.assertEqual(len(walked["stops"]), len(WALK_SECONDS))
        self.assertLess(walked["fetched"] * 5, walked["hull"],
                        f"useful {walked['useful']} B cost {walked['fetched']} B against a stored "
                        f"distance of {walked['hull']} B")
        self.assertLessEqual(walked["fetched"], walked["planned"],
                             "the walk paid for more than it had planned")
        self.assertLess(walked["seconds"], 3.0 * len(WALK_SECONDS),
                        f"the walk took {walked['seconds']:.2f}s")
        for stop in walked["stops"]:
            # The window a seek needs is the samples it plays, not the disc distance between them:
            # contiguous in presentation order, with both tracks of every instant inside it.
            self.assertGreaterEqual(stop["length"], stop["samples"])
            self.assertLessEqual(stop["length"], stop["samples"] + 4096,
                                 f"a window of {stop['samples']} B of samples spanned "
                                 f"{stop['length']} B, and its stored span was {stop['stored_hull']} B")
        # The defect is positional, and the suite is honest about that: the fixture's separation grows
        # towards the end of the program, so only the deep positions pay the distance.  Asserting it
        # for every stop would grade the wrong claim - and passed only where the file is already wide.
        deep = next(stop for stop in walked["stops"] if stop["at"] == DEEP_SECONDS)
        self.assertGreater(deep["stored_hull"], 100 * MiB,
                           f"at 45 minutes the stored span of one window was {deep['stored_hull']} B")
        self.assertGreater(deep["stored_hull"], 32 * deep["length"],
                           "the stored distance stopped being orders of magnitude wider than "
                           f"the {deep['length']} B the player needed")
        shallow = [stop for stop in walked["stops"] if stop["at"] < DEEP_SECONDS]
        self.assertTrue(any(stop["stored_hull"] < deep["stored_hull"] // 8 for stop in shallow),
                        "the walk no longer spans both sides of the separation, so the deep "
                        "numbers prove nothing about position")

    async def test_the_walk_touches_no_other_file_and_holds_the_registry_ceiling(self):
        await self._open_start()
        walked = await self._walk()
        self.assertGreater(walked["fetched"], 0,
                           "the walk fetched no bytes, so the single-file claim below would be vacuous")
        keys = {key.split("|v38:")[0] for key, _block in self.mgr._cache}
        self.assertEqual(len(keys), 1, f"one viewer reached {len(keys)} files: {sorted(keys)[:3]}")
        self.assertTrue(next(iter(keys)).startswith("tg:"),
                        f"the stream key of this film is not a telegram key: {next(iter(keys))}")
        stats = self._stats()
        self.assertLessEqual(stats["retained_bytes"], 96 * MiB,
                             "the walk pushed the registry past its own retained-bytes ceiling")
        self.assertLessEqual(stats["file_views"], 4, "one viewer made more than one file view")
        self.assertLessEqual(stats["pins"], 4096, "one viewer out-pinned the default ledger")


if __name__ == "__main__":
    unittest.main()
