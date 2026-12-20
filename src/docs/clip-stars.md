# Clip stars

Filming skating means lots of short clips that all look alike. A star marks the
keepers ("makes") so they can be found again on the phone and on a computer.

## Using it

- **Web app:** tap ☆ at the right of a clip row. It turns into an amber ★. Tap
  "★ Starred only (n)" above the list to show starred clips only.
- **Device, while recording:** press **up** or **down** to star (or unstar)
  the clip being recorded. A small star appears next to `REC ●`. After you
  stop, a star after `RECORD` on the idle screen means the clip you just
  recorded is starred.
- **Computer:** a starred clip has a `<clip>.star` file next to it, the same
  way its thumbnail is `<clip>.jpg`. Search the captures folder for `*.star`
  to list the keepers. Delete the `.star` file to unstar a clip. If you rename
  a clip, rename its `.star` (and `.jpg`) too.

## Storage: one `<stem>.star` file per starred take

A take is starred when `<stem>.star` exists in the captures folder, for
example `capture_20261220_101500.star` next to `capture_20261220_101500.mov`.
The file holds one line of text for anyone who opens it. Only its presence
counts, so an empty or truncated `.star` file still means starred.

Why this and not one hidden index file (for example `.equip1-stars.json`):

| Need | `<stem>.star` sidecar | single JSON index |
| --- | --- | --- |
| Power loss on exFAT (no journal) | Each change is one create/rename or one unlink. Nothing to parse, so nothing to corrupt. The worst case is losing the last tap. | A read-modify-write of the whole file. Needs temp file plus rename, and a fallback when the rename itself is torn. |
| Visible on a computer | Yes, for free (`*.star` search, sits next to the clip in Finder or Explorer). | No. That needs a second mechanism. |
| Copying clips to a computer | Travels with the folder, and with a hand-picked selection when the `.star` is picked too. | Only when the whole folder (including hidden files) is copied. |
| USB mass-storage edits | The host can add or delete marks, and the daemon just sees files. | The host can't safely edit it, and a stale index needs reconciling. |
| Listing cost | Recognised by name in the `iterdir()` the list already does: zero extra syscalls. | One extra file read per list. |
| MP4 export | Same stem, so the `.mp4` is starred with no extra code. | Must copy the entry on export. |
| Concurrency | Per-take files, no shared read-modify-write. | Needs a lock around the read-modify-write. |

The cost is one extra small file per *starred* clip (a minority) next to the
`.jpg` that every clip already has.

Not chosen:

- **Renaming the clip** (for example `★_clip.mov`). That breaks open URLs,
  the thumbnail and MP4 pairing, and is a heavy operation on the very files
  being protected.
- **macOS Finder tags or xattrs.** exFAT stores them in `._` AppleDouble files
  that only macOS writes, and Linux can't set them reliably.
- **Editor metadata** (XMP sidecars, Resolve or Premiere markers). Each editor
  differs, and `.star` is enough to find the clips.

### Write path (crash safety)

`StorageManager.set_starred(name, True)`:

1. Remove any leftover `<stem>.star.tmp`.
2. Write the note to `<stem>.star.tmp`, then `fsync`.
3. `os.replace` it to `<stem>.star`, then `fsync` the captures directory.

A crash before step 3 leaves `<stem>.star.tmp`. That file has suffix `.tmp`,
so it is never a star and never a capture. It means "not starred" (the old
state), and the next star or delete of that clip removes it. Unstar is a
single `unlink` plus a directory `fsync`. Re-starring a starred clip does
nothing.

## Consistency

- **MP4 export:** the `.mp4` shares the stem, so it is starred with its
  original. Starring or unstarring either row changes the whole take, and the
  web UI shows one star per take.
- **Delete:** deleting the take (`DELETE /api/captures/{name}?related=true`)
  removes its `.star`. Deleting only the MP4 export keeps the original
  starred. `.star` is removed only when no capture file with
  that stem is left.
- **Rename** (the daemon has no rename, so this means renaming on a
  computer): rename the `.star` with the clip and the star follows. A `.star`
  left behind by a delete or rename on a computer is harmless.
  `RecordingTracker.unique_capture_path` treats such a stem as taken (as it
  already did for `.jpg`), so a new recording never inherits an old star.
- **Storage switches, reboots, USB mass-storage mode:** the marks live on the
  data drive itself, so they follow the drive. Starring is refused (`409`)
  while `mounting` or `usb_transfer`, because the drive is not the daemon's to
  write then. Recording does not block starring.

## Performance

`list_captures` checks each directory entry's suffix before calling `stat()`.
`.star` names go into a set, and `.jpg` and other non-captures are skipped
without a stat (this is faster than before the feature). Starring patches the
cached capture list in place and pushes it over the WebSocket, with no folder
rescan per tap. The test lists 2000 clips with 200 stars using at most two
`stat()` calls per clip.

## Device button choice

While recording, the OLED app ignored up and down: `navigate_up/down` return
early and the record screen is locked. Mapping either button to "toggle star
of the current clip" therefore changes no existing behaviour:

- Select still stops recording. The star request runs on its own thread, not
  the shared command thread, so a stop press right after a star is never
  refused.
- When not recording, up and down still navigate and never star.
- Up and down in the same poll count as one toggle.
- A failed star is logged, not shown as an OLED error mid-take.

Not done: a long-press on select. Select acts on the press edge, so
long-press detection would delay start and stop recording. There is also no
idle "star last clip" button: up and down navigate when idle, and there is no
spare button. Star the last clip from the web app, or press up or down before
stopping.

## API

See [daemon-api.md](daemon-api.md): `PUT`/`DELETE /api/captures/{name}/star`,
`GET /api/captures?starred=true`, `POST /api/commands/toggle-star`, and
`state.recording.starred` / `last_filename` / `last_starred`.
