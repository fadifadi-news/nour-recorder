#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""مسجّل إذاعة النور — Al-Nour radio recorder.

يسجّل صباح كل يوم من البثّ الحيّ ويقطّع التسجيل إلى نوافذ البرنامج الخمس
(بتوقيت بيروت): 06:45-07:35، 07:30-08:10، 08:55-09:50، 09:45-10:35، 10:30-11:05.

لماذا تسجيل متواصل بدل تشغيل لكل نافذة: جدولة غيت هب لا تلتزم بالخمس دقائق
(شوهدت تعمل مرة كل ساعة تقريباً)، فالتشغيل الواحد الذي يبدأ في أول فرصة
ويسجّل حتى 11:05 يضمن أن أي تشغيل، ولو تأخّر، ينتج أكبر قدر من النوافذ.
كل نافذة تُسلَّم لحظة انتهائها، فإذا انقطع التشغيل لا يضيع ما أُرسل.

Subcommands
  plan   decide whether this run should record (prints GitHub Actions outputs)
  run    wait for 06:45 if needed, record to 11:05, split into the five windows,
         send each finished window to Telegram, publish status + release
  test   record N seconds and send them (manual test)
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
MAX_LATE_MIN = 18        # how late a window may start and still be recorded
MIN_SECONDS = 60         # shortest window worth delivering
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


def day_bounds(day):
    return (dt.datetime.combine(day, hm(WINDOWS[0][0]), TZ),
            dt.datetime.combine(day, hm(WINDOWS[-1][1]), TZ))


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


def done_today(day):
    out = set()
    for a, _ in WINDOWS:
        st = load_status(a)
        if st.get("date") == day.isoformat() and st.get("state") == "done":
            out.add(a)
    return out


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
        start, end = day_bounds(day)
        done = done_today(day)
        if now >= end:
            out = {"action": "skip", "reason": "the morning is over (%s)" % now.strftime("%H:%M")}
        elif len(done) == len(WINDOWS):
            out = {"action": "skip", "reason": "all five windows already delivered"}
        elif now < start - dt.timedelta(minutes=45):
            out = {"action": "skip", "reason": "too early to wait (%s)" % now.strftime("%H:%M")}
        else:
            out = {"action": "record", "window": "day", "date": day.isoformat(),
                   "end": WINDOWS[-1][1], "seconds": "",
                   "file": "",
                   "reason": "%d/5 windows delivered; recording until %s" % (len(done), hhmm(WINDOWS[-1][1]))}
    for k in ("action", "window", "date", "end", "seconds", "file", "reason"):
        print("%s=%s" % (k, out.get(k, "")))
    log("plan:", out.get("action"), "-", out.get("reason"))


# --------------------------------------------------------------------------
# recording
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


def window_ffmpeg(url, seconds, dest):
    return ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning", "-y",
            "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_at_eof", "1",
            "-reconnect_delay_max", "10", "-rw_timeout", "20000000",
            "-i", url, "-t", str(int(seconds)), "-vn", "-map", "0:a:0",
            "-c:a", "copy", dest]


def launch_window(seconds, dest):
    """Start a recording process for one window; the first stream URL that opens wins."""
    for url in stream_urls():
        log("$", " ".join(window_ffmpeg(url, seconds, dest)))
        proc = subprocess.Popen(window_ffmpeg(url, seconds, dest),
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                text=True)
        time.sleep(6)
        if proc.poll() is None:
            return proc
        log("  stream did not open:", (proc.stderr.read() or "")[:200])
    return None


def encode_window(src, dest, title):
    p = run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning", "-y",
             "-i", src, "-vn", "-ac", "1", "-ar", "48000", "-c:a", "libopus",
             "-b:a", "48k", "-vbr", "on", "-application", "audio",
             "-map_metadata", "-1", "-metadata", "title=%s" % title, dest], timeout=2400)
    if not p or p.returncode != 0 or not os.path.exists(dest) or os.path.getsize(dest) < 4096:
        return None
    return probe_duration(dest)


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
    with urllib.request.urlopen(req, timeout=900) as r:
        return json.loads(r.read().decode("utf-8"))


def send_file(path, caption):
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat:
        log("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are missing")
        return None
    if not os.path.exists(path):
        log("missing file:", path)
        return None
    for method, field in (("sendAudio", "audio"), ("sendDocument", "document")):
        for attempt in range(3):
            try:
                res = tg_upload(token, method,
                                {"chat_id": chat, "caption": caption,
                                 "title": os.path.basename(path)}, field, path)
                if res.get("ok"):
                    mid = (res.get("result") or {}).get("message_id")
                    log("sent via %s, message_id=%s" % (method, mid))
                    return mid
                log("telegram refused:", json.dumps(res, ensure_ascii=False)[:400])
                break
            except urllib.error.HTTPError as e:
                try:
                    detail = e.read().decode("utf-8", "replace")[:500]
                except Exception:
                    detail = ""
                log("send error (%s try %d): %s %s" % (method, attempt + 1, e, detail))
                if e.code == 400:
                    break
                time.sleep(10)
            except Exception as e:
                log("send error (%s try %d): %s" % (method, attempt + 1, e))
                time.sleep(10)
    return None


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


def publish_window(day, window, state, note, path=None, duration=None,
                   late_min=0, message_id=None):
    entry = load_status(window)
    if entry.get("date") == day.isoformat() and entry.get("state") == "done" and state != "done":
        log("keeping the earlier successful entry for", window)
        return
    data = {
        "date": day.isoformat(),
        "window": window,
        "start": hhmm(window),
        "end": hhmm(dict(WINDOWS).get(window, "")),
        "state": state,
        "file": os.path.basename(path) if path else "",
        "bytes": os.path.getsize(path) if path and os.path.exists(path) else None,
        "duration": duration,
        "late_min": late_min,
        "message_id": message_id,
        "note": note,
        "updated": now_local().isoformat(timespec="seconds"),
    }
    save_status(window, data)
    git_commit_push([status_path(window)], "%s %s: %s" % (window, day.isoformat(), state))
    if path and os.path.exists(path):
        publish_release(day.isoformat(), path)
    cleanup_releases(day.isoformat())
    log("status:", json.dumps(data, ensure_ascii=False))


