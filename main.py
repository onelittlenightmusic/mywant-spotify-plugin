#!/usr/bin/env python3
"""
Spotify now-playing monitor + playback controller.

Called by monitor_mrs_agent on each polling tick. Receives a JSON argument:
  {"action":"","oauth_code":"","rate_limit_until":"","last_state_poll_at":"",
   "want_name":""}

"want_name" is the engine-provided %{want_name} — the want the token is asked
for (the engine's sign-in comes back to it by name). "oauth_code" is only seen
to know a sign-in just came back: the engine takes the code in itself.

The token comes from the engine: the server signs in to Spotify once, keeps
the refresh token and the app's secret, and lends this script a short-lived
access token (POST /api/v1/wants/<want>/oauth/spotify/token, for the scopes
this type declares in its label spotify-scopes). None to lend: the engine
answers with the sign-in page, given to the card as oauth_url. Neither the
secret nor a refresh token is ever here.
"""

import base64
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# Where this plugin may keep files: plugin-data/<plugin>, given by the runner
# that shuts it in (mywant runner), and the old secrets directory when it is
# run without one — which a sandboxed run can no longer see.
DATA_DIR = os.environ.get("MYWANT_PLUGIN_DATA") or os.path.expanduser("~/.mywant/secrets")
# Our own record of when we last polled Spotify, keyed by want name. The engine
# is supposed to round-trip last_state_poll_at through want state, but that has
# been unreliable — when it comes back as "0" the 5s throttle never engages and
# the script polls on every agent tick, which gets the app 429'd. This file is
# the throttle's source of truth; the arg value is only a fallback.
# Beside the timestamp it now keeps two more facts per want, for the same
# reason: whether playback was going (which decides how soon we may ask again)
# and when a rate limit lifts. Both used to live only in want state, and a
# round-trip that came back empty turned the backoff off entirely — which is
# how a limited app went on being asked every five seconds until Spotify
# answered with hours of Retry-After.
POLL_STATE_FILE = os.path.join(DATA_DIR, "spotify_poll_state.json")

try:
    import certifi
    _SSL_CTX = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    _SSL_CTX = None


def progress(pct: int, msg: str = "") -> None:
    print(json.dumps({"_progress": pct, "_message": msg}, ensure_ascii=False), flush=True)


def load_poll_state(want_name: str) -> dict:
    """What we last knew about polling this want: when, whether it was playing,
    and when a rate limit lifts. Older files kept only the timestamp."""
    try:
        with open(POLL_STATE_FILE) as f:
            d = json.load(f)
        entry = d.get(want_name or "_", 0)
    except (FileNotFoundError, json.JSONDecodeError, ValueError, TypeError, AttributeError):
        return {"at": 0.0, "playing": False, "rate_limit_until": ""}
    if isinstance(entry, dict):
        try:
            at = float(entry.get("at", 0))
        except (TypeError, ValueError):
            at = 0.0
        return {
            "at": at,
            "playing": bool(entry.get("playing", False)),
            "rate_limit_until": str(entry.get("rate_limit_until", "") or ""),
        }
    try:
        return {"at": float(entry), "playing": False, "rate_limit_until": ""}
    except (TypeError, ValueError):
        return {"at": 0.0, "playing": False, "rate_limit_until": ""}


def save_poll_state(want_name: str, **fields) -> None:
    """Merge facts about this want's polling into POLL_STATE_FILE. Best-effort."""
    try:
        os.makedirs(os.path.dirname(POLL_STATE_FILE), exist_ok=True)
        try:
            with open(POLL_STATE_FILE) as f:
                d = json.load(f)
            if not isinstance(d, dict):
                d = {}
        except (FileNotFoundError, json.JSONDecodeError):
            d = {}
        key = want_name or "_"
        entry = d.get(key)
        if not isinstance(entry, dict):
            try:
                entry = {"at": float(entry)}
            except (TypeError, ValueError):
                entry = {}
        entry.update(fields)
        d[key] = entry
        with open(POLL_STATE_FILE, "w") as f:
            json.dump(d, f)
    except OSError:
        pass


# What the card does with Spotify: read what is playing, and play it.
SCOPES = "user-read-playback-state user-modify-playback-state user-read-currently-playing"


class SignInNeeded(Exception):
    """The engine holds no Spotify token that works: the person signs in."""

    def __init__(self, url: str, reason: str):
        super().__init__(reason or "sign-in needed")
        self.url, self.reason = url, reason


