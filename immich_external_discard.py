#!/usr/bin/env python3
"""immich-external-discard: make deletions stick in Immich external libraries.

The problem: when you trash or delete a photo that lives in an Immich *external
library*, Immich only removes its database record. The file stays on disk
(external libraries are often mounted read-only), so the next library scan
imports it again as if it were new.

What this tool does, in separate steps you run yourself:

  plan     (default) list what would be discarded and check every file. Changes nothing.
  move     move each file into a discard folder next to your photos, outside the
           library import path, keeping the folder structure. Logs every move.
  forget   delete the Immich records of files that were moved (they can't come back,
           because the scan no longer sees them). Needs an API key with asset.delete.
  undo     move logged files back to where they were. Run a library scan afterwards.

Nothing is ever deleted from disk. Python 3.9+ standard library only.

What gets discarded:
  - assets of external libraries that are in the Immich trash, and
  - optionally, asset IDs listed in a file (--ids-file), one per line, e.g. the
    output of a duplicate finder.

Configuration (flags or environment variables):
  IMMICH_URL        e.g. http://immich.local:2283   (--url)
  IMMICH_API_KEY    API key of the photos' owner     (--key-file to read it from a file)
  --map CONTAINER=HOST   path prefix as Immich sees it = the same folder on this machine,
                         writable for 'move'/'undo'. Repeatable, one per library folder.
  --discard-dir NAME     folder created inside each mapped root (default: _Discarded).
                         Immich must not import it: add it to the library's exclusion
                         patterns (e.g. **/_Discarded/**) before the next scan.
  --log FILE             JSON-lines log of moves (default: ./discarded.jsonl)

Example:
  export IMMICH_URL=http://immich.local:2283 IMMICH_API_KEY=...
  ./immich_external_discard.py plan  --map /mnt/media/photos=/srv/photos
  ./immich_external_discard.py move  --map /mnt/media/photos=/srv/photos
  ./immich_external_discard.py forget --map /mnt/media/photos=/srv/photos

Tested with Immich v3.3.5.
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

PAGE = 1000


class Immich:
    def __init__(self, url, key):
        self.api = url.rstrip("/") + "/api"
        self.key = key

    def call(self, method, path, body=None):
        req = urllib.request.Request(
            self.api + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"x-api-key": self.key, "Content-Type": "application/json",
                     "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            sys.exit(f"Immich API {method} {path}: HTTP {e.code} {e.read().decode()[:200]}")

    def search(self, **filters):
        """All assets matching a metadata search, page by page."""
        page = 1
        while page:
            r = self.call("POST", "/search/metadata", {**filters, "page": page, "size": PAGE})
            yield from r["assets"]["items"]
            page = int(r["assets"]["nextPage"]) if r["assets"].get("nextPage") else None

    def asset(self, asset_id):
        return self.call("GET", f"/assets/{asset_id}")

    def exists(self, asset_id):
        """True if the asset record still exists (trashed counts as existing)."""
        req = urllib.request.Request(f"{self.api}/assets/{asset_id}",
                                     headers={"x-api-key": self.key, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60):
                return True
        except urllib.error.HTTPError as e:
            if e.code in (400, 404):
                return False
            sys.exit(f"Immich API GET /assets/{asset_id}: HTTP {e.code} {e.read().decode()[:200]}")


def parse_maps(values):
    maps = []
    for v in values or []:
        if "=" not in v:
            sys.exit(f"--map needs CONTAINER=HOST, got: {v}")
        c, h = v.split("=", 1)
        maps.append((c.rstrip("/") + "/", h.rstrip("/") + "/"))
    if not maps:
        sys.exit("At least one --map CONTAINER=HOST is required")
    # longest prefix first
    return sorted(maps, key=lambda m: -len(m[0]))


def locate(path, maps):
    """(host root, relative path) for an Immich path, or None if no mapping covers it."""
    for c, h in maps:
        if path.startswith(c):
            return h, path[len(c):]
    return None


def candidates(immich, ids_file):
    found = {}
    for a in immich.search(withDeleted=True, trashedAfter="1970-01-01T00:00:00.000Z"):
        if a.get("libraryId") and a.get("isTrashed"):
            found[a["id"]] = (a, "trash")
    if ids_file:
        for line in Path(ids_file).read_text().split():
            if line and line not in found:
                a = immich.asset(line)
                if a.get("libraryId"):
                    found[line] = (a, "ids-file")
                else:
                    print(f"  skipped {line}: not in an external library (upload: delete it in Immich)")
    return found


def shared_with_live(immich, path, discard_ids):
    """True if another asset that is NOT being discarded uses the same file."""
    for a in immich.search(originalPath=path):
        if a["id"] not in discard_ids and a.get("originalPath") == path and not a.get("isTrashed"):
            return True
    return False


def read_log(log):
    entries = {}
    if os.path.exists(log):
        for line in open(log, encoding="utf-8"):
            if line.strip():
                e = json.loads(line)
                entries[e["id"]] = e  # last entry per asset wins
    return entries


def append_log(log, entry):
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", nargs="?", default="plan", choices=["plan", "move", "forget", "undo"])
    p.add_argument("--url", default=os.environ.get("IMMICH_URL"))
    p.add_argument("--key-file")
    p.add_argument("--map", action="append", dest="maps")
    p.add_argument("--discard-dir", default="_Discarded")
    p.add_argument("--ids-file")
    p.add_argument("--log", default="discarded.jsonl")
    args = p.parse_args()

    key = Path(args.key_file).read_text().strip() if args.key_file else os.environ.get("IMMICH_API_KEY")
    if not args.url or not key:
        sys.exit("Set IMMICH_URL and IMMICH_API_KEY (or --url / --key-file)")
    maps = parse_maps(args.maps)
    immich = Immich(args.url, key)
    log = read_log(args.log)

    if args.command == "undo":
        back = 0
        for e in log.values():
            if e.get("state") not in ("moved", "forgotten"):
                continue
            src, dst = Path(e["host_root"]) / e["to"], Path(e["host_root"]) / e["from"]
            if src.is_file() and not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                src.rename(dst)
                append_log(args.log, {**e, "state": "restored", "date": now()})
                back += 1
        print(f"restored {back} files. Run a scan of the library in Immich to see them again.")
        return

    if args.command == "forget":
        moved = [e for e in log.values() if e.get("state") == "moved"]
        ids, gone, unsure = [], 0, []
        for e in moved:
            # Immich rejects the whole batch (HTTP 400) if one ID no longer exists,
            # e.g. a record you already deleted by hand: skip those.
            if not immich.exists(e["id"]):
                append_log(args.log, {**e, "state": "forgotten", "date": now()})
                gone += 1
                continue
            src, dst = Path(e["host_root"]) / e["from"], Path(e["host_root"]) / e["to"]
            if dst.is_file() and not src.exists():
                ids.append(e["id"])
            else:
                unsure.append(str(src))
        if gone:
            print(f"already gone from Immich: {gone} (marked as forgotten)")
        if unsure:
            print(f"skipped {len(unsure)}: the original still shows up or the moved file doesn't.")
            print("  On a network mount this can be a stale cache: check the paths and run 'forget' again.")
            for s in unsure[:5]:
                print(f"  {s}")
        print(f"records to delete in Immich (file already in {args.discard_dir}): {len(ids)}")
        for i in range(0, len(ids), 500):
            batch = ids[i:i + 500]
            immich.call("DELETE", "/assets", {"ids": batch, "force": True})
            for asset_id in batch:
                append_log(args.log, {**log[asset_id], "state": "forgotten", "date": now()})
        print(f"deleted {len(ids)} records")
        return

    # plan / move
    found = candidates(immich, args.ids_file)
    discard_ids = set(found)
    todo, problems = [], []
    for asset_id, (a, reason) in found.items():
        if asset_id in log and log[asset_id].get("state") in ("moved", "forgotten"):
            continue
        loc = locate(a["originalPath"], maps)
        if not loc:
            problems.append(("no --map covers it", a["originalPath"]))
            continue
        root, rel = loc
        src, dst = Path(root) / rel, Path(root) / args.discard_dir / rel
        if not src.is_file():
            problems.append(("file not found on disk", str(src)))
        elif dst.exists():
            problems.append(("already exists in discard folder", str(dst)))
        elif shared_with_live(immich, a["originalPath"], discard_ids):
            problems.append(("another live asset uses this file", str(src)))
        else:
            todo.append((asset_id, reason, root, rel, src, dst))

    reasons = {}
    for t in todo:
        reasons[t[1]] = reasons.get(t[1], 0) + 1
    size = sum(t[4].stat().st_size for t in todo)
    print(f"to discard: {len(todo)} files, {size / 1e9:.2f} GB {reasons or ''}")
    print(f"skipped: {len(problems)}")
    for why, what in problems[:10]:
        print(f"  {why}: {what}")
    for t in todo[:5]:
        print(f"  {t[1]}: {t[3]}  ->  {args.discard_dir}/{t[3]}")

    if args.command == "plan":
        print("\nNothing changed. Next: 'move', then 'forget'.")
        return

    moved = errors = 0
    for asset_id, reason, root, rel, src, dst in todo:
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dst)  # same filesystem: a rename, not a copy
        except OSError as e:
            errors += 1
            print(f"  error: {rel}: {e}")
            continue
        append_log(args.log, {"id": asset_id, "reason": reason, "host_root": root,
                              "from": rel, "to": f"{args.discard_dir}/{rel}",
                              "state": "moved", "date": now()})
        moved += 1
    print(f"moved {moved}, errors {errors}. Next: 'forget' to delete their records in Immich.")
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