def caption_for(day, window, duration):
    end = dict(WINDOWS).get(window, "")
    return ("إذاعة النور — %s — النافذة %s–%s\n%d د %02d ث"
            % (day.isoformat(), hhmm(window), hhmm(end),
               *divmod(int(duration or 0), 60)))


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------
def cmd_run(args):
    os.makedirs(OUT_DIR, exist_ok=True)
    day = dt.date.fromisoformat(args.date)
    day_start, day_end = day_bounds(day)
    now = now_local()
    if now >= day_end:
        log("the morning is over; nothing to record")
        return 0
    if now < day_start:
        wait = min((day_start - now).total_seconds(), 3600)
        log("waiting %.0f s for the first window" % wait)
        time.sleep(wait)
        now = now_local()
        if now < day_start:
            log("still before %s; leaving this run to the next one" % hhmm(WINDOWS[0][0]))
            return 0

    state = done_today(day)
    if state:
        log("already delivered today:", ", ".join(sorted(state)))
    running = {}      # window -> (proc, path, started_at)
    finished = set(state)

    while True:
        now = now_local()
        for a, _ in WINDOWS:
            if a in running or a in finished:
                continue
            ws, we = window_bounds(day, a)
            late = (now - ws).total_seconds() / 60.0
            if ws <= now < we and late <= MAX_LATE_MIN:
                secs = (we - now).total_seconds()
                if secs < MIN_SECONDS:
                    continue
                path = os.path.join(OUT_DIR, "raw_%s.mka" % a)
                proc = launch_window(secs, path)
                if proc:
                    running[a] = (proc, path, now)
                    log("window %s: recording %.0f s (%.0f min late)" % (a, secs, late))
        for a in list(running):
            proc, path, started = running[a]
            _, we = window_bounds(day, a)
            if now_local() < we:
                continue
            try:
                proc.wait(timeout=180)
            except subprocess.TimeoutExpired:
                proc.terminate()
                log("window %s: recording did not stop in time" % a)
            del running[a]
            deliver_window(day, a, path, started)
            finished.add(a)

        now = now_local()
        if now >= day_end and not running:
            break
        time.sleep(10)

    for a, _ in WINDOWS:
        if a not in finished:
            publish_window(day, a, "missed", "لم يبدأ التسجيل في وقته")
            finished.add(a)
    log("finished; delivered %d/%d%s" % (len(finished - set(state)), len(WINDOWS),
        ("; already done earlier " + ", ".join(sorted(state))) if state else ""))
    return 0


def deliver_window(day, window, raw_path, started):
    ws, we = window_bounds(day, window)
    if not os.path.exists(raw_path) or os.path.getsize(raw_path) < 4096:
        publish_window(day, window, "missed", "لا يوجد صوت مسجَّل")
        return
    out = os.path.join(OUT_DIR, "nour-%s_%s.ogg" % (day.isoformat(), window))
    title = "إذاعة النور %s %s" % (day.isoformat(), hhmm(window))
    duration = encode_window(raw_path, out, title)
    if not duration or duration < MIN_SECONDS:
        publish_window(day, window, "missed", "التسجيل أقصر من دقيقة")
        return
    late_min = round(max(0.0, (started - ws).total_seconds() / 60.0), 1)
    mid = send_file(out, caption_for(day, window, duration))
    if mid:
        publish_window(day, window, "done", "", out, duration, late_min, mid)
    else:
        publish_window(day, window, "failed", "فشل الإرسال إلى تلغرام",
                       out, duration, late_min, None)


def cmd_test(args):
    os.makedirs(OUT_DIR, exist_ok=True)
    now = now_local()
    total = int(args.seconds or 120)
    seg_dir = tempfile.mkdtemp(prefix="nour-seg-")
    seg = os.path.join(seg_dir, "seg_000.mka")
    if not record_segment(stream_urls(), total, seg):
        log("no audio captured")
        return 1
    out = os.path.join(OUT_DIR, "nour-test-%s.ogg" % now.strftime("%Y-%m-%d_%H%M"))
    p = run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning", "-y",
             "-i", seg, "-vn", "-ac", "1", "-ar", "48000", "-c:a", "libopus",
             "-b:a", "48k", "-vbr", "on", "-application", "audio",
             "-map_metadata", "-1", "-metadata", "title=اختبار إذاعة النور", out],
            timeout=1800)
    shutil.rmtree(seg_dir, ignore_errors=True)
    if not p or p.returncode != 0 or not os.path.exists(out):
        log("encoding failed")
        return 1
    duration = probe_duration(out)
    log("recorded %s — %.2f MB — %s s" % (out, os.path.getsize(out) / 1e6, duration))
    mid = send_file(out, "اختبار — مسجّل إذاعة النور (%.0f ثانية). الملف يعمل؟" % duration)
    if mid:
        publish_window(now.date(), "test", "done", "", out, duration, 0, mid)
        return 0
    log("could not send the test file")
    return 1


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("plan")
    r = sub.add_parser("run")
    r.add_argument("--date", required=True)
    t = sub.add_parser("test")
    t.add_argument("--seconds", default="120")
    args = ap.parse_args()
    return {"plan": cmd_plan, "run": cmd_run, "test": cmd_test}[args.cmd](args) or 0


if __name__ == "__main__":
    sys.exit(main())
