import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

VK_API_VERSION = "5.199"
MAX_POSTED_IDS = 200
MAX_TG_BYTES = 49 * 1024 * 1024
TARGET_COMPRESS_BYTES = 43 * 1024 * 1024
DEFAULT_VK_TARGET = "https://vk.com/dom_na_lesnoy"

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}


def redact_secrets(text: str, secrets: list[str]) -> str:
    result = text
    for secret in secrets:
        if secret:
            result = result.replace(secret, "[REDACTED]")
    return result


def parse_targets(raw: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"[\s,;]+", raw or "") if p.strip()]
    return parts or [DEFAULT_VK_TARGET]


def extract_vk_identifier(target: str) -> str:
    target = target.strip().rstrip("/")
    if re.fullmatch(r"-?\d+", target):
        return target
    m = re.match(r"^(?:https?://)?(?:(?:m|new)\.)?(?:vk\.com|vkvideo\.ru)/(.+)$", target)
    path = m.group(1) if m else target
    path = path.split("?")[0].split("#")[0].strip("/")
    if path.startswith("video/@"):
        path = path[len("video/@") :]
    elif path.startswith("clips/"):
        path = path[len("clips/") :]
    elif path.startswith("@"):
        path = path[1:]
    if "/" in path:
        path = path.split("/")[0]
    return path.lstrip("@")


def vk_api_call(method: str, vk_token: str, **params: Any) -> dict[str, Any]:
    payload = {**params, "access_token": vk_token, "v": VK_API_VERSION}
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            resp = requests.get(
                f"https://api.vk.com/method/{method}",
                params=payload,
                headers=HTTP_HEADERS,
                timeout=20,
            )
            resp.raise_for_status()
            data = resp.json()
            if "error" in data:
                err = data["error"]
                raise RuntimeError(f"VK API {method} error {err.get('error_code')}: {err.get('error_msg')}")
            return data.get("response", {})
        except Exception as exc:
            last_err = exc
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(redact_secrets(str(last_err), [vk_token]))


def resolve_owner_id(identifier: str, vk_token: str) -> tuple[str, str]:
    if re.fullmatch(r"-\d+", identifier):
        gid = identifier.lstrip("-")
        resp = vk_api_call("groups.getById", vk_token, group_id=gid)
        groups = resp.get("groups") if isinstance(resp, dict) else resp
        name = groups[0]["name"] if groups else f"club{gid}"
        return identifier, name

    m = re.fullmatch(r"(?:club|public)(\d+)", identifier)
    if m:
        gid = m.group(1)
        resp = vk_api_call("groups.getById", vk_token, group_id=gid)
        groups = resp.get("groups") if isinstance(resp, dict) else resp
        name = groups[0]["name"] if groups else identifier
        return f"-{gid}", name

    try:
        resp = vk_api_call("groups.getById", vk_token, group_id=identifier)
        groups = resp.get("groups") if isinstance(resp, dict) else resp
        if groups:
            return f"-{groups[0]['id']}", groups[0].get("name", identifier)
    except Exception:
        pass

    resolved = vk_api_call("utils.resolveScreenName", vk_token, screen_name=identifier)
    if not resolved or "object_id" not in resolved:
        raise RuntimeError(f"Could not resolve VK target: {identifier}")
    obj_type = resolved.get("type")
    obj_id = resolved["object_id"]
    oid = f"-{obj_id}" if obj_type in ("group", "page", "event") else str(obj_id)
    return oid, identifier


def build_video_record(vid: dict[str, Any], source_name: str, post_text: str = "", post_date: int | None = None) -> dict[str, Any] | None:
    owner_id = vid.get("owner_id")
    video_id = vid.get("id")
    if owner_id is None or video_id is None:
        return None
    canonical_id = f"{owner_id}_{video_id}"
    vtype = vid.get("type") or "video"
    is_clip = vtype == "short_video"
    url = f"https://vk.com/clip{canonical_id}" if is_clip else f"https://vkvideo.ru/video{canonical_id}"
    title = (vid.get("title") or "").strip()
    description = (vid.get("description") or "").strip() or post_text.strip()
    date_ts = int(vid.get("date") or post_date or 0)
    duration = int(vid.get("duration") or 0)
    return {
        "id": canonical_id,
        "owner_id": owner_id,
        "video_id": video_id,
        "is_clip": is_clip,
        "title": title,
        "description": description,
        "date": date_ts,
        "duration": duration,
        "url": url,
        "source_name": source_name,
        "access_key": vid.get("access_key"),
    }


