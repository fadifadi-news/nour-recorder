#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""مسجّل إذاعة النور — Al-Nour radio recorder.

يسجّل صباح كل يوم من البثّ الحيّ (يبدأ 07:15:00 بتوقيت بيروت) ويقطّع التسجيل
إلى ثلاث نوافذ: 07:15-07:50 (صحافة اليوم)، 09:00-09:12 (النشرة الإخبارية)،
09:12-11:00 (المواكبة السياسية والمداخلات).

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
WINDOWS = [("0715", "0750", "صحافة اليوم"),
           ("0900", "0912", "النشرة الإخبارية"),
           ("0912", "1100", "المواكبة السياسية والمداخلات")]
END = {a: b for a, b, _n in WINDOWS}
NAME = {a: n for a, _b, n in WINDOWS}
# كم دقيقة يجوز أن يتأخّر بدء النافذة ويبقى تسجيلها مفيداً
LATE_MIN = {"0715": 5, "0900": 5, "0912": 25}   # المواكبة طويلة: يُقبل بدء متأخر
DEFAULT_LATE_MIN = 8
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
    for a, b, _n in WINDOWS:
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
    for a, _b, _n in WINDOWS:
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
            out = {"action": "skip", "reason": "all the windows already delivered"}
        elif now < start - dt.timedelta(minutes=45):
            out = {"action": "skip", "reason": "too early to wait (%s)" % now.strftime("%H:%M")}
        else:
            out = {"action": "record", "window": "day", "date": day.isoformat(),
                   "end": WINDOWS[-1][1], "seconds": "",
                   "file": "",
                   "reason": "%d/%d windows delivered; recording until %s"
                   % (len(done), len(WINDOWS), hhmm(WINDOWS[-1][1]))}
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


CHUNK = 60               # ثواني كل ملف مقطع من التسجيل المتواصل


def recorder_cmd(url, seconds, outdir, start_number):
    return ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning", "-y",
            "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_at_eof", "1",
            "-reconnect_delay_max", "10", "-rw_timeout", "20000000",
            "-i", url, "-t", str(int(seconds)), "-vn", "-map", "0:a:0",
            "-c:a", "copy", "-f", "segment", "-segment_time", str(CHUNK),
            "-reset_timestamps", "1", "-segment_start_number", str(start_number),
            os.path.join(outdir, "part_%04d.mka")]


def parts_in(outdir):
    out = []
    for name in sorted(os.listdir(outdir)):
        if name.startswith("part_") and name.endswith(".mka"):
            p = os.path.join(outdir, name)
            if os.path.getsize(p) > 1024:
                out.append(p)
    return out


def start_recorder(seconds, outdir, start_number):
    """Open one continuous connection for the whole morning (no per-window reconnect)."""
    for url in stream_urls():
        log("$", " ".join(recorder_cmd(url, seconds, outdir, start_number)))
        proc = subprocess.Popen(recorder_cmd(url, seconds, outdir, start_number),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(8)
        if proc.poll() is None:
            return proc
        log("  stream did not open")
    return None


def write_silence(outdir, index, seconds):
    dest = os.path.join(outdir, "part_%04d.mka" % index)
    run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
         "-t", "%.2f" % seconds, "-c:a", "libmp3lame", "-b:a", "64k", dest], timeout=600)
    return dest


