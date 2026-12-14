import asyncio
from datetime import datetime
import hashlib
import json
import os
import re
import time
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

MIRRORLIST_URL = "https://download.opensuse.org/tumbleweed/iso/openSUSE-Tumbleweed-KDE-Live-x86_64-Snapshot20261210-Media.iso?mirrorlist"
BASE_DIR_URL = "https://download.opensuse.org/tumbleweed/iso/"

CHUNK_SIZE = 100 * 1024 * 1024  # 100 MB per segment
MAX_CONCURRENT_MIRRORS = 12     # Simultaneous mirror workers
READ_TIMEOUT = 25.0             # Max seconds stalled before switching mirrors

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) openSUSE-ChunkTracker/3.2"
}

# --- ANSI 256-Color Definitions ---
RESET = "\033[0m"
BOLD = "\033[1m"

COLOR_ORANGE = "\033[38;5;208m"     # Older snapshot (> 1 day old)
COLOR_TURQUOISE = "\033[38;5;45m"   # Fresh / newer snapshot (<= 1 day old)
COLOR_MAGENTA = "\033[38;5;201m"    # Errors, warnings, or user declining ('no')

# Distinct mirror colors excluding:
# - Reserved: Orange (208), Turquoise (45), Magenta (201)
# - Forbidden standard terminal colors: Red, Green, White, Grey, Black
MIRROR_PALETTE = [
    "\033[38;5;220m",  # Gold
    "\033[38;5;141m",  # Soft Violet
    "\033[38;5;39m",   # Deep Sky Blue
    "\033[38;5;210m",  # Salmon / Coral
    "\033[38;5;184m",  # Olive Gold
    "\033[38;5;177m",  # Orchid
    "\033[38;5;75m",   # Cornflower Blue
    "\033[38;5;215m",  # Apricot / Peach
    "\033[38;5;105m",  # Periwinkle Indigo
    "\033[38;5;186m",  # Warm Sand
    "\033[38;5;171m",  # Medium Purple-Pink
    "\033[38;5;111m",  # Steel Blue
    "\033[38;5;222m",  # Light Amber
    "\033[38;5;147m",  # Lavender
    "\033[38;5;180m",  # Tan / Ochre
    "\033[38;5;69m",   # Cobalt Blue
]


def c_text(text: str, color: str, bold: bool = False) -> str:
    prefix = f"{BOLD}{color}" if bold else color
    return f"{prefix}{text}{RESET}"


def assign_mirror_colors(mirrors: list[str]) -> dict[str, str]:
    """Assigns each unique mirror host a distinct color from the non-forbidden palette."""
    host_colors: dict[str, str] = {}
    idx = 0
    for url in mirrors:
        host = urlparse(url).netloc
        if host not in host_colors:
            host_colors[host] = MIRROR_PALETTE[idx % len(MIRROR_PALETTE)]
            idx += 1
    return host_colors


async def get_available_mirrors(client: httpx.AsyncClient, mirrorlist_url: str) -> list[str]:
    """Fetches and parses all direct .iso mirror links from the mirrorlist page."""
    print(f"Fetching mirror list from:\n  {mirrorlist_url}\n")
    try:
        resp = await client.get(mirrorlist_url, timeout=15.0)
        resp.raise_for_status()
    except httpx.HTTPError as e:
        print(c_text(f"Failed to fetch mirrorlist: {e}", COLOR_MAGENTA, bold=True))
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    mirrors = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if href.startswith("http") and href.endswith(".iso") and href not in mirrors:
            mirrors.append(href)

    return mirrors


async def check_current_version(client: httpx.AsyncClient) -> tuple[str | None, str | None]:
    """Checks the base openSUSE Tumbleweed ISO directory for the latest KDE Live snapshot."""
    print("Checking openSUSE servers for the current Tumbleweed KDE Live version...")
    try:
        resp = await client.get(BASE_DIR_URL, timeout=15.0)
        resp.raise_for_status()
        matches = re.findall(
            r"openSUSE-Tumbleweed-KDE-Live-x86_64-Snapshot(\d+)-Media\.iso",
            resp.text,
        )
        if matches:
            latest_snapshot = max(set(matches))
            latest_filename = f"openSUSE-Tumbleweed-KDE-Live-x86_64-Snapshot{latest_snapshot}-Media.iso"
            return latest_snapshot, latest_filename
    except httpx.HTTPError as e:
        print(c_text(f"Could not check latest version directory: {e}", COLOR_MAGENTA))

    return None, None