def fetch_videos_via_vk_api(targets: list[str], vk_token: str) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for target in targets:
        ident = extract_vk_identifier(target)
        oid, source_name = resolve_owner_id(ident, vk_token)

        # 1. Wall posts (captures VK Clips and wall-shared videos)
        wall = vk_api_call("wall.get", vk_token, owner_id=oid, count=30)
        for post in wall.get("items", []):
            post_text = post.get("text") or ""
            post_date = post.get("date")
            for att in post.get("attachments", []):
                atype = att.get("type")
                if atype in ("video", "clip") and isinstance(att.get(atype), dict):
                    rec = build_video_record(att[atype], source_name, post_text, post_date)
                    if rec and rec["id"] not in by_id:
                        by_id[rec["id"]] = rec

        # 2. Direct channel video library (captures long-form videos not on wall)
        try:
            vids = vk_api_call("video.get", vk_token, owner_id=oid, count=20)
            for item in vids.get("items", []):
                rec = build_video_record(item, source_name)
                if rec and rec["id"] not in by_id:
                    by_id[rec["id"]] = rec
        except Exception as exc:
            print(f"[warn] video.get owner_id={oid} skipped: {exc}", file=sys.stderr)

    items = list(by_id.values())
    items.sort(key=lambda x: (x["date"], x["video_id"]))
    return items


def enrich_video_metadata(item: dict[str, Any], vk_token: str | None) -> None:
    if not vk_token:
        return
    if item["description"] and item["title"] and not item["title"].startswith("Clip by "):
        return
    try:
        vid_ref = item["id"]
        if item.get("access_key"):
            vid_ref = f"{vid_ref}_{item['access_key']}"
        resp = vk_api_call("video.get", vk_token, videos=vid_ref)
        entries = resp.get("items", [])
        if entries:
            v = entries[0]
            if v.get("description") and not item["description"]:
                item["description"] = v["description"].strip()
            if v.get("title") and (not item["title"] or item["title"].startswith("Clip by ")):
                item["title"] = v["title"].strip()
            if v.get("duration") and not item["duration"]:
                item["duration"] = int(v["duration"])
    except Exception:
        pass


def fetch_videos_via_ytdlp(targets: list[str], cookies_path: str | None) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for target in targets:
        cmd = [
            sys.executable,
            "-m",
            "yt_dlp",
            "--flat-playlist",
            "--dump-single-json",
            "--playlist-end",
            "15",
            "--no-write-subs",
        ]
        if cookies_path:
            cmd.extend(["--cookies", cookies_path])
        cmd.append(target)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if proc.returncode != 0 or not proc.stdout.strip():
            print(f"[warn] yt-dlp playlist fetch failed for {target}: {proc.stderr[:300]}", file=sys.stderr)
            continue
        data = json.loads(proc.stdout)
        entries = data.get("entries") or []
        source_name = data.get("title") or "@dom_na_lesnoy"
        for idx, entry in enumerate(entries):
            if not entry:
                continue
            vid_id = str(entry.get("id") or "")
            if not vid_id:
                continue
            url = entry.get("webpage_url") or entry.get("url") or f"https://vkvideo.ru/video{vid_id}"
            by_id[vid_id] = {
                "id": vid_id,
                "owner_id": None,
                "video_id": idx,
                "is_clip": "/clip" in url,
                "title": (entry.get("title") or "").strip(),
                "description": (entry.get("description") or "").strip(),
                "date": int(entry.get("timestamp") or 0),
                "duration": int(entry.get("duration") or 0),
                "url": url,
                "source_name": source_name,
            }
    items = list(by_id.values())
    items.sort(key=lambda x: (x["date"], x["video_id"]))
    return items


def load_posted_ids(path: Path) -> list[str]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        ids = data.get("posted_ids", [])
        return [str(x) for x in ids if x]
    except Exception:
        return []


