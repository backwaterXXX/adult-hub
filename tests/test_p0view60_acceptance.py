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

import asyncio
import contextlib
import copy
import io
import json
import os
import sys
import time
import unittest
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

_HERE = Path(__file__).parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE / "fixtures"))

import join38_scale_synth as synth
import test_join38_e2e_scale as scale
import test_serve38_e2e_range as e2e
from common import transfer_priority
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
#: A range the gate has to book as qualified.  Only a read ``transport_choice`` counted on the
#: ``qualifies`` side may be billed as an unserved view, and a fixture's own stop is twelve samples: its
#: byte length is a property of the synthetic file, not of the rule under test.  Four times the probe
#: line makes the assertions below about the booking rather than about the layout.
QUALIFYING_WINDOW = 8 * playback_view.SMALL_PROBE_BYTES


class _Thresholds:
    """The tool's own ceilings, read the way ``parse_thresholds`` reads argparse's namespace.

    ``min_window_seconds`` is the one default this suite cannot honour: its ticks are written seconds
    apart, while the shipped default is the resolver's six-hour lapse grace, which no test can wait
    out.  The window-length rule is proven on its own in ``test_p0view60_canary.py``; here the ticks
    only have to be foldable, so the floor is switched off explicitly rather than silently.
    """

    max_retained_bytes = canary.MAX_RETAINED_BYTES
    max_file_views = canary.MAX_FILE_VIEWS
    max_pins = canary.MAX_PINS
    max_pressure_share = 0.25
    min_qualified = 1
    min_window_seconds = 0


def _metric_lines(records) -> list[str]:
    """The exact bytes the periodic logger writes for these records, marker and all."""
    return [f"resolver[123]: transfer_metrics {transfer_metrics.format_period_log_line(record)}\n"
            for record in records]


def _cli_verdict(lines: list[str], *, window=None, report: str = None) -> tuple[int, dict]:
    """Run the operator's own command line over these log lines, and read the verdict back.

    Not the library call: the promotion is made by ``tools/mp4_view_canary.py`` as a program, with its
    reader, its argparse defaults and its ``--json`` file, so that is the consumer this suite ties to
    the producer.
    """
    with TemporaryDirectory() as tmp:
        log = Path(tmp) / "resolver.log"
        out = Path(tmp) / "verdict.json"
        log.write_text("".join(lines), encoding="utf-8")
        argv = ["--metrics-log", str(log), "--json", str(out),
                "--min-window-seconds", str(_Thresholds.min_window_seconds)]
        if window is not None:
            argv += ["--since", str(window[0]), "--until", str(window[1])]
        if report is not None:
            argv += ["--report", report]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = canary.main(argv)
        return code, json.loads(out.read_text(encoding="utf-8"))


def _failed(verdict: dict) -> list[str]:
    return [check["name"] for check in verdict.get("checks", []) if check["ok"] is False]


def _observed(verdict: dict, name: str) -> str:
    return next((check["observed"] for check in verdict.get("checks", [])
                 if check["name"] == name), "")


def _linkage_report(start: float, end: float, *, truncated: bool = False,
                   events: int = 40, cancelled: int = 0) -> dict:
    """A linkage report from the tool that publishes it, stamped over the ticks' own interval.

    ``playback_prewarm_view`` is the real producer of ``playback_vs_prewarm``, and ``iso_utc`` the real
    producer of ``window``: the canary's cross-check is only worth anything if it is fed what the
    release actually writes, not what a test remembers it writing.
    """
    from resolver import playback_measurement as measure
    from tools import report_playback_measurement as producer

    kinds = {kind: {"events": 0, "bytes": 0, "session_id_stated": 0, "session_id_coverage": None,
                    "overload_requests": 0, "cancelled_requests": 0}
             for kind in ("playback", "prewarm")}
    kinds["playback"] = {"events": events, "bytes": events * 4 * (1 << 20),
                         "session_id_stated": events,
                         "session_id_coverage": measure._coverage(events, events),
                         "overload_requests": 0, "cancelled_requests": cancelled}
    kinds["prewarm"] = {"events": 5, "bytes": 5 * (1 << 20), "session_id_stated": 0,
                        "session_id_coverage": None, "overload_requests": 0,
                        "cancelled_requests": 0}
    report: dict = {"background": {"kinds": kinds},
                    "window": {"start": measure.iso_utc(start), "end": measure.iso_utc(end),
                               "hours": (end - start) / 3600.0},
                    "row_counts": {"events": events + 5, "truncated": truncated}}
    report["playback_vs_prewarm"] = producer.playback_prewarm_view(report)
    return report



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
                canary.parse_thresholds(_Thresholds()), None, bad_lines=stats["bad_lines"])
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


