#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""مسجّل إذاعة النور — Al-Nour radio recorder.

Windows (Beirut time), each recorded as one ogg/opus mono file at 48 kbps:
  06:45-07:35   07:30-08:10   08:55-09:50   09:45-10:35   10:30-11:05

Subcommands
  plan     decide what this run should do (prints GitHub Actions outputs)
  record   capture the stream in 10-minute segments, merge, encode
  send     deliver the file to Fadi's Telegram chat
  publish  write status/<window>.json, push it, upload the release asset,
           delete every release older than today
"""

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Beirut")
WINDOWS = [("0645", "0735"), ("0730", "0810"), ("0855", "0950"),
           ("0945", "1035"), ("1030", "1105")]
MAX_LATE_MIN = 18        # how late a run may start a window and still record
MIN_SECONDS = 90         # shortest recording worth producing
SEGMENT_SECONDS = 600    # 10-minute segments, each with its own reconnect
OUT_DIR = "out"
STATUS_DIR = "status"


def log(*a):
    print(*a, flush=True, file=sys.stderr)


def now_local():
    return dt.datetime.now(TZ)


def hm(s):
    return dt.time(int(s[:2]), int(s[2:]))


def hhmm(s):
    if not s or not s.isdigit() or len(s) != 4:
        return s or ""
    return "%s:%s" % (s[:2], s[2:])


def window_bounds(day, window):
    for a, b in WINDOWS:
        if a == window:
            return (dt.datetime.combine(day, hm(a), TZ),
                    dt.datetime.combine(day, hm(b), TZ))
    raise SystemExit("unknown window %r" % window)


def stream_urls():
    urls = [(os.environ.get(k) or "").strip()
            for k in ("STREAM_URL", "STREAM_FALLBACK")]
    urls = [u for u in urls if u]
    if not urls:
        urls = ["https://l3.itworkscdn.net/itwaudio/9066/stream",
                "http://audiostreaming.itworkscdn.com:9066/"]
    return urls


def run(cmd, timeout=None):
    log("$", " ".join(cmd))
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        log("  timed out")
        return None
    if p.returncode != 0:
        log("  exit %d: %s" % (p.returncode, (p.stderr or "").strip()[:400]))
    return p


# --------------------------------------------------------------------------
# status files
# --------------------------------------------------------------------------
def status_path(window):
    return os.path.join(STATUS_DIR, "%s.json" % window)


def load_status(window):
    try:
        with open(status_path(window), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_status(window, data):
    os.makedirs(STATUS_DIR, exist_ok=True)
    with open(status_path(window), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def meta_path():
    return os.path.join(OUT_DIR, "meta.json")


def load_meta():
    try:
        with open(meta_path(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_meta(meta):
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(meta_path(), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)


# --------------------------------------------------------------------------
# plan
# --------------------------------------------------------------------------
def cmd_plan(args):
    now = now_local()
    test = (os.environ.get("TEST_SECONDS") or "0").strip()
    out = {}
    if test.isdigit() and int(test) > 0:
        out = {"action": "test", "window": "test", "date": now.strftime("%Y-%m-%d"),
               "end": "", "seconds": str(int(test)),
               "file": "nour-test-%s.ogg" % now.strftime("%Y-%m-%d_%H%M"),
               "reason": "manual test run"}
    else:
        day = now.date()
        active = []
        for a, b in WINDOWS:
            s = dt.datetime.combine(day, hm(a), TZ)
            e = dt.datetime.combine(day, hm(b), TZ)
            if s <= now < e:
                active.append((a, b, s, e))
        if not active:
            out = {"action": "skip", "reason": "no window open at %s" % now.strftime("%H:%M")}
        else:
            a, b, s, e = max(active, key=lambda x: x[2])
            late = (now - s).total_seconds() / 60.0
            entry = load_status(a)
            if entry.get("date") == day.isoformat() and entry.get("state") == "done":
                out = {"action": "skip", "reason": "window %s already recorded" % a}
            elif late > MAX_LATE_MIN:
                out = {"action": "skip",
                       "reason": "window %s started %.0f min ago (limit %d)" % (a, late, MAX_LATE_MIN)}
            else:
                out = {"action": "record", "window": a, "date": day.isoformat(),
                       "end": b, "seconds": "",
                       "file": "nour-%s_%s.ogg" % (day.isoformat(), a),
                       "reason": "window %s-%s, started %.0f min late" % (a, b, late)}
    for k in ("action", "window", "date", "end", "seconds", "file", "reason"):
        print("%s=%s" % (k, out.get(k, "")))
    log("plan:", out.get("action"), "-", out.get("reason"))


# --------------------------------------------------------------------------
# record
# --------------------------------------------------------------------------
def ffmpeg_segment(url, seconds, dest):
    return ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning", "-y",
            "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_at_eof", "1",
            "-reconnect_delay_max", "10", "-rw_timeout", "20000000",
            "-i", url, "-t", str(int(seconds)), "-vn", "-map", "0:a:0",
            "-c:a", "copy", dest]


def record_segment(urls, seconds, dest, attempts=2):
    for _ in range(attempts):
        for url in urls:
            p = run(ffmpeg_segment(url, seconds, dest), timeout=seconds + 240)
            if p and p.returncode == 0 and os.path.exists(dest) and os.path.getsize(dest) > 4096:
                return True
        time.sleep(5)
    return False


def probe_duration(path):
    p = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", path], timeout=120)
    try:
        return round(float((p.stdout or "").strip()), 1)
    except Exception:
        return 0.0


def cmd_record(args):
    os.makedirs(OUT_DIR, exist_ok=True)
    now = now_local()
    day = dt.date.fromisoformat(args.date)
    meta = {"date": args.date, "window": args.window, "mode": args.mode,
            "file": args.file, "started_at": now.strftime("%H:%M:%S"), "ok": False}

    if args.mode == "test":
        total = int(args.seconds or 120)
        meta["late_min"] = 0
    else:
        start, end = window_bounds(day, args.window)
        total = int((end - now).total_seconds())
        meta["late_min"] = round(max(0.0, (now - start).total_seconds() / 60.0), 1)

    if total < (20 if args.mode == "test" else MIN_SECONDS):
        meta["reason"] = "started too late: only %d s left in the window" % total
        save_meta(meta)
        log("nothing recorded:", meta["reason"])
        return 0

    log("recording %d s from %s" % (total, " / ".join(stream_urls())))
    seg_dir = tempfile.mkdtemp(prefix="nour-seg-")
    segs, idx, remaining, t0 = [], 0, total, time.time()
    urls = stream_urls()
    while remaining >= 5:
        seg_len = min(SEGMENT_SECONDS, remaining)
        seg = os.path.join(seg_dir, "seg_%03d.mka" % idx)
        log("segment %d: %d s" % (idx + 1, seg_len))
        if record_segment(urls, seg_len, seg):
            segs.append(seg)
            log("  ok %.1f MB" % (os.path.getsize(seg) / 1e6))
        else:
            log("  FAILED")
        remaining -= seg_len
        idx += 1
        if time.time() - t0 > total + 900:
            log("safety stop")
            break

    meta["segments"] = len(segs)
    if not segs:
        meta["reason"] = "no audio captured from the stream"
        save_meta(meta)
        shutil.rmtree(seg_dir, ignore_errors=True)
        log("recording failed:", meta["reason"])
        return 0

    lst = os.path.join(seg_dir, "list.txt")
    with open(lst, "w", encoding="utf-8") as f:
        for s in segs:
            f.write("file '%s'\n" % s)

    outpath = os.path.join(OUT_DIR, args.file)
    title = "إذاعة النور %s %s" % (args.date, hhmm(args.window) if args.window != "test" else "")
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning", "-y"]
    cmd += ["-f", "concat", "-safe", "0", "-i", lst] if len(segs) > 1 else ["-i", segs[0]]
    cmd += ["-vn", "-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", "48k",
            "-vbr", "on", "-application", "audio", "-map_metadata", "-1",
            "-metadata", "title=%s" % title.strip(), outpath]
    p = run(cmd, timeout=1800)
    if not p or p.returncode != 0 or not os.path.exists(outpath) or os.path.getsize(outpath) < 4096:
        meta["reason"] = "encoding failed"
        save_meta(meta)
        shutil.rmtree(seg_dir, ignore_errors=True)
        log("encoding failed")
        return 0

    meta.update({"ok": True, "bytes": os.path.getsize(outpath),
                 "duration": probe_duration(outpath),
                 "finished_at": now_local().strftime("%H:%M:%S")})
    save_meta(meta)
    shutil.rmtree(seg_dir, ignore_errors=True)
    log("recorded %s — %.2f MB — %s s" % (outpath, meta["bytes"] / 1e6, meta["duration"]))
    return 0


# --------------------------------------------------------------------------
# telegram
# --------------------------------------------------------------------------
def tg_upload(token, method, fields, filefield, filepath):
    boundary = "----nour" + uuid.uuid4().hex
    body = bytearray()
    for k, v in fields.items():
        body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                 % (boundary, k, v)).encode("utf-8")
    name = os.path.basename(filepath)
    body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\n"
             "Content-Type: audio/ogg\r\n\r\n" % (boundary, filefield, name)).encode("utf-8")
    with open(filepath, "rb") as f:
        body += f.read()
    body += b"\r\n"
    body += ("--%s--\r\n" % boundary).encode()
    req = urllib.request.Request(
        "https://api.telegram.org/bot%s/%s" % (token, method),
        data=bytes(body),
        headers={"Content-Type": "multipart/form-data; boundary=%s" % boundary})
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.loads(r.read().decode("utf-8"))


def cmd_send(args):
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat:
        raise SystemExit("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are missing")
    meta = load_meta()
    if not meta.get("ok"):
        log("nothing to send:", meta.get("reason"))
        return 0
    path = args.file
    if not os.path.exists(path):
        log("missing file:", path)
        return 1

    size_mb = os.path.getsize(path) / 1e6
    if args.mode == "test":
        caption = "اختبار — مسجّل إذاعة النور (%.0f ثانية). الملف يعمل؟" % (meta.get("duration") or 0)
    else:
        caption = ("إذاعة النور — %s — النافذة %s–%s\n%s · %.1f ميغابايت"
                   % (args.date, hhmm(args.window), args.end and hhmm(args.end) or "",
                      "%d د %02d ث" % divmod(int(meta.get("duration") or 0), 60), size_mb))

    last = None
    for method, field in (("sendAudio", "audio"), ("sendDocument", "document")):
        for attempt in range(3):
            try:
                fields = {"chat_id": chat, "caption": caption, "title": os.path.basename(path)}
                res = tg_upload(token, method, fields, field, path)
                if res.get("ok"):
                    mid = (res.get("result") or {}).get("message_id")
                    log("sent via %s, message_id=%s" % (method, mid))
                    meta["message_id"] = mid
                    meta["sent_at"] = now_local().strftime("%H:%M:%S")
                    save_meta(meta)
                    return 0
                last = res
                log("telegram refused:", json.dumps(res, ensure_ascii=False)[:400])
                break
            except urllib.error.HTTPError as e:
                try:
                    detail = e.read().decode("utf-8", "replace")[:500]
                except Exception:
                    detail = ""
                last = "%s %s" % (e, detail)
                log("send error (%s try %d): %s" % (method, attempt + 1, last))
                if e.code == 400:
                    break
                time.sleep(10)
            except Exception as e:
                last = e
                log("send error (%s try %d): %s" % (method, attempt + 1, e))
                time.sleep(10)
    log("could not send:", last)
    return 1


# --------------------------------------------------------------------------
# publish
# --------------------------------------------------------------------------
def git_commit_push(paths, message):
    run(["git", "config", "user.name", "nour-recorder"])
    run(["git", "config", "user.email", "nour-recorder@users.noreply.github.com"])
    run(["git", "add"] + paths)
    p = run(["git", "commit", "-m", message])
    if p and "nothing to commit" in (p.stdout or ""):
        return True
    branch = os.environ.get("GITHUB_REF_NAME") or "main"
    for _ in range(4):
        run(["git", "pull", "--rebase", "--autostash"])
        p = run(["git", "push", "origin", "HEAD:%s" % branch])
        if p and p.returncode == 0:
            return True
        time.sleep(6)
    log("push failed")
    return False


def publish_release(date, path):
    if not os.path.exists(path):
        log("no file to publish to the release")
        return
    tag = "audio-%s" % date
    v = run(["gh", "release", "view", tag])
    if not v or v.returncode != 0:
        run(["gh", "release", "create", tag,
             "--title", "تسجيلات %s" % date,
             "--notes", "تسجيلات إذاعة النور ليوم %s. تُحذف تلقائياً في اليوم التالي." % date])
    run(["gh", "release", "upload", tag, path, "--clobber"])


def cleanup_releases(date):
    keep = "audio-%s" % date
    p = run(["gh", "release", "list", "--limit", "100", "--json", "tagName"])
    if not p or p.returncode != 0:
        return
    try:
        tags = [r.get("tagName", "") for r in json.loads(p.stdout or "[]")]
    except Exception:
        return
    for t in tags:
        if t.startswith("audio-") and t != keep:
            run(["gh", "release", "delete", t, "--yes", "--cleanup-tag"])
            log("deleted old release", t)


def cmd_publish(args):
    meta = load_meta()
    state = args.state
    note = args.note or ""
    if state == "done" and not meta.get("ok"):
        state = "missed"
        note = meta.get("reason") or note

    entry = load_status(args.window)
    if entry.get("date") == args.date and entry.get("state") == "done" and state != "done":
        log("keeping the earlier successful entry")
        return 0

    data = {
        "date": args.date,
        "window": args.window,
        "start": hhmm(args.window),
        "end": hhmm(args.end) if args.end else "",
        "state": state,
        "file": args.file,
        "bytes": meta.get("bytes"),
        "duration": meta.get("duration"),
        "started_at": meta.get("started_at"),
        "late_min": meta.get("late_min"),
        "message_id": meta.get("message_id"),
        "note": note,
        "updated": now_local().isoformat(timespec="seconds"),
    }
    save_status(args.window, data)
    git_commit_push([status_path(args.window)],
                    "%s %s: %s" % (args.window, args.date, state))

    if meta.get("ok") and os.path.exists(os.path.join(OUT_DIR, args.file)):
        publish_release(args.date, os.path.join(OUT_DIR, args.file))
    cleanup_releases(args.date)
    log("status:", json.dumps(data, ensure_ascii=False))
    return 0


# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("plan")

    r = sub.add_parser("record")
    r.add_argument("--mode", default="record")
    r.add_argument("--date", required=True)
    r.add_argument("--window", required=True)
    r.add_argument("--end", default="")
    r.add_argument("--file", required=True)
    r.add_argument("--seconds", default="")

    s = sub.add_parser("send")
    s.add_argument("--mode", default="record")
    s.add_argument("--date", default="")
    s.add_argument("--window", default="")
    s.add_argument("--end", default="")
    s.add_argument("--file", required=True)

    p = sub.add_parser("publish")
    p.add_argument("--date", required=True)
    p.add_argument("--window", required=True)
    p.add_argument("--end", default="")
    p.add_argument("--file", required=True)
    p.add_argument("--state", required=True)
    p.add_argument("--note", default="")

    args = ap.parse_args()
    return {"plan": cmd_plan, "record": cmd_record,
            "send": cmd_send, "publish": cmd_publish}[args.cmd](args) or 0


if __name__ == "__main__":
    sys.exit(main())
