#!/usr/bin/env python3
"""End-to-end test with a fake Immich API on temporary folders. No real Immich needed.

  python3 test_cycle.py
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

TOOL = Path(__file__).with_name("immich_external_discard.py")
CONTAINER = "/mnt/media/photos/"

# Fake library: a1/a2 trashed external, a3 live external, u1 trashed upload,
# a4 trashed external whose record is deleted by hand before 'forget'.
ASSETS = {
    "a1": {"libraryId": "L", "isTrashed": True, "originalPath": CONTAINER + "2024/one.jpg"},
    "a2": {"libraryId": "L", "isTrashed": True, "originalPath": CONTAINER + "2024/sub dir/two.jpg"},
    "a3": {"libraryId": "L", "isTrashed": False, "originalPath": CONTAINER + "2024/three.jpg"},
    "u1": {"libraryId": None, "isTrashed": True, "originalPath": "/data/upload/u1.jpg"},
    "a4": {"libraryId": "L", "isTrashed": True, "originalPath": CONTAINER + "2025/four.jpg"},
}
DELETED = []


class FakeImmich(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, body=None):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        if body is not None:
            self.wfile.write(json.dumps(body).encode())

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n)) if n else {}

    def do_GET(self):
        aid = self.path.rsplit("/", 1)[-1]
        if aid in ASSETS:
            self.reply(200, {"id": aid, **ASSETS[aid]})
        else:
            self.reply(400, {"message": "Not found or no asset.read access"})

    def do_POST(self):
        b = self.body()
        items = [{"id": k, **v} for k, v in ASSETS.items()
                 if ("originalPath" not in b or v["originalPath"] == b["originalPath"])
                 and (b.get("withDeleted") or not v["isTrashed"])
                 and ("trashedAfter" not in b or v["isTrashed"])]
        self.reply(200, {"assets": {"items": items, "nextPage": None}})

    def do_DELETE(self):
        ids = self.body()["ids"]
        if any(i not in ASSETS for i in ids):  # like Immich v3: whole batch rejected
            return self.reply(400, {"message": "Not found or no asset.delete access"})
        for i in ids:
            DELETED.append(i)
            del ASSETS[i]
        self.reply(204)


def run(*args, env):
    r = subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True, env=env)
    print(f"$ {' '.join(args[:1])}\n{r.stdout}{r.stderr}")
    return r


def main():
    srv = HTTPServer(("127.0.0.1", 0), FakeImmich)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "photos"
        for a in ASSETS.values():
            if a["libraryId"]:
                f = root / a["originalPath"][len(CONTAINER):]
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(b"jpg")
        env = {**os.environ, "IMMICH_URL": f"http://127.0.0.1:{srv.server_port}", "IMMICH_API_KEY": "k"}
        common = ["--map", f"{CONTAINER}={root}", "--log", str(Path(tmp) / "log.jsonl")]
        ok = True

        def check(cond, what):
            nonlocal ok
            print(("PASS " if cond else "FAIL ") + what)
            ok &= cond

        run("plan", *common, env=env)
        check((root / "2024/one.jpg").exists(), "plan changes nothing")

        run("move", *common, env=env)
        check((root / "_Discarded/2024/one.jpg").exists(), "trashed file moved")
        check((root / "_Discarded/2024/sub dir/two.jpg").exists(), "folder with space moved")
        check((root / "2024/three.jpg").exists(), "live file untouched")
        check(not (root / "_Discarded/data").exists(), "upload untouched")

        del ASSETS["a4"]  # record deleted by hand in Immich
        r = run("forget", *common, env=env)
        check(r.returncode == 0, "forget succeeds with an already-gone record")
        check(sorted(DELETED) == ["a1", "a2"], "only existing moved records deleted")

        run("undo", *common, env=env)
        check((root / "2024/one.jpg").exists() and (root / "2025/four.jpg").exists(), "undo restores files")
        check(not any((root / "_Discarded").rglob("*.jpg")), "discard folder empty after undo")
    srv.shutdown()
    print("\nALL PASSED" if ok else "\nSOME FAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
