"""verify_videos.py — 存量视频完整性校验 + 清理

ffprobe 快检每个视频（moov/流索引能不能读）；验不过的（残件/0 字节）删掉。
范围：bulk 全目录、streams、Downloads 里 tgview 命名的文件（{cid}_{mid}.* 或 {mid}_*）。
报告落 D:\\dsh-tgview-cache\\verify-report.json，日志 verify-videos.log。
2026-12-26 阿垚指令：不可用的视频可以删除。
"""
import json
import os
import subprocess
import time

CACHE = os.path.abspath(os.environ.get("TGVIEW_CACHE") or r"D:\dsh-tgview-cache")
FFPROBE = (r"C:\Users\Yaojie\AppData\Local\Microsoft\WinGet\Packages"
           r"\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe"
           r"\ffmpeg-9.1-full_build\bin\ffprobe.exe")
DL_DIR = r"C:\Users\Yaojie\Downloads"
VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".flv", ".wmv", ".3gp", ".ogv")
REPORT = os.path.join(CACHE, "verify-report.json")
LOG = os.path.join(CACHE, "verify-videos.log")

_invalid = []
_scanned = 0
_deleted = 0
_bytes_freed = 0


def log(msg):
    line = "%s %s" % (time.strftime("%H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def is_tgview_name(name):
    base = os.path.splitext(name)[0]
    return base.replace(".", "").replace("_", "").isdigit() or "_" in base and base.split("_")[0].isdigit()


def check(path):
    """返回 (ok, reason)"""
    try:
        sz = os.path.getsize(path)
    except OSError:
        return False, "stat-fail"
    if sz == 0:
        return False, "zero-byte"
    if sz < 4096:
        return False, "too-small(%dB)" % sz
    try:
        r = subprocess.run(
            [FFPROBE, "-v", "error", "-show_entries", "stream=codec_type",
             "-of", "json", path],
            capture_output=True, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return False, "probe-timeout"
    except OSError as exc:
        return False, "probe-error(%s)" % type(exc).__name__
    if r.returncode != 0:
        err = (r.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        return False, "probe-fail: " + (err[-1][:120] if err else "rc=%s" % r.returncode)
    try:
        j = json.loads(r.stdout or b"{}")
        if not (j.get("streams") or []):
            return False, "no-streams"
    except Exception:
        return False, "bad-probe-json"
    return True, ""


def scan_dir(root, filter_name=None):
    global _scanned, _deleted, _bytes_freed
    if not os.path.isdir(root):
        return
    for dirpath, _dn, fnames in os.walk(root):
        for fn in fnames:
            if os.path.splitext(fn)[1].lower() not in VIDEO_EXTS:
                continue
            if filter_name and not filter_name(fn):
                continue
            p = os.path.join(dirpath, fn)
            _scanned += 1
            ok, reason = check(p)
            if ok:
                continue
            sz = 0
            try:
                sz = os.path.getsize(p)
            except OSError:
                pass
            _invalid.append({"path": p, "size": sz, "reason": reason})
            try:
                os.remove(p)
                _deleted += 1
                _bytes_freed += sz
                log("[del] %s (%s, %dB)" % (p, reason, sz))
            except OSError as exc:
                log("[del-fail] %s :: %s" % (p, exc))


def main():
    t0 = time.time()
    log("[start] verify videos under %s + streams + Downloads" % CACHE)
    scan_dir(os.path.join(CACHE, "bulk"))
    scan_dir(os.path.join(CACHE, "streams"))
    scan_dir(DL_DIR, filter_name=is_tgview_name)
    rep = {
        "ts": time.time(), "scanned": _scanned, "invalid": len(_invalid),
        "deleted": _deleted, "bytes_freed": _bytes_freed,
        "detail": _invalid,
    }
    tmp = REPORT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rep, f, ensure_ascii=False, indent=1)
    os.replace(tmp, REPORT)
    log("[done] scanned=%s invalid=%s deleted=%s freed=%.1fMB %.0fs" % (
        _scanned, len(_invalid), _deleted, _bytes_freed / 1048576, time.time() - t0))


if __name__ == "__main__":
    main()