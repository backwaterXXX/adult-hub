"""Image validation, perceptual hashing, and frame extraction utilities."""

import io
import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple, Union

from PIL import Image, ImageStat

logger = logging.getLogger("common.image_utils")

# Known exact MD5 hashes of 100% black thumbnails from Telegram / broken syncs
KNOWN_BLACK_IMAGE_MD5S = {
    "12e8c0e2e2e1e48d5d9f493b2e37136f",
    "6d0bd622d9e60c7791a85c7ea04a6cf6",
    "22f39beb11dee0d03252d330e50ada50",
    "9d8f8d9b15b3c3741829e1f91c9d89d4",
}

# Timeout limits for frame extraction attempts
DEFAULT_FRAME_EXTRACTION_TIMEOUT = 20.0
DEFAULT_ARTWORK_EXTRACTION_TIMEOUT = 90.0

BUMPER_CACHE_FILENAME = "bumper_dhashes.json"
REPO_ROOT = Path(__file__).resolve().parent.parent
# Bumper hashes are compared against library posters, so the two sides must hash
# the same way. The marker lets a cache written by an older contract be ignored
# instead of silently deciding which posters are start screens.
BUMPER_HASH_CONTRACT = "content-v1"
# A frame narrower or shorter than this after the bars are gone is a sliver, not
# a picture: fall back to the whole frame so the hash still means something.
FRAME_CONTENT_MIN_SIDE = 16
FRAME_CONTENT_MIN_BRIGHTNESS = 40


def bumper_cache_candidates() -> Tuple[Path, ...]:
    """Return the places the bumper cache may live, most specific first."""
    explicit = os.getenv("BUMPER_CACHE_FILE")
    if explicit:
        return (Path(explicit),)
    return (
        Path("/data/cache") / BUMPER_CACHE_FILENAME,
        Path("data/cache") / BUMPER_CACHE_FILENAME,
        REPO_ROOT / "data" / "cache" / BUMPER_CACHE_FILENAME,
    )


def resolve_bumper_cache_path(*, for_write: bool = False) -> Optional[Path]:
    """Return the bumper cache file in use, or where a new one should be written.

    Readers and writers share this lookup so the sync pass and the artwork
    checks cannot end up on two different files.
    """
    candidates = bumper_cache_candidates()
    existing = next((candidate for candidate in candidates if candidate.is_file()), None)
    if existing is not None or not for_write:
        return existing
    usable = next((candidate for candidate in candidates if candidate.parent.is_dir()), None)
    return usable or candidates[0]


def _open_image_for_black_check(data_or_path: Union[bytes, str, Path, Image.Image]) -> Optional[Image.Image]:
    """Return an opened image for black-frame inspection, or None when there is nothing to inspect."""
    if isinstance(data_or_path, Image.Image):
        return data_or_path
    if isinstance(data_or_path, bytes):
        if not data_or_path:
            return None
        return Image.open(io.BytesIO(data_or_path))
    path = Path(data_or_path)
    if not path.is_file():
        return None
    return Image.open(path)


def _has_dark_extrema(img: Image.Image, max_brightness_threshold: int) -> bool:
    """Return True when the peak channel value of the image is below the threshold."""
    extrema = img.getextrema()
    if isinstance(extrema, (list, tuple)) and len(extrema) > 0:
        if isinstance(extrema[0], tuple):
            # RGB / RGBA / CMYK: list of (min, max) per channel
            max_val = max(e[1] for e in extrema[:3])
        else:
            # Grayscale / 1-channel: (min, max)
            max_val = extrema[1] if len(extrema) > 1 else extrema[0]
        if max_val < max_brightness_threshold:
            return True
    return False


def _has_dark_mean(img: Image.Image, mean_threshold: float) -> bool:
    """Return True when the mean brightness across RGB channels is below the threshold."""
    stat = ImageStat.Stat(img)
    means = stat.mean[:3] if len(stat.mean) >= 3 else stat.mean
    if means:
        avg_mean = sum(means) / len(means)
        if avg_mean < mean_threshold:
            return True
    return False