def borrow_token(want_name: str, renew: bool = False) -> str:
    """An access token lent by the engine; SignInNeeded with the page to sign
    in on when it holds none that works. renew: Spotify refused the last one."""
    base = (os.environ.get("MYWANT_URL") or os.environ.get("MYWANT_SERVER")
            or "http://127.0.0.1:8080").rstrip("/")
    path = "/api/v1/wants/" + urllib.parse.quote(want_name, safe="") + "/oauth/spotify/token"
    body = json.dumps({"scope": SCOPES, "purpose": "Spotify", "renew": renew}).encode()
    req = urllib.request.Request(base + path, data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    if os.environ.get("MYWANT_TOKEN"):
        req.add_header("Authorization", "Bearer " + os.environ["MYWANT_TOKEN"])
    elif os.environ.get("MYWANT_USERNAME"):
        creds = f"{os.environ['MYWANT_USERNAME']}:{os.environ.get('MYWANT_PASSWORD', '')}"
        req.add_header("Authorization", "Basic " + base64.b64encode(creds.encode()).decode())
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return (json.loads(resp.read().decode() or "{}")).get("access_token", "")
    except urllib.error.HTTPError as e:
        try:
            got = json.loads(e.read().decode() or "{}")
        except Exception:
            got = {}
        if e.code == 409:
            raise SignInNeeded(got.get("consent_url", ""), got.get("reason", "")) from None
        raise RuntimeError(got.get("message") or got.get("details") or got.get("error") or f"HTTP {e.code}") from None


def sign_in_result(e: SignInNeeded) -> dict:
    """What the card shows when the person has to sign in: the page, and why."""
    if e.reason:
        msg = f"Spotify との接続が切れました（{e.reason}）。Connect to Spotify からつなぎ直してください。"
    else:
        msg = "Spotify とつながっていません。Connect to Spotify からつないでください。"
    return empty_result(msg, e.url)


def spotify_api(method: str, path: str, access_token: str, body=None) -> tuple:
    """Returns (status_code, response_dict_or_None)."""
    url = f"https://api.spotify.com/v1{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Authorization": f"Bearer {access_token}",
                 "Content-Type": "application/json"},
    )
    try:
        resp = urllib.request.urlopen(req, timeout=8, context=_SSL_CTX)
        status = resp.status
        raw = resp.read().strip()
        if raw:
            try:
                return status, json.loads(raw.decode())
            except (json.JSONDecodeError, UnicodeDecodeError):
                return status, None
        return status, None
    except urllib.error.HTTPError as e:
        retry_after = None
        if e.headers:
            val = e.headers.get("Retry-After")
            if val and val.isdigit():
                retry_after = int(val)
        out = {"retry_after": retry_after or 30}
        # What Spotify said: {"error": {"status", "message", "reason"}} —
        # NO_ACTIVE_DEVICE, PREMIUM_REQUIRED, ...
        try:
            err = (json.loads(e.read().decode() or "{}") or {}).get("error") or {}
            if isinstance(err, dict):
                out["message"] = err.get("message", "")
                out["reason"] = err.get("reason", "")
        except Exception:
            pass
        return e.code, out


# No device to play on: the card offers to open Spotify's web player, which
# becomes one (no_device), and the person presses ▶ again.
NO_DEVICE_ERROR = "再生できる Spotify の端末がありません。Spotify を開いてから ▶ を押してください。"
WEB_PLAYER_URL = "https://open.spotify.com/"


def execute_action(action: str, token: str) -> str:
    """Executes a playback action against the Spotify Web API.
    Returns an error message on failure, or "" on success/no-op."""
    if not action:
        return ""
    if action == "play":
        status, _ = spotify_api("PUT", "/me/player/play", token)
        if status == 404:
            # Spotify requires an already-active/visible device to target — it
            # won't "wake up" playback out of thin air. Fall back to the first
            # available device (e.g. a phone/desktop app that's open but idle).
            _, ddata = spotify_api("GET", "/me/player/devices", token)
            devices = (ddata or {}).get("devices") or []
            if not devices:
                return NO_DEVICE_ERROR
            # None of them active (a web player just opened is idle): playback
            # is moved onto one, which wakes it and plays where it left off.
            # (The device of /me/player/play goes in its query, not its body —
            # given in the body it was ignored, and Spotify answered 404.)
            device = next((d for d in devices if d.get("is_active")), devices[0])
            status2, data2 = spotify_api("PUT", "/me/player", token,
                                         {"device_ids": [device.get("id")], "play": True})
            if status2 not in (200, 202, 204):
                why = (data2 or {}).get("message") or f"status {status2}"
                return f"{device.get('name') or '端末'} で再生できませんでした（{why}）。"
            return ""
        if status not in (200, 202, 204):
            return f"Play failed (status {status})."
        return ""
    elif action == "pause":
        spotify_api("PUT", "/me/player/pause", token)
    elif action == "next":
        spotify_api("POST", "/me/player/next", token)
    elif action == "previous":
        spotify_api("POST", "/me/player/previous", token)
    elif action.startswith("volume:"):
        try:
            pct = int(action.split(":", 1)[1])
            pct = max(0, min(100, pct))
            spotify_api("PUT", f"/me/player/volume?volume_percent={pct}", token)
        except ValueError:
            pass
    return ""