def evaluate_snapshot_freshness(snapshot_str: str) -> tuple[int | None, str, str]:
    """
    Compares the YYYYMMDD snapshot version against today's date.
    Returns (age_in_days, colored_suggestion_message, status_color).
    """
    today = datetime.now().date()
    try:
        snap_date = datetime.strptime(snapshot_str, "%Y%m%d").date()
    except ValueError:
        return None, c_text("Suggestion: Could not parse snapshot date.", COLOR_MAGENTA), COLOR_MAGENTA

    age_days = (today - snap_date).days

    if age_days <= 1:
        color = COLOR_TURQUOISE
        if age_days < 0:
            raw_msg = f"Suggestion: Snapshot is dated {snap_date} (ahead of local clock {today}). Safe to download."
        elif age_days == 0:
            raw_msg = "Suggestion: Released today (0 days old). Fresh roll — good to download."
        else:
            raw_msg = "Suggestion: Only 1 day old. Fresh roll — good to download."
    else:
        color = COLOR_ORANGE
        raw_msg = (
            f"Suggestion: Older roll ({age_days} days old as of {today.strftime('%d %B %Y')}). "
            f"Avoid downloading unless you specifically need this snapshot."
        )

    return age_days, c_text(raw_msg, color, bold=True), color


async def get_file_size(client: httpx.AsyncClient, urls: list[str]) -> int | None:
    """Queries mirrors via HEAD to determine exact total ISO byte size."""
    for url in urls:
        try:
            resp = await client.head(url, timeout=10.0)
            if resp.status_code == 200 and "Content-Length" in resp.headers:
                size = int(resp.headers["Content-Length"])
                if size > 0:
                    return size
        except httpx.HTTPError:
            continue
    return None


async def get_expected_sha256(client: httpx.AsyncClient, iso_url: str) -> str | None:
    """Fetches the official .sha256 file corresponding to the ISO."""
    sha_url = iso_url + ".sha256"
    print(f"Fetching official checksum from:\n  {sha_url}")
    try:
        resp = await client.get(sha_url, timeout=15.0)
        resp.raise_for_status()
        match = re.search(r"([a-fA-F0-9]{64})", resp.text)
        if match:
            return match.group(1).lower()
    except httpx.HTTPError as e:
        print(c_text(f"Warning: Could not retrieve .sha256 file ({e})", COLOR_MAGENTA))
    return None


def build_or_load_manifest(state_path: str, dest_path: str, total_size: int) -> list[dict]:
    """
    Creates or loads a chunk manifest tracking `start`, `stop` (current cursor),
    and `end` (inclusive last byte) for every 100 MB chunk.
    """
    if os.path.exists(state_path) and os.path.exists(dest_path) and os.path.getsize(dest_path) == total_size:
        try:
            with open(state_path, "r") as f:
                data = json.load(f)
            if data.get("total_size") == total_size and isinstance(data.get("chunks"), list):
                chunks = data["chunks"]
                for c in chunks:
                    c["done"] = c["stop"] > c["end"]
                return chunks
        except (OSError, json.JSONDecodeError, KeyError):
            pass

    with open(dest_path, "wb") as f:
        f.truncate(total_size)

    chunks = []
    idx = 0
    for start in range(0, total_size, CHUNK_SIZE):
        end = min(start + CHUNK_SIZE - 1, total_size - 1)
        chunks.append({
            "id": idx,
            "start": start,
            "stop": start,
            "end": end,
            "done": False,
        })
        idx += 1

    save_manifest(state_path, total_size, chunks)
    return chunks