# A frame whose mean grayscale luminance sits outside this band makes a card
# nobody can recognize; measured on the library, real artwork lands between
# roughly 70 and 180 while unusable frames come out below ~30 or above ~230.
ARTWORK_DARK_MEAN_THRESHOLD = 40.0
ARTWORK_BRIGHT_MEAN_THRESHOLD = 220.0


def mean_frame_luminance(data_or_path: Union[bytes, str, Path, Image.Image]) -> Optional[float]:
    """Return the mean grayscale luminance of an image, or None on failure."""
    img = None
    try:
        img = _open_image_for_black_check(data_or_path)
        if img is None:
            return None
        stat = ImageStat.Stat(img.convert("L"))
        return float(stat.mean[0]) if stat.mean else None
    except Exception as exc:
        logger.debug("Could not measure frame luminance: %s", exc)
        return None
    finally:
        if img is not None and not isinstance(data_or_path, Image.Image):
            try:
                img.close()
            except Exception:
                pass


def is_poorly_exposed_frame(
    data_or_path: Union[bytes, str, Path, Image.Image],
    dark_mean_threshold: float = ARTWORK_DARK_MEAN_THRESHOLD,
    bright_mean_threshold: float = ARTWORK_BRIGHT_MEAN_THRESHOLD,
) -> bool:
    """Return True when the frame is too dark or too washed out for artwork.

    ``is_black_image`` covers the degenerate all-black poster; a night scene
    or a fade-to-white flash is still a real frame, but as a card nobody can
    recognize it. Mean grayscale luminance outside the band marks exactly those.
    """
    mean = mean_frame_luminance(data_or_path)
    if mean is None:
        return False
    return mean < dark_mean_threshold or mean > bright_mean_threshold


# The smallest artwork any client draws a card from (a Telegram "m" preview is
# 320x180 and a portrait poster 180x320). Anything below it — the 90x50 preview
# some uploads carry — is not a poster, it is a thumbnail of one.
ARTWORK_MIN_LONG_EDGE = 320


def artwork_too_small(data_or_path: Union[bytes, str, Path, Image.Image]) -> bool:
    """True when the image's longer edge is below what a catalog card needs.

    The long edge is what matters: a portrait poster is legitimately narrow but
    still 320 px tall. Unreadable input is not judged here, so a missing Pillow
    never re-queues the whole library.
    """
    img = None
    try:
        img = _open_image_for_black_check(data_or_path)
        if img is None:
            return False
        return max(img.size) < ARTWORK_MIN_LONG_EDGE
    except Exception as exc:
        logger.debug("Could not measure artwork: %s", exc)
        return False
    finally:
        if img is not None and not isinstance(data_or_path, Image.Image):
            try:
                img.close()
            except Exception:
                pass


def is_black_image(
    data_or_path: Union[bytes, str, Path, Image.Image],
    max_brightness_threshold: int = 25,
    mean_threshold: float = 5.0,
) -> bool:
    """Return True if the image is entirely or almost entirely black.

    Evaluates both peak brightness across color channels (getextrema) and
    overall mean brightness (ImageStat).
    """
    img = None
    try:
        img = _open_image_for_black_check(data_or_path)
        if img is None:
            return False

        if _has_dark_extrema(img, max_brightness_threshold):
            return True
        return _has_dark_mean(img, mean_threshold)
    except Exception as exc:
        logger.debug("Could not determine if image is black: %s", exc)
        return False
    finally:
        if img is not None and not isinstance(data_or_path, Image.Image):
            try:
                img.close()
            except Exception:
                logger.debug("Ignored exception in is_black_image", exc_info=True)


def compute_dhash(
    img_or_path: Union[bytes, str, Path, Image.Image],
    hash_size: int = 8,
) -> str:
    """Compute a 64-bit difference hash (dHash) as a 16-character hex string.

    Fast perceptual hash ideal for grouping identical or near-identical
    bumpers, intro animations, and studio logos.
    """
    img = None
    try:
        if isinstance(img_or_path, Image.Image):
            source = img_or_path
        elif isinstance(img_or_path, bytes):
            source = Image.open(io.BytesIO(img_or_path))
            img = source
        else:
            source = Image.open(str(img_or_path))
            img = source

        # Convert to grayscale and resize to (hash_size + 1, hash_size)
        resized = source.convert("L").resize(
            (hash_size + 1, hash_size),
            Image.Resampling.BILINEAR,
        )
        raw_bytes = resized.tobytes()

        val = 0
        stride = hash_size + 1
        for row in range(hash_size):
            offset = row * stride
            for col in range(hash_size):
                bit = 1 if raw_bytes[offset + col] > raw_bytes[offset + col + 1] else 0
                val = (val << 1) | bit

        return f"{val:016x}"
    finally:
        if img is not None:
            try:
                img.close()
            except Exception:
                logger.debug("Ignored exception in compute_dhash", exc_info=True)


