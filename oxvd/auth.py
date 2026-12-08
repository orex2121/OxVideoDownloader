"""YouTube (Google) sign-in helper using an isolated browser profile.

Launches a normal, unmodified desktop browser (Edge, Chrome, or Firefox)
with a dedicated portable profile folder inside the application directory so
Google never rejects the sign-in as an automated/insecure browser and the
user's personal browser profile is never touched.

After the user signs in and closes the browser window, cookies are exported
to a standard Netscape cookies.txt file via local CDP (for Chromium browsers,
bypassing Windows DPAPI / App-Bound Encryption issues) or directly via yt-dlp
(for Firefox / fallback).
"""

import asyncio
import hashlib
import json
import os
import shutil
import socket
import subprocess
import time
import urllib.request

from .i18n import T

YT_LOGIN_URL = (
    "https://accounts.google.com/ServiceLogin"
    "?service=youtube&continue=https%3A%2F%2Fwww.youtube.com%2F"
)

_YT_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "google.com",
    "googlevideo.com",
    "ytimg.com",
    "ggpht.com",
)

_AUTH_COOKIE_NAMES = frozenset({
    "SAPISID",
    "__Secure-3PAPISID",
    "__Secure-1PAPISID",
    "LOGIN_INFO",
    "SID",
    "__Secure-3PSID",
    "__Secure-1PSID",
})

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def find_browser():
    """Return (kind, exe_path) for the best available desktop browser.

    Prefers Microsoft Edge on Windows (preinstalled everywhere), then Chrome,
    then Firefox.
    """
    candidates = []
    if os.name == "nt":
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        la = os.environ.get("LOCALAPPDATA", "")
        candidates = [
            ("edge", os.path.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe")),
            ("edge", os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe")),
            ("chrome", os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe")),
            ("chrome", os.path.join(pf86, "Google", "Chrome", "Application", "chrome.exe")),
            ("chrome", os.path.join(la, "Google", "Chrome", "Application", "chrome.exe")),
            ("firefox", os.path.join(pf, "Mozilla Firefox", "firefox.exe")),
            ("firefox", os.path.join(pf86, "Mozilla Firefox", "firefox.exe")),
        ]
    else:
        for kind, names in (
            ("firefox", ("firefox",)),
            ("chrome", ("google-chrome", "chromium", "chromium-browser")),
            ("edge", ("microsoft-edge",)),
        ):
            for name in names:
                p = shutil.which(name)
                if p:
                    candidates.append((kind, p))
    for kind, path in candidates:
        if path and os.path.isfile(path):
            return kind, path
    return None, None


def _domain_relevant(domain):
    d = (domain or "").lstrip(".").lower()
    return any(d == base or d.endswith("." + base) for base in _YT_DOMAINS)


def write_netscape_cookies(cookies, out_file):
    """Write CDP cookie dicts to a Netscape cookies.txt file.

    Returns (total_written, has_auth_cookie).
    """
    lines = ["# Netscape HTTP Cookie File\n"]
    written = 0
    has_auth = False
    for c in cookies:
        domain = c.get("domain") or ""
        name = c.get("name") or ""
        value = c.get("value") or ""
        if not domain or not name or not _domain_relevant(domain):
            continue
        if "\n" in value or "\r" in value or "\t" in value:
            continue
        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        path = c.get("path") or "/"
        secure = "TRUE" if c.get("secure") else "FALSE"
        exp = c.get("expires")
        try:
            expires = int(exp) if exp and float(exp) > 0 else 0
        except (TypeError, ValueError):
            expires = 0
        lines.append(
            f"{domain}\t{include_sub}\t{path}\t{secure}\t{expires}\t{name}\t{value}\n"
        )
        written += 1
        if name in _AUTH_COOKIE_NAMES and (
            "youtube.com" in domain.lower() or "google.com" in domain.lower()
        ):
            has_auth = True
    parent = os.path.dirname(out_file)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = out_file + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.writelines(lines)
    os.replace(tmp, out_file)
    return written, has_auth


def has_yt_auth_cookies(cookies_file):
    """Return True if cookies_file exists and contains YouTube auth cookies."""
    if not cookies_file or not os.path.isfile(cookies_file):
        return False
    try:
        with open(cookies_file, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if not line or line.startswith("#"):
                    continue
                parts = line.rstrip("\r\n").split("\t")
                if len(parts) >= 7:
                    dom = parts[0].lower()
                    name = parts[5]
                    if name in _AUTH_COOKIE_NAMES and (
                        "youtube.com" in dom or "google.com" in dom
                    ):
                        return True
    except OSError:
        return False
    return False


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _kill_tree(pid):
    if not pid:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_NO_WINDOW,
        )
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def _export_via_cdp(browser_exe, profile_dir, out_file):
    """Export cookies from a Chromium profile via headless CDP Storage.getCookies."""
    import websockets

    port = _free_port()
    cmd = [
        browser_exe,
        f"--user-data-dir={profile_dir}",
        "--headless=new",
        f"--remote-debugging-port={port}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
        "about:blank",
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=_NO_WINDOW,
    )
    try:
        ws_url = None
        for _ in range(40):
            if proc.poll() is not None:
                break
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/json/version", timeout=1
                ) as r:
                    info = json.loads(r.read())
                    ws_url = info.get("webSocketDebuggerUrl")
                    if ws_url:
                        break
            except Exception:
                time.sleep(0.25)
        if not ws_url:
            return 0, False

        async def _fetch():
            async with websockets.connect(
                ws_url, max_size=20 * 1024 * 1024, open_timeout=10
            ) as ws:
                await ws.send(json.dumps({"id": 1, "method": "Storage.getCookies"}))
                while True:
                    msg = json.loads(await ws.recv())
                    if msg.get("id") == 1:
                        cookies = msg.get("result", {}).get("cookies", [])
                        break
                try:
                    await ws.send(json.dumps({"id": 2, "method": "Browser.close"}))
                except Exception:
                    pass
                return cookies

        cookies = asyncio.run(_fetch())
        return write_netscape_cookies(cookies, out_file)
    finally:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _kill_tree(proc.pid)


def _export_via_ytdlp(browser_kind, profile_dir, out_file):
    """Fallback cookie exporter using yt-dlp's built-in browser reader."""
    from yt_dlp.cookies import extract_cookies_from_browser

    target = (
        os.path.join(profile_dir, "Default")
        if browser_kind in ("edge", "chrome")
        else profile_dir
    )
    cj = extract_cookies_from_browser(browser_kind, target)
    cookies = []
    for c in cj:
        cookies.append({
            "domain": c.domain,
            "name": c.name,
            "value": c.value,
            "path": c.path or "/",
            "secure": bool(c.secure),
            "expires": c.expires or 0,
        })
    return write_netscape_cookies(cookies, out_file)


def sign_in_youtube(profile_dir, out_file, on_status=None, cancel_event=None):
    """Run an interactive YouTube sign-in flow and save Netscape cookies.

    Returns (ok: bool, message: str).
    """
    kind, exe = find_browser()
    if not exe:
        return False, T("No supported browser (Edge, Chrome, or Firefox) was found.")

    os.makedirs(profile_dir, exist_ok=True)
    if kind in ("edge", "chrome"):
        cmd = [
            exe,
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-mode",
            "--disable-extensions",
            "--disable-sync",
            "--new-window",
            YT_LOGIN_URL,
        ]
    else:
        cmd = [exe, "-no-remote", "-profile", profile_dir, YT_LOGIN_URL]

    if on_status:
        on_status("waiting")

    try:
        proc = subprocess.Popen(cmd)
    except OSError as e:
        return False, str(e)

    # Wait until the user closes the browser window or cancels in the app.
    while proc.poll() is None:
        if cancel_event is not None and cancel_event.is_set():
            _kill_tree(proc.pid)
            return False, T("Canceled")
        time.sleep(0.3)

    if cancel_event is not None and cancel_event.is_set():
        return False, T("Canceled")

    if on_status:
        on_status("exporting")

    # Give background browser helper processes a moment to flush and unlock DB.
    time.sleep(0.8)

    written, has_auth = 0, False
    last_err = None
    if kind in ("edge", "chrome"):
        for attempt in range(3):
            try:
                written, has_auth = _export_via_cdp(exe, profile_dir, out_file)
                if written:
                    break
            except Exception as e:
                last_err = e
            time.sleep(0.8)

    if not written:
        try:
            written, has_auth = _export_via_ytdlp(kind, profile_dir, out_file)
        except Exception as e:
            last_err = e

    if has_auth:
        return True, T("Signed in to YouTube.")
    if written:
        # Remove anonymous-only file so we don't pretend sign-in succeeded.
        try:
            os.remove(out_file)
        except OSError:
            pass
        return False, T(
            "Sign-in was not completed. Please log in to your Google account "
            "on YouTube before closing the browser window."
        )
    detail = f" ({last_err})" if last_err else ""
    return False, T("Could not read browser cookies after closing the window.") + detail


def _find_json_key(obj, key):
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            res = _find_json_key(v, key)
            if res is not None:
                return res
    elif isinstance(obj, list):
        for v in obj:
            res = _find_json_key(v, key)
            if res is not None:
                return res
    return None


def load_cached_account_info(meta_path, avatar_path=None):
    """Load cached YouTube account name/handle and avatar path from disk."""
    info = {"name": "", "handle": "", "avatar_path": None}
    if meta_path and os.path.isfile(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                info["name"] = str(data.get("name") or "")
                info["handle"] = str(data.get("handle") or "")
        except Exception:
            pass
    if avatar_path and os.path.isfile(avatar_path) and os.path.getsize(avatar_path) > 100:
        info["avatar_path"] = avatar_path
    return info


def fetch_yt_account_info(cookies_file, avatar_path=None, meta_path=None):
    """Fetch signed-in YouTube account name and avatar via Innertube API.

    Uses SAPISIDHASH authentication from cookies_file, downloads the account
    avatar image to avatar_path, and caches metadata to meta_path.
    """
    if not cookies_file or not os.path.isfile(cookies_file):
        return None
    try:
        from curl_cffi import requests as cffi
        from yt_dlp.cookies import YoutubeDLCookieJar

        cj = YoutubeDLCookieJar(cookies_file)
        cj.load(ignore_discard=True, ignore_expires=True)
        cookies_dict = {c.name: c.value for c in cj if "youtube.com" in c.domain}
        sapisid = (
            cookies_dict.get("SAPISID")
            or cookies_dict.get("__Secure-3PAPISID")
            or cookies_dict.get("__Secure-1PAPISID")
        )
        if not sapisid:
            return None

        ts = str(int(time.time()))
        origin = "https://www.youtube.com"
        digest = hashlib.sha1(f"{ts} {sapisid} {origin}".encode("utf-8")).hexdigest()
        headers = {
            "Authorization": f"SAPISIDHASH {ts}_{digest}",
            "Origin": origin,
            "Referer": origin + "/",
            "X-Origin": origin,
            "Content-Type": "application/json",
        }
        payload = {
            "context": {
                "client": {
                    "clientName": "WEB",
                    "clientVersion": "2.20261201.00.00",
                    "hl": "en",
                }
            }
        }
        r = cffi.post(
            "https://www.youtube.com/youtubei/v1/account/account_menu",
            headers=headers,
            cookies=cookies_dict,
            json=payload,
            impersonate="chrome",
            timeout=15,
        )
        if r.status_code != 200:
            return None
        hdr = _find_json_key(r.json(), "activeAccountHeaderRenderer")
        if not isinstance(hdr, dict):
            return None

        name = (hdr.get("accountName") or {}).get("simpleText") or ""
        handle = (hdr.get("channelHandle") or {}).get("simpleText") or ""
        thumbs = (hdr.get("accountPhoto") or {}).get("thumbnails") or []
        photo_url = thumbs[-1].get("url") if thumbs else ""

        saved_avatar = None
        if photo_url and avatar_path:
            img_r = cffi.get(photo_url, impersonate="chrome", timeout=15)
            if img_r.status_code == 200 and len(img_r.content) > 100:
                parent = os.path.dirname(avatar_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                tmp = avatar_path + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(img_r.content)
                os.replace(tmp, avatar_path)
                saved_avatar = avatar_path

        if meta_path:
            parent = os.path.dirname(meta_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = meta_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"name": name, "handle": handle, "photo_url": photo_url},
                          f, ensure_ascii=False, indent=2)
            os.replace(tmp, meta_path)

        return {"name": name, "handle": handle, "avatar_path": saved_avatar}
    except Exception:
        return None


def sign_out_youtube(profile_dir, out_file, avatar_path=None, meta_path=None):
    """Remove saved YouTube cookies, cached avatar/meta, and isolated profile."""
    for fpath in (out_file, avatar_path, meta_path):
        if fpath and os.path.isfile(fpath):
            try:
                os.remove(fpath)
            except OSError:
                pass
    if profile_dir and os.path.isdir(profile_dir):
        shutil.rmtree(profile_dir, ignore_errors=True)
