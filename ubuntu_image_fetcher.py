#!/usr/bin/env python3
"""
Ubuntu-Inspired Image Fetcher
"I am because we are" — download images mindfully, safely, and respectfully.
"""
import os
import sys
import json
import hashlib
import re
import time
import argparse
from pathlib import Path
from urllib.parse import urlparse, unquote
import mimetypes

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

APP_NAME = "Ubuntu Image Fetcher"
DEST_DIR = Path("Fetched_Images")
MANIFEST = DEST_DIR / "manifest.json"   # stores hashes & filenames to prevent duplicates
META_DIR = DEST_DIR / ".meta"           # stores per-file metadata
DEFAULT_TIMEOUT = (5, 20)               # (connect, read) seconds
MAX_SIZE_BYTES = 50 * 1024 * 1024       # 50 MB safety cap
ALLOWED_MIME_PREFIXES = ("image/",)     # only save responses that are images

# -------- Utilities --------

def log(msg):
    print(msg, flush=True)

def sanitize_filename(name: str) -> str:
    """
    Remove path traversal attempts and illegal filename characters.
    """
    name = unquote(name)
    name = name.strip().replace("\\", "/")
    name = name.split("/")[-1]  # drop any provided path
    # remove dangerous characters
    name = re.sub(r'[^a-zA-Z0-9._-]+', "_", name)
    # avoid empty names
    return name or "downloaded_image"

def guess_extension_from_mime(mime: str) -> str:
    if not mime:
        return ".img"
    ext = mimetypes.guess_extension(mime.split(";")[0].strip())
    # normalize jpeg
    if ext == ".jpe":
        ext = ".jpg"
    return ext or ".img"