def hamming_distance(h1: str, h2: str) -> int:
    """Calculate the bitwise Hamming distance between two hex hashes."""
    try:
        return (int(h1, 16) ^ int(h2, 16)).bit_count()
    except (ValueError, TypeError):
        return 64


def face_crop_jpeg(image_bytes: bytes, box: tuple[int, int, int, int], *,
                   margin: float = 1.0, headroom: float = 0.45, max_side: int = 240,
                   quality: int = 84) -> Optional[bytes]:
    """Crop the face a decision compared, with context around it.

    A detector box is tight around the eyes, nose and mouth, so a crop of exactly
    that box - or one squeezed into a square tile - cuts the chin and the hair and
    makes people unrecognisable. The crop keeps the frame's proportions, adds a
    wide margin on every side and extra room above the head; the reviewer compares
    a face, not a fragment of one.

    Returns None when the bytes or the box cannot produce a usable crop, because a
    missing preview must never break a decision that was already taken.
    """
    img = None
    try:
        if not isinstance(box, (tuple, list)) or len(box) != 4:
            return None
        x, y, width, height = (int(value) for value in box)
        if width <= 0 or height <= 0:
            return None
        source = Image.open(io.BytesIO(image_bytes))
        img = source
        frame_w, frame_h = source.size
        side_margin = max(0.0, min(float(margin), 3.0))
        pad_x = int(width * side_margin / 2)
        pad_y = int(height * side_margin / 2)
        # Hair and forehead sit above the detector box; a box-height of headroom
        # keeps the head whole instead of slicing it at the eyebrows.
        pad_top = pad_y + int(height * max(0.0, min(float(headroom), 1.5)))
        left = max(0, x - pad_x)
        upper = max(0, y - pad_top)
        right = min(frame_w, x + width + pad_x)
        lower = min(frame_h, y + height + pad_y)

        if right <= left or lower <= upper:
            return None
        crop = source.convert("RGB").crop((left, upper, right, lower))
        longest = max(crop.size)
        if longest > max_side:
            scale = max_side / float(longest)
            crop = crop.resize((max(1, int(crop.width * scale)), max(1, int(crop.height * scale))),
                               Image.LANCZOS)
        out = io.BytesIO()
        crop.save(out, format="JPEG", quality=max(40, min(int(quality), 95)), optimize=True)
        data = out.getvalue()
        return data or None
    except Exception:
        return None
    finally:
        if img is not None:
            try:
                img.close()
            except Exception:
                logger.debug("Ignored exception in face_crop_jpeg", exc_info=True)


def content_box(grey: Image.Image, min_brightness: int = FRAME_CONTENT_MIN_BRIGHTNESS):
    """Return the box of the picture inside uniform black bars, or None when empty."""
    mask = grey.point(lambda value: 255 if value > min_brightness else 0)
    box = mask.getbbox()
    if box is None:
        return None
    left, upper, right, lower = box
    if right - left < FRAME_CONTENT_MIN_SIDE or lower - upper < FRAME_CONTENT_MIN_SIDE:
        return None
    return box


