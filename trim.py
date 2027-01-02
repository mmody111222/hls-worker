"""Video Trimmer CLI & Processor for Telegram Bot.

Cuts/trims any video range from Pixeldrain, direct URLs, or recordings,
uploads directly to Telegram if <= 50MB, and provides a permanent Pixeldrain download link.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional
import urllib.request
import urllib.parse

logger = logging.getLogger("trimmer")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

MEDIA_DIR = Path(os.getenv("MEDIA_DIR", "./recordings_data"))
RECORDINGS_DIR = MEDIA_DIR / "recordings"
RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)


BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def resolve_turbo_cr(url: str) -> Optional[str]:
    """turbo.cr viewer/embed page -> its signed direct file URL.

    The page prints a plain CDN link, but the CDN answers that one with 403; the
    playable URL is signed and comes from the site's own /api/sign endpoint. No
    account or captcha is involved, so the bot can ask for it directly.
    """
    match = re.search(r"turbo\.cr/(?:v|embed|d)/([A-Za-z0-9_-]+)", url)
    if not match:
        return None
    video_id = match.group(1)
    try:
        request = urllib.request.Request(
            f"https://turbo.cr/api/sign?v={video_id}",
            headers={
                "User-Agent": BROWSER_UA,
                "Accept": "application/json",
                "Referer": f"https://turbo.cr/embed/{video_id}",
            },
        )
        with urllib.request.urlopen(request, timeout=25) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
        signed = str(payload.get("url") or "").strip()
        if payload.get("success") and signed.startswith("http"):
            logger.info("turbo.cr link resolved to its signed direct url")
            return signed
        logger.warning(f"turbo.cr did not sign {video_id}: {payload.get('error') or 'no url'}")
    except Exception as e:  # noqa: BLE001 - the caller falls back to the raw url
        logger.warning(f"turbo.cr sign request failed: {e}")
    return None


def normalize_video_url(url: str) -> str:
    """Converts viewing URLs (like Pixeldrain viewer) to direct media stream URLs."""
    clean = url.strip()
    # Pixeldrain: https://pixeldrain.com/u/{id} -> https://pixeldrain.com/api/file/{id}
    pd_match = re.search(r"pixeldrain\.com/u/([a-zA-Z0-9_-]+)", clean)
    if pd_match:
        return f"https://pixeldrain.com/api/file/{pd_match.group(1)}"
    # turbo.cr: https://turbo.cr/v/{id} is a viewer page, not a stream.
    turbo = resolve_turbo_cr(clean)
    if turbo:
        return turbo
    return clean


def parse_timestamp_seconds(ts: str) -> Optional[float]:
    """Parses 'mm:ss', 'hh:mm:ss' or plain seconds into a float number of seconds."""
    s = str(ts).strip().replace(",", ".")
    if not s:
        return None
    parts = s.split(":")
    try:
        if len(parts) == 3:
            return float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return float(parts[0]) * 60 + float(parts[1])
        if len(parts) == 1:
            return float(parts[0])
    except ValueError:
        return None
    return None


def probe_duration(file_path: Path) -> Optional[float]:
    """Reads the real duration of a produced file with ffprobe."""
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(file_path),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if res.returncode == 0 and res.stdout.strip():
            return float(res.stdout.strip())
    except Exception as e:
        logger.warning(f"ffprobe could not read the duration: {e}")
    return None


def upload_to_pixeldrain(file_path: Path, api_key: str = "") -> Optional[str]:
    key = (api_key or os.getenv("PIXELDRAIN_API_KEY", "")).strip()
    if not key:
        logger.info("PIXELDRAIN_API_KEY not configured; skipping Pixeldrain and falling back to Gofile.")
        return None

    base = os.getenv("PIXELDRAIN_API_BASE", "https://pixeldrain.com").rstrip("/")
    b64 = base64.b64encode(f":{key}".encode("utf-8")).decode("ascii")
    user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) savelink-trimmer/1.0"
    url = f"{base}/api/file/{urllib.parse.quote(file_path.name)}"

    try:
        status = 0
        raw_body = ""
        curl_bin = shutil.which("curl")
        if curl_bin:
            curl_cmd = [
                curl_bin,
                "-sS",
                "-X", "PUT",
                "-w", "\n%{http_code}",
                "-H", f"Authorization: Basic {b64}",
                "-H", f"User-Agent: {user_agent}",
                "--upload-file", str(file_path),
                url,
            ]
            res = subprocess.run(curl_cmd, capture_output=True, text=True, timeout=600)
            if res.returncode != 0:
                logger.error(f"Pixeldrain upload failed via curl (exit {res.returncode})")
                return None
            out = res.stdout.rstrip("\r\n")
            if "\n" in out:
                raw_body, code_str = out.rsplit("\n", 1)
                status = int(code_str) if code_str.strip().isdigit() else 0
            else:
                raw_body = out
        else:
            import requests
            with open(file_path, "rb") as f:
                resp = requests.put(
                    url,
                    data=f,
                    headers={"Authorization": f"Basic {b64}", "User-Agent": user_agent},
                    timeout=600,
                )
            status = resp.status_code
            raw_body = resp.text

        data = json.loads(raw_body) if raw_body.strip().startswith("{") else {}
        file_id = data.get("id")
        if 200 <= status < 300 and file_id and data.get("success", True) is not False:
            return f"https://pixeldrain.com/u/{file_id}"
        err_detail = data.get("message") or data.get("value") or f"HTTP {status or 'unknown'}"
        logger.error(f"Pixeldrain upload failed: {err_detail}")
    except Exception as e:
        logger.error(f"Pixeldrain upload failed: {e}")
    return None


def upload_to_gofile(file_path: Path) -> Optional[str]:
    try:
        srv_req = urllib.request.Request("https://api.gofile.io/servers", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(srv_req, timeout=15) as resp:
            srv_data = json.loads(resp.read().decode("utf-8"))
            server = srv_data.get("data", {}).get("servers", [{}])[0].get("name")
            if not server:
                return None

        import requests
        with open(file_path, "rb") as f:
            up_resp = requests.post(
                f"https://{server}.gofile.io/contents/uploadfile",
                files={"file": (file_path.name, f, "video/mp4")},
                timeout=600,
            )
            up_data = up_resp.json()
            if up_data.get("status") == "ok":
                return up_data.get("data", {}).get("downloadPage")
    except Exception as e:
        logger.error(f"Gofile upload failed: {e}")
    return None


def send_telegram_video(bot_token: str, chat_id: int | str, video_path: Path, caption: str) -> bool:
    if not bot_token or not chat_id or not video_path.exists():
        return False
    size = video_path.stat().st_size
    if size > 50 * 1024 * 1024:
        return False
    try:
        import requests
        url = f"https://api.telegram.org/bot{bot_token}/sendVideo"
        with open(video_path, "rb") as f:
            files = {"video": (video_path.name, f, "video/mp4")}
            data = {
                "chat_id": chat_id,
                "caption": caption,
                "parse_mode": "HTML",
                "supports_streaming": "true",
            }
            resp = requests.post(url, data=data, files=files, timeout=300)
            res_data = resp.json()
            if res_data.get("ok"):
                logger.info(f"Trimmed video uploaded directly to Telegram chat {chat_id}")
                return True
    except Exception as e:
        logger.error(f"Failed to send direct Telegram video: {e}")
    return False


def notify_telegram(bot_token: str, chat_id: int | str, text: str, download_url: Optional[str] = None) -> None:
    if not bot_token or not chat_id:
        return
    try:
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
        }
        if download_url:
            payload["reply_markup"] = {
                "inline_keyboard": [
                    [{"text": "🚀 تحميل الفيديو المقصوص", "url": download_url}],
                ]
            }
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            headers={"Content-Type": "application/json"},
            data=json.dumps(payload).encode("utf-8"),
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
    except Exception as e:
        logger.error(f"Failed to send Telegram notification: {e}")


def trim_video(url: str, start: str, end: str, chat_id: int | str, bot_token: str = "") -> bool:
    direct_url = normalize_video_url(url)
    timestamp = int(time.time())
    output_path = RECORDINGS_DIR / f"trimmed_{timestamp}.mp4"

    logger.info(f"Trimming {direct_url} from {start} to {end} -> {output_path}")

    # Expected length of the cut, when both timestamps are readable.
    start_sec = parse_timestamp_seconds(start)
    end_sec = parse_timestamp_seconds(end)
    expected = None
    if start_sec is not None and end_sec is not None and end_sec > start_sec:
        expected = end_sec - start_sec

    # First attempt: Fast stream copy. A copy can only start on a keyframe, so the
    # cut can begin earlier than asked and run longer than asked; the duration is
    # checked below and the clip is re-encoded when the copy missed.
    if expected is not None:
        stop_args = ["-t", f"{expected:.3f}"]
    else:
        stop_args = ["-to", str(end)]

    cmd_fast = [
        "ffmpeg",
        "-y",
        "-ss", str(start),
        "-i", direct_url,
        *stop_args,
        "-c", "copy",
        "-avoid_negative_ts", "make_zero",
        str(output_path),
    ]

    success = False
    try:
        res = subprocess.run(cmd_fast, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=180)
        if res.returncode != 0:
            logger.warning(f"ffmpeg copy failed ({res.returncode}): {(res.stderr or '')[-300:].strip()}")
        if res.returncode == 0 and output_path.exists() and output_path.stat().st_size > 20 * 1024:
            success = True
    except Exception as e:
        logger.warning(f"Fast trim copy failed: {e}")

    if success and expected is not None:
        copy_duration = probe_duration(output_path)
        logger.info(f"Stream copy produced {copy_duration}s, asked for {expected:.2f}s")
        if copy_duration is None or copy_duration > expected + 0.4:
            logger.info("Stream copy started on an earlier keyframe; re-encoding for an exact cut.")
            success = False

    # Second attempt: Transcode when the copy failed, was empty, or cut the wrong length.
    if not success:
        logger.info("Retrying with re-encode...")
        cmd_transcode = [
            "ffmpeg",
            "-y",
            "-ss", str(start),
            "-i", direct_url,
            *stop_args,
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "23",
            "-c:a", "aac",
            str(output_path),
        ]
        try:
            res = subprocess.run(cmd_transcode, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=300)
            if res.returncode != 0:
                logger.warning(f"ffmpeg re-encode failed ({res.returncode}): {(res.stderr or '')[-300:].strip()}")
            if res.returncode == 0 and output_path.exists() and output_path.stat().st_size > 20 * 1024:
                success = True
        except Exception as e:
            logger.error(f"Transcode trim failed: {e}")

    if not success:
        notify_telegram(
            bot_token,
            chat_id,
            f"❌ <b>تعذر قص الفيديو</b>\nتأكد من صحة الرابط والتوقيتات:\nالبداية: <code>{start}</code> | النهاية: <code>{end}</code>",
        )
        return False

    size_bytes = output_path.stat().st_size
    size_mb = size_bytes / (1024 * 1024)
    size_str = f"{size_mb:.1f} MB" if size_mb < 1024 else f"{(size_mb / 1024):.2f} GB"
    final_duration = probe_duration(output_path)
    duration_str = f"{final_duration:.2f} ثانية" if final_duration else ""

    caption = (
        f"✂️ <b>تم قص الفيديو بنجاح!</b>\n\n"
        f"⏱️ <b>المقطع:</b> من <code>{start}</code> إلى <code>{end}</code>\n"
        + (f"🎬 <b>مدة المقطع:</b> {duration_str}\n" if duration_str else "")
        + f"📦 <b>الحجم:</b> {size_str}\n"
    )

    # Direct Telegram upload first: most clips fit, and an upload to a public host
    # is only needed when the file is too big or Telegram refused it.
    uploaded_direct = False
    if size_bytes <= 50 * 1024 * 1024:
        uploaded_direct = send_telegram_video(bot_token, chat_id, output_path, caption)

    if not uploaded_direct:
        logger.info(f"Direct Telegram send failed or the clip is {size_str}; uploading a download link...")
        download_url = upload_to_pixeldrain(output_path) or upload_to_gofile(output_path)
        if download_url:
            caption += f"🔗 <b>الرابط المباشر:</b>\n{download_url}"
        notify_telegram(bot_token, chat_id, caption, download_url)

    logger.info(f"Trim completed: {size_str}, {duration_str or 'duration unknown'}")

    try:
        output_path.unlink()
    except Exception:
        pass

    return True


if __name__ == "__main__":
    if len(sys.argv) < 5:
        print("Usage: python trim.py <url> <start> <end> <chat_id>  (BOT_TOKEN from env)")
        sys.exit(1)

    cli_url = sys.argv[1]
    cli_start = sys.argv[2]
    cli_end = sys.argv[3]
    cli_chat = sys.argv[4]
    arg5 = sys.argv[5] if len(sys.argv) > 5 else ""
    cli_token = os.getenv("BOT_TOKEN", "").strip() or (arg5 if ":" in arg5 else "")

    trim_video(cli_url, cli_start, cli_end, cli_chat, cli_token)
