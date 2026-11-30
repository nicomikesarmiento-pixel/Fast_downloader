import hashlib
import math
import re
import urllib.parse
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
import httpx

app = FastAPI(title="Render Deep-Resolver & Micro-Chunk Relay")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

DEFAULT_CHUNK_SIZE = 256 * 1024
MIN_CHUNK_SIZE = 64 * 1024
MAX_CHUNK_SIZE = 2 * 1024 * 1024

RELAY_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 13; Mobile) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

BINARY_EXTS = (".apk", ".xapk", ".apks", ".zip", ".7z", ".rar", ".obb", ".iso")


def clean_label(text: str, fallback_url: str) -> str:
    cleaned = re.sub(r"<[^>]+>", "", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if cleaned and len(cleaned) <= 80:
        return cleaned
    parsed = urllib.parse.urlparse(fallback_url)
    last_seg = urllib.parse.unquote(parsed.path.split("/")[-1] or "")
    return last_seg or parsed.netloc or "App / Game"


def is_direct_binary_url(url: str) -> bool:
    low = url.lower()
    if "download.mediafire.com" in low or re.search(r"https?://download\d*\.mediafire\.com/", low):
        return True
    parsed_path = urllib.parse.urlparse(low).path
    return any(parsed_path.endswith(ext) for ext in BINARY_EXTS)


def extract_final_download_from_html(html: str, base_url: str) -> str | None:
    """Hinahanap ang final direct download link sa loob ng intermediate download page"""
    # 1. MediaFire direct links
    mf = re.findall(r"https?://download\d*\.mediafire\.com/[^\s\"'<>\\]+", html, flags=re.IGNORECASE)
    if mf:
        return mf[0].replace("&amp;", "&").strip()

    # 2. Download button id o direct binary links sa href/src/data-url
    btn_match = re.findall(
        r"""id=["']downloadButton["'][^>]*href=["']([^"']+)["']""",
        html,
        flags=re.IGNORECASE,
    )
    for b in btn_match:
        full_b = urllib.parse.urljoin(base_url, b.replace("&amp;", "&").strip())
        if not full_b.startswith(("javascript:", "mailto:", "#")):
            return full_b

    for attr_val in re.findall(r"""(?:href|src|data-url|data-href)=["']([^"']+)["']""", html, flags=re.IGNORECASE):
        cleaned = attr_val.replace("&amp;", "&").replace("\\/", "/").strip()
        if not cleaned or cleaned.startswith(("javascript:", "mailto:", "#")):
            continue
        full = urllib.parse.urljoin(base_url, cleaned)
        if is_direct_binary_url(full):
            return full

    return None


def scan_apps_from_html(html: str, base_url: str) -> list[dict]:
    items: list[dict] = []
    seen_urls: set[str] = set()

    for href, inner in re.findall(
        r"""<a\b[^>]*href=["']([^"']+)["'][^>]*>(.*?)</a>""",
        html,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        raw_href = href.replace("&amp;", "&").strip()
        if not raw_href or raw_href.startswith(("javascript:", "mailto:", "#")):
            continue
        full_u = urllib.parse.urljoin(base_url, raw_href)
        low_u = full_u.lower()
        low_txt = re.sub(r"<[^>]+>", " ", inner or "").lower()

        is_candidate = any(
            k in low_u or k in low_txt
            for k in [".apk", ".xapk", ".zip", ".7z", ".obb", "/download", "download", "mod", "game", "apk"]
        )
        if not is_candidate:
            continue

        if full_u not in seen_urls:
            seen_urls.add(full_u)
            kind = "GAME" if ("game" in low_u or "game" in low_txt or ".obb" in low_u or ".xapk" in low_u) else "APP"
            items.append({
                "name": clean_label(inner, full_u),
                "url": full_u,
                "kind": kind,
            })

    return items[:24]


async def inspect_remote_file(client: httpx.AsyncClient, url: str) -> tuple[int, bool, str, str]:
    total_size = 0
    supports_range = False
    content_type = "application/octet-stream"

    try:
        head = await client.head(url, headers={**RELAY_HEADERS, "Referer": url})
        content_type = head.headers.get("content-type", content_type)
        cl = head.headers.get("content-length")
        if cl and cl.isdigit():
            total_size = int(cl)
        if "bytes" in head.headers.get("accept-ranges", "").lower():
            supports_range = True
    except httpx.HTTPError:
        pass

    if total_size <= 0 or not supports_range:
        probe = await client.get(
            url,
            headers={**RELAY_HEADERS, "Referer": url, "Range": "bytes=0-0"},
        )
        content_type = probe.headers.get("content-type", content_type)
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
    raw_name = urllib.parse.unquote(parsed_path.split("/")[-1] or "downloaded_app.apk")
    filename = raw_name if "." in raw_name else f"{raw_name}.apk"

    return total_size, supports_range, filename, content_type


@app.get("/")
async def health_check():
    return {
        "status": "online",
        "service": "Render Deep-Resolver & Micro-Chunk Relay",
        "default_chunk_bytes": DEFAULT_CHUNK_SIZE,
    }


@app.get("/scan-apps")
async def scan_apps(url: str):
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="URL must start with http:// or https://")

    async with httpx.AsyncClient(follow_redirects=True, timeout=50.0) as client:
        try:
            resp = await client.get(url, headers=RELAY_HEADERS)
            final_url = str(resp.url)
            ctype = resp.headers.get("content-type", "").lower()

            if "text/html" in ctype or resp.text.lstrip().startswith(("<!DOCTYPE", "<html", "<HTML")):
                html = resp.text
                title_match = re.search(r"<title[^>]*>(.*?)</title>", html, flags=re.IGNORECASE | re.DOTALL)
                page_title = re.sub(r"\s+", " ", title_match.group(1)).strip() if title_match else "Scanned Page"
                scanned = scan_apps_from_html(html, final_url)
                return {
                    "kind": "html_list",
                    "resolved_url": final_url,
                    "page_title": page_title,
                    "apps": scanned,
                }

            total_size, supports_range, filename, _ = await inspect_remote_file(client, final_url)
            return {
                "kind": "single_direct",
                "resolved_url": final_url,
                "page_title": filename,
                "apps": [
                    {
                        "name": filename,
                        "url": final_url,
                        "kind": "DIRECT FILE",
                        "size_bytes": total_size,
                        "supports_range": supports_range,
                    }
                ],
            }
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Server failed to browse/scan link: {exc}")


@app.get("/bypass-download")
async def bypass_download(url: str):
    """Sinusundan ang intermediate download page sa server at kinukuha ang final direct binary URL"""
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="URL must start with http:// or https://")

    async with httpx.AsyncClient(follow_redirects=True, timeout=50.0) as client:
        try:
            current_url = url
            for _ in range(3):
                resp = await client.get(current_url, headers=RELAY_HEADERS)
                final_url = str(resp.url)
                ctype = resp.headers.get("content-type", "").lower()

                # Kung direct file na ang inabot ng server
                if "text/html" not in ctype and not resp.text.lstrip().startswith(("<!DOCTYPE", "<html", "<HTML")):
                    return {
                        "final_url": final_url,
                        "is_direct_file": True,
                    }

                extracted = extract_final_download_from_html(resp.text, final_url)
                if not extracted:
                    break
                if is_direct_binary_url(extracted):
                    return {
                        "final_url": extracted,
                        "is_direct_file": True,
                    }
                current_url = extracted

            return {
                "final_url": current_url,
                "is_direct_file": is_direct_binary_url(current_url),
            }
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Failed to resolve final download URL: {exc}")


@app.get("/manifest")
async def get_manifest(
    url: str,
    chunk_size: int = Query(default=DEFAULT_CHUNK_SIZE, ge=MIN_CHUNK_SIZE, le=MAX_CHUNK_SIZE),
):
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="URL must start with http:// or https://")

    async with httpx.AsyncClient(follow_redirects=True, timeout=60.0) as client:
        try:
            total_size, supports_range, filename, _ = await inspect_remote_file(client, url)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Unable to inspect source URL: {exc}")

        if total_size <= 0:
            raise HTTPException(
                status_code=400,
                detail="Could not read file size from source URL.",
            )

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
                headers={**RELAY_HEADERS, "Referer": url, "Range": f"bytes={start}-{end}"},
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
                             
