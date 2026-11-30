import hashlib
import math
import re
import urllib.parse
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, Response
import httpx

app = FastAPI(title="Render Locked Visual & Micro-Chunk Relay")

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


def extract_single_app_link(html: str, base_url: str) -> tuple[str | None, list[str]]:
    candidates: list[str] = []

    def add_candidate(raw_url: str):
        cleaned = raw_url.replace("&amp;", "&").replace("\\/", "/").strip().strip("\"'")
        if not cleaned or cleaned.startswith(("javascript:", "mailto:", "#")):
            return
        full = urllib.parse.urljoin(base_url, cleaned)
        if "mediafire.com/file/" in full.lower() and "download" not in full.lower():
            return
        if full not in candidates:
            candidates.append(full)

    for m in re.findall(r"https?://download\d*\.mediafire\.com/[^\s\"'<>\\]+", html, flags=re.IGNORECASE):
        add_candidate(m)

    for m in re.findall(r"""id=["']downloadButton["'][^>]*href=["']([^"']+)["']""", html, flags=re.IGNORECASE):
        add_candidate(m)

    for attr_val in re.findall(r"""(?:href|src|data-url|data-href)=["']([^"']+)["']""", html, flags=re.IGNORECASE):
        low = attr_val.lower()
        if any(ext in low for ext in [".apk", ".xapk", ".zip", ".7z", ".obb", "download.mediafire.com"]):
            add_candidate(attr_val)

    primary = candidates[0] if candidates else None
    return primary, candidates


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
        "service": "Render Locked Visual & Micro-Chunk Relay",
        "default_chunk_bytes": DEFAULT_CHUNK_SIZE,
    }


@app.get("/resolve")
async def resolve_link(url: str):
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="URL must start with http:// or https://")

    async with httpx.AsyncClient(follow_redirects=True, timeout=45.0) as client:
        try:
            resp = await client.get(url, headers=RELAY_HEADERS)
            final_url = str(resp.url)
            ctype = resp.headers.get("content-type", "").lower()

            if "text/html" in ctype or resp.text.lstrip().startswith(("<!DOCTYPE", "<html", "<HTML")):
                html = resp.text
                title_match = re.search(r"<title[^>]*>(.*?)</title>", html, flags=re.IGNORECASE | re.DOTALL)
                page_title = re.sub(r"\s+", " ", title_match.group(1)).strip() if title_match else "App Page"
                direct_link, candidates = extract_single_app_link(html, final_url)

                file_info = None
                if direct_link:
                    try:
                        sz, rng, fname, _ = await inspect_remote_file(client, direct_link)
                        file_info = {
                            "filename": fname,
                            "total_size": sz,
                            "supports_range": rng,
                        }
                    except Exception:
                        file_info = None

                return {
                    "kind": "html_app_page",
                    "resolved_url": final_url,
                    "page_title": page_title,
                    "direct_download_url": direct_link,
                    "file_info": file_info,
                    "candidates_count": len(candidates),
                }

            total_size, supports_range, filename, _ = await inspect_remote_file(client, final_url)
            return {
                "kind": "direct_file",
                "resolved_url": final_url,
                "filename": filename,
                "total_size": total_size,
                "supports_range": supports_range,
                "direct_download_url": final_url,
                "file_info": {
                    "filename": filename,
                    "total_size": total_size,
                    "supports_range": supports_range,
                },
            }
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Server failed to inspect link: {exc}")


@app.get("/server-view", response_class=HTMLResponse)
async def server_view(url: str):
    if not url.startswith(("http://", "https://")):
        return HTMLResponse("<h3>Invalid URL</h3>", status_code=400)

    async with httpx.AsyncClient(follow_redirects=True, timeout=45.0) as client:
        try:
            resp = await client.get(url, headers=RELAY_HEADERS)
            final_url = str(resp.url)
            ctype = resp.headers.get("content-type", "").lower()

            if "text/html" not in ctype and not resp.text.lstrip().startswith(("<!DOCTYPE", "<html", "<HTML")):
                return HTMLResponse(
                    f"""
                    <body style="font-family:sans-serif;background:#0f172a;color:#e2e8f0;padding:12px;">
                      <div><strong>Locked Render Signal Target</strong></div>
                      <div style="font-size:12px;color:#22c55e;word-break:break-all;margin-top:6px;">{final_url}</div>
                    </body>
                    """
                )

            html = resp.text
            direct_link, _ = extract_single_app_link(html, final_url)
            base_tag = f'<base href="{urllib.parse.quote(final_url, safe=":/?=&%#")}" />'

            lock_script = """
            <script>
              document.addEventListener("click", function(e) {
                const targetEl = e.target.closest("a, button, input[type='button'], input[type='submit'], [data-url], [data-href], [href]");
                if (!targetEl) return;
                const picked =
                  targetEl.getAttribute("href") ||
                  targetEl.href ||
                  targetEl.getAttribute("data-url") ||
                  targetEl.getAttribute("data-href") ||
                  "";
                if (picked && !picked.startsWith("javascript:") && !picked.startsWith("#")) {
                  e.preventDefault();
                  e.stopPropagation();
                  window.parent.postMessage({ type: "RENDER_LOCKED_ACTION", url: picked }, "*");
                }
              }, true);

              document.addEventListener("submit", function(e) {
                e.preventDefault();
                e.stopPropagation();
                const form = e.target;
                const actionUrl = form.getAttribute("action") || window.location.href;
                window.parent.postMessage({ type: "RENDER_LOCKED_ACTION", url: actionUrl }, "*");
              }, true);
            </script>
            """
            if "<head>" in html.lower():
                html = re.sub(r"<head[^>]*>", lambda m: m.group(0) + base_tag, html, count=1, flags=re.IGNORECASE)
            else:
                html = base_tag + html

            if "</body>" in html.lower():
                html = re.sub(r"</body>", lock_script + "</body>", html, count=1, flags=re.IGNORECASE)
            else:
                html = html + lock_script

            banner = f"""
            <div style="background:#1e293b;color:#f8fafc;padding:8px 10px;font-family:sans-serif;font-size:12px;border-bottom:1px solid #334155;">
              <div><strong>Render Server Locked View:</strong> {final_url}</div>
              <div style="margin-top:4px;color:#22c55e;word-break:break-all;">
                <strong>Detected Single App Link:</strong> {direct_link or "Tap any button/link inside view (routed via Render)"}
              </div>
            </div>
            """
            return HTMLResponse(banner + html)
        except Exception as exc:
            return HTMLResponse(
                f"""
                <body style="font-family:sans-serif;background:#0f172a;color:#fca5a5;padding:12px;">
                  <div><strong>Render View Error:</strong> {exc}</div>
                </body>
                """,
                status_code=200,
            )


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
                detail="Source URL is still a webpage or did not expose byte size. Tap the actual file/download link in Render View.",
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
                    