def empty_result(error: str = "", oauth_url: str = "") -> dict:
    return {
        "oauth_url": oauth_url,
        "webhook_payload": None,
        "track_name": "",
        "artist_name": "",
        "album_name": "",
        "album_art_url": "",
        "is_playing": False,
        "progress_ms": 0,
        "duration_ms": 0,
        "device_name": "",
        "volume_percent": 0,
        "last_error": error,
        "no_device": False,
    }


# How soon we may ask Spotify again.
#
# While something is playing the card is a live player — a progress bar, a
# track that changes — and five seconds is what keeps it honest. While nothing
# is playing there is nothing to follow, and asking twelve times a minute all
# day is most of what the app spends its rate limit on. The idle interval is
# what it costs to notice that playback has STARTED somewhere else, which is
# worth half a minute of lag.
PLAYING_POLL_INTERVAL_MS = 5000
IDLE_POLL_INTERVAL_MS    = 30000


def rate_limit_remaining(until_iso: str) -> int:
    """Seconds left on a rate limit, or 0 when it has lifted / is unreadable."""
    if not until_iso:
        return 0
    try:
        until_dt = datetime.fromisoformat(until_iso.replace("Z", "+00:00"))
    except ValueError:
        return 0
    return max(0, int((until_dt - datetime.now(timezone.utc)).total_seconds()))


def main() -> None:
    arg = {}
    if len(sys.argv) > 1:
        try:
            arg = json.loads(sys.argv[1])
        except json.JSONDecodeError:
            pass

    def clean(val: str) -> str:
        v = val.strip()
        return "" if (v.startswith("%{") and v.endswith("}")) else v

    # Only non-sensitive fields come via args now
    action           = clean(arg.get("action", ""))
    oauth_code       = clean(arg.get("oauth_code", ""))
    rate_limit_until = clean(arg.get("rate_limit_until", ""))
    want_name        = clean(arg.get("want_name", ""))
    # Trust whichever source is more recent: the arg (engine state round-trip)
    # or our own file. If the round-trip breaks and sends "0", the file keeps
    # the throttle honest so we don't hammer the API on every tick.
    poll_state = load_poll_state(want_name)
    last_state_poll_at = max(
        float(clean(arg.get("last_state_poll_at", "")) or "0"),
        poll_state["at"],
    )
    now_ms = time.time() * 1000
    interval = PLAYING_POLL_INTERVAL_MS if poll_state["playing"] else IDLE_POLL_INTERVAL_MS
    state_poll_due = (now_ms - last_state_poll_at) >= interval

    # A rate limit is obeyed FIRST, before anything that talks to Spotify —
    # including asking for a token, which may have the engine refresh it at
    # Spotify (it used to be made on every tick of a limited want). Whichever source
    # knows about the limit is believed: the want state, or our own file for
    # when that round-trip is lost.
    limit_until = rate_limit_until or poll_state["rate_limit_until"]
    remaining = rate_limit_remaining(limit_until)
    if remaining > 0 and not action and not oauth_code:
        out = {"last_error": f"Rate limited by Spotify ({remaining}s remaining)"}
        if not rate_limit_until:
            # Say it back, so the card and the want state agree with the file.
            out["rate_limit_until"] = limit_until
        print(json.dumps(out, ensure_ascii=False), flush=True)
        return
    if remaining == 0 and poll_state["rate_limit_until"]:
        save_poll_state(want_name, rate_limit_until="")

    # Fast path: nothing to do
    if not action and not oauth_code and not state_poll_due:
        print(json.dumps({"last_state_poll_at": str(last_state_poll_at)}, ensure_ascii=False), flush=True)
        return

    # The token is the engine's, lent (a code just sent back from the sign-in
    # is taken in by the engine on this same ask).
    progress(20, "borrowing a Spotify token")
    try:
        new_token = borrow_token(want_name)
    except SignInNeeded as e:
        print(json.dumps(sign_in_result(e), ensure_ascii=False), flush=True)
        return
    except Exception as e:
        print(json.dumps(empty_result(f"Spotify の許可をサーバーから借りられませんでした: {e}"), ensure_ascii=False), flush=True)
        return

    # Execute pending action
    executed_action = False
    action_error = ""
    if action:
        progress(40, f"action: {action}")
        action_error = execute_action(action, new_token)
        time.sleep(0.1)
        executed_action = True

    # Fetch playback state
    progress(70, "fetching playback state")
    status, data = spotify_api("GET", "/me/player", new_token)
    # Record the call the moment it is made — before any early return below — so
    # the throttle holds even on a 429/401, and even if the engine drops the
    # returned last_state_poll_at.
    poll_ts = int(time.time() * 1000)
    save_poll_state(want_name, at=poll_ts)

    if status == 429:
        from datetime import timedelta
        retry_after = (data or {}).get("retry_after", 30)
        until_dt = datetime.now(timezone.utc) + timedelta(seconds=retry_after)
        until_local = datetime.fromtimestamp(until_dt.timestamp()).strftime('%H:%M:%S')
        # Kept in the file as well as returned: the return trip through want
        # state is what used to be lost, and losing it means polling straight
        # through the limit.
        save_poll_state(want_name, rate_limit_until=until_dt.isoformat())
        result = {
            "rate_limit_until": until_dt.isoformat(),
            "last_error": f"Rate limited by Spotify (until {until_local})",
        }
        if executed_action:
            result["spotify_action"] = ""
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return

    if status == 401:
        # Refused the token lent: a new one, once.
        progress(75, "token refused, borrowing a new one")
        try:
            new_token = borrow_token(want_name, renew=True)
            status, data = spotify_api("GET", "/me/player", new_token)
        except SignInNeeded as e:
            print(json.dumps(sign_in_result(e), ensure_ascii=False), flush=True)
            return
        except Exception as e:
            print(json.dumps(empty_result(f"Spotify の許可をサーバーから借りられませんでした: {e}"), ensure_ascii=False), flush=True)
            return

    result = empty_result()
    result["last_state_poll_at"] = str(poll_ts)

    if rate_limit_until:
        result["rate_limit_until"] = ""
    if executed_action:
        result["spotify_action"] = ""

    if status == 200 and data:
        item = data.get("item") or {}
        if item:
            result["track_name"]   = item.get("name", "")
            artists = item.get("artists") or []
            result["artist_name"]  = ", ".join(a.get("name", "") for a in artists)
            album = item.get("album") or {}
            result["album_name"]   = album.get("name", "")
            images = album.get("images") or []
            if images:
                result["album_art_url"] = images[0].get("url", "")
            result["duration_ms"]  = item.get("duration_ms", 0)
        result["is_playing"]   = data.get("is_playing", False)
        # Decides how soon we may ask again — see the interval constants.
        save_poll_state(want_name, playing=bool(result["is_playing"]))
        result["progress_ms"]  = data.get("progress_ms", 0)
        device = data.get("device") or {}
        result["device_name"]    = device.get("name", "")
        result["volume_percent"] = device.get("volume_percent", 0)
    elif status == 204:
        result["last_error"] = ""
        save_poll_state(want_name, playing=False)
    elif status and status != 200:
        result["last_error"] = f"Spotify API returned {status}"

    # A failed play/pause/next/previous/volume action takes priority over
    # whatever the immediately-following state poll reports (a device that
    # just failed to start playback correctly shows up as 204/"nothing
    # playing" otherwise, silently masking the real cause).
    if action_error:
        result["last_error"] = action_error
        result["no_device"] = action_error == NO_DEVICE_ERROR

    progress(100, result.get("track_name") or "no playback")
    print(json.dumps(result, ensure_ascii=False), flush=True)