def compute_content_dhash(
    img_or_path: Union[bytes, str, Path, Image.Image],
    hash_size: int = 8,
) -> str:
    """Hash the picture, ignoring the black bars around it.

    A pillarboxed or letterboxed frame spends most of the dHash grid on black, so
    every such frame lands on nearly the same value and matches unrelated bumpers.
    Cropping the bars first keeps the hash about the picture, which is what tells a
    channel start screen apart from a frame of the film.
    """
    img = None
    try:
        if isinstance(img_or_path, Image.Image):
            source = img_or_path
        elif isinstance(img_or_path, bytes):
            source = Image.open(io.BytesIO(img_or_path))
            img = source
        else:
            source = Image.open(str(img_or_path))
            img = source
        grey = source.convert("L")
        box = content_box(grey)
        if box is None:
            return compute_dhash(grey, hash_size=hash_size)
        return compute_dhash(grey.crop(box), hash_size=hash_size)
    finally:
        if img is not None:
            try:
                img.close()
            except Exception:
                logger.debug("Ignored exception in compute_content_dhash", exc_info=True)


def find_bumper_clusters(
    file_hashes: Dict[Union[str, Path], str],
    max_distance: int = 4,
    min_count: int = 5,
) -> List[Dict[str, Union[str, Set[str], List[Path], int]]]:
    """Cluster image file hashes using bitwise Hamming distance on dHash.

    Groups files where hamming_distance(h1, h2) <= max_distance.
    Clusters with total count >= min_count are returned, sorted by count descending.
    Each cluster dictionary contains:
      - 'representative_hash': the most frequent 16-hex dHash in the cluster
      - 'hashes': set of all hex hashes present in the cluster
      - 'files': list of Path objects in the cluster
      - 'count': total number of files in the cluster
    """
    if not file_hashes:
        return []

    hash_to_files = _index_files_by_hash(file_hashes)
    if not hash_to_files:
        return []

    valid_hexes, unique_ints = _valid_hex_hashes(list(hash_to_files.keys()))

    groups = _group_hashes_by_distance(unique_ints, max_distance)
    return _build_bumper_clusters(groups, valid_hexes, hash_to_files, min_count)


def _index_files_by_hash(file_hashes: Dict[Union[str, Path], str]) -> Dict[str, List[Path]]:
    """Map each normalised 16-character hex hash to the files that carry it."""
    hash_to_files: Dict[str, List[Path]] = defaultdict(list)
    for p, h in file_hashes.items():
        if h:
            h_clean = str(h).strip().lower()
            if len(h_clean) == 16:
                hash_to_files[h_clean].append(Path(p))
    return hash_to_files


def _valid_hex_hashes(unique_hexes: List[str]) -> Tuple[List[str], List[int]]:
    """Return parallel lists of hex hashes and their integer values, skipping unparseable hashes."""
    valid_hexes: List[str] = []
    unique_ints: List[int] = []
    for h in unique_hexes:
        try:
            val = int(h, 16)
            unique_ints.append(val)
            valid_hexes.append(h)
        except ValueError:
            continue
    return valid_hexes, unique_ints


def _uf_find(parent: List[int], i: int) -> int:
    """Return the union-find root of index i, compressing the path along the way."""
    root = i
    while parent[root] != root:
        root = parent[root]
    curr = i
    while curr != root:
        nxt = parent[curr]
        parent[curr] = root
        curr = nxt
    return root


def _uf_union(parent: List[int], i: int, j: int) -> None:
    """Merge the union-find sets containing i and j."""
    ri, rj = _uf_find(parent, i), _uf_find(parent, j)
    if ri != rj:
        parent[ri] = rj


def _group_hashes_by_distance(unique_ints: List[int], max_distance: int) -> Dict[int, List[int]]:
    """Group hash indexes whose pairwise Hamming distance is within max_distance (union-find)."""
    n = len(unique_ints)
    parent = list(range(n))

    if max_distance > 0:
        for i in range(n):
            hi = unique_ints[i]
            for j in range(i + 1, n):
                if (hi ^ unique_ints[j]).bit_count() <= max_distance:
                    _uf_union(parent, i, j)

    groups: Dict[int, List[int]] = defaultdict(list)
    for idx in range(n):
        root = _uf_find(parent, idx)
        groups[root].append(idx)
    return groups


