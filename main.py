import os
import re
import shutil
import tempfile
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel
from starlette.background import BackgroundTask
import yt_dlp

app = FastAPI(title="QuickSnap Video API", version="0.1.0")

allowed_origins_env = os.getenv("ALLOWED_ORIGINS", "")
allowed_origins = [
    origin.strip()
    for origin in allowed_origins_env.split(",")
    if origin.strip()
] or [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "https://quicksnap.io.vn",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


class VideoInfoRequest(BaseModel):
    url: str
    cookies: str | None = None


def normalize_video_url(raw_input: str) -> str:
    text = raw_input.strip()
    match = re.search(r"https?://[^\s<>\"']+", text)
    url = match.group(0) if match else text
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="Đường dẫn không hợp lệ.")

    # Convert Douyin ?modal_id=123456 (e.g. /jingxuan?modal_id=...) to /video/123456
    if "douyin.com" in url:
        modal_match = re.search(r"[?&]modal_id=(\d+)", url)
        if modal_match:
            return f"https://www.douyin.com/video/{modal_match.group(1)}"

    # Convert localized Bilibili URLs like /vi/video/BV... to /video/BV...
    if "bilibili.com" in url:
        bili_match = re.search(r"bilibili\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?video/([A-Za-z0-9]+)", url)
        if bili_match:
            return f"https://www.bilibili.com/video/{bili_match.group(1)}"

    return url


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', "_", name).strip()
    return (cleaned[:90] or "quicksnap-media").strip("._ ")


def format_filesize(size: int | float | None) -> str | None:
    if not size or size <= 0:
        return None
    units = ["B", "KB", "MB", "GB"]
    val = float(size)
    for unit in units:
        if val < 1024 or unit == units[-1]:
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024
    return None


def pick_formats(raw_formats: list[dict[str, Any]]) -> list[dict[str, Any]]:
    options: list[dict[str, Any]] = [
        {
            "id": "best_mp4",
            "label": "MP4 Tốt nhất (Tự động ghép hình + tiếng)",
            "ext": "mp4",
            "kind": "video",
            "quality": "Best",
            "sizeText": None,
        },
        {
            "id": "mp4_1080",
            "label": "MP4 Full HD (tối đa 1080p)",
            "ext": "mp4",
            "kind": "video",
            "quality": "1080p",
            "sizeText": None,
        },
        {
            "id": "mp4_720",
            "label": "MP4 HD (tối đa 720p)",
            "ext": "mp4",
            "kind": "video",
            "quality": "720p",
            "sizeText": None,
        },
        {
            "id": "audio_mp3",
            "label": "Tách nhạc MP3 (192kbps)",
            "ext": "mp3",
            "kind": "audio",
            "quality": "Audio",
            "sizeText": None,
        },
    ]

    # Also expose a few direct progressive/video heights if reported
    seen_heights: set[int] = set()
    for fmt in raw_formats:
        height = fmt.get("height")
        vcodec = fmt.get("vcodec")
        acodec = fmt.get("acodec")
        if (
            isinstance(height, int)
            and height in (480, 360)
            and height not in seen_heights
            and vcodec not in (None, "none")
        ):
            seen_heights.add(height)
            size = fmt.get("filesize") or fmt.get("filesize_approx")
            label_suffix = " (có tiếng)" if acodec not in (None, "none") else ""
            options.append(
                {
                    "id": f"mp4_{height}",
                    "label": f"MP4 {height}p{label_suffix}",
                    "ext": "mp4",
                    "kind": "video",
                    "quality": f"{height}p",
                    "sizeText": format_filesize(size),
                }
            )
    return options


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "ok": True,
        "ytDlpVersion": yt_dlp.version.__version__,
        "ffmpegAvailable": shutil.which("ffmpeg") is not None,
    }


@app.get("/api/video/thumbnail")
def proxy_thumbnail(url: str = Query(..., min_length=8)) -> Response:
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="URL ảnh không hợp lệ.")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Referer": "https://www.bilibili.com/" if "hdslb.com" in url else "",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            content_type = resp.headers.get("Content-Type", "image/jpeg")
            if not content_type.startswith("image/"):
                raise HTTPException(status_code=400, detail="Không phải định dạng ảnh.")
            data = resp.read(5 * 1024 * 1024)
            return Response(
                content=data,
                media_type=content_type,
                headers={"Cache-Control": "public, max-age=3600"},
            )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Không tải được ảnh bìa: {exc}") from exc


