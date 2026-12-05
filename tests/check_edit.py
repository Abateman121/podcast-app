"""Checks for editing skipped ranges: Tag ad, Not an ad, adjusting a range's start and end, and Re-scan ads.

Run it inside a container where the app listens on port 8099 with an empty DATA_DIR and DISABLE_WORKERS=1.
It makes one invented show and episode (audio from ffmpeg, a saved transcript) and drives the API.

    docker exec podcast-test python3 /tests/check_edit.py
"""
import json
import os
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.environ.get("APP_DIR", "/srv/app"))
import db  # noqa: E402

BASE = "http://127.0.0.1:8099"
DATA_DIR = os.environ.get("DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "podcasts.db")
AUDIO = os.path.join(DATA_DIR, "edit-check.mp3")
LENGTH = 120.0
passed = failed = 0


def check(name, ok, detail=""):
    global passed, failed
    if ok:
        passed += 1
    else:
        failed += 1
    print(f"[{passed + failed}] {'ok  ' if ok else 'FAIL'} {name}{'' if ok else '  -> ' + str(detail)}")


def call(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, None


def headers(path):
    with urllib.request.urlopen(BASE + path, timeout=30) as resp:
        return resp.headers


def setup():
    """One show, one ready episode with a detected ad at 30-60 and a transcript that finds it again."""
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"anoisesrc=color=pink:duration={LENGTH}:sample_rate=44100:seed=7",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={LENGTH}",
         "-filter_complex", "amix=inputs=2,volume=0.5", "-ac", "1", AUDIO],
        check=True,
    )
    conn = sqlite3.connect(DB_PATH)
    cur = conn.execute("INSERT INTO shows (feed_url, title) VALUES ('http://example.invalid/edit.xml', 'Edit check')")
    show_id = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO episodes (show_id, guid, title, duration, file_path, status, ads_json) "
        "VALUES (?, 'edit-1', 'Edit check episode', ?, ?, 'ready', ?)",
        (show_id, int(LENGTH), AUDIO, json.dumps([[30.0, 60.0]])),
    )
    episode_id = cur.lastrowid
    conn.commit()
    conn.close()
    segments = [
        {"start": 0.0, "end": 28.0, "text": "Welcome back to the show, today we talk about the weather."},
        {"start": 32.0, "end": 40.0, "text": "This episode is brought to you by Zanzibar Mattress Company."},
        {"start": 40.0, "end": 55.0, "text": "Use promo code sleepwell for twenty percent off."},
        {"start": 62.0, "end": 78.0, "text": "Anyway, back to the weather and the rain this week."},
        {"start": 82.0, "end": 95.0, "text": "Quantum Pickle Gardens grows heirloom cucumbers nationwide."},
        {"start": 100.0, "end": 118.0, "text": "That is all for today, see you next time."},
    ]
    os.makedirs(os.path.dirname(db.transcript_path(episode_id)), exist_ok=True)
    with open(db.transcript_path(episode_id), "w") as fh:
        json.dump(segments, fh)
    return episode_id


def tags(eid):
    return sorted((t["kind"], t["start"], t["end"]) for t in call("GET", f"/api/episodes/{eid}/ad-tags")[1])


def main():
    eid = setup()

    status, body = call("GET", f"/api/episodes/{eid}/ad-tags")
    check("new episode has no tags", status == 200 and body == [], (status, body))

    status, body = call("POST", f"/api/episodes/{eid}/ad-ranges/adjust", {"old_start": 30, "old_end": 60, "start": 35, "end": 55})
    check("shrink 30-60 to 35-55", status == 200 and body["ads"] == [[35.0, 55.0]], (status, body))
    check("shrink saves an ad tag and two 'not ad' edges",
          tags(eid) == [("ad", 35.0, 55.0), ("not_ad", 30.0, 35.0), ("not_ad", 55.0, 60.0)], tags(eid))

    status, body = call("POST", f"/api/episodes/{eid}/rescan")
    status2, ads = call("GET", f"/api/episodes/{eid}/ad-tags")
    conn = db.connect()
    import adlearn  # noqa: E402
    current = adlearn.current_ads(conn, eid)
    conn.close()
    check("re-scan uses the saved transcript", status == 200 and body.get("mode") == "saved transcript", body)
    check("edited edges survive a re-scan", current == [[35.0, 55.0]], current)

    status, body = call("POST", f"/api/episodes/{eid}/ad-ranges/adjust", {"old_start": 35, "old_end": 55, "start": 33, "end": 58})
    check("widen 35-55 to 33-58", status == 200 and body["ads"] == [[33.0, 58.0]], (status, body))
    check("widen replaces the old ad tag and drops 'not ad' in the way",
          [t for t in tags(eid) if t[0] == "ad"] == [("ad", 33.0, 58.0)], tags(eid))

    status, body = call("POST", f"/api/episodes/{eid}/ad-ranges/adjust", {"old_start": 33, "old_end": 58, "start": 100, "end": 500})
    check("end past the file is clamped to the real length",
          status == 200 and body["ads"] and abs(body["ads"][-1][1] - LENGTH) < 1.0, (status, body))

    status, body = call("POST", f"/api/episodes/{eid}/ad-tags", {"start": 62, "end": 80, "kind": "ad"})
    check("missed ad 62-80 is skipped", status == 200 and [62.0, 80.0] in body["ads"], (status, body))
    status, body = call("POST", f"/api/episodes/{eid}/ad-tags", {"start": 70, "end": 74, "kind": "not_ad"})
    check("'not ad' 70-74 cuts a hole in it", [62.0, 70.0] in body["ads"] and [74.0, 80.0] in body["ads"], body["ads"])

    not_ad = next(t for t in call("GET", f"/api/episodes/{eid}/ad-tags")[1] if t["kind"] == "not_ad" and t["start"] == 70.0)
    status, body = call("DELETE", f"/api/ad-tags/{not_ad['id']}")
    check("deleting the 'not ad' closes the hole", status == 200 and [62.0, 80.0] in body["ads"], (status, body))

    status, body = call("POST", f"/api/episodes/{eid}/ad-tags", {"start": 82, "end": 96, "kind": "ad"})
    tag = next(t for t in call("GET", f"/api/episodes/{eid}/ad-tags")[1] if t["kind"] == "ad" and t["start"] == 82.0)
    check("tagged ad gets an audio fingerprint", tag["has_audio"], tag)
    check("tagged ad learns phrases", tag["phrases"] > 0, tag)

    status, _ = call("POST", f"/api/episodes/{eid}/ad-tags", {"start": 10, "end": 12, "kind": "ad"})
    check("a 2 second ad is refused (400)", status == 400, status)
    status, _ = call("POST", f"/api/episodes/{eid}/ad-tags", {"start": 10, "end": 30, "kind": "maybe"})
    check("an unknown kind is refused (400)", status == 400, status)
    status, _ = call("POST", "/api/episodes/999999/ad-ranges/adjust", {"old_start": 1, "old_end": 20, "start": 2, "end": 20})
    check("adjusting a missing episode is 404", status == 404, status)
    status, _ = call("DELETE", "/api/ad-tags/999999")
    check("deleting a missing tag is 404", status == 404, status)

    for path, want in (("/", True), ("/index.html", True), ("/manifest.webmanifest", True), ("/icon.png", False)):
        cc = headers(path).get("Cache-Control")
        check(f"{path} Cache-Control {'no-cache' if want else 'unset'}", (cc == "no-cache") == want, cc)

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
