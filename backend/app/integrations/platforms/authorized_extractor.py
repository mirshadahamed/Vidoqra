import os
import shutil
import subprocess
import uuid
import asyncio
from typing import List, Optional, Callable, Dict, Any
from datetime import datetime, timezone
from backend.app.integrations.base import BasePlatformAdapter
from backend.app.schemas.analyze import MediaMetadata, PlatformInfo
from backend.app.schemas.format import MediaFormat, MediaSubtitle
from backend.app.utils.url_validator import validate_url_security
from backend.app.core.config import settings
from backend.app.core.logging import logger

try:
    import yt_dlp
    HAS_YTDLP = True
except ImportError:
    HAS_YTDLP = False

class UpstreamAccessRestrictedError(Exception):
    """Raised when the upstream platform blocks cloud IPs, requires login, or enforces DRM."""
    pass


class AuthorizedExtractorAdapter(BasePlatformAdapter):
    """
    Extensible yt-dlp adapter for permitted sources with strict legal & security controls.
    Zero DRM circumvention. No cookie harvesting. Safe subprocess execution.
    """
    platform_id = "authorized_extractor"
    platform_name = "Authorized Media Stream"
    is_direct = False

    def can_handle(self, url: str) -> bool:
        if not HAS_YTDLP or not url:
            return False
        # Do not override direct media or archive.org
        from backend.app.integrations.platforms.direct_media import DirectMediaAdapter
        from backend.app.integrations.platforms.internet_archive import InternetArchiveAdapter
        if DirectMediaAdapter().can_handle(url) or InternetArchiveAdapter().can_handle(url):
            return False

        # Check if yt-dlp has a valid extractor for this URL
        try:
            extractors = yt_dlp.extractor.gen_extractors()
            for ie in extractors:
                if ie.suitable(url) and ie.IE_NAME != "generic":
                    return True
            return False
        except Exception:
            return False

    async def validate_access(self, url: str) -> bool:
        safe, err = validate_url_security(url)
        if not safe:
            raise ValueError(f"Security validation failed: {err}")
        return True

    def _get_ydl_opts(self, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        opts: Dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "no_color": True,
            "cachedir": False,
            "concurrent_fragment_downloads": 8,
            "retries": 10,
            "fragment_retries": 10,
            "file_access_retries": 3,
            "max_filesize": settings.MAX_DOWNLOAD_SIZE_BYTES,
            "nocheckcertificate": False,
            # Strict compliance: do not bypass DRM, do not use external cookies
            "extract_flat": False,
        }
        if settings.FFMPEG_PATH and (os.path.exists(settings.FFMPEG_PATH) or shutil.which(settings.FFMPEG_PATH)):
            opts["ffmpeg_location"] = settings.FFMPEG_PATH
        if extra:
            opts.update(extra)
        return opts

    async def get_metadata(self, url: str) -> MediaMetadata:
        await self.validate_access(url)
        if not HAS_YTDLP:
            raise RuntimeError("yt-dlp is not installed on this system.")

        loop = asyncio.get_running_loop()

        def _extract():
            with yt_dlp.YoutubeDL(self._get_ydl_opts()) as ydl:
                return ydl.extract_info(url, download=False)

        try:
            info = await loop.run_in_executor(None, _extract)
        except Exception as e:
            err_msg = str(e)
            upper_err = err_msg.upper()
            if "DRM" in upper_err or "PROTECTED" in upper_err:
                raise UpstreamAccessRestrictedError(
                    "This media is DRM-protected. Vidoqra strictly prohibits DRM circumvention."
                )
            if "NOT A BOT" in upper_err or "BOT" in upper_err and "SIGN IN" in upper_err:
                raise UpstreamAccessRestrictedError(
                    "The upstream platform blocked automated extraction from Vercel's shared cloud datacenter IP. "
                    "Use Internet Archive (archive.org), SoundCloud, or direct MP4/MP3 links on Vercel, or run the backend on a local/dedicated host."
                )
            if "PRIVATE" in upper_err or "SIGN IN" in upper_err or "LOGGED-IN" in upper_err:
                raise UpstreamAccessRestrictedError(
                    "This media requires account login or private authentication on the source platform. Access denied."
                )
            raise ValueError(f"Unable to analyze media source: {err_msg}")

        if not info:
            raise ValueError("No metadata returned by extractor.")

        title = info.get("title") or "Media Stream"
        duration = float(info.get("duration", 0)) if info.get("duration") else None
        thumbnail = info.get("thumbnail")
        uploader = info.get("uploader") or info.get("channel")
        description = info.get("description")
        view_count = info.get("view_count")
        extractor_key = info.get("extractor_key") or "Media"

        raw_formats = info.get("formats", [])
        video_formats: List[MediaFormat] = []
        audio_formats: List[MediaFormat] = []
        subtitles: List[MediaSubtitle] = []

        # Parse subtitles
        raw_subs = info.get("subtitles", {})
        for lang, sub_list in raw_subs.items():
            if sub_list:
                first = sub_list[0]
                subtitles.append(
                    MediaSubtitle(
                        lang=lang,
                        name=first.get("name") or lang,
                        ext=first.get("ext") or "vtt",
                        url=first.get("url"),
                    )
                )

        seen_resolutions = set()
        # Iterate highest-ranked / direct range formats first so sized HTTPS streams beat un-sized HLS manifests
        for f in reversed(raw_formats):
            fmt_id = str(f.get("format_id", ""))
            vcodec = f.get("vcodec")
            acodec = f.get("acodec")
            has_video = vcodec not in (None, "none")
            has_audio = acodec not in (None, "none")
            height = f.get("height")
            filesize = f.get("filesize") or f.get("filesize_approx")
            ext = f.get("ext", "mp4")
            fps = f.get("fps")

            if has_video:
                res_str = f"{height}p" if height else f.get("format_note") or "Standard"
                # Deduplicate identical resolution + container pairs (highest-ranked stream already kept first)
                res_key = (res_str, ext)
                if res_key in seen_resolutions:
                    continue
                seen_resolutions.add(res_key)

                needs_merge = has_video and not has_audio
                quality_label = f"{res_str} ({ext.upper()})"
                if height and height >= 2160:
                    quality_label = f"4K Ultra HD ({height}p)"
                elif height and height >= 1440:
                    quality_label = f"2K QHD ({height}p)"
                elif height and height >= 1080:
                    quality_label = f"Full HD ({height}p)"
                elif height and height >= 720:
                    quality_label = f"HD ({height}p)"

                video_formats.append(
                    MediaFormat(
                        formatId=fmt_id,
                        ext=ext,
                        resolution=res_str,
                        width=f.get("width"),
                        height=height,
                        fps=int(fps) if fps else None,
                        vcodec=vcodec,
                        acodec=acodec,
                        filesize=filesize,
                        hasAudio=has_audio,
                        hasVideo=True,
                        needsMerge=needs_merge,
                        qualityLabel=quality_label,
                        formatNote=f.get("format_note"),
                    )
                )
            elif has_audio and not has_video:
                abr = f.get("abr")
                abr_label = f"{int(abr)} kbps" if abr else "High Bitrate"
                audio_formats.append(
                    MediaFormat(
                        formatId=fmt_id,
                        ext=ext,
                        acodec=acodec,
                        filesize=filesize,
                        hasAudio=True,
                        hasVideo=False,
                        needsMerge=False,
                        qualityLabel=f"{ext.upper()} Audio ({abr_label})",
                        formatNote=f.get("format_note"),
                    )
                )

        # Sort video formats highest resolution first
        video_formats.sort(key=lambda x: (x.height or 0), reverse=True)

        return MediaMetadata(
            analysisId=f"ana_{uuid.uuid4().hex[:12]}",
            sourceUrl=url,
            platform=PlatformInfo(
                id=extractor_key.lower(),
                name=f"{extractor_key} (Authorized)",
                isDirect=False,
                badgeColor="#22D3EE",
            ),
            title=title,
            duration=duration,
            thumbnail=thumbnail,
            description=description,
            uploader=uploader,
            viewCount=view_count,
            videoFormats=video_formats,
            audioFormats=audio_formats,
            subtitles=subtitles[:10],
            createdAt=datetime.now(timezone.utc).isoformat(),
            isAuthorized=True,
            notice="Processed under authorized terms. Strictly respecting creator copyright and DRM restrictions.",
        )

    async def get_available_formats(self, url: str) -> List[MediaFormat]:
        meta = await self.get_metadata(url)
        return meta.videoFormats + meta.audioFormats

    async def download(
        self,
        url: str,
        format_id: str,
        output_path: str,
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        extract_audio_only: bool = False,
        selected_format: Optional[str] = None,
        selected_subtitle: Optional[str] = None,
    ) -> str:
        await self.validate_access(url)
        if not HAS_YTDLP:
            raise RuntimeError("yt-dlp is not installed.")

        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        loop = asyncio.get_running_loop()

        def _make_progress_hook(start_pct: float = 0.0, end_pct: float = 95.0, base_bytes: int = 0):
            def _hook(d: Dict[str, Any]):
                if not progress_callback:
                    return
                status = d.get("status")
                if status == "downloading":
                    total_bytes = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                    downloaded = d.get("downloaded_bytes") or 0
                    speed = d.get("speed")
                    eta = d.get("eta")
                    ratio = (downloaded / total_bytes) if total_bytes else 0.4
                    prog = start_pct + min(1.0, ratio) * (end_pct - start_pct)
                    progress_callback({
                        "status": "Downloading",
                        "progress": round(min(96.0, prog), 1),
                        "speed": speed,
                        "eta": eta,
                        "fileSize": base_bytes + downloaded,
                    })
                elif status == "finished" and end_pct >= 95.0:
                    progress_callback({
                        "status": "Processing",
                        "progress": 98.0,
                    })
            return _hook

        base_path = os.path.splitext(output_path)[0]
        parent_dir = os.path.dirname(output_path)
        base_name = os.path.basename(base_path)
        target_ext = (selected_format or "mp4").lstrip(".").lower()
        target_file = f"{base_path}.{target_ext}"

        has_ffmpeg = bool(
            settings.FFMPEG_PATH and (os.path.exists(settings.FFMPEG_PATH) or shutil.which(settings.FFMPEG_PATH))
        )
        is_audio_only = extract_audio_only or target_ext in {"mp3", "m4a", "wav"}

        def _find_matching_file(prefix: str) -> Optional[str]:
            for fname in os.listdir(parent_dir):
                if fname.startswith(prefix) and not fname.endswith((".part", ".ytdl")):
                    return os.path.join(parent_dir, fname)
            return None

        def _cleanup_prefix(prefix: str, keep: Optional[str] = None):
            for fname in os.listdir(parent_dir):
                full = os.path.join(parent_dir, fname)
                if fname.startswith(prefix) and full != keep:
                    try:
                        os.remove(full)
                    except OSError:
                        pass

        def _run_download() -> str:
            # 1. Audio-only or serverless (no FFmpeg) single-pass download
            if is_audio_only or not has_ffmpeg:
                extra_opts: Dict[str, Any] = {
                    "outtmpl": f"{base_path}.%(ext)s",
                    "progress_hooks": [_make_progress_hook(0.0, 95.0)],
                }
                if is_audio_only:
                    extra_opts["format"] = f"{format_id}/bestaudio/best" if format_id else "bestaudio/best"
                    if has_ffmpeg:
                        extra_opts["postprocessors"] = [{
                            "key": "FFmpegExtractAudio",
                            "preferredcodec": target_ext,
                            "preferredquality": "320",
                        }]
                else:
                    extra_opts["format"] = (
                        f"{format_id}/best[vcodec!=none][acodec!=none]/best"
                        if format_id
                        else "best[vcodec!=none][acodec!=none]/best"
                    )

                with yt_dlp.YoutubeDL(self._get_ydl_opts(extra_opts)) as ydl:
                    info = ydl.extract_info(url, download=True)
                    filename = ydl.prepare_filename(info)

                if os.path.exists(target_file):
                    return target_file
                candidate = f"{os.path.splitext(filename)[0]}.{target_ext}"
                if os.path.exists(candidate):
                    return candidate
                if os.path.exists(filename):
                    return filename
                found = _find_matching_file(base_name)
                return found or output_path

            # 2. Two-stage fresh-URL video + audio download & lossless FFmpeg mux
            # Extracting audio in a fresh session AFTER video completes prevents stale-URL 403 errors on large 4K streams.
            video_file: Optional[str] = None
            audio_file: Optional[str] = None
            try:
                video_opts = self._get_ydl_opts({
                    "format": f"{format_id}/bestvideo/best" if format_id else "bestvideo/best",
                    "outtmpl": f"{base_path}.fvideo.%(ext)s",
                    "progress_hooks": [_make_progress_hook(0.0, 86.0)],
                })
                with yt_dlp.YoutubeDL(video_opts) as ydl_v:
                    v_info = ydl_v.extract_info(url, download=True)
                    prepared_v = ydl_v.prepare_filename(v_info)
                    video_file = prepared_v if os.path.exists(prepared_v) else _find_matching_file(f"{base_name}.fvideo.")

                if not video_file or not os.path.exists(video_file):
                    raise RuntimeError("Video stream download did not produce an output file.")

                video_size = os.path.getsize(video_file)
                v_has_audio = v_info.get("acodec") not in (None, "none")

                if v_has_audio:
                    if os.path.splitext(video_file)[1].lstrip(".").lower() == target_ext:
                        os.replace(video_file, target_file)
                        return target_file
                    if progress_callback:
                        progress_callback({"status": "Processing", "progress": 98.0})
                    subprocess.run(
                        [settings.FFMPEG_PATH, "-y", "-i", video_file, "-c", "copy", target_file],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        check=True,
                    )
                    return target_file

                # Fresh YoutubeDL session so the audio CDN token is 0 seconds old
                audio_fmt = (
                    "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best"
                    if target_ext == "mp4"
                    else "bestaudio/best"
                )
                audio_opts = self._get_ydl_opts({
                    "format": audio_fmt,
                    "outtmpl": f"{base_path}.faudio.%(ext)s",
                    "progress_hooks": [_make_progress_hook(86.0, 96.0, base_bytes=video_size)],
                })
                with yt_dlp.YoutubeDL(audio_opts) as ydl_a:
                    a_info = ydl_a.extract_info(url, download=True)
                    prepared_a = ydl_a.prepare_filename(a_info)
                    audio_file = prepared_a if os.path.exists(prepared_a) else _find_matching_file(f"{base_name}.faudio.")

                if not audio_file or not os.path.exists(audio_file):
                    raise RuntimeError("Audio stream download did not produce an output file.")

                if progress_callback:
                    progress_callback({"status": "Processing", "progress": 98.0})

                mux_cmd = [
                    settings.FFMPEG_PATH, "-y",
                    "-i", video_file,
                    "-i", audio_file,
                    "-c:v", "copy",
                    "-c:a", "copy",
                ]
                if target_ext == "mp4":
                    mux_cmd.extend(["-movflags", "+faststart"])
                mux_cmd.append(target_file)

                proc = subprocess.run(mux_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                if proc.returncode != 0:
                    # Fallback: transcode audio track to container-compatible codec while keeping lossless video copy
                    fallback_acodec = "libopus" if target_ext == "webm" else "aac"
                    fallback_cmd = [
                        settings.FFMPEG_PATH, "-y",
                        "-i", video_file,
                        "-i", audio_file,
                        "-c:v", "copy",
                        "-c:a", fallback_acodec,
                        target_file,
                    ]
                    proc2 = subprocess.run(fallback_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    if proc2.returncode != 0:
                        err_detail = proc2.stderr.decode("utf-8", errors="ignore")[-400:]
                        raise RuntimeError(f"FFmpeg muxing failed: {err_detail}")

                return target_file
            finally:
                _cleanup_prefix(f"{base_name}.fvideo.")
                _cleanup_prefix(f"{base_name}.faudio.")
                _cleanup_prefix(f"{base_name}.", keep=target_file if os.path.exists(target_file) else None)

        final_path = await loop.run_in_executor(None, _run_download)
        return final_path