class TestDataFlowsFromProducerToConsumer(_Walk):
    """The canary's two halves run against each other, on lines and reports the release itself made.

    ``test_p0view60_canary.py`` proves the verdict rules on ticks a test wrote by hand.  That alone is
    not enough: a tool can be perfectly consistent and still measure a log nobody emits, which is
    exactly how this branch's report key, its ``seq == 1`` baseline and its treatment of a null
    registry block were all wrong.  So every case here starts from
    ``TransferMetrics.period_log_record()`` and ``format_period_log_line()`` — the bytes the resolver
    appends — and hands them to ``tools/mp4_view_canary.py`` the way an operator does, as a command
    line, with ``--json`` read back.

    The shapes a promotion gate has to survive are the four the prompt names: a window that served
    views, one whose counters reset, one that carried no traffic, and one whose data is incomplete.
    """

    async def _served_ticks(self, session_id: str = "p0view60flow001") -> list[dict]:
        """Three real ticks around a real walk: baseline, one read, six seeks."""
        metrics = transfer_metrics.get_transfer_metrics()
        opened = metrics.period_log_record()
        await self._open_start(session_id=session_id)
        warmed = metrics.period_log_record()
        await self._walk(session_id=session_id)
        return [opened, warmed, metrics.period_log_record()]

    async def test_the_command_line_an_operator_runs_goes_green_on_its_own_window(self):
        records = await self._served_ticks()
        start = canary.parse_instant(records[0]["logged_at"], "logged_at")
        end = canary.parse_instant(records[-1]["logged_at"], "logged_at")
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            path.write_text(json.dumps(_linkage_report(start, end)), encoding="utf-8")
            code, verdict = _cli_verdict(_metric_lines(records), window=(start, end),
                                         report=str(path))
        self.assertEqual(code, 0,
                         f"the tool refused the window its own release produced: "
                         f"{verdict.get('refused') or _failed(verdict)}")
        self.assertEqual(verdict["verdict"], "GO")
        self.assertGreater(verdict["tally"]["viewed"], 0,
                           "a served walk folded to no view-served read")
        names = [check["name"] for check in verdict["checks"]]
        for clause in ("playback-linkage", "playback-delivered", "playback-window",
                       "session-coverage"):
            self.assertIn(clause, names, f"the report cross-check never ran: {names}")

    async def test_the_same_lines_withheld_or_broken_are_refused_not_guessed(self):
        """Every way this window could be doctored leaves a mark, and the tool reads the mark."""
        records = await self._served_ticks()
        start = canary.parse_instant(records[0]["logged_at"], "logged_at")
        end = canary.parse_instant(records[-1]["logged_at"], "logged_at")
        with TemporaryDirectory() as tmp:
            truncated = Path(tmp) / "truncated.json"
            truncated.write_text(json.dumps(_linkage_report(start, end, truncated=True)),
                                 encoding="utf-8")
            cases = {
                "no-registry": [self._strip(item, "registry") for item in records],
                "qualify-vanished": records[:2] + [self._strip(records[-1], "qualify")],
                "seq-hole": records[:1] + records[2:],
            }
            for name, mutated in cases.items():
                with self.subTest(case=name):
                    code, verdict = _cli_verdict(_metric_lines(mutated), window=(start, end))
                    self.assertEqual(code, 2, f"{name} still cleared the gate: {verdict['checks']}")
                    self.assertFalse(verdict["ok"])

            with self.subTest(case="unparseable-line"):
                lines = (_metric_lines(records[:1])
                         + ['resolver[123]: transfer_metrics {"seq": 99, "mp4_view": \n']
                         + _metric_lines(records[1:]))
                code, verdict = _cli_verdict(lines, window=(start, end))
                self.assertEqual(code, 2, "the tool went GO on a log it could not fully read")
                self.assertIn("complete-read", _failed(verdict))
                self.assertIn("not a readable", verdict.get("refused", ""))

            with self.subTest(case="report-read-was-truncated"):
                code, verdict = _cli_verdict(_metric_lines(records), window=(start, end),
                                             report=str(truncated))
                self.assertEqual(code, 2)
                self.assertIn("playback-window", _failed(verdict))
                self.assertIn("bounded", _observed(verdict, "playback-window"))

    async def test_a_window_that_served_views_cannot_prove_what_it_did_not_book(self):
        """The honest limit of the instrument, on a real GO: what the log cannot see stays unstated.

        A producer that quietly stopped writing its stored fallbacks would fold to a clean window, and
        no reading of these lines could tell.  The tool says so instead of implying otherwise, and that
        statement is part of the contract this suite pins.
        """
        records = await self._served_ticks()
        code, verdict = _cli_verdict(_metric_lines(records))
        self.assertEqual(code, 0, f"the window refused itself: {verdict.get('refused')}")
        self.assertTrue(verdict["not_proven_by_log"],
                        "the verdict no longer admits what a log window cannot prove")

    @staticmethod
    def _strip(record: dict, key: str) -> dict:
        clone = copy.deepcopy(record)
        block = clone.get(canary.VIEW_KEY)
        if isinstance(block, dict):
            block.pop(key, None)
        return clone

    async def test_a_counter_that_resets_under_one_run_is_refused_where_a_restart_is_two(self):
        """The reset case, both readings of it: an erased counter, and a process that really turned over."""
        records = await self._served_ticks()
        base = copy.deepcopy(records[0])
        base["seq"] = records[-1]["seq"] + 1
        base["logged_at"] = records[-1]["logged_at"] + 60.0
        reset = _cli_verdict(_metric_lines(records + [base]))[1]
        self.assertFalse(reset["ok"], "a since-start counter that fell back over was folded as growth")
        self.assertIn("fell from", reset.get("refused", ""))

        restarted = copy.deepcopy(base)
        restarted["run_id"] = uuid.uuid4().hex[:12]
        restarted["seq"] = 1
        # A process that turned over starts its own since-start series from its own first read, and that
        # read was served: the shape is the producer's, taken from a tick the walk really wrote.
        restarted[canary.VIEW_KEY] = {"qualify": {"qualifies": 1}, "raw": {},
                                      "registry": dict(records[-1][canary.VIEW_KEY]["registry"])}
        code, verdict = _cli_verdict(_metric_lines(records + [restarted]))
        self.assertEqual(code, 0,
                         f"a second process was refused for being a second process: "
                         f"{verdict.get('refused') or _failed(verdict)}")
        self.assertIn("2 measured run(s)", _observed(verdict, "per-run"))
        self.assertGreater(verdict["tally"]["viewed"], 0)

    async def test_the_unserved_booking_follows_the_qualify_side_not_the_failure(self):
        """A probe that met the same broken ledger books nothing, and a qualified read books one.

        The two sides of one rule: ``transport_choice`` counts a small window ``probe``, the tool sets
        probes aside on both sides of the tally, and a probe of a session that already holds view bytes
        still rides that binding into ``select_view``.  Billing its failure as an unserved read would
        subtract from a ``qualifies`` that never happened, and enough of them turn a healthy window into a
        false NO-GO.
        """
        metrics = transfer_metrics.get_transfer_metrics()
        kwargs = await self._captured_seam("p0view60probe01")
        ledger = Path(playback_view.binding_store.binding_path())
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_bytes(b"{not the ledger the release writes")

        for name, length in (("probe-sized", playback_view.SMALL_PROBE_BYTES // 2),
                             ("qualified", QUALIFYING_WINDOW)):
            before = dict((metrics.mp4_view_record() or {}).get("raw", {}))
            with transfer_priority.transfer_role("playback"), \
                    transfer_priority.playback_session_id_context(f"p0view60probe-{name}"):
                with self.assertRaises(playback_view.ViewBindingError):
                    await playback_view.select_view(**dict(kwargs, length=length))
            after = dict((metrics.mp4_view_record() or {}).get("raw", {}))
            booked = after.get("binding-error", 0) - before.get("binding-error", 0)
            self.assertEqual(booked, 1 if name == "qualified" else 0,
                             f"a {name} read booked {booked} unserved view read(s) on a ledger failure")

    async def test_a_window_that_carried_no_view_traffic_says_it_measured_nothing(self):
        """Brak ruchu: the switch off is an absent measurement, and must never fold to a clean zero."""
        metrics = transfer_metrics.get_transfer_metrics()
        opened = metrics.period_log_record()
        stop = self._stop(DEEP_SECONDS)
        with patch.dict(os.environ, {playback_view.FLAG_ENABLED: "false"}):
            for index in range(3):
                status, _h, _b, _e, _r = await self._get(
                    self._range(stop["begin"], stop["length"]),
                    session_id=f"p0view60idle{index:04d}")
            self.assertEqual(status, 206)
        closed = metrics.period_log_record()
        self.assertEqual(opened[canary.VIEW_KEY], closed[canary.VIEW_KEY],
                         "an off window moved the view tally: a null must stay a null, not an almost-null")
        code, verdict = _cli_verdict(_metric_lines([opened, closed]))
        self.assertEqual(code, 2, "a window that carried no view traffic cleared the gate")
        self.assertTrue({"measured", "qualified"} & set(_failed(verdict)),
                        f"it was refused for some reason other than having measured nothing: "
                        f"{_failed(verdict)}")
        self.assertNotEqual(verdict.get("verdict"), "GO")

    async def test_an_unreadable_ledger_books_the_read_as_unserved_and_not_as_a_view(self):
        """The fail-closed path: no bytes of either order went out, and the tally has to admit it."""
        metrics = transfer_metrics.get_transfer_metrics()
        from fastapi import HTTPException
        before = metrics.period_log_record()
        ledger = Path(playback_view.binding_store.binding_path())
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_bytes(b"{not the ledger the release writes")
        booked = dict((metrics.mp4_view_record() or {}).get("raw", {}))
        stop = self._stop(DEEP_SECONDS)
        try:
            status, _h, body, _e, _r = await self._get(
                self._range(stop["begin"], QUALIFYING_WINDOW), session_id="p0view60ledger1")
        except (playback_view.ViewBindingError, HTTPException) as refused:
            # The proxy cannot answer a ledger it does not vouch for, so the read leaves as its 502:
            # no bytes of either order went out, which is the fact the tally has to carry.
            status, body = getattr(refused, "status_code", None), b""
        after = metrics.period_log_record()
        raw = dict((metrics.mp4_view_record() or {}).get("raw", {}))
        self.assertEqual(body, b"", "a read the ledger refused to vouch for still delivered bytes")
        self.assertNotEqual(status, 206, "a fail-closed ledger was answered with a bare 206")
        refused = raw.get("binding-error", 0) - booked.get("binding-error", 0)
        self.assertGreaterEqual(refused, 1, f"the refused read booked {raw} and not a binding-error")
        self.assertIn("binding-error", canary.UNSERVED_REASONS)

        code, verdict = _cli_verdict(_metric_lines([before, after]))
        self.assertEqual(code, 2, "a window of ledger failures read as a success")
        self.assertIn("served", _failed(verdict))
        self.assertIn("none were served under a view", verdict.get("refused", ""))
        # The count the tool reports is the count the path booked, not a number this suite remembers.
        self.assertIn(f"{refused} left the path with no bytes at all", _observed(verdict, "served"))

    async def test_a_viewer_that_hangs_up_before_the_answer_lands_is_booked_as_cancelled(self):
        """The read left the path with no bytes because the reader went away; the canary bills it."""
        session_id = "p0view60abort01"
        kwargs = await self._captured_seam(session_id)
        metrics = transfer_metrics.get_transfer_metrics()
        before = metrics.period_log_record()
        booked = dict((metrics.mp4_view_record() or {}).get("raw", {}))

        async def _upstream_that_never_answers(*_args, **_kwargs):
            await asyncio.Event().wait()

        with patch.object(playback_view, "_stream_recovered_binding",
                          _upstream_that_never_answers), \
                patch.object(playback_view, "_stream_decided_binding",
                             _upstream_that_never_answers), \
                transfer_priority.transfer_role("playback"), \
                transfer_priority.playback_session_id_context(session_id):
            # The provider's two seam calls in their real order: qualify the read, then ask for bytes.
            playback_view.transport_choice(ref=kwargs["ref"], file_key=kwargs["file_key"],
                                           total=kwargs["total"], offset=kwargs["offset"],
                                           length=kwargs["length"])
            task = asyncio.ensure_future(playback_view.select_view(**kwargs))
            await asyncio.sleep(0.05)
            self.assertFalse(task.done(), "the read answered, so nothing was aborted")
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        after = metrics.period_log_record()
        raw = dict((metrics.mp4_view_record() or {}).get("raw", {}))
        aborted = raw.get("cancelled", 0) - booked.get("cancelled", 0)
        self.assertEqual(aborted, 1, f"an aborted read booked {raw} and not a cancellation")

        code, verdict = _cli_verdict(_metric_lines([before, after]))
        self.assertEqual(code, 2, "an aborted read counted as one the view served")
        self.assertIn("served", _failed(verdict))
        self.assertIn(f"{aborted} left the path with no bytes at all", _observed(verdict, "served"))

    async def _captured_seam(self, session_id: str) -> dict:
        """The arguments the real provider passes to ``select_view``, taken from a served read.

        The read runs to completion first, so the session is genuinely bound and the abort below walks
        the same keys production uses; only the wait for upstream bytes is held open, which is what a
        viewer hanging up looks like from inside the resolver.
        """
        seen: dict = {}
        real_select = playback_view.select_view

        def _spy(**kwargs):
            seen.update(kwargs)
            return real_select(**kwargs)

        stop = self._stop(300.0)
        with patch.object(playback_view, "select_view", _spy):
            _s, _h, _b, _e, _r = await self._get(self._range(stop["begin"], QUALIFYING_WINDOW),
                                                 session_id=session_id)
        self.assertTrue(seen, "the served read never reached the view seam to capture its arguments")
        self.assertGreater(playback_view._window(seen["offset"], seen["length"], seen["total"]),
                           playback_view.SMALL_PROBE_BYTES,
                           "the captured read was a probe, so it never booked a qualified read")
        return seen


if __name__ == "__main__":
    unittest.main()