def save_posted_ids(path: Path, posted_ids: list[str]) -> None:
    trimmed = posted_ids[-MAX_POSTED_IDS:]
    path.write_text(
        json.dumps({"posted_ids": trimmed}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def candidate_urls(item: dict[str, Any]) -> list[str]:
    vid = item["id"]
    ak = f"?access_key={item['access_key']}" if item.get("access_key") else ""
    if item.get("is_clip"):
        urls = [
            f"https://vk.com/clip{vid}{ak}",
            f"https://vkvideo.ru/video{vid}{ak}",
            f"https://vkvideo.ru/clip{vid}{ak}",
            f"https://vk.com/video{vid}{ak}",
        ]
    else:
        urls = [
            f"https://vkvideo.ru/video{vid}{ak}",
            f"https://vk.com/video{vid}{ak}",
        ]
    if item.get("url") and item["url"] not in urls:
        urls.insert(0, item["url"])
    return urls


def run_ytdlp_download(url: str, out_tmpl: str, cookies_path: str | None) -> tuple[bool, str]:
    fmt = (
        "bv*[ext=mp4][filesize<48M]+ba[ext=m4a]/"
        "b[ext=mp4][filesize<48M]/"
        "bv*[height<=720][ext=mp4]+ba[ext=m4a]/"
        "b[ext=mp4][height<=720]/"
        "b[ext=mp4]/b"
    )
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-playlist",
        "--no-write-subs",
        "--no-write-auto-subs",
        "--merge-output-format",
        "mp4",
        "-f",
        fmt,
        "--retries",
        "3",
        "--socket-timeout",
        "20",
        "-o",
        out_tmpl,
    ]
    if cookies_path:
        cmd.extend(["--cookies", cookies_path])
    cmd.append(url)
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
    if proc.returncode == 0:
        return True, ""
    return False, (proc.stderr or proc.stdout or "yt-dlp failed")


def download_video(item: dict[str, Any], work_dir: Path, cookies_path: str | None) -> Path | None:
    out_tmpl = str(work_dir / "video.%(ext)s")
    for url in candidate_urls(item):
        for attempt in range(2):
            for f in work_dir.glob("video.*"):
                f.unlink(missing_ok=True)
            ok, err = run_ytdlp_download(url, out_tmpl, cookies_path)
            if ok:
                files = sorted(work_dir.glob("video.*"), key=lambda p: p.stat().st_size, reverse=True)
                for f in files:
                    if f.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov") and f.stat().st_size > 0:
                        return f
            print(f"[warn] download attempt {attempt + 1} failed for {url}: {err[:220]}", file=sys.stderr)
            if "NoneType" in err and "split" in err:
                break
            time.sleep(1.5)
    return None


def probe_video_info(path: Path) -> tuple[float, int, int]:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height:format=duration",
        "-of",
        "json",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if proc.returncode != 0:
        return 0.0, 0, 0
    try:
        data = json.loads(proc.stdout)
        dur = float((data.get("format") or {}).get("duration") or 0)
        streams = data.get("streams") or []
        w = int(streams[0].get("width") or 0) if streams else 0
        h = int(streams[0].get("height") or 0) if streams else 0
        return dur, w, h
    except Exception:
        return 0.0, 0, 0


def ensure_telegram_size(video_path: Path, duration_hint: int, work_dir: Path) -> Path | None:
    size = video_path.stat().st_size
    if size <= MAX_TG_BYTES and video_path.suffix.lower() == ".mp4":
        return video_path

    dur, _, _ = probe_video_info(video_path)
    duration = dur if dur > 1 else float(max(duration_hint, 10))
    target_bits = TARGET_COMPRESS_BYTES * 8

    for idx, (max_dim, audio_bps, crf_floor) in enumerate([(1280, 96_000, 150_000), (720, 64_000, 100_000)]):
        video_bps = max(crf_floor, int((target_bits / duration) - audio_bps))
        out_path = work_dir / f"compressed_{idx}.mp4"
        vf = f"scale='if(gt(iw,ih),min({max_dim},iw),-2)':'if(gt(iw,ih),-2,min({max_dim},ih))'"
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(video_path),
            "-vf",
            vf,
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-b:v",
            str(video_bps),
            "-maxrate",
            str(int(video_bps * 1.2)),
            "-bufsize",
            str(int(video_bps * 2)),
            "-c:a",
            "aac",
            "-b:a",
            f"{audio_bps // 1000}k",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
        print(f"[info] compressing {video_path.name} ({size / 1024 / 1024:.1f} MB) -> target <45 MB...")
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if proc.returncode == 0 and out_path.exists():
            new_size = out_path.stat().st_size
            print(f"[info] compressed size: {new_size / 1024 / 1024:.1f} MB")
            if new_size <= MAX_TG_BYTES:
                return out_path
    return None


def format_caption(item: dict[str, Any]) -> str:
    title = item.get("title") or "Новое видео"
    desc = item.get("description") or ""
    source = item.get("source_name") or "Дом на Лесной"
    kind = "Клип" if item.get("is_clip") else "Видео"

    lines = [f"<b>{html.escape(source)} — {kind}</b>"]
    if title and not title.startswith("Clip by "):
        lines.append(html.escape(title))
    if desc and desc != title:
        lines.append(html.escape(desc[:500] + ("..." if len(desc) > 500 else "")))

    if item.get("date"):
        dt = datetime.fromtimestamp(item["date"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        lines.append(f"🕒 {dt}")
    lines.append(f"🔗 <a href=\"{html.escape(item['url'], quote=True)}\">Открыть в VK</a>")

    caption = "\n".join(lines)
    return caption[:1020] + "..." if len(caption) > 1024 else caption


def send_telegram_message(bot_token: str, chat_id: str, text: str) -> None:
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": "false",
            },
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram sendMessage failed: {data}")
    except Exception as exc:
        raise RuntimeError(redact_secrets(str(exc), [bot_token])) from None


def send_telegram_video(bot_token: str, chat_id: str, video_path: Path, item: dict[str, Any]) -> None:
    dur, w, h = probe_video_info(video_path)
    caption = format_caption(item)
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "caption": caption,
        "parse_mode": "HTML",
        "supports_streaming": "true",
    }
    if dur > 0:
        payload["duration"] = str(int(round(dur)))
    if w > 0 and h > 0:
        payload["width"] = str(w)
        payload["height"] = str(h)

    try:
        with video_path.open("rb") as fh:
            resp = requests.post(
                f"https://api.telegram.org/bot{bot_token}/sendVideo",
                data=payload,
                files={"video": (video_path.name, fh, "video/mp4")},
                timeout=180,
            )
        resp.raise_for_status()
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram sendVideo failed: {data}")
    except Exception as exc:
        raise RuntimeError(redact_secrets(str(exc), [bot_token])) from None


def deliver_item(bot_token: str, chat_id: str, item: dict[str, Any], vk_token: str | None, cookies_path: str | None) -> None:
    enrich_video_metadata(item, vk_token)
    with tempfile.TemporaryDirectory(prefix="vk_dl_") as tmp:
        work_dir = Path(tmp)
        downloaded = download_video(item, work_dir, cookies_path)
        if downloaded:
            ready = ensure_telegram_size(downloaded, item.get("duration", 0), work_dir)
            if ready:
                try:
                    send_telegram_video(bot_token, chat_id, ready, item)
                    print(f"[ok] sent video {item['id']} ({ready.stat().st_size / 1024 / 1024:.2f} MB)")
                    return
                except Exception as exc:
                    err_msg = redact_secrets(str(exc), [bot_token, vk_token or ""])
                    print(f"[warn] sendVideo failed for {item['id']}, falling back to text link: {err_msg}", file=sys.stderr)

        fallback_text = format_caption(item) + "\n⚠️ <i>Видео слишком большое или недоступно для прямой загрузки — отправлена ссылка.</i>"
        send_telegram_message(bot_token, chat_id, fallback_text)
        print(f"[ok] sent fallback link for {item['id']}")


def main() -> int:
    bot_token = os.environ.get("TG_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TG_CHAT_ID", "").strip()
    vk_token = os.environ.get("VK_TOKEN", "").strip() or None
    vk_cookies = os.environ.get("VK_COOKIES", "").strip() or None
    targets = parse_targets(os.environ.get("VK_TARGETS", DEFAULT_VK_TARGET))
    posted_path = Path(os.environ.get("POSTED_IDS_FILE", Path(__file__).resolve().parent / "posted_ids.json"))

    if not bot_token or not chat_id:
        print("Error: TG_BOT_TOKEN and TG_CHAT_ID environment variables are required.", file=sys.stderr)
        return 1

    cookies_file: Path | None = None
    try:
        if vk_cookies:
            fd, tmp_name = tempfile.mkstemp(prefix="vk_cookies_", suffix=".txt")
            os.close(fd)
            cookies_file = Path(tmp_name)
            cookies_file.write_text(vk_cookies, encoding="utf-8")

        cookies_arg = str(cookies_file) if cookies_file else None
        if vk_token:
            items = fetch_videos_via_vk_api(targets, vk_token)
        else:
            items = fetch_videos_via_ytdlp(targets, cookies_arg)

        if not items:
            print("[info] No videos found from VK targets.")
            return 0

        posted_ids = load_posted_ids(posted_path)
        seen = set(posted_ids)

        if not posted_ids:
            # Bootstrap mode: deliver only the 1 newest video and mark older ones as seen.
            newest = items[-1]
            older_ids = [it["id"] for it in items[:-1]]
            print(f"[info] First run bootstrap: marking {len(older_ids)} older items seen, delivering newest {newest['id']}")
            deliver_item(bot_token, chat_id, newest, vk_token, cookies_arg)
            posted_ids.extend(older_ids)
            posted_ids.append(newest["id"])
            save_posted_ids(posted_path, posted_ids)
            return 0

        unseen = [it for it in items if it["id"] not in seen]
        if not unseen:
            print(f"[info] No new videos (checked {len(items)} items).")
            return 0

        print(f"[info] Found {len(unseen)} new video(s) to deliver.")
        for item in unseen:
            deliver_item(bot_token, chat_id, item, vk_token, cookies_arg)
            posted_ids.append(item["id"])
            save_posted_ids(posted_path, posted_ids)

        return 0
    finally:
        if cookies_file and cookies_file.exists():
            cookies_file.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
