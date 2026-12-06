# immich-external-discard

Make deletions stick in [Immich](https://immich.app) **external libraries**.

## The problem

When you trash or delete a photo that lives in an external library, Immich only removes
its database record. The file stays on disk (external libraries are often mounted
read-only), so the next library scan imports it again as a new photo. See
[immich#32778](https://github.com/immich-app/immich/issues/32778).

Duplicate finders that send copies to the trash hit the same wall.

## What this does

It moves the files you discarded out of the way, into a `_Discarded` folder next to
your photos, keeping the folder structure. Then it deletes their Immich records. The
scan no longer sees them, so they don't come back.

**Nothing is ever deleted from disk.** Every move is logged and `undo` puts files back.

Discarded = external-library assets in the Immich trash, plus (optionally) asset IDs
from a file, for example the output of a duplicate finder.

## Usage

Python 3.9+, standard library only. Run it on a machine that can write to the photo
folders (e.g. the NAS or the Immich host).

```sh
export IMMICH_URL=http://immich.local:2283
export IMMICH_API_KEY=...        # key of the photos' owner

# 1. See what would happen. Changes nothing.
./immich_external_discard.py plan --map /mnt/media/photos=/srv/photos

# 2. Move the files into /srv/photos/_Discarded/...
./immich_external_discard.py move --map /mnt/media/photos=/srv/photos

# 3. Delete their records in Immich (needs a key with asset.read and asset.delete)
./immich_external_discard.py forget --map /mnt/media/photos=/srv/photos
```

`--map CONTAINER=HOST` tells the tool where a path that Immich sees (inside its
container) lives on this machine. Repeat it for each library folder.

**Before the next scan**, add `**/_Discarded/**` to the library's exclusion patterns
(Administration → External libraries → your library → Scan settings).

Other options: `--ids-file FILE` (extra asset IDs, one per line), `--discard-dir NAME`,
`--log FILE` (default `discarded.jsonl`), `--key-file FILE`.

### Undo

```sh
./immich_external_discard.py undo --map /mnt/media/photos=/srv/photos
```

Moves logged files back. Then run a library scan to import them again (as new records:
albums and faces of the old ones are lost once `forget` has run).

## Safety

- `plan` is the default and only reads.
- Uploads (non-external assets) are never touched: delete those in Immich as usual.
- A file is skipped if it is missing, if the destination already exists, or if another
  asset that is not being discarded uses the same file.
- `forget` only deletes records whose file is already in the discard folder and gone
  from its original place.
- Records that are already gone from Immich (e.g. deleted by hand) are skipped, so one
  missing ID doesn't make Immich reject the whole batch.
- Use a key with the fewest permissions you can. `plan` and `move` only need to read
  assets; keep `asset.delete` for `forget`, ideally on a temporary key you delete after.

### Network mounts (NAS over SMB/NFS)

Run `move` and `forget` through the **same writable mount**. If you check the files
through a second mount (say, a read-only one), its cache can keep showing moved files
for a while, and `forget` will skip them until it catches up.

Tested with Immich v3.3.5: `plan` against a real external library on a NAS, and the
whole cycle (`plan`, `move`, `forget`, `undo`) with `test_cycle.py`, which fakes the
Immich API on temporary folders.

## License

MIT

Made by [Manel García Pérez](https://manel.latribu.casa) for his family's photo library.
