"""join38: an index45-scale synthetic MP4 whose payload is computed, never stored.

The shape follows the measured file in ``index45-result``: progressive faststart, one default
H.264 track and one AAC track, ~100k chunks and ~320k samples, a ~3.3 MB ``moov`` with ``stts``
rows per chunk, signed ``ctts`` reorder rows, an ``edts/elst`` shift on both tracks, and a single
``mdat`` whose chunks tile it with no hole.  Physically the audio stream is written *ahead* of the
video stream by a skew that grows from the twelfth minute and recovers at the end, so the bytes of
the two tracks that play at one instant sit ~163 MiB apart at 45 minutes and ~206 MiB at three
quarters, while the opening and the final seconds stay chunk-interleaved the way an ordinary file
is.

Nothing here holds media.  ``source_bytes`` is a pure function of the physical offset, so a
3.6 GiB file answers real Range requests inside a 512 MiB test budget.  Every chunk opens with a
record naming itself, its track and its samples, so a reader of the *served* stream can prove
which chunks arrived, in what order, and whether every byte of every sample is the byte the source
keeps at that physical address.

Test-only module: no production code imports it, and no real media or user data is involved.
"""
from __future__ import annotations

import bisect
import hashlib
import struct
from array import array

# --------------------------------------------------------------------------- shape

V_TS, V_DT, V_SPC = 90000, 3600, 2          # 25 fps, two samples per video chunk
A_TS, A_DT, A_SPC = 51200, 1024, 4          # 20 ms AAC frames, four samples per audio chunk
CHUNK_SECONDS = V_SPC * V_DT / V_TS         # 0.08 s, the same for both tracks
MOVIE_TS = 1000
#: The measured edit shifts of the reported file: 66.7 ms of video, 46.4 ms of audio.
V_MEDIA_TIME, A_MEDIA_TIME = 6003, 2376
#: ctts rows of an I-B-B-P group: two frames of reorder, signed offsets (ctts v1).
CTTS_PATTERN = ((1, 0), (1, 2 * V_DT), (2, -V_DT))
V_OFFSETS = tuple(offset for _count, offset in CTTS_PATTERN for _k in range(_count))
V_CHUNK_BYTES, A_CHUNK_BYTES = 63_500, 2_399
#: A keyframe every 7.04 s, the measured GOP median of 6.51 MiB; the mean chunk lands on the
#: measured 68 kB so the video totals the reported 3.64 GB and the file stays inside ``stco``.
GOP_CHUNKS = 88
#: The audio stream runs ahead of the video stream in *bytes* by an amount that grows from the
#: second minute and recovers by the end, which is the measured index45 shape: ~0 for the opening,
#: 133/163/206 MiB of equal-time separation at 2137/2697/3206 s, locally interleaved again at the
#: very end.  Both streams still tile the payload from end to end.
DEEP_SECONDS = 2700                         # the reported 45-minute deep seek
SKEW_START, SKEW_RATE, SKEW_RECOVER = 1500, 0.0741, 0.30

VIDEO, AUDIO = 0, 1
TAG_MAGIC = b"J38C"
TAG = struct.Struct("<4sBIIiqqq")            # magic, track, chunk, samples, flags, dts0, pts0, size
SAMPLE_TAG = struct.Struct("<Iqq")           # sample bytes, dts, pts
TAG_BYTES = TAG.size
SAMPLE_TAG_BYTES = SAMPLE_TAG.size
FILL = 2048


# --------------------------------------------------------------------------- boxes


def u32(value: int) -> bytes:
    return int(value).to_bytes(4, "big")


def i16(value: int) -> bytes:
    return int(value).to_bytes(2, "big", signed=True)


def box(kind: bytes, payload: bytes) -> bytes:
    return u32(len(payload) + 8) + kind + payload


def fullbox(kind: bytes, payload: bytes, version: int = 0, flags: int = 0) -> bytes:
    return box(kind, bytes([version]) + flags.to_bytes(3, "big") + payload)


def mvhd(duration: int) -> bytes:
    return fullbox(b"mvhd", b"\0" * 8 + u32(MOVIE_TS) + u32(duration) + b"\0" * 72)


def tkhd(duration: int, track_id: int) -> bytes:
    return fullbox(b"tkhd", b"\0" * 8 + u32(track_id) + b"\0" * 4 + u32(duration)
                   + b"\0" * 8 + i16(0) + i16(0) + i16(0) + b"\0" * 2 + b"\0" * 36
                   + u32(0) + u32(0), flags=3)