def save_manifest(state_path: str, total_size: int, chunks: list[dict]):
    """Atomically persists the chunk manifest (`start`, `stop`, `end`) to disk."""
    tmp_path = state_path + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump({"total_size": total_size, "chunks": chunks}, f, indent=2)
    os.replace(tmp_path, state_path)


def print_chunk_table(chunks: list[dict], snap_color: str):
    """Displays each chunk's exact start, stop, end byte offsets and completion status."""
    print("\nChunk Manifest (start -> stop / end):")
    for c in chunks:
        total_chunk_bytes = c["end"] - c["start"] + 1
        written_bytes = c["stop"] - c["start"]
        pct = (written_bytes / total_chunk_bytes) * 100
        status = "DONE" if c["done"] else ("PARTIAL" if written_bytes > 0 else "QUEUED")
        line = (
            f"  Chunk {c['id']:02d} [{status:<7}] "
            f"start={c['start']:<10} stop={c['stop']:<10} end={c['end']:<10} ({pct:5.1f}%)"
        )
        print(c_text(line, snap_color) if c["done"] else line)
    print()


async def mirror_worker(
    mirror_url: str,
    mirror_color: str,
    client: httpx.AsyncClient,
    chunk_queue: asyncio.Queue,
    chunks: list[dict],
    dest_path: str,
    state_path: str,
    total_size: int,
    file_lock: asyncio.Lock,
    progress: dict,
):
    """
    Pulls a chunk, requests `Range: bytes=<stop>-<end>`, writes directly to `stop`
    on disk as data streams in, and updates `stop` continuously.
    """
    host = urlparse(mirror_url).netloc
    colored_host = c_text(host, mirror_color, bold=True)
    timeout = httpx.Timeout(connect=10.0, read=READ_TIMEOUT, write=10.0, pool=10.0)

    while not chunk_queue.empty():
        try:
            chunk = chunk_queue.get_nowait()
        except asyncio.QueueEmpty:
            break

        if chunk["stop"] > chunk["end"]:
            chunk["done"] = True
            chunk_queue.task_done()
            continue

        req_headers = {"Range": f"bytes={chunk['stop']}-{chunk['end']}"}
        t0 = time.perf_counter()
        bytes_this_session = 0

        try:
            async with client.stream("GET", mirror_url, headers=req_headers, timeout=timeout) as r:
                if r.status_code != 206:
                    raise httpx.HTTPError(f"Expected HTTP 206, got {r.status_code}")

                async for part in r.aiter_bytes(chunk_size=1024 * 1024):
                    if not part:
                        continue

                    remaining = (chunk["end"] - chunk["stop"]) + 1
                    if remaining <= 0:
                        break
                    if len(part) > remaining:
                        part = part[:remaining]

                    async with file_lock:
                        with open(dest_path, "r+b") as f:
                            f.seek(chunk["stop"])
                            f.write(part)
                        chunk["stop"] += len(part)
                        if chunk["stop"] > chunk["end"]:
                            chunk["done"] = True
                        save_manifest(state_path, total_size, chunks)

                    bytes_this_session += len(part)
                    progress["bytes_downloaded"] += len(part)

                    elapsed_total = time.perf_counter() - progress["start_time"]
                    speed = (progress["bytes_downloaded"] / (1024 * 1024)) / max(elapsed_total, 0.1)
                    done_count = sum(1 for c in chunks if c["done"])
                    total_pct = (sum(c["stop"] - c["start"] for c in chunks) / total_size) * 100
                    padded_host = c_text(f"{host[:26]:<26}", mirror_color)
                    print(
                        f"\rTotal: {total_pct:5.1f}% | Completed Chunks: {done_count}/{len(chunks)} | "
                        f"Speed: {speed:5.2f} MB/s | Mirror: {padded_host}",
                        end="",
                        flush=True,
                    )

                    if chunk["done"]:
                        break

            if not chunk["done"]:
                raise httpx.HTTPError(
                    f"Stream ended early at stop={chunk['stop']} (expected end={chunk['end']})"
                )

            dt = time.perf_counter() - t0
            mb_s = (bytes_this_session / (1024 * 1024)) / max(dt, 0.01)
            print(
                f"\n[Chunk {chunk['id']:02d} Complete] start={chunk['start']} stop={chunk['stop']} "
                f"end={chunk['end']} | {colored_host} ({c_text(f'{mb_s:.2f} MB/s', mirror_color)})"
            )
            chunk_queue.task_done()

        except (httpx.HTTPError, OSError) as e:
            await chunk_queue.put(chunk)
            chunk_queue.task_done()
            err_msg = (
                f"\n[Chunk {chunk['id']:02d} Paused at stop={chunk['stop']}] "
                f"{host} interrupted ({e.__class__.__name__}) -> re-queued"
            )
            print(c_text(err_msg, COLOR_MAGENTA))
            break


