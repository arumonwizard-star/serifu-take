#!/usr/bin/env python3
"""セリフテイク（Mac版）の裏方。

- アプリ内の画面（web/）を 127.0.0.1 で配信し、専用ウインドウ（pywebview）で開く
- 素材フォルダの選択（Finder のダイアログ）、素材ファイルの部分読み出し（Range 対応）
- 文字起こし（whisper.cpp の whisper-cli、端末内で処理）
- FCPXML の保存と Final Cut Pro での読み込み
- GitHub から新しい版を取り込む（自動更新）
標準ライブラリだけで動く（専用ウインドウの pywebview は入っていれば使う）。
"""
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent            # ~/Library/Application Support/SerifuTake/app
WEB = HERE / "web"
SUPPORT = Path(os.environ.get("ST_SUPPORT", Path.home() / "Library/Application Support/SerifuTake"))
SUPPORT.mkdir(parents=True, exist_ok=True)
PORT = int(os.environ.get("ST_PORT", "8790"))
REPO_RAW = "https://raw.githubusercontent.com/arumonwizard-star/serifu-take/main/"
os.environ["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + os.environ.get("PATH", "")
MODEL_CANDIDATES = [
    Path.home() / ".local/share/whisper-cpp/ggml-large-v3-turbo-q5_0.bin",
    Path.home() / ".local/share/whisper-cpp/ggml-large-v3-turbo.bin",
    Path.home() / ".local/share/whisper-cpp/ggml-large-v3.bin",
]
MEDIA_EXT = {".mov", ".mp4", ".m4v", ".wav", ".bwf", ".txt", ".md", ".fountain"}
JOBS = {}
LOCK = threading.Lock()
WIN = []  # 専用ウインドウ（あれば、その中でフォルダ選択・保存の画面を出す）


def dialog_folder():
    if WIN:
        import webview
        r = WIN[0].create_file_dialog(webview.FOLDER_DIALOG)
        if not r:
            return None
        return r[0] if isinstance(r, (list, tuple)) else r
    return osascript('tell me to activate\nPOSIX path of (choose folder with prompt "素材フォルダを選択")')


def dialog_save(name, where):
    if WIN:
        import webview
        r = WIN[0].create_file_dialog(webview.SAVE_DIALOG, directory=where, save_filename=name + ".fcpxml")
        if not r:
            return None
        return r[0] if isinstance(r, (list, tuple)) else r
    return osascript('tell me to activate\nPOSIX path of (choose file name with prompt "FCPXMLの保存先" default name "%s.fcpxml" default location (POSIX file "%s"))' % (name, where.replace('"', "")))


# 動作記録：Claude から読める場所（~/Applications/.serifutake.log）にも残す
LOGFILE = Path.home() / "Applications/.serifutake.log"


def log(*a):
    line = time.strftime("%m-%d %H:%M:%S") + " " + " ".join(str(x) for x in a)
    print(line, flush=True)
    try:
        if LOGFILE.exists() and LOGFILE.stat().st_size > 1_000_000:
            LOGFILE.write_text(LOGFILE.read_text(encoding="utf-8", errors="replace")[-200_000:], encoding="utf-8")
        with open(LOGFILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def find_whisper():
    if os.environ.get("ST_WHISPER"):
        return os.environ["ST_WHISPER"]
    for name in ("whisper-cli", "whisper-cpp"):
        p = shutil.which(name)
        if p:
            return p
    return None


def find_model():
    if os.environ.get("ST_MODEL"):
        return os.environ["ST_MODEL"]
    for p in MODEL_CANDIDATES:
        if p.exists():
            return str(p)
    d = Path.home() / ".local/share/whisper-cpp"
    if d.exists():
        bins = sorted(d.glob("ggml-*.bin"), key=lambda x: x.stat().st_size, reverse=True)
        if bins:
            return str(bins[0])
    return None


def python_app():
    """Mac の許可設定（フルディスクアクセス）に追加すべき Python の場所"""
    cands = [Path(sys.base_prefix) / "Resources/Python.app", Path(os.path.realpath(sys.executable))]
    for c in cands:
        if c.exists():
            return str(c)
    return sys.executable


def web_version():
    try:
        return json.loads((WEB / "version.json").read_text())["version"]
    except Exception:
        return "?"


def osascript(script):
    r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    if r.returncode != 0:
        return None
    return r.stdout.strip()


import unicodedata


def real_path(p):
    """濁点などの文字の表し方（NFC/NFD）が違っても、実際にあるフォルダ・ファイルの名前に合わせる。"""
    try:
        if not p:
            return p
        if os.path.exists(p):
            return p
        cur = Path("/")
        for comp in Path(p).parts[1:]:
            nxt = cur / comp
            if not nxt.exists():
                want = unicodedata.normalize("NFC", comp)
                hit = None
                try:
                    for n in os.listdir(cur):
                        if unicodedata.normalize("NFC", n) == want:
                            hit = n
                            break
                except OSError:
                    pass
                if hit is None:
                    return p
                nxt = cur / hit
            cur = nxt
        return str(cur)
    except Exception:
        return p


def list_folder(root):
    root = Path(real_path(str(root)))
    out = []
    top = root.name
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and not d.endswith(".fcpbundle"))
        for fn in sorted(filenames):
            if fn.startswith("."):
                continue
            p = Path(dirpath) / fn
            if p.suffix.lower() not in MEDIA_EXT:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            rel = top + "/" + str(p.relative_to(root)).replace(os.sep, "/")
            out.append({"abs": str(p), "rel": rel, "name": fn, "size": st.st_size, "mtime": int(st.st_mtime * 1000)})
    return out


def list_dirs(p):
    """画面内のフォルダ選択用：フォルダの中身（フォルダと素材の数）"""
    home = Path.home()
    places = [{"name": "ホーム", "path": str(home)}]
    for n in ("Movies", "Desktop", "Documents", "Downloads"):
        if (home / n).is_dir():
            places.append({"name": {"Movies": "ムービー", "Desktop": "デスクトップ", "Documents": "書類", "Downloads": "ダウンロード"}[n], "path": str(home / n)})
    try:
        for v in sorted(Path("/Volumes").iterdir()):
            if v.is_dir() and not v.name.startswith(".") and v.name != "Macintosh HD":
                places.append({"name": v.name, "path": str(v)})
    except Exception:
        pass
    cur = Path(real_path(p)) if p else home
    # 前回の場所が無いときは、あるところまで戻る
    while not cur.exists() and cur.parent != cur:
        cur = cur.parent
    dirs, media = [], 0
    err = None
    try:
        for e in sorted(cur.iterdir(), key=lambda x: x.name.lower()):
            if e.name.startswith("."):
                continue
            try:
                if e.is_dir() and not e.name.endswith((".fcpbundle", ".app", ".photoslibrary")):
                    dirs.append(e.name)
                elif e.suffix.lower() in MEDIA_EXT:
                    media += 1
            except OSError:
                pass
    except Exception as ex:
        err = str(ex)
        log("フォルダ一覧エラー:", repr(p), "->", err)
    if err and "not permitted" in err:
        threading.Thread(target=write_diag, args=(str(cur),), daemon=True).start()
    parent = str(cur.parent) if cur.parent != cur else None
    try:
        names = sorted(e.name for e in cur.iterdir() if not e.name.startswith("."))
        log("一覧:", str(cur), "フォルダ", len(dirs), "素材", media, "中身", names[:30])
    except Exception:
        pass
    return {"path": str(cur), "parent": parent, "dirs": dirs, "media": media, "places": places, "error": err}


def write_diag(path):
    if not (Path.home() / "Applications/.serifutake-debug").exists():
        return
    """読めなかったときの記録（~/Applications/.serifutake-diag.txt）。原因調べ用"""
    try:
        out = ["path: " + path, "python: " + os.path.realpath(sys.executable), "pid %d ppid %d" % (os.getpid(), os.getppid())]
        for cmd in (["ps", "-o", "pid,ppid,comm", "-p", "%d,%d" % (os.getpid(), os.getppid())],
                    ["codesign", "-dv", "--verbose=2", os.environ.get("ST_BUNDLE", "")],
                    ["log", "show", "--last", "2m", "--style", "compact", "--predicate", 'subsystem == "com.apple.TCC"']):
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            out.append("$ " + " ".join(cmd))
            out.append((r.stdout + r.stderr)[-20000:])
        (Path.home() / "Applications/.serifutake-diag.txt").write_text("\n".join(out), encoding="utf-8")
    except Exception as e:
        log("diag", e)


def write_wav16(path, pcm_f32_bytes):
    n = len(pcm_f32_bytes) // 4
    samples = struct.unpack("<%df" % n, pcm_f32_bytes[: n * 4])
    data = bytearray(n * 2)
    for i, v in enumerate(samples):
        v = 32767 if v >= 1 else -32768 if v <= -1 else int(v * 32767)
        struct.pack_into("<h", data, i * 2, v)
    with open(path, "wb") as f:
        f.write(b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVE")
        f.write(b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16))
        f.write(b"data" + struct.pack("<I", len(data)) + data)


def run_whisper(job_id, pcm_bytes):
    job = JOBS[job_id]
    try:
        whisper, model = find_whisper(), find_model()
        if not whisper or not model:
            raise RuntimeError("文字起こしの部品が見つかりません")
        tmp = Path(tempfile.mkdtemp(prefix="serifutake-"))
        wav = tmp / "a.wav"
        write_wav16(wav, pcm_bytes)
        out = tmp / "out"
        cmd = [whisper, "-m", model, "-l", "ja", "-oj", "-of", str(out), "-pp",
               "-t", str(max(2, min(8, (os.cpu_count() or 4)))), "-f", str(wav)]
        log("whisper:", " ".join(cmd))
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        tail = []
        for line in p.stdout:
            tail = (tail + [line.rstrip()])[-20:]
            if "progress" in line:
                try:
                    job["progress"] = int(line.split("=")[-1].strip().rstrip("%")) / 100
                except Exception:
                    pass
        p.wait()
        jf = Path(str(out) + ".json")
        if p.returncode != 0 or not jf.exists():
            raise RuntimeError("文字起こしに失敗：" + " / ".join(tail[-3:]))
        data = json.loads(jf.read_text(encoding="utf-8", errors="replace"))
        segs = []
        for s in data.get("transcription", []):
            text = (s.get("text") or "").strip()
            off = s.get("offsets", {})
            if text:
                segs.append({"start": off.get("from", 0) / 1000.0, "end": off.get("to", 0) / 1000.0, "text": text})
        job.update(done=True, segments=segs, progress=1)
        shutil.rmtree(tmp, ignore_errors=True)
    except Exception as e:
        log("whisper error", traceback.format_exc())
        job.update(done=True, error=str(e))


# ------------------------------------------------------------ 自動更新
def check_update():
    """GitHub の manifest と比べて、変わったファイルだけ取り込む。"""
    try:
        # raw の古い写し（数分）を避けるため、最新の版の番号を取ってからその版のファイルを読む
        base = REPO_RAW
        try:
            req = urllib.request.Request("https://api.github.com/repos/arumonwizard-star/serifu-take/commits/main", headers={"Accept": "application/vnd.github+json", "User-Agent": "serifutake"})
            with urllib.request.urlopen(req, timeout=15) as r:
                sha_c = json.loads(r.read())["sha"]
            base = REPO_RAW.replace("/main/", "/" + sha_c + "/")
        except Exception as e:
            log("update: sha lookup failed:", e)
        with urllib.request.urlopen(base + "mac/manifest.json?t=%d" % time.time(), timeout=20) as r:
            man = json.loads(r.read())
        if man.get("version") == web_version() and all((HERE / k).exists() for k in man["files"]):
            return False
        changed = 0
        for rel, sha in man["files"].items():
            dst = HERE / rel
            if dst.exists() and hashlib.sha1(dst.read_bytes()).hexdigest() == sha:
                continue
            src = rel[4:] if rel.startswith("web/") else "mac/" + rel
            with urllib.request.urlopen(base + urllib.parse.quote(src), timeout=60) as r:
                body = r.read()
            if hashlib.sha1(body).hexdigest() != sha:
                raise RuntimeError("内容が一致しません: " + rel)
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(dst.name + ".new")
            tmp.write_bytes(body)
            os.replace(tmp, dst)
            changed += 1
        log("update: %d files -> %s" % (changed, man.get("version")))
        return changed > 0
    except Exception as e:
        log("update check failed:", e)
        return False


def updater():
    time.sleep(5)
    while True:
        check_update()
        time.sleep(3 * 60)


# ------------------------------------------------------------ HTTP
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def send_json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def do_GET(self):
        try:
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            if u.path == "/api/ping":
                return self.send_json({"ok": True, "version": web_version(), "whisper": bool(find_whisper()), "model": bool(find_model())})
            if u.path == "/api/list":
                p = q.get("p", [""])[0]
                if not p or not Path(p).is_dir():
                    return self.send_json({"files": [], "missing": True})
                return self.send_json({"path": real_path(p), "files": list_folder(p)})
            if u.path == "/api/diag":
                out = {"python": os.path.realpath(sys.executable), "pid": os.getpid(), "ppid": os.getppid(), "bundle": os.environ.get("ST_BUNDLE")}
                try:
                    out["parent"] = subprocess.run(["ps", "-o", "comm=", "-p", str(os.getppid())], capture_output=True, text=True).stdout.strip()
                    out["sign"] = subprocess.run(["codesign", "-dv", out["bundle"] or ""], capture_output=True, text=True).stderr.strip().splitlines()[-3:]
                except Exception as e:
                    out["err"] = str(e)
                return self.send_json(out)
            if u.path == "/api/dirs":
                return self.send_json(list_dirs(q.get("p", [""])[0]))
            if u.path == "/api/job":
                j = JOBS.get(q.get("id", [""])[0])
                if not j:
                    return self.send_json({"error": "no job"}, 404)
                out = {k: v for k, v in j.items() if k != "thread"}
                if j.get("done"):
                    JOBS.pop(q["id"][0], None)
                return self.send_json(out)
            if u.path == "/api/project":
                f = SUPPORT / "project.json"
                b = f.read_bytes() if f.exists() else b"null"
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(b)
                return
            if u.path == "/media":
                return self.send_file(Path(real_path(q.get("p", [""])[0])), media=True)
            # 画面のファイル
            rel = urllib.parse.unquote(u.path).lstrip("/") or "index.html"
            f = (WEB / rel).resolve()
            if not str(f).startswith(str(WEB.resolve())) or not f.is_file():
                self.send_response(404); self.send_header("Content-Length", "0"); self.end_headers(); return
            return self.send_file(f)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            log(traceback.format_exc())
            try:
                self.send_json({"error": "server"}, 500)
            except Exception:
                pass

    def send_file(self, f, media=False):
        if not f.is_file():
            self.send_response(404); self.send_header("Content-Length", "0"); self.end_headers(); return
        size = f.stat().st_size
        ext = f.suffix.lower()
        ctype = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript",
                 ".css": "text/css; charset=utf-8", ".json": "application/json", ".svg": "image/svg+xml", ".png": "image/png",
                 ".wasm": "application/wasm", ".webmanifest": "application/manifest+json", ".mov": "video/quicktime",
                 ".mp4": "video/mp4", ".m4v": "video/x-m4v", ".wav": "audio/wav", ".gz": "application/octet-stream",
                 ".txt": "text/plain; charset=utf-8"}.get(ext, "application/octet-stream")
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        code = 200
        if rng and rng.startswith("bytes="):
            a, _, b = rng[6:].split(",")[0].partition("-")
            if a:
                start = int(a)
                end = int(b) if b else size - 1
            else:
                start = max(0, size - int(b))
            end = min(end, size - 1)
            if start > end:
                self.send_response(416); self.send_header("Content-Range", "bytes */%d" % size); self.send_header("Content-Length", "0"); self.end_headers(); return
            code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store" if not media else "private, max-age=0")
        if code == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(f, "rb") as fh:
            fh.seek(start)
            left = length
            while left > 0:
                chunk = fh.read(min(1 << 20, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def do_HEAD(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/media":
            q = urllib.parse.parse_qs(u.query)
            return self.send_file(Path(real_path(q.get("p", [""])[0])), media=True)
        self.send_response(200); self.send_header("Content-Length", "0"); self.end_headers()

    def do_POST(self):
        try:
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            if u.path == "/api/pick-folder":
                body = self.body()
                jid = uuid.uuid4().hex
                JOBS[jid] = {"done": False}
                def work():
                    try:
                        req = json.loads(body or b"{}")
                        p = req.get("path") or os.environ.get("ST_FAKE_PICK") or dialog_folder()
                        if not p:
                            JOBS[jid].update(done=True, cancel=True); return
                        p = str(p).rstrip("/")
                        log("folder:", p)
                        JOBS[jid].update(done=True, path=real_path(p), files=list_folder(p))
                    except Exception as e:
                        log(traceback.format_exc())
                        JOBS[jid].update(done=True, error=str(e))
                threading.Thread(target=work, daemon=True).start()
                return self.send_json({"id": jid})
            if u.path == "/api/transcribe":
                data = self.body()
                jid = uuid.uuid4().hex
                JOBS[jid] = {"progress": 0, "done": False}
                threading.Thread(target=run_whisper, args=(jid, data), daemon=True).start()
                return self.send_json({"id": jid})
            if u.path == "/api/project":
                data = self.body()
                tmp = SUPPORT / "project.json.new"
                tmp.write_bytes(data)
                os.replace(tmp, SUPPORT / "project.json")
                return self.send_json({"ok": True})
            if u.path == "/api/backup":
                try:
                    src = SUPPORT / "project.json"
                    if src.exists():
                        bd = SUPPORT / "backup"
                        bd.mkdir(exist_ok=True)
                        import shutil
                        shutil.copyfile(src, bd / ("project-" + time.strftime("%Y%m%d-%H%M%S") + ".json"))
                except Exception as e:
                    log("backup: %s" % e)
                return self.send_json({"ok": True})
            if u.path == "/api/save-fcpxml":
                req = json.loads(self.body() or b"{}")
                jid = uuid.uuid4().hex
                JOBS[jid] = {"done": False}
                def work():
                    try:
                        JOBS[jid].update(done=True, **self.save_fcpxml(req))
                    except Exception as e:
                        log(traceback.format_exc())
                        JOBS[jid].update(done=True, error=str(e))
                threading.Thread(target=work, daemon=True).start()
                return self.send_json({"id": jid})
            if u.path == "/api/log":
                try:
                    req = json.loads(self.body() or b"{}")
                    log("[画面]", req.get("msg", "")[:2000])
                except Exception:
                    pass
                return self.send_json({"ok": True})
            if u.path == "/api/open-privacy":
                subprocess.run(["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"])
                return self.send_json({"ok": True, "python": python_app()})
            if u.path == "/api/relaunch":
                app = os.environ.get("ST_BUNDLE") or str(Path.home() / "Applications/セリフテイク.app")
                subprocess.Popen(["/bin/sh", "-c", 'sleep 1; open "%s"' % app])
                threading.Thread(target=lambda: (time.sleep(0.3), os._exit(0)), daemon=True).start()
                return self.send_json({"ok": True})
            if u.path == "/api/reveal":
                req = json.loads(self.body() or b"{}")
                subprocess.run(["open", "-R", req.get("path", "")])
                return self.send_json({"ok": True})
            self.send_json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            log(traceback.format_exc())
            try:
                self.send_json({"error": "server"}, 500)
            except Exception:
                pass

    def save_fcpxml(self, req):
        name = (req.get("name") or "セリフテイク").replace('"', "")
        where = real_path(req.get("dir") or "") or str(Path.home() / "Movies")
        if os.environ.get("ST_FAKE_SAVE"):
            path = os.environ["ST_FAKE_SAVE"]
        else:
            base = Path(where) if Path(where).is_dir() else Path.home() / "Movies"
            safe = "".join(c if c not in '/\\:*?"<>|' else "_" for c in name)
            path = base / (safe + ".fcpxml")
            i = 2
            while path.exists():
                path = base / ("%s_%d.fcpxml" % (safe, i)); i += 1
            path = str(path)
        Path(path).write_text(req.get("xml", ""), encoding="utf-8")
        opened = False
        if req.get("open") and not os.environ.get("ST_FAKE_SAVE"):
            opened = subprocess.run(["open", "-a", "Final Cut Pro", path]).returncode == 0
        return {"path": path, "opened": opened}


def serve():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def set_app_name():
    # メニューバーの表示を「Python」ではなく「セリフテイク」に
    try:
        from Foundation import NSBundle
        info = NSBundle.mainBundle().localizedInfoDictionary() or NSBundle.mainBundle().infoDictionary()
        if info is not None:
            info["CFBundleName"] = "セリフテイク"
            info["CFBundleDisplayName"] = "セリフテイク"
    except Exception:
        pass


def set_dock_icon():
    try:
        from AppKit import NSApplication, NSImage
        icns = HERE / "AppIcon.icns"
        if icns.exists():
            NSApplication.sharedApplication().setApplicationIconImage_(NSImage.alloc().initWithContentsOfFile_(str(icns)))
    except Exception:
        pass


def main():
    log("=== セリフテイク 起動", web_version(), "port", PORT)
    try:
        serve()
    except OSError:
        # 既に動いている（前回の残り）→ 少し待って再挑戦
        time.sleep(2)
        serve()
    if os.environ.get("ST_NO_UPDATE") != "1":
        threading.Thread(target=updater, daemon=True).start()
    url = "http://127.0.0.1:%d/" % PORT
    if os.environ.get("ST_HEADLESS") == "1":
        while True:
            time.sleep(3600)
    try:
        import webview
        set_app_name()
        win = webview.create_window("セリフテイク", url, width=1500, height=950, min_size=(1000, 650), background_color="#121418")
        WIN.append(win)
        try:
            win.events.closed += lambda *a: os._exit(0)
        except Exception:
            pass
        storage = SUPPORT / "webview"
        storage.mkdir(exist_ok=True)
        webview.start(set_dock_icon, private_mode=False, storage_path=str(storage))
    except Exception:
        log("専用ウインドウを使えないため、ブラウザで開きます", traceback.format_exc())
        subprocess.run(["open", url])
        while True:
            time.sleep(3600)
    os._exit(0)


if __name__ == "__main__":
    main()