def mdhd(timescale: int, duration: int) -> bytes:
    return fullbox(b"mdhd", b"\0" * 8 + u32(timescale) + u32(duration) + b"\0" * 4)


def hdlr(handler: bytes) -> bytes:
    return fullbox(b"hdlr", b"\0" * 4 + handler + b"\0" * 12 + b"\0")


def mhdr(handler: bytes) -> bytes:
    return fullbox(b"vmhd", b"\0" * 8) if handler == b"vide" else fullbox(b"smhd", b"\0" * 4)


def dinf() -> bytes:
    """Self-contained data reference: the media is inside this file."""
    return box(b"dinf", fullbox(b"dref", u32(1) + fullbox(b"url ", b"", flags=1), flags=1))


def stsd(codec: bytes) -> bytes:
    return fullbox(b"stsd", u32(1) + box(codec, b"\0" * 8))


def stts(rows: list[tuple[int, int]]) -> bytes:
    """Run-length rows; one per chunk keeps the index at the measured ~3.3 MB."""
    return fullbox(b"stts", u32(len(rows))
                   + b"".join(u32(count) + u32(delta) for count, delta in rows))


def ctts(rows: list[tuple[int, int]]) -> bytes:
    return fullbox(b"ctts", u32(len(rows))
                   + b"".join(u32(count) + offset.to_bytes(4, "big", signed=True)
                              for count, offset in rows),
                   version=1)


def stsc(per_chunk: int) -> bytes:
    return fullbox(b"stsc", u32(1) + u32(1) + u32(per_chunk) + u32(1))


def stsz(sizes: array) -> bytes:
    return fullbox(b"stsz", u32(0) + u32(len(sizes)) + b"".join(u32(s) for s in sizes))


def stco(offsets: array) -> bytes:
    return fullbox(b"stco", u32(len(offsets)) + b"".join(u32(o) for o in offsets))


def stss(count: int, every: int) -> bytes:
    return fullbox(b"stss", u32(count) + b"".join(u32(1 + every * k) for k in range(count)))


def edts(segment: int, media_time: int) -> bytes:
    return box(b"edts", fullbox(b"elst", u32(1) + u32(segment) + u32(media_time)
                                + u32(0x00010000)))


# --------------------------------------------------------------------------- chunk records


def chunk_size(track: int, index: int) -> int:
    """Deterministic sizes around the measured medians, with a keyframe per GOP."""
    if track == AUDIO:
        return A_CHUNK_BYTES - 170 + index % 341
    slot = index % GOP_CHUNKS
    if slot == 0:
        return 400_000 + (index * 7919) % 40_000
    if slot == 1:
        return 100_000 + (index * 6553) % 20_000
    if slot < 4:
        return 90_000 + (index * 4099) % 10_000
    return V_CHUNK_BYTES - 5_500 + (index * 7919) % 11_000


def spc_of(track: int) -> int:
    return V_SPC if track == VIDEO else A_SPC


def composition_offset(track: int, sample: int) -> int:
    """The ``ctts`` offset of one sample, counted from the start of the track."""
    return 0 if track == AUDIO else V_OFFSETS[sample % len(V_OFFSETS)]


def sample_times(track: int, chunk: int) -> tuple[tuple[int, int], ...]:
    """``(dts, pts)`` of every sample of one chunk, in decode order."""
    spc = spc_of(track)
    dt = V_DT if track == VIDEO else A_DT
    dts0 = chunk * spc * dt
    return tuple((dts0 + n * dt, dts0 + n * dt + composition_offset(track, chunk * spc + n))
                 for n in range(spc))