def _build_bumper_clusters(
    groups: Dict[int, List[int]],
    valid_hexes: List[str],
    hash_to_files: Dict[str, List[Path]],
    min_count: int,
) -> List[Dict[str, Union[str, Set[str], List[Path], int]]]:
    """Turn hash groups into cluster dictionaries that meet min_count, sorted by count descending."""
    clusters: List[Dict[str, Union[str, Set[str], List[Path], int]]] = []
    for idxs in groups.values():
        cluster_files: List[Path] = []
        cluster_hashes: Set[str] = set()
        hash_counts: Dict[str, int] = {}
        for idx in idxs:
            h_str = valid_hexes[idx]
            files = hash_to_files[h_str]
            cluster_files.extend(files)
            cluster_hashes.add(h_str)
            hash_counts[h_str] = len(files)

        if len(cluster_files) >= min_count:
            rep_hash = max(hash_counts.items(), key=lambda kv: kv[1])[0]
            clusters.append({
                "representative_hash": rep_hash,
                "hashes": cluster_hashes,
                "files": cluster_files,
                "count": len(cluster_files),
            })

    clusters.sort(key=lambda c: int(c["count"]), reverse=True)
    return clusters


def is_bumper_hash(
    dhash_hex_or_int: Union[str, int],
    bumper_hashes: Union[Set[int], List[int], Set[str], List[str]],
    max_distance: int = 4,
) -> bool:
    """Return True if dhash matches any known bumper hash within max_distance bits."""
    if not dhash_hex_or_int or not bumper_hashes:
        return False

    try:
        if isinstance(dhash_hex_or_int, int):
            target_val = dhash_hex_or_int
        else:
            target_val = int(str(dhash_hex_or_int).strip(), 16)
    except (ValueError, TypeError):
        return False

    for b in bumper_hashes:
        try:
            b_val = b if isinstance(b, int) else int(str(b).strip(), 16)
            if (target_val ^ b_val).bit_count() <= max_distance:
                return True
        except (ValueError, TypeError):
            continue

    return False


def load_bumper_hashes(cache_path: Union[str, Path]) -> Set[int]:
    """Load bumper dHashes from a JSON cache file as a set of 64-bit integers.

    A cache written under another hashing contract is ignored: comparing hashes of
    different shapes would mark real film frames as start screens. The next refresh
    rewrites the file with the current contract.
    """
    path = Path(cache_path)
    if not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            contract = data.get("hash_contract")
            if contract != BUMPER_HASH_CONTRACT:
                logger.info(
                    "Ignoring bumper cache %s written with contract %s; the next artwork "
                    "refresh rebuilds it as %s", path, contract, BUMPER_HASH_CONTRACT,
                )
                return set()
        raw_list = data.get("dhashes", []) if isinstance(data, dict) else data
        result: Set[int] = set()
        for item in raw_list:
            if isinstance(item, int):
                result.add(item)
            elif isinstance(item, str):
                try:
                    result.add(int(item.strip(), 16))
                except ValueError:
                    pass
        return result
    except Exception as exc:
        logger.warning("Failed to load bumper hashes from %s: %s", path, exc)
        return set()


