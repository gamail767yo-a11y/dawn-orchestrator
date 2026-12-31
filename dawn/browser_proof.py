"""Original local UI fixture; genuine Playwright capture when available.

Run: python -m dawn.browser_proof --output NEW_DIRECTORY
Verify: python -m dawn.browser_proof --verify OUTPUT_DIRECTORY

No app under test from a third party, no model, no external data or network
requests. The app is served only on loopback, ephemeral port; all browser
requests outside that origin are denied. Browser/ffmpeg installation is not
automatic. Missing supported browser is an explicit unavailable result (3),
not manufactured video. On success record full unedited browser video and
trace, then trim a 15s excerpt of those real pixels. The fixture is always
synthetic; even valid recordings do not attest a real project's acceptance.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import importlib.resources
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit
import zipfile

_APP = Path(__file__).resolve().parents[1] / "examples" / "verification_app"
_FILES = {"/": ("index.html", "text/html; charset=utf-8"),
          "/style.css": ("style.css","text/css; charset=utf-8"),
          "/app.js": ("app.js","text/javascript; charset=utf-8")}
_CHECKS = ("initial_queue","add_item","mark_reviewed","filter_queue","persist_after_reload")
_REQUIRED = {"playwright_trace":"trace.zip","raw_browser_video":"capture.webm",
             "demo_video":"demo-15s.mp4"}
_MAX_ARTIFACT = 96*1024*1024


class BrowserUnavailable(ValueError):
    pass


def _utc():
    return datetime.now(timezone.utc).isoformat()


def _app_hashes():
    return {filename: hashlib.sha256((_APP / filename).read_bytes()).hexdigest()
            for filename,_ in _FILES.values()}


@contextmanager
def fixture_server():
    """Serve only predeclared files, no directory listing/write endpoints."""
    payloads = {url:((_APP/filename).read_bytes(), mime)
                for url,(filename,mime) in _FILES.items()}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):  # No historical traffic or user data.
            pass

        def do_GET(self):
            route = urlsplit(self.path)
            if route.scheme or route.netloc or route.query or route.fragment or route.path not in payloads:
                self.send_error(404)
                return
            data, mime = payloads[route.path]
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                "base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _system_tool(name):
    exe = shutil.which(name,path=os.defpath)
    if not exe:
        raise BrowserUnavailable(f"Local {name} binary unavailable")
    return exe


def _find_browser():
    """Find only official revision-local or system-package executable paths.

    Read Playwright's installed revision metadata; avoid starting its driver
    just to discover the binary is absent. This does not fetch anything.
    """
    candidates=[Path("/usr/lib/chromium/chromium"),Path("/opt/google/chrome/chrome"),
                Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")]
    try:
        package=Path(str(importlib.resources.files("playwright")/"driver"/"package"))
        revisions=json.loads((package/"browsers.json").read_text())["browsers"]
        custom=os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
        cache=(package/".local-browsers" if custom=="0" else
               Path(custom).expanduser().absolute() if custom else
               Path.home()/("Library/Caches/ms-playwright" if sys.platform=="darwin" else ".cache/ms-playwright"))
        for spec in revisions:
            name=spec.get("name")
            rev=str(spec.get("revision"))
            if name not in ("chromium","chromium-headless-shell") or not rev.isdecimal():
                continue
            base=cache/(name.replace("-","_")+"-"+rev)
            for rel in ("chrome-linux64/chrome","chrome-linux/chrome",
                        "chrome-headless-shell-linux64/chrome-headless-shell",
                        "chrome-linux/headless_shell",
                        "chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
                        "chrome-mac-x64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
                        "chrome-headless-shell-mac-arm64/chrome-headless-shell",
                        "chrome-headless-shell-mac-x64/chrome-headless-shell"):
                candidates.append(base/rel)
    except (OSError,ValueError,KeyError,TypeError,ModuleNotFoundError):
        pass
    for path in candidates:
        try:
            if path.is_file() and path.stat().st_size>1024*1024 and os.access(path,os.X_OK):
                return path
        except OSError:
            continue
    raise BrowserUnavailable("Supported Chromium executable missing. Install the official compatible "
                             "Playwright Chromium on this host with: python -m playwright install chromium")


def _digest_file(directory, name):
    if name not in _REQUIRED.values():
        raise ValueError("unknown artifact name")
    path = directory/name
    if path.is_symlink() or not path.is_file():
        raise ValueError("regular local artifact required")
    with path.open("rb") as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= _MAX_ARTIFACT:
            raise ValueError("artifact empty or over size limit")
        h = hashlib.sha256()
        for block in iter(lambda:stream.read(65536),b""):
            h.update(block)
    return h.hexdigest(),st.st_size


def _probe_video(path):
    proc=subprocess.run([_system_tool("ffprobe"),"-v","error","-protocol_whitelist","file",
                         "-show_entries","format=duration:stream=codec_name,codec_type,width,height",
                         "-of","json",str(path)],
                         stdin=subprocess.DEVNULL,capture_output=True,timeout=15,check=True,
                         env={"PATH":os.defpath,"LC_ALL":"C"})
    meta=json.loads(proc.stdout)
    duration=float(meta["format"]["duration"])
    stream=next((s for s in meta["streams"] if s.get("codec_type")=="video"),None)
    if (not math.isfinite(duration) or duration<=0 or not stream or
        stream.get("codec_name") not in ("vp8","vp9","av1","h264") or
        min(stream.get("width",0),stream.get("height",0))<400):
        raise ValueError("video metadata invalid")
    return duration, stream


def _probe_trace(path):
    """A bounded format check, not an authenticity/behavior guarantee."""
    with zipfile.ZipFile(path) as z:
        members=z.infolist()
        if (len(members)>2000 or sum(m.file_size for m in members)>128*1024*1024
                or len(z.namelist())!=len(set(z.namelist()))):
            raise ValueError("trace archive exceeds bounds")
        files=[m for m in members if m.filename.endswith(".trace") and m.file_size<=8*1024*1024]
        events=set()
        actions=set()
        for item in files:
            with z.open(item) as s:
                for line in s:
                    ev=json.loads(line)
                    if isinstance(ev,dict):
                        typ=ev.get("type")
                        if isinstance(typ,str):
                            events.add(typ)
                        if typ=="before":
                            name=ev.get("method") or ev.get("apiName")
                            if isinstance(name,str):
                                actions.add(name)
        if not {"context-options","before","after"}.issubset(events) or not any("click" in n.lower() for n in actions):
            raise ValueError("trace lacks browser action receipts")
    return sorted(actions)


def _proof_artifacts(directory):
    items=[]
    for kind,name in _REQUIRED.items():
        sha,size=_digest_file(directory,name)
        record={"kind":kind,"path":name,"sha256":sha,"bytes":size,
                "source":"local_playwright","fixture":True,"proves_acceptance":False}
        if kind=="playwright_trace":
            record["action_types"]=_probe_trace(directory/name)
        else:
            duration, stream = _probe_video(directory/name)
            record.update(duration_s=duration, codec=stream["codec_name"],
                          width=stream["width"],height=stream["height"])
        items.append(record)
    raw=next(a for a in items if a["kind"]=="raw_browser_video")
    clip=next(a for a in items if a["kind"]=="demo_video")
    if raw["duration_s"]<15 or not 14.5<=clip["duration_s"]<=15.5:
        raise ValueError("15-second clip is not backed by a sufficiently long recording")
    return items


def validate_fixture_manifest(directory):
    """Inspect the explicit fixture/status manifest and original local formats.

    Even a passing result proves only this exercise's reported checks; it
    never becomes real user-project evidence. The directory is assumed to
    be supervisor-owned. It cannot authenticate a malicious same-UID writer.
    """
    original=Path(directory).absolute()
    root=original.resolve(strict=True)
    if root!=original or not root.is_dir():
        raise ValueError("canonical proof directory required")
    manifest_path=root/"status.json"
    if manifest_path.is_symlink() or not manifest_path.is_file() or manifest_path.stat().st_size>256*1024:
        raise ValueError("manifest invalid")
    doc=json.loads(manifest_path.read_text())
    if (not isinstance(doc,dict) or doc.get("schema_version")!=1 or
        doc.get("simulated") is not True or doc.get("acceptance_evidence") is not False or
        doc.get("fixture_sources")!=_app_hashes() or doc.get("status") not in ("passed","failed","unavailable")):
        raise ValueError("fixture status or provenance mismatch")
    checks=doc.get("checks")
    artifacts=doc.get("artifacts")
    if not isinstance(checks,list) or not isinstance(artifacts,list):
        raise ValueError("invalid check/artifact inventory")
    names=[c.get("name") if isinstance(c,dict) else None for c in checks]
    if names!=list(_CHECKS)[:len(names)] or any(c.get("outcome") not in ("passed","failed") for c in checks):
        raise ValueError("invalid or unexpected check result")
    if doc["status"]!="passed":
        if artifacts:
            raise ValueError("nonpassing fixture must not claim verified media")
        if not isinstance(doc.get("reason"),str) or not doc["reason"].strip():
            raise ValueError("nonpassing fixture requires reason")
        if doc["status"]=="unavailable" and checks:
            raise ValueError("unavailable browser cannot claim executed checks")
        return doc
    if names!=list(_CHECKS) or any(c["outcome"]!="passed" for c in checks):
        raise ValueError("passing fixture lacks required browser assertions")
    # Exact readback; a correct checksum alone cannot certify fake text media.
    actual=_proof_artifacts(root)
    if artifacts!=actual or not doc.get("browser_version"):
        raise ValueError("recording provenance, SHA or actual file metadata mismatch")
    return doc


def _check(report,name,fn):
    start=time.monotonic()
    try:
        fn()
    except Exception:
        report["checks"].append({"name":name,"outcome":"failed","duration_s":round(time.monotonic()-start,3)})
        raise
    report["checks"].append({"name":name,"outcome":"passed","duration_s":round(time.monotonic()-start,3)})


def _scenario(page, expect, base, report):
    title="Review evidence card"

    def initial():
        page.goto(base,wait_until="domcontentloaded")
        expect(page.get_by_role("heading",name="A clear start.")).to_be_visible()
        expect(page.locator("#total")).to_have_text("3")
        expect(page.locator("#reviewed")).to_have_text("1")

    def add():
        page.get_by_label("Task name").fill(title)
        page.get_by_role("button",name="Add task", exact=True).click()
        row=page.get_by_test_id("task-4")
        expect(row.get_by_text(title,exact=True)).to_be_visible()
        expect(row.get_by_text("Pending",exact=True)).to_be_visible()
        expect(page.locator("#total")).to_have_text("4")

    def review():
        page.get_by_role("button",name=f"Mark {title} reviewed").click()
        expect(page.get_by_test_id("task-4").get_by_text("Reviewed",exact=True)).to_be_visible()
        expect(page.locator("#reviewed")).to_have_text("2")

    def filters():
        page.get_by_role("button",name="Reviewed only",exact=True).click()
        expect(page.get_by_test_id("task-4")).to_be_visible()
        expect(page.get_by_test_id("task-2")).to_have_count(0)
        page.get_by_role("button",name="All tasks",exact=True).click()
        expect(page.get_by_test_id("task-2")).to_be_visible()

    def reload():
        page.reload(wait_until="domcontentloaded")
        expect(page.locator("#total")).to_have_text("4")
        expect(page.locator("#reviewed")).to_have_text("2")
        expect(page.get_by_test_id("task-4").get_by_text("Reviewed",exact=True)).to_be_visible()

    for name,fn in zip(_CHECKS,(initial,add,review,filters,reload)):
        _check(report,name,fn)
        # A small intentional dwell lets a human see each actual UI state.
        # This does not decide any assertion outcome.
        page.wait_for_timeout(550)


def run_browser_proof(output):
    output=Path(output).absolute()
    if output.parent.resolve(strict=True)!=output.parent:
        raise ValueError("use canonical output path")
    output.mkdir(mode=0o700,exist_ok=False)
    report={"schema_version":1,"status":"unavailable","simulated":True,"acceptance_evidence":False,
            "fixture":"verification_app","fixture_sources":_app_hashes(),
            "started_at":_utc(),"checks":[],"artifacts":[],"clip_scope":None}
    browser_started=False
    try:
        try:
            from playwright.sync_api import sync_playwright, expect
        except ImportError as exc:
            raise BrowserUnavailable("Official Playwright Python package unavailable") from exc
        ffmpeg=_system_tool("ffmpeg")
        _system_tool("ffprobe")
        executable=_find_browser()
        with sync_playwright() as pw:
            with fixture_server() as base:
                try:
                    browser=pw.chromium.launch(executable_path=str(executable),headless=True,
                                               chromium_sandbox=True,timeout=15000)
                except Exception as exc:
                    raise BrowserUnavailable("Supported executable could not launch with Chromium sandbox enabled") from exc
                try:
                    browser_started=True
                    report["browser_version"]=browser.version
                    capdir=output/"original"
                    capdir.mkdir(mode=0o700)
                    context=browser.new_context(viewport={"width":1280,"height":720},
                       record_video_dir=str(capdir), record_video_size={"width":1280,"height":720},
                       accept_downloads=False)
                    target=urlsplit(base)
                    def route_guard(route):
                        target_url=urlsplit(route.request.url)
                        if (target_url.scheme,target_url.netloc)==(target.scheme,target.netloc):
                            route.continue_()
                        else:
                            route.abort()
                    context.route("**/*",route_guard)
                    context.tracing.start(screenshots=True,snapshots=True,sources=True)
                    page=context.new_page()
                    page.set_default_timeout(5000)
                    errors=[]
                    page.on("pageerror",lambda _:errors.append("page JavaScript error"))
                    start=time.monotonic()
                    try:
                        _scenario(page,expect,base,report)
                        if errors:
                            raise ValueError("fixture emitted JavaScript error")
                        # Record real final state long enough to trim 15 seconds.
                        remaining=max(0,16.2-(time.monotonic()-start))
                        page.wait_for_timeout(int(remaining*1000))
                    finally:
                        context.tracing.stop(path=str(output/"trace.zip"))
                        video=page.video
                        context.close()
                    if video is None:
                        raise ValueError("browser did not create a video recording")
                    raw=Path(video.path()).resolve(strict=True)
                    if raw.parent!=capdir or raw.suffix!=".webm":
                        raise ValueError("unexpected raw recording path/type")
                    raw.rename(output/"capture.webm")
                finally:
                    browser.close()
        raw_duration,_=_probe_video(output/"capture.webm")
        if raw_duration<15:
            raise ValueError("capture shorter than 15 seconds; no synthetic padding permitted")
        subprocess.run([ffmpeg,"-v","error","-nostdin","-n","-protocol_whitelist","file",
            "-i",str(output/"capture.webm"),"-t","15","-c:v","libx264","-pix_fmt","yuv420p",
            "-movflags","+faststart","-an",str(output/"demo-15s.mp4")],
            stdin=subprocess.DEVNULL,capture_output=True,timeout=90,check=True,
            env={"PATH":os.defpath,"LC_ALL":"C"})
        report["artifacts"]=_proof_artifacts(output)
        report["clip_scope"]="First 15 seconds of actual browser capture; full trace and raw video retained."
        report["status"]="passed"
    except Exception as exc:
        report["status"]="failed" if browser_started else "unavailable"
        # Do not expose arbitrary browser logs/CLI argv. Fixture paths/status
        # are local; bounded type/reason only.
        reason=str(exc) if isinstance(exc,(BrowserUnavailable,ValueError)) else type(exc).__name__
        report["reason"]=reason[:400] or "Browser verification unavailable"
        report["artifacts"]=[]
        report["clip_scope"]=None
        if not browser_started:
            report["checks"]=[]
    report["ended_at"]=_utc()
    (output/"status.json").write_text(json.dumps(report,ensure_ascii=False,indent=2))
    return validate_fixture_manifest(output)


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    group=p.add_mutually_exclusive_group(required=True)
    group.add_argument("--output",type=Path)
    group.add_argument("--verify",type=Path)
    a=p.parse_args(argv)
    doc=run_browser_proof(a.output) if a.output else validate_fixture_manifest(a.verify)
    print(json.dumps(doc,ensure_ascii=False,indent=2))
    return {"passed":0,"failed":2,"unavailable":3}[doc["status"]]


if __name__=="__main__":
    raise SystemExit(main())