def ctts_rows(samples: int) -> list[tuple[int, int]]:
    """The I-B-B-P rows repeated over ``samples``, with the tail clipped to fit."""
    rows = list(CTTS_PATTERN) * ((samples + len(V_OFFSETS) - 1) // len(V_OFFSETS))
    out: list[tuple[int, int]] = []
    left = samples
    for count, offset in rows:
        if left <= 0:
            break
        out.append((min(count, left), offset))
        left -= count
    return out


def sample_seconds(track: int, chunk: int) -> tuple[tuple[float, float], ...]:
    """``(dts_seconds, pts_seconds)`` of every sample, with the edit shift applied."""
    ts = V_TS if track == VIDEO else A_TS
    shift = (V_MEDIA_TIME if track == VIDEO else A_MEDIA_TIME) / ts
    return tuple((dts / ts + shift, pts / ts + shift) for dts, pts in sample_times(track, chunk))


def sample_sizes(track: int, index: int) -> list[int]:
    """How a chunk splits across its samples; the tag bytes belong to the first sample.

    ``stsz`` has to add up to the chunk's physical length, so the record lives inside sample 0
    rather than beside the media.
    """
    spc, size = spc_of(track), chunk_size(track, index)
    step = (size - TAG_BYTES - SAMPLE_TAG_BYTES * spc) // spc
    return [size - step * (spc - 1)] + [step] * (spc - 1)


def _pattern(track: int, index: int) -> bytes:
    """Deterministic filler for one chunk: 2 KiB of distinct bytes, cheap to repeat."""
    seed = (track << 40) ^ (index * 0x9E3779B97F4A7C15)
    return b"".join(hashlib.blake2b((seed + n).to_bytes(16, "big"),
                                    digest_size=32, key=b"join38").digest()
                    for n in range(FILL // 32))


def chunk_record(track: int, index: int) -> bytes:
    """Every stored byte of one chunk, in source order: tag, sample table, filler."""
    size = chunk_size(track, index)
    times = sample_times(track, index)
    sizes = sample_sizes(track, index)
    head = TAG.pack(TAG_MAGIC, track, index, len(times), 0, times[0][0], times[0][1], size)
    table = b"".join(SAMPLE_TAG.pack(sizes[n], dts, pts)
                     for n, (dts, pts) in enumerate(times))
    filler = _pattern(track, index)
    need = size - len(head) - len(table)
    return head + table + (filler * (need // len(filler) + 1))[:need]


# --------------------------------------------------------------------------- geometry


def _skew(index: int, total: int) -> int:
    """How far ahead of the video stream the audio chunk ``index`` is written."""
    up = SKEW_RATE * max(0, index - SKEW_START)
    down = SKEW_RECOVER * max(0, total - index)
    return int(up if up < down else down)


def _plan(program: float) -> list[tuple[int, int]]:
    """``(track, chunk)`` pairs in the order the file writes them."""
    total = int(program / CHUNK_SECONDS) + 1
    plan: list[tuple[int, int]] = []
    audio = 0
    for video in range(total):
        plan.append((VIDEO, video))
        while audio < total and audio - _skew(audio, total) <= video:
            plan.append((AUDIO, audio))
            audio += 1
    while audio < total:
        plan.append((AUDIO, audio))
        audio += 1
    return plan


def _check_head(prefix: bytes, payload_start: int, file_size: int) -> None:
    """The head invariants: settled length, mdat tail, and a size that still fits stco."""
    if len(prefix) != payload_start:
        raise AssertionError(f"head settled at {len(prefix)} B, geometry assumed {payload_start} B")
    if not prefix.endswith(b"mdat"):
        raise AssertionError("the head does not end with the mdat header")
    if file_size >= 1 << 32:
        raise AssertionError(f"file_size {file_size} no longer fits in stco")


def _tiling(absolute: dict, sizes: dict, file_size: int) -> tuple[array, list[int]]:
    """Chunk starts in the physical order the file writes them, proven to tile the payload."""
    flat = array("q")
    order: list[int] = []
    nv = len(absolute[VIDEO])
    i = j = 0
    while i < nv or j < len(absolute[AUDIO]):
        if j >= len(absolute[AUDIO]) or (i < nv and absolute[VIDEO][i] < absolute[AUDIO][j]):
            flat.append(int(absolute[VIDEO][i]))
            order.append(i)
            i += 1
        else:
            flat.append(int(absolute[AUDIO][j]))
            order.append(nv + j)
            j += 1
    if flat != array("q", sorted(flat)):
        raise AssertionError("chunk starts are not the tiling the file writes")
    for k in range(len(flat) - 1):
        chunk = order[k]
        track = VIDEO if chunk < nv else AUDIO
        local = chunk if track == VIDEO else chunk - nv
        if int(flat[k]) + int(sizes[track][local]) != int(flat[k + 1]):
            raise AssertionError(f"chunk {track}/{local} does not abut the next stored chunk")
    if int(flat[-1]) + int(sizes[AUDIO][-1]) != file_size:
        raise AssertionError("the stored chunks do not reach the end of the file")
    return flat, order


def build(program: float = 4275.0, moov_pad: int = 0) -> dict:
    """The synthetic head plus every piece of geometry the transport tests need."""
    plan = _plan(program)
    sizes = {track: array("I") for track in (VIDEO, AUDIO)}
    for track, index in plan:
        sizes[track].append(chunk_size(track, index))
    relative = {track: array("q") for track in (VIDEO, AUDIO)}
    cursor = 0
    for track, _index in plan:
        relative[track].append(cursor)
        cursor += sizes[track][len(relative[track]) - 1]
    media_bytes = cursor
    if len(sizes[VIDEO]) != len(sizes[AUDIO]):
        raise AssertionError("the two tracks stopped at different chunks")

    head = _compose({track: relative[track] for track in (VIDEO, AUDIO)}, media_bytes,
                    program, moov_pad)
    payload_start = len(head)
    absolute = {track: array("q", (int(o) + payload_start for o in relative[track]))
                for track in (VIDEO, AUDIO)}
    prefix = _compose(absolute, media_bytes, program, moov_pad)
    file_size = payload_start + media_bytes
    _check_head(prefix, payload_start, file_size)

    flat, order = _tiling(absolute, sizes, file_size)
    return {
        "prefix": prefix,
        "file_size": file_size,
        "payload_start": payload_start,
        "head_len": payload_start,
        "moov_bytes": _box_span(prefix, b"moov"),
        "starts": absolute,
        "sizes": sizes,
        "chunks": len(sizes[VIDEO]),
        "flat_starts": flat,
        "order": order,
        "program": program,
        "written": len(plan),
    }


def _box_span(prefix: bytes, kind: bytes) -> int:
    pos = prefix.find(kind, 4)
    return int.from_bytes(prefix[pos - 4:pos], "big") if pos > 0 else 0


def _compose(starts: dict, media_bytes: int, program: float, moov_pad: int = 0) -> bytes:
    """ftyp + moov + mdat header for these chunk offsets.

    ``moov_pad`` is the metadata a packager leaves inside moov: it lengthens the head without touching
    the media, which is how a file ends up with an index the resolver is not allowed to read whole.
    """
    ftyp = box(b"ftyp", b"isom" + b"\0" * 4 + b"isom")
    moov = box(b"moov", mvhd(int(program * MOVIE_TS))
               + _trak(VIDEO, starts[VIDEO], program)
               + _trak(AUDIO, starts[AUDIO], program)
               + (box(b"udta", b"\0" * moov_pad) if moov_pad else b""))
    return ftyp + moov + u32(media_bytes + 8) + b"mdat"


def _trak(track: int, starts: array, program: float) -> bytes:
    handler = b"vide" if track == VIDEO else b"soun"
    codec = b"avc1" if track == VIDEO else b"mp4a"
    ts, dt = (V_TS, V_DT) if track == VIDEO else (A_TS, A_DT)
    spc = spc_of(track)
    chunks, samples = len(starts), len(starts) * spc
    duration = samples * dt
    per_sample = array("I")
    for index in range(chunks):
        per_sample.extend(sample_sizes(track, index))
    if sum(int(s) for s in per_sample) != sum(chunk_size(track, i) for i in range(chunks)):
        raise AssertionError(f"{handler}: stsz does not add up to the written bytes")
    tables = [stsd(codec), stts([(spc, dt)] * chunks)]
    if track == VIDEO:
        tables.append(ctts(ctts_rows(samples)))
    tables += [stsc(spc), stsz(per_sample), stco(starts)]
    if track == VIDEO:
        every = GOP_CHUNKS * spc
        tables.append(stss((samples + every - 1) // every, every))
    media_time = V_MEDIA_TIME if track == VIDEO else A_MEDIA_TIME
    minf = box(b"minf", mhdr(handler) + dinf() + box(b"stbl", b"".join(tables)))
    movie_duration = int(duration * MOVIE_TS / ts)
    return box(b"trak", tkhd(movie_duration, 1 if track == VIDEO else 2)
               + edts(duration - media_time, media_time)
               + box(b"mdia", mdhd(ts, duration) + hdlr(handler) + minf))


# --------------------------------------------------------------------------- virtual source


def chunk_at(file: dict, offset: int):
    """``(track, chunk, start, size)`` of the stored chunk holding ``offset``, else ``None``."""
    if offset < file["payload_start"] or offset >= file["file_size"]:
        return None
    starts, order = file["flat_starts"], file["order"]
    place = bisect.bisect_right(starts, offset) - 1
    index = order[place]
    n_video = file["chunks"]
    track, local = (VIDEO, index) if index < n_video else (AUDIO, index - n_video)
    return (track, local, int(starts[place]), int(file["sizes"][track][local]))


def source_bytes(file: dict, offset: int, length: int) -> bytes:
    """The stored bytes of ``[offset, offset+length)``, computed from the offset alone."""
    out = bytearray()
    pos, remaining = int(offset), int(length)
    while remaining > 0:
        found = chunk_at(file, pos)
        if found is None:
            take = min(remaining, file["payload_start"] - pos)
            out += file["prefix"][pos:pos + take]
        else:
            track, index, start, size = found
            take = min(remaining, start + size - pos)
            out += chunk_record(track, index)[pos - start:pos - start + take]
        pos += take
        remaining -= take
    return bytes(out)


# --------------------------------------------------------------------------- served stream


def virtual_starts(file: dict, layout) -> dict:
    """Where each stored chunk lands in the virtual file, as ``{track: array of offsets}``.

    This is the address translation the transport uses.  :func:`read_tags` then checks the tags
    carried by the *served bytes* against it, so a chunk placed somewhere else shows up as a
    disagreement instead of a self-confirming test.
    """
    out = {track: array("q", [-1] * file["chunks"]) for track in (VIDEO, AUDIO)}
    cursor = file["payload_start"]
    for phys, count in layout.iter_spans(file["payload_start"], file["file_size"]):
        pos, remaining = int(phys), int(count)
        while remaining > 0:
            found = chunk_at(file, pos)
            if found is None:
                raise AssertionError(f"a span reaches {pos}, outside the media area")
            track, index, start, size = found
            if start == pos:
                out[track][index] = cursor
            take = min(remaining, start + size - pos)
            pos, cursor, remaining = pos + take, cursor + take, remaining - take
    for track in (VIDEO, AUDIO):
        if -1 in out[track]:
            raise AssertionError(f"track {track} keeps chunks the layout never placed")
    return out


def read_tags(file: dict, body: bytes, *, virtual_start: int, vstarts: dict) -> list[dict]:
    """Every chunk the served bytes name for themselves, walked chunk to chunk.

    ``body`` must begin on a chunk boundary.  No layout information is used to decide which chunk
    comes next: the size in the tag of the previous chunk does that, exactly as a demuxer would.
    ``vstarts`` is then only used to *cross-check*, so a chunk that landed somewhere else shows up
    as ``misplaced`` instead of silently confirming itself.
    """
    found: list[dict] = []
    pos = 0
    while pos + TAG_BYTES <= len(body):
        magic, track, index, spc, _flags, dts0, pts0, size = TAG.unpack(body[pos:pos + TAG_BYTES])
        if magic != TAG_MAGIC:
            raise AssertionError(f"no chunk record at virtual offset {virtual_start + pos}")
        table = [SAMPLE_TAG.unpack(body[pos + TAG_BYTES + n * SAMPLE_TAG_BYTES:
                                       pos + TAG_BYTES + (n + 1) * SAMPLE_TAG_BYTES])
                 for n in range(spc)]
        placed = int(vstarts[track][index])
        virtual = virtual_start + pos
        found.append({"track": track, "index": index, "size": size, "samples": spc,
                      "dts0": dts0, "pts0": pts0, "table": table, "placed": placed,
                      "misplaced": placed != virtual, "virtual": virtual})
        pos += size
    return found


def check_samples(file: dict, body: bytes, tags: list[dict], *, virtual_start: int) -> int:
    """Compare every delivered sample of every named chunk with the stored bytes.

    A chunk the response cut short is skipped, because that is the window edge and not damage;
    anything else that does not match raises.  Returns the number of samples compared.
    """
    checked = 0
    for tag in tags:
        record = chunk_record(tag["track"], tag["index"])
        start = tag["virtual"] - virtual_start
        if tag["size"] != len(record):
            raise AssertionError(f"chunk {tag['track']}/{tag['index']} lies about its length")
        if sample_times(tag["track"], tag["index"]) != tuple(
                (dts, pts) for _s, dts, pts in tag["table"]):
            raise AssertionError(f"chunk {tag['track']}/{tag['index']} sample times are not "
                                 "the ones the track tables describe")
        if start + tag["size"] > len(body):
            return checked                        # the window ended inside this chunk
        cursor = 0
        for n, (size, _dts, _pts) in enumerate(tag["table"]):
            served = body[start + cursor:start + cursor + size]
            if served != record[cursor:cursor + size] or len(served) != size:
                raise AssertionError(f"sample {n} of chunk {tag['track']}/{tag['index']} is not"
                                     " the stored byte sequence")
            cursor += size
            checked += 1
        if cursor != tag["size"]:
            raise AssertionError(f"chunk {tag['track']}/{tag['index']} sample sizes add up to"
                                 f" {cursor}, not its length {tag['size']}")
    return checked