async def download_segmented(
    client: httpx.AsyncClient,
    mirrors: list[str],
    mirror_colors: dict[str, str],
    dest_path: str,
    snap_color: str,
) -> bool:
    """Coordinates parallel downloads using per-chunk start/stop/end state tracking."""
    total_size = await get_file_size(client, mirrors)
    if not total_size:
        print(c_text("Could not determine ISO file size from mirrors.", COLOR_MAGENTA, bold=True))
        return False

    state_path = dest_path + ".state.json"
    chunks = build_or_load_manifest(state_path, dest_path, total_size)
    print_chunk_table(chunks, snap_color)

    chunk_queue: asyncio.Queue = asyncio.Queue()
    for c in chunks:
        if not c["done"]:
            chunk_queue.put_nowait(c)

    if chunk_queue.empty():
        print("All chunks are already complete.")
        return True

    active_mirrors = mirrors[:MAX_CONCURRENT_MIRRORS]
    already_written = sum(c["stop"] - c["start"] for c in chunks)
    progress = {
        "bytes_downloaded": 0,
        "start_time": time.perf_counter(),
    }

    print(
        f"Starting download: {already_written / (1024 * 1024):.2f} / {total_size / (1024 * 1024):.2f} MB "
        f"already on disk | {chunk_queue.qsize()} chunk(s) active across {len(active_mirrors)} mirror(s)"
    )

    file_lock = asyncio.Lock()
    retry_round = 0

    while not chunk_queue.empty() and retry_round < 20:
        workers = [
            asyncio.create_task(
                mirror_worker(
                    mirror_url,
                    mirror_colors.get(urlparse(mirror_url).netloc, MIRROR_PALETTE[0]),
                    client,
                    chunk_queue,
                    chunks,
                    dest_path,
                    state_path,
                    total_size,
                    file_lock,
                    progress,
                )
            )
            for mirror_url in active_mirrors
        ]

        await asyncio.gather(*workers)

        if not chunk_queue.empty():
            retry_round += 1
            reconnect_msg = (
                f"\n[Auto-Reconnect] {chunk_queue.qsize()} chunk(s) incomplete. "
                f"Resuming from exact `stop` offsets in 5s (Round {retry_round}/20)..."
            )
            print(c_text(reconnect_msg, COLOR_MAGENTA))
            await asyncio.sleep(5)

    print()
    print_chunk_table(chunks, snap_color)
    return all(c["done"] for c in chunks)


def verify_sha256(file_path: str, expected_hash: str) -> bool:
    """Calculates the SHA256 hash of the downloaded file and compares it."""
    print("Verifying SHA256 checksum...")
    sha256 = hashlib.sha256()
    with open(file_path, "rb") as f:
        while chunk := f.read(8 * 1024 * 1024):
            sha256.update(chunk)

    actual_hash = sha256.hexdigest().lower()
    print(f"Expected: {expected_hash}")
    print(f"Actual:   {actual_hash}")
    return actual_hash == expected_hash