@app.post("/api/video/info")
def get_video_info(payload: VideoInfoRequest) -> dict[str, Any]:
    url = normalize_video_url(payload.url)
    cookie_file: Path | None = None
    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 20,
    }

    if payload.cookies and payload.cookies.strip():
        fd, tmp_cookie = tempfile.mkstemp(prefix="qs_ck_", suffix=".txt")
        os.close(fd)
        cookie_file = Path(tmp_cookie)
        cookie_file.write_text(payload.cookies.strip() + "\n", encoding="utf-8")
        ydl_opts["cookiefile"] = str(cookie_file)

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as exc:
        msg = str(exc)
        if "Fresh cookies" in msg:
            raise HTTPException(
                status_code=422,
                detail="Douyin yêu cầu cookies trình duyệt mới (Fresh cookies). Hãy mở mục 'Cookies (tùy chọn)' và dán cookies của douyin.com.",
            ) from exc
        if "Sign in to confirm" in msg or "bot" in msg.lower():
            raise HTTPException(
                status_code=422,
                detail="Nền tảng nguồn (ví dụ YouTube) đang yêu cầu xác nhận bot trên IP này. Bạn có thể dán Cookies ở mục Nâng cao.",
            ) from exc
        raise HTTPException(status_code=400, detail=f"Không thể đọc link: {msg}") from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Lỗi xử lý: {exc}") from exc
    finally:
        if cookie_file and cookie_file.exists():
            cookie_file.unlink(missing_ok=True)

    if not info:
        raise HTTPException(status_code=404, detail="Không tìm thấy thông tin video.")

    if "entries" in info and isinstance(info["entries"], list) and info["entries"]:
        info = info["entries"][0]

    return {
        "id": info.get("id") or "",
        "title": info.get("title") or "Video",
        "uploader": info.get("uploader") or info.get("channel") or "Không rõ",
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "extractor": info.get("extractor_key") or info.get("extractor") or "Media",
        "webpageUrl": info.get("webpage_url") or url,
        "formats": pick_formats(info.get("formats") or []),
    }


@app.get("/api/video/download")
def download_video(
    url: str = Query(..., min_length=8),
    preset: str = Query("best_mp4"),
) -> FileResponse:
    url = normalize_video_url(url)

    tmp_dir = Path(tempfile.mkdtemp(prefix="quicksnap_"))
    output_template = str(tmp_dir / "%(title).80B.%(ext)s")

    has_ffmpeg = shutil.which("ffmpeg") is not None

    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "outtmpl": output_template,
        "restrictfilenames": True,
        "socket_timeout": 30,
    }

    if preset == "audio_mp3":
        if not has_ffmpeg:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise HTTPException(
                status_code=500, detail="Server chưa cài ffmpeg để tách MP3."
            )
        ydl_opts["format"] = "bestaudio/best"
        ydl_opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ]
    else:
        height_map = {
            "mp4_1080": 1080,
            "mp4_720": 720,
            "mp4_480": 480,
            "mp4_360": 360,
        }
        max_h = height_map.get(preset)
        if has_ffmpeg:
            if max_h:
                ydl_opts["format"] = (
                    f"bestvideo[height<={max_h}][ext=mp4]+bestaudio[ext=m4a]/"
                    f"best[height<={max_h}][ext=mp4]/best[height<={max_h}]/best"
                )
            else:
                ydl_opts["format"] = (
                    "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best"
                )
            ydl_opts["merge_output_format"] = "mp4"
        else:
            ydl_opts["format"] = (
                f"best[height<={max_h}][ext=mp4]/best[ext=mp4]/best"
                if max_h
                else "best[ext=mp4]/best"
            )

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except yt_dlp.utils.DownloadError as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=f"Tải thất bại: {exc}") from exc
    except Exception as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=f"Lỗi server: {exc}") from exc

    files = [p for p in tmp_dir.iterdir() if p.is_file()]
    if not files:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail="Không tạo được file đầu ra.")

    file_path = max(files, key=lambda p: p.stat().st_size)
    raw_title = (info or {}).get("title") or file_path.stem
    download_name = f"{sanitize_filename(str(raw_title))}{file_path.suffix}"

    return FileResponse(
        path=file_path,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(download_name)}"
        },
        background=BackgroundTask(shutil.rmtree, tmp_dir, True),
    )