class _TaggedStdout:
    """stdout for one resident request: every JSON line main() prints goes out
    carrying the request's _id, which is how the engine matches the answer."""

    def __init__(self, out, rid):
        self.out, self.rid, self.buf = out, rid, ""

    def write(self, s: str) -> int:
        self.buf += s
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            self._emit(line)
        return len(s)

    def _emit(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            return  # not part of the protocol; never let it reach the engine
        obj["_id"] = self.rid
        self.out.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.out.flush()

    def flush(self) -> None:
        if self.buf:
            self._emit(self.buf)
            self.buf = ""


def serve() -> None:
    """Resident mode (MYWANT_MRS_SERVE=1, skill_serve on the want).

    The engine keeps this one interpreter alive and sends a request per tick,
    {"_id": n, "args": [...]} on a line, instead of starting python3 and
    importing urllib every 300ms. Each request runs main() exactly as a spawn
    would, with the args in sys.argv.
    """
    real_stdout = sys.stdout
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except json.JSONDecodeError:
            continue
        rid = req.get("_id")
        sys.argv = [sys.argv[0]] + [str(a) for a in (req.get("args") or [])]
        tagged = _TaggedStdout(real_stdout, rid)
        sys.stdout = tagged
        try:
            main()
        except Exception as e:  # one bad tick must not take the process down
            tagged.flush()
            sys.stdout = real_stdout
            real_stdout.write(json.dumps({"_id": rid, "error": f"{type(e).__name__}: {e}"}) + "\n")
            real_stdout.flush()
            continue
        tagged.flush()
        sys.stdout = real_stdout


if __name__ == "__main__":
    if os.environ.get("MYWANT_MRS_SERVE") == "1":
        serve()
    else:
        main()