def save_bumper_hashes(
    cache_path: Union[str, Path],
    hashes: Union[Set[Union[str, int]], List[Union[str, int]]],
    metadata: Optional[dict] = None,
) -> None:
    """Atomically save bumper dHashes to a JSON cache file."""
    path = Path(cache_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    hex_list = sorted({
        f"{h:016x}" if isinstance(h, int) else str(h).strip().lower()
        for h in hashes
        if h
    })

    payload = {
        "updated_at": time.time(),
        "count": len(hex_list),
        "hash_contract": BUMPER_HASH_CONTRACT,
        "dhashes": hex_list,
    }
    if metadata:
        payload.update(metadata)

    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    # Sync runs as its own user and shares the cache with the host tooling, so the
    # replaced file must stay readable outside the container.
    try:
        os.chmod(tmp, 0o644)
    except OSError:
        logger.debug("Could not make %s readable", path, exc_info=True)
    tmp.replace(path)


def extract_video_frame(
    stream_url: str,
    dest_path: Union[str, Path],
    offset_seconds: int = 60,
    timeout: float = DEFAULT_FRAME_EXTRACTION_TIMEOUT,
    fallback_seconds: int = 15,
) -> Tuple[bool, str]:
    """Extract a representative artwork frame from video stream using ffmpeg.

    Applies fast input seeking first (offset_seconds, e.g. 60s); when that fails it
    re-reads the stream as non-seekable input, and falls back to sequential output
    seeking (fallback_seconds, e.g. 15s) as the last resort. If the extracted frame
    is still black, attempts offset_seconds + 30s.
    """
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.NamedTemporaryFile(
        prefix=".artwork-gen-",
        suffix=".jpg",
        dir=dest.parent,
        delete=False,
    ) as tmp_file:
        tmp_path = Path(tmp_file.name)
    # NamedTemporaryFile creates 0600; the published artwork must stay readable by the media server.
    os.chmod(tmp_path, 0o644)
    try:
        success = _extract_frame_at(
            stream_url, tmp_path, offset=offset_seconds,
            fallback=fallback_seconds, timeout=timeout,
        )
        if _frame_missing(success, tmp_path):
            # ffmpeg leaves an empty placeholder behind; a failed attempt must not
            # litter the media directory with .artwork-gen-* files.
            tmp_path.unlink(missing_ok=True)
            return False, "ffmpeg failed to extract a video frame from stream."

        # Check if the frame is black; if so, retry with offset + 30s
        if is_black_image(tmp_path):
            alt_offset = offset_seconds + 30
            logger.info("Frame at %ss was black, trying %ss", offset_seconds, alt_offset)
            alt_success = _extract_frame_at(
                stream_url, tmp_path, offset=alt_offset,
                fallback=fallback_seconds, timeout=timeout,
            )
            if alt_success and tmp_path.exists() and not is_black_image(tmp_path):
                success = True

        _finalize_extracted_frame(tmp_path, dest)
        return True, ""
    except Exception as exc:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        return False, str(exc)


FRAME_SCALE_FILTER = "scale='min(640,iw)':-2"


def _extract_frame_at(stream_url: str, dest: Path, *, offset: int, fallback: int,
                      timeout: float) -> bool:
    """Write one frame at the offset, trying the seek strategies a server allows.

    Fast input seeking is what a healthy stream answers, but a Telegram document can
    carry an index whose keyframes sit too far apart: ffmpeg then spends the whole
    timeout looking for one over HTTP and exits empty. Telling it the input cannot
    seek makes it read from the start and decode up to the offset, which reaches the
    frame the fast seek never found.
    """
    output = ["-frames:v", "1", "-update", "1", "-vf", FRAME_SCALE_FILTER, "-q:v", "3", str(dest)]
    strategies = (
        ("fast seek", ["-ss", str(offset), "-i", stream_url]),
        ("non-seekable read", ["-seekable", "0", "-ss", str(offset), "-i", stream_url]),
        ("sequential seek", ["-i", stream_url, "-ss", str(fallback)]),
    )
    for name, args in strategies:
        if not _frame_missing(_run_ffmpeg(args + output, stream_url, timeout), dest):
            if name != "fast seek":
                logger.info("Frame at %ss needed the %s path", offset, name)
            return True
    return False


def _run_ffmpeg(args: list[str], stream_url: str, timeout: float) -> bool:
    """Run ffmpeg with the given arguments and report whether it exited successfully."""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"] + args
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        return res.returncode == 0
    except subprocess.TimeoutExpired:
        logger.warning("ffmpeg timed out extracting frame from %s", stream_url)
        return False
    except Exception as err:
        logger.warning("ffmpeg execution failed: %s", err)
        return False


def _frame_missing(success: bool, tmp_path: Path) -> bool:
    """Return True when an ffmpeg attempt failed or left no non-empty frame file behind."""
    return not success or not tmp_path.exists() or tmp_path.stat().st_size == 0


def _finalize_extracted_frame(tmp_path: Path, dest: Path) -> None:
    """Make the extracted frame readable, move it into place, and clear any failure marker."""
    # Ensure file permissions allow reading by all containers and host
    try:
        os.chmod(str(tmp_path), 0o666)
    except Exception:
        logger.debug("Ignored exception in extract_video_frame", exc_info=True)

    # Atomically replace destination file
    shutil.move(str(tmp_path), str(dest))
    # Remove any failure marker next to dest
    dest.with_suffix(".thumb_fail").unlink(missing_ok=True)