def assemble_window(outdir, rec_start, day, window, min_covered, proc=None, timeout_s=180):
    """Cut the window out of the continuous recording parts."""
    ws, we = window_bounds(day, window)
    offset = max(0.0, (ws - rec_start).total_seconds())
    duration = (we - rec_start).total_seconds() - offset
    deadline = time.time() + timeout_s
    while True:
        parts = parts_in(outdir)
        done = proc is None or proc.poll() is not None
        # the last part is still being written unless the recorder has stopped
        closed = parts if done else (parts[:-1] if len(parts) > 1 else [])
        covered = len(closed) * CHUNK
        if covered >= min_covered or done or time.time() >= deadline:
            break
        time.sleep(5)
    if not closed:
        return None, "لا توجد مقاطع مسجّلة"
    tmp = tempfile.mkdtemp(prefix="nour-win-")
    lst = os.path.join(tmp, "list.txt")
    with open(lst, "w", encoding="utf-8") as f:
        for p in closed:
            f.write("file '%s'\n" % p)
    out = os.path.join(OUT_DIR, "nour-%s_%s.ogg" % (day.isoformat(), window))
    title = "إذاعة النور %s %s" % (day.isoformat(), hhmm(window))
    p = run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning", "-y",
             "-ss", "%.3f" % offset, "-f", "concat", "-safe", "0",
             "-i", lst, "-t", "%.3f" % duration,
             "-vn", "-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", "32k",
             "-vbr", "on", "-application", "audio", "-map_metadata", "-1",
             "-metadata", "title=%s" % title, out], timeout=2400)
    shutil.rmtree(tmp, ignore_errors=True)
    if not p or p.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) < 4096:
        return None, "فشل الترميز"
    dur = probe_duration(out)
    if dur < MIN_SECONDS:
        return None, "مدة قصيرة: %.0f ث" % dur
    return out, dur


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
    token = (os.environ.get("TELEGRAM_NUR_BOT_TOKEN") or "").strip()
    chat = (os.environ.get("TELEGRAM_NUR_CHAT_ID") or "").strip()
    if not token or not chat:
        log("TELEGRAM_NUR_BOT_TOKEN / TELEGRAM_NUR_CHAT_ID are missing")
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
                   late_min=0, message_id=None, started_at=""):
    entry = load_status(window)
    if entry.get("date") == day.isoformat() and entry.get("state") == "done" and state != "done":
        log("keeping the earlier successful entry for", window)
        return
    data = {
        "date": day.isoformat(),
        "window": window,
        "start": hhmm(window),
        "end": hhmm(END.get(window, "")),
        "state": state,
        "file": os.path.basename(path) if path else "",
        "bytes": os.path.getsize(path) if path and os.path.exists(path) else None,
        "duration": duration,
        "late_min": late_min,
        "started_at": started_at or (load_status(window).get("started_at") or ""),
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


AR_MONTHS = ["كانون الثاني", "شباط", "آذار", "نيسان", "أيار", "حزيران",
             "تموز", "آب", "أيلول", "تشرين الأول", "تشرين الثاني", "كانون الأول"]


def arabic_date(day):
    return "%d %s %d" % (day.day, AR_MONTHS[day.month - 1], day.year)


def caption_for(day, window, duration):
    """سطر واحد فقط: التاريخ واسم المقطع."""
    return "%s — %s" % (arabic_date(day), NAME.get(window, window))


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

    state = done_today(day)
    if state:
        log("already delivered today:", ", ".join(sorted(state)))

    start_at = None
    for a, _b, _n in WINDOWS:
        if a in state:
            continue
        ws, we = window_bounds(day, a)
        if now < we and (now - ws).total_seconds() / 60.0 <= LATE_MIN.get(a, DEFAULT_LATE_MIN):
            start_at = max(now, ws)
            break
    if start_at is None:
        for a, _b, _n in WINDOWS:
            if a in state:
                continue
            ws, _we = window_bounds(day, a)
            if ws > now:
                start_at = ws
                break
    if start_at is None:
        log("nothing left to record")
        return 0
    if start_at > now:
        log("waiting until %s" % start_at.strftime("%H:%M:%S"))
        while now_local() < start_at:
            time.sleep(min(30.0, max(0.5, (start_at - now_local()).total_seconds())))

    rec_start = now_local()
    seg_dir = tempfile.mkdtemp(prefix="nour-live-")
    seconds = (day_end - rec_start).total_seconds()
    log("recording continuously from %s for %.0f s" % (rec_start.strftime("%H:%M:%S"), seconds))
    proc = start_recorder(seconds, seg_dir, 0)
    if not proc:
        log("could not open the stream")
        return 1

    finished = set(state)
    while True:
        now = now_local()
        if proc.poll() is not None and now < day_end - dt.timedelta(seconds=30):
            log("recorder stopped early; restarting")
            parts = parts_in(seg_dir)
            gap = (now - (rec_start + dt.timedelta(seconds=len(parts) * CHUNK))).total_seconds()
            if gap > 5:
                write_silence(seg_dir, len(parts), gap)
                log("  filled %.0f s gap with silence" % gap)
            proc = start_recorder((day_end - now).total_seconds(), seg_dir, len(parts_in(seg_dir)))
            if not proc:
                log("  restart failed")
        for a, _b, _n in WINDOWS:
            if a in finished:
                continue
            _ws, we = window_bounds(day, a)
            if we <= now_local():
                deliver_window(day, a, seg_dir, rec_start, proc)
                finished.add(a)
        now = now_local()
        if now >= day_end and proc.poll() is not None:
            break
        if now >= day_end + dt.timedelta(minutes=3):
            proc.terminate()
            break
        time.sleep(15)

    shutil.rmtree(seg_dir, ignore_errors=True)
    log("finished; delivered %d/%d%s" % (len(finished - set(state)), len(WINDOWS),
        ("; already done earlier " + ", ".join(sorted(state))) if state else ""))
    return 0


def deliver_window(day, window, seg_dir, rec_start, proc=None):
    ws, we = window_bounds(day, window)
    min_covered = max(0.0, (we - rec_start).total_seconds())
    out, info = assemble_window(seg_dir, rec_start, day, window, min_covered, proc)
    if not out:
        log("window %s: %s" % (window, info))
        publish_window(day, window, "missed", "لم يُسجَّل: %s" % info)
        return
    late_min = round(max(0.0, (rec_start - ws).total_seconds() / 60.0), 1)
    mid = send_file(out, caption_for(day, window, info))
    if mid:
        publish_window(day, window, "done", "", out, info, late_min, mid,
                       started_at=ws.strftime("%H:%M"))
    else:
        publish_window(day, window, "failed", "فشل الإرسال إلى تلغرام", out, info, late_min, None)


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
             "-b:a", "32k", "-vbr", "on", "-application", "audio",
             "-map_metadata", "-1", "-metadata", "title=اختبار إذاعة النور", out],
            timeout=1800)
    shutil.rmtree(seg_dir, ignore_errors=True)
    if not p or p.returncode != 0 or not os.path.exists(out):
        log("encoding failed")
        return 1
    duration = probe_duration(out)
    log("recorded %s — %.2f MB — %s s" % (out, os.path.getsize(out) / 1e6, duration))
    mid = send_file(out, "%s — اختبار مسجّل إذاعة النور (%.0f ثانية)" % (arabic_date(now.date()), duration))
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