async def main():
    async with httpx.AsyncClient(headers=HEADERS, http2=True, follow_redirects=True) as client:
        # 1. Discover available mirrors & assign unique non-forbidden colors
        mirrors = await get_available_mirrors(client, MIRRORLIST_URL)
        mirror_colors = assign_mirror_colors(mirrors)

        if not mirrors:
            print(c_text("No mirrors found. The snapshot URL may have expired or been superseded.", COLOR_MAGENTA, bold=True))
        else:
            print(f"Found {len(mirrors)} available mirror(s):")
            for i, m in enumerate(mirrors[:15], 1):
                host = urlparse(m).netloc
                m_color = mirror_colors[host]
                print(f"  {i}. {c_text(host, m_color)}")
            if len(mirrors) > 15:
                print(f"  ... and {len(mirrors) - 15} more.")

        print("-" * 60)

        # 2. Check current date & server snapshot version
        today = datetime.now().date()
        print(f"Current Date:               {today.strftime('%Y%m%d')} ({today.strftime('%d %B %Y')})")
        print("Checking openSUSE servers for the current Tumbleweed KDE Live version...")

        requested_match = re.search(r"Snapshot(\d+)", MIRRORLIST_URL)
        requested_snap = requested_match.group(1) if requested_match else "Unknown"
        latest_snap, latest_filename = await check_current_version(client)

        if not mirrors and latest_filename:
            mirrors = [urljoin(BASE_DIR_URL, latest_filename)]
            mirror_colors = assign_mirror_colors(mirrors)
        if not mirrors:
            print(c_text("No valid download URLs available. Exiting.", COLOR_MAGENTA, bold=True))
            return

        filename = os.path.basename(mirrors[0].split("?")[0])
        active_snap_match = re.search(r"Snapshot(\d+)", filename)
        active_snap = active_snap_match.group(1) if active_snap_match else requested_snap

        # Determine freshness color: Orange (> 1 day old) vs Turquoise (<= 1 day old)
        _, suggestion, snap_color = evaluate_snapshot_freshness(active_snap)

        print(f"Requested Snapshot Version: {c_text(requested_snap, snap_color, bold=True)}")
        if latest_snap:
            _, _, latest_color = evaluate_snapshot_freshness(latest_snap)
            print(
                f"Current Latest Version:     {c_text(latest_snap, latest_color, bold=True)} "
                f"({c_text(latest_filename, latest_color)})"
            )
            if latest_snap != requested_snap:
                print(c_text("Note: A newer Tumbleweed snapshot is available on the server.", COLOR_TURQUOISE))
        else:
            print(c_text("Current Latest Version:     Could not be determined.", COLOR_MAGENTA))

        print("-" * 60)

        # 3. User confirmation
        print(f"Target ISO: {c_text(filename, snap_color, bold=True)}")
        print(suggestion)

        choice = input("\nDo you accept and want to start downloading? (y/n): ").strip().lower()
        if choice not in ("y", "yes"):
            print(c_text("Download cancelled by user.", COLOR_MAGENTA, bold=True))
            return

        # 4. Fetch official SHA256 checksum
        expected_sha256 = await get_expected_sha256(client, mirrors[0])
        if not expected_sha256:
            expected_sha256 = await get_expected_sha256(client, urljoin(BASE_DIR_URL, filename))

        if not expected_sha256:
            print(c_text("Cannot verify file integrity without an official SHA256 hash. Aborting.", COLOR_MAGENTA, bold=True))
            return

        # 5. Segmented download + auto-reconnect + checksum verification loop
        state_path = filename + ".state.json"
        while True:
            success = await download_segmented(client, mirrors, mirror_colors, filename, snap_color)
            if not success:
                print(c_text("Download incomplete after maximum reconnect rounds.", COLOR_MAGENTA, bold=True))
                break

            if verify_sha256(filename, expected_sha256):
                if os.path.exists(state_path):
                    os.remove(state_path)
                print(c_text("\ndownloaded sucessful", COLOR_TURQUOISE, bold=True))
                break
            else:
                print(c_text("\nChecksum mismatch! File is corrupted.", COLOR_MAGENTA, bold=True))
                print(c_text(f"Deleting {filename} and restarting download...", COLOR_MAGENTA))
                for path in (filename, state_path):
                    if os.path.exists(path):
                        os.remove(path)
                await asyncio.sleep(3)


if __name__ == "__main__":
    asyncio.run(main())