def load_manifest():
    if MANIFEST.exists():
        try:
            with open(MANIFEST, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {"hashes": {}, "files": []}
    return {"hashes": {}, "files": []}

def save_manifest(data):
    META_DIR.mkdir(parents=True, exist_ok=True)
    with open(MANIFEST, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

def build_session():
    session = requests.Session()
    retries = Retry(
        total=3,
        backoff_factor=0.5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["HEAD", "GET", "OPTIONS"]
    )
    adapter = HTTPAdapter(max_retries=retries)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    # respectful default headers
    session.headers.update({
        "User-Agent": f"{APP_NAME}/1.0 (+community-use; respectful; python-requests)",
        "Accept": "image/*,application/octet-stream;q=0.9,*/*;q=0.1",
        "Accept-Encoding": "gzip, deflate, br",
        "Connection": "keep-alive",
    })
    return session

def derive_filename(url: str, headers: dict) -> str:
    # 1) Try Content-Disposition
    cd = headers.get("Content-Disposition", "")
    match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', cd, flags=re.IGNORECASE)
    if match:
        return sanitize_filename(match.group(1))

    # 2) From URL path
    parsed = urlparse(url)
    path_name = sanitize_filename(os.path.basename(parsed.path))
    if path_name and "." in path_name:
        return path_name

    # 3) Fall back to mime-derived extension
    mime = headers.get("Content-Type", "")
    ext = guess_extension_from_mime(mime)
    host_part = re.sub(r'[^a-zA-Z0-9.-]+', "_", parsed.netloc or "image")
    return f"{host_part}{ext}"

def is_image_response(headers: dict) -> bool:
    ctype = headers.get("Content-Type", "")
    return any(ctype.startswith(prefix) for prefix in ALLOWED_MIME_PREFIXES)

def stream_and_hash(response, out_path: Path) -> str:
    """
    Stream response to disk while computing SHA256. Aborts if exceeds MAX_SIZE_BYTES.
    """
    sha = hashlib.sha256()
    bytes_written = 0
    with open(out_path, "wb") as f:
        for chunk in response.iter_content(chunk_size=8192):
            if not chunk:
                continue
            bytes_written += len(chunk)
            if bytes_written > MAX_SIZE_BYTES:
                f.close()
                out_path.unlink(missing_ok=True)
                raise ValueError(f"File size exceeded safety cap of {MAX_SIZE_BYTES // (1024*1024)} MB")
            f.write(chunk)
            sha.update(chunk)
    return sha.hexdigest()

def unique_path(base: Path) -> Path:
    """
    Avoid accidental overwrite by appending numeric suffixes.
    """
    if not base.exists():
        return base
    stem = base.stem
    suffix = base.suffix
    for i in range(2, 10000):
        candidate = base.with_name(f"{stem}_{i}{suffix}")
        if not candidate.exists():
            return candidate
    # fallback
    ts = int(time.time())
    return base.with_name(f"{stem}_{ts}{suffix}")

def save_metadata(meta_path: Path, info: dict):
    META_DIR.mkdir(parents=True, exist_ok=True)
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(info, f, indent=2, ensure_ascii=False)

# -------- Core Download Logic --------

def fetch_one(session: requests.Session, url: str) -> str:
    """
    Fetch a single image URL. Returns a human-friendly status line.
    """
    url = url.strip()
    if not url:
        return "✗ Skipped empty URL"

    # HEAD check to validate type and size before downloading
    try:
        head = session.head(url, allow_redirects=True, timeout=DEFAULT_TIMEOUT)
    except requests.RequestException as e:
        return f"✗ Connection error (HEAD): {e}"

    if head.status_code >= 400:
        return f"✗ HTTP error {head.status_code} for {url}"

    if not is_image_response(head.headers):
        return f"✗ Not an image (Content-Type={head.headers.get('Content-Type')}) for {url}"

    # Optional size check
    content_length = head.headers.get("Content-Length")
    if content_length and content_length.isdigit():
        size = int(content_length)
        if size > MAX_SIZE_BYTES:
            return f"✗ Image too large ({size // (1024*1024)} MB > {MAX_SIZE_BYTES // (1024*1024)} MB) for {url}"

    # Determine filename
    filename = derive_filename(url, head.headers)
    filename = sanitize_filename(filename)
    DEST_DIR.mkdir(parents=True, exist_ok=True)

    # GET the actual content (streamed)
    try:
        resp = session.get(url, stream=True, allow_redirects=True, timeout=DEFAULT_TIMEOUT)
        resp.raise_for_status()
    except requests.RequestException as e:
        return f"✗ Connection error: {e}"

    if not is_image_response(resp.headers):
        return f"✗ Not an image on GET (Content-Type={resp.headers.get('Content-Type')}) for {url}"

    # Confirm/adjust extension if URL filename had none or mismatched
    ext_from_mime = guess_extension_from_mime(resp.headers.get("Content-Type", ""))
    if "." not in filename:
        filename += ext_from_mime
    else:
        # normalize extension if obviously wrong (optional conservative behavior)
        pass

    out_path = unique_path(DEST_DIR / filename)
    temp_path = out_path.with_suffix(out_path.suffix + ".part")

    # Stream to temp file & hash
    try:
        file_hash = stream_and_hash(resp, temp_path)
    except Exception as e:
        return f"✗ Download aborted: {e}"

    # Duplicate prevention via manifest
    manifest = load_manifest()
    if file_hash in manifest["hashes"]:
        # existing duplicate — delete temp and skip
        temp_path.unlink(missing_ok=True)
        existing = manifest["hashes"][file_hash]
        return f"• Duplicate skipped: {existing} (same content)"
    else:
        temp_path.rename(out_path)

    # Save metadata and update manifest
    meta = {
        "source_url": url,
        "filename": out_path.name,
        "saved_path": str(out_path),
        "sha256": file_hash,
        "content_type": resp.headers.get("Content-Type"),
        "content_length": resp.headers.get("Content-Length"),
        "etag": resp.headers.get("ETag"),
        "last_modified": resp.headers.get("Last-Modified"),
        "fetched_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
    }
    save_metadata(META_DIR / f"{out_path.name}.json", meta)

    manifest["hashes"][file_hash] = out_path.name
    if out_path.name not in manifest["files"]:
        manifest["files"].append(out_path.name)
    save_manifest(manifest)

    return f"✓ Successfully fetched: {out_path.name}\n✓ Image saved to {out_path}"

# -------- CLI --------

def parse_args(argv):
    p = argparse.ArgumentParser(
        description=f"{APP_NAME} — mindfully collect images from the web.",
        epilog="Ubuntu principle: Community & Respect — handle the network kindly and your files safely.",
    )
    p.add_argument("urls", nargs="*", help="One or more image URLs to download.")
    p.add_argument("-f", "--file", help="Path to a text file containing URLs (one per line).")
    p.add_argument("--no-color", action="store_true", help="Disable colored output.")
    return p.parse_args(argv)

def main(argv=None):
    args = parse_args(argv or sys.argv[1:])

    print("Welcome to the Ubuntu Image Fetcher")
    print("A tool for mindfully collecting images from the web\n")

    urls = list(args.urls)

    if args.file:
        try:
            with open(args.file, "r", encoding="utf-8") as fh:
                urls += [line.strip() for line in fh if line.strip() and not line.strip().startswith("#")]
        except Exception as e:
            log(f"✗ Could not read URLs from file: {e}")

    if not urls:
        try:
            user_in = input("Please enter one or more image URLs (separate with spaces): ").strip()
            urls = [u for u in re.split(r'[\s,]+', user_in) if u]
        except EOFError:
            pass

    if not urls:
        log("✗ No URLs provided. Exiting.")
        return 2

    session = build_session()

    results = []
    for url in urls:
        status = fetch_one(session, url)
        results.append(status)
        log(status)

    print("\nConnection strengthened. Community enriched.")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
