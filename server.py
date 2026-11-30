import hashlib
import math
import urllib.parse
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
import httpx

app = FastAPI(title="Render Micro-Chunk Continuous Relay")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# 256 KB default chunk para magaan kahit mahina ang signal ng user
DEFAULT_CHUNK_SIZE = 256 * 1024
MIN_CHUNK_SIZE = 64 * 1024
MAX_CHUNK_SIZE = 2 * 1024 * 1024

RELAY_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 13; TECNO POVA Neo) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
    )
}


async def inspect_remote_file(client: httpx.AsyncClient, url: str) -> tuple[int, bool, str]:
    total_size = 0
    supports_range = False

    try:
        head = await client.head(url, headers=RELAY_HEADERS)
        cl = head.headers.get("content-length")
        if cl and cl.isdigit():
            total_size = int(cl)
        if "bytes" in head.headers.get("accept-ranges", "").lower():
            supports_range = True
    except httpx.HTTPError:
        pass

    # Fallback: 1-byte range probe para makuha ang total size at range support
    if total_size <= 0 or not supports_range:
        probe = await client.get(
            url,
            headers={**RELAY_HEADERS, "Range": "bytes=0-0"},
        )
        if probe.status_code == 206:
            supports_range = True
            cr = probe.headers.get("content-range", "")
            if "/" in cr:
                tail = cr.split("/")[-1].strip()
                if tail.isdigit():
                    total_size = int(tail)
        elif probe.status_code == 200 and total_size <= 0:
            cl = probe.headers.get("content-length")
            if cl and cl.isdigit():
                total_size = int(cl)

    parsed_path = urllib.parse.urlparse(url).path
    raw_name = parsed_path.split("/")[-1] or "downloaded_app.apk"
    filename = urllib.parse.unquote(raw_name)
    if "." not in filename:
        filename = f"{filename}.apk"

    return total_size, supports_range, filename


@app.get("/")
async def health_check():
    return {
        "status": "online",
        "service": "Render Micro-Chunk Continuous Relay",
        "default_chunk_bytes": DEFAULT_CHUNK_SIZE,
    }


@app.get("/manifest")
async def get_manifest(
    url: str,
    chunk_size: int = Query(default=DEFAULT_CHUNK_SIZE, ge=MIN_CHUNK_SIZE, le=MAX_CHUNK_SIZE),
):
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="URL must start with http:// or https://")

    async with httpx.AsyncClient(follow_redirects=True, timeout=60.0) as client:
        try:
            total_size, supports_range, filename = await inspect_remote_file(client, url)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Unable to inspect source URL: {exc}")

        if total_size <= 0:
            raise HTTPException(status_code=400, detail="Could not read file size from source URL.")

        total_chunks = math.ceil(total_size / chunk_size)
        return {
            "filename": filename,
            "total_size": total_size,
            "chunk_size": chunk_size,
            "total_chunks": total_chunks,
            "supports_range": supports_range,
        }


@app.get("/chunk/{index}")
async def fetch_single_chunk(
    index: int,
    url: str,
    chunk_size: int = Query(default=DEFAULT_CHUNK_SIZE, ge=MIN_CHUNK_SIZE, le=MAX_CHUNK_SIZE),
):
    if index < 0:
        raise HTTPException(status_code=400, detail="Invalid chunk index.")
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="Invalid source URL.")

    start = index * chunk_size
    end = start + chunk_size - 1

    async with httpx.AsyncClient(follow_redirects=True, timeout=60.0) as client:
        try:
            resp = await client.get(
                url,
                headers={**RELAY_HEADERS, "Range": f"bytes={start}-{end}"},
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Relay failed to fetch chunk: {exc}")

        if resp.status_code == 416:
            raise HTTPException(status_code=404, detail="Chunk index beyond file end.")
        if resp.status_code not in (200, 206):
            raise HTTPException(status_code=resp.status_code, detail="Source rejected chunk request.")

        data = resp.content
        if resp.status_code == 200:
            data = data[start : end + 1]

        if not data:
            raise HTTPException(status_code=404, detail="Chunk has no bytes.")

        digest = hashlib.sha256(data).hexdigest()
        return Response(
            content=data,
            media_type="application/octet-stream",
            headers={
                "X-Chunk-Index": str(index),
                "X-Chunk-Byte-Start": str(start),
                "X-Chunk-Byte-End": str(start + len(data) - 1),
                "X-Chunk-SHA256": digest,
                "Content-Length": str(len(data)),
                "Cache-Control": "no-store",
            },
)
      
