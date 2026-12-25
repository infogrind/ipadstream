# ipadstream

**Watch your MKV movies on the iPad (or on the iPhone or Mac) with Spatial
Audio, without converting them first.**

Run ipadstream on the computer or NAS that stores your movies. It serves them
via HTTP, in a format that Safari on the iPad can stream directly.

You may need this if you have a collection of MKV files and found that:

- there is no good, free iPad player that streams MKV files with Spatial Audio
  support;
- converting every movie (e.g. using
  [ipadmp4](https://github.com/infogrind/ipadmp4)) first takes time, and disk
  space for a second copy.

With ipadstream, you open its URL in Safari, tap a movie, and it plays:

- **Spatial Audio.** Surround sound in Dolby Digital, Dolby Digital Plus, Atmos,
  DTS and TrueHD all plays as Spatial Audio. Where needed, it is converted on
  the fly.
- **Original picture quality.** The video is never re-encoded, only repackaged.
  That includes 4K and HDR.
- **No waiting, no extra copies.** Movies are repackaged as you watch, and you
  can jump anywhere. Only a small part is ever on disk, and your files are never
  changed.
- **Light on the server.** With no video to encode, a home NAS is enough.
- **Nothing to install on the iPad.** All you need is Safari.
- **Continues where you stopped**, even on another device.
- **Subtitles**, also from `.srt` files next to the movie.

**Limitations:**

- English sound and subtitles are preferred; other languages can't be chosen
  yet.
- Image subtitles (PGS, VobSub) aren't shown.
- Video must be H.264 (8-bit) or HEVC; see [What plays](#what-plays).
- There is no password, so use it in your home network only.
- This is a young project.

To take movies along offline, see its sibling
[ipadmp4](https://github.com/infogrind/ipadmp4), which makes MP4 files.

See [How it works](#how-it-works) for more details.

## Quick start with Docker

On the server that stores the movies, with Docker and its Compose plugin:

```sh
git clone https://github.com/infogrind/ipadstream.git
cd ipadstream
cp compose.override.example.yaml compose.override.yaml
```

Edit `compose.override.yaml`:

- `volumes`: one entry per folder with movies or shows. The name after
  `/library/` is what the start page shows.
- `user`: the output of `id -u` and `id -g` for a user who may read these
  folders, not root. The `data` folder must be writable for this user.

Then start it:

```sh
docker compose up -d --build
```

Open `http://<address of the server>:8780/` in Safari on the iPad. If port 8780
is taken, put `PORT=...` into a file named `.env`.

Later on:

- **Change the folders:** edit `compose.override.yaml`, then
  `docker compose up -d`.
- **Update:** `git pull && docker compose up -d --build`.
- **Logs:** `docker compose logs --tail 100`.
- **Remove:** `docker compose down --rmi local`, then delete the folder.

## Run without Docker

Requires `ffmpeg` (tested with 9.1; old versions lose Atmos), Python 3.13 and
`uv`.

```sh
uv run ipadstream /path/to/movies /path/to/tv --host 0.0.0.0
```

Give one or more folders. Then open `http://<address of this computer>:8780/` in
Safari. The library is only ever read. `--cache DIR` sets where temporary pieces
of the movie go, `-v` logs every request.

There is no password: anyone who can reach the port can watch. By default only
this computer can (`127.0.0.1`). Use a VPN to watch from outside, don't open the
port to the internet.

## Finding something

The pages follow the folders on disk, for example show, season, episode. A
folder with a single video opens that video directly. Lists with more than 20
entries have a search box, which filters that list. New files appear after at
most ten minutes and a reload. Videos smaller than 50 MB are left out as
samples.

## Play positions

A video continues where it was stopped, on any device. There is one position per
video, not per person. It is forgotten in the last 5% of the video, and when the
file is moved or renamed. Positions are stored in `data/positions.json`; without
Docker, choose the folder with `--data DIR`, else they last until the server
stops.

## What plays

| In the movie | What happens |
| ------------------------------------------------ | ------------------------------------------------------------------ |
| H.264 (8-bit), HEVC | copied |
| AC-3, E-AC-3, Atmos | copied |
| DTS, TrueHD, other surround | converted to AC-3 5.1 |
| stereo AAC | copied |
| other stereo | converted to AAC |
| English text subtitles (also `.srt` files) | switchable subtitles |
| image subtitles (PGS, VobSub) | left out |
| other video (10-bit H.264, VC-1, AVI files, ...) | not supported, use [ipadmp4](https://github.com/infogrind/ipadmp4) |

MP4 files are sent as they are. English sound is preferred, then the track with
the most channels, then one that needs no conversion.

Subtitles that only translate foreign dialogue ("forced") are not used. Some
movies don't mark them, so if there are several English tracks, those with far
fewer lines than the others are skipped. If the file doesn't list the number of
lines, opening the movie for the first time can take a few seconds longer.

## How it works

1. ipadstream uses HLS (HTTP Live Streaming), Apple's streaming protocol. A movie
   is served over HTTP as many short pieces, plus a playlist that lists them.
   Safari plays HLS natively, including surround sound as Spatial Audio.
1. An MKV has an index of its keyframes. `mkv.py` reads it in a few small reads,
   and `playlist.py` turns it into a complete HLS playlist, so Safari knows the
   full length right away.
1. When Safari asks for a piece, `session.py` starts ffmpeg at that point. Its
   output is cut at the keyframes promised in the playlist.
1. ffmpeg runs ten pieces (about a minute or more) ahead of the player and then
   waits. If the player jumps, ffmpeg is restarted at the new position. Pieces
   already watched are deleted.

After a jump, the picture is identical to an uninterrupted run. The sound can be
off by one audio frame (about 30 ms) at the point where it resumes.

An HDR movie on a screen without HDR plays without subtitles, because Apple's
player refuses the normal playlist there.

## Step by step on a Synology NAS

These steps are written so that an AI assistant such as Claude Code can follow
them on the NAS, but they work by hand too. Needed: DSM 7 on an x86 or ARM64
model, with **Container Manager** installed from the Package Center.

**For AI assistants:** only create files in the installation folder. Never
change permissions, owners or contents of the movie library, the firewall, or
the router. If `sudo` needs a password, ask the user to run that command. Ask
the user rather than guess when a step says so.

1. **Check Docker.** `docker` may need its full path `/usr/local/bin/docker`,
   and usually `sudo`. `sudo docker compose version` must work (on older systems
   the command is `docker-compose`).

1. **Get the code** into a folder that survives DSM updates, such as
   `/volume1/docker/ipadstream`: `git clone` this repository. Without `git`,
   download and unpack the archive of the `main` branch from GitHub.

1. **Configure it, locally.** Copy `compose.override.example.yaml` to
   `compose.override.yaml` and edit the copy. Git ignores it, so it stays on the
   NAS and updates don't touch it.

   - `volumes`: one entry per library folder. The name after `/library/` is what
     the start page shows. **Ask the user which folders to include**; look in
     `/volume1` for likely ones to suggest, for example movies and TV shows.
   - `user`: the output of `id -u` and `id -g` for a user who may read these
     folders, not root.

   If port 8780 is taken, put `PORT=...` into a file named `.env`.

1. **Start it:** `sudo docker compose up -d --build`. It restarts by itself when
   the NAS does.

1. **Check it:**

   - `sudo docker compose ps` shows `healthy` after about a minute.
   - `sudo docker compose exec ipadstream sh -c 'ls /library/* | head -50'`
     lists the folders' contents. If permission is denied, `user` is wrong. Fix
     that, not the library's permissions.
   - `sudo docker compose exec ipadstream touch /data/test` succeeds. Then
     remove that file again. If it is denied, make the `data` folder in the
     installation folder (only that one) belong to the `user` from
     `compose.override.yaml`, with `sudo chown`, and restart with
     `sudo docker compose restart`.
   - `curl -s http://localhost:8780/ | grep '<li>'` lists the library folders.

1. **Measure sound conversion**, the only heavy work. Choose a movie with DTS
   sound and run:

   ```sh
   sudo docker compose exec ipadstream ffmpeg -nostdin -hide_banner -t 300 \
     -i "/library/Movies/FOLDER/MOVIE.mkv" -map 0:a:0 -c:a ac3 -b:a 640k -ac 6 -f null -
   ```

   Report the last `speed=` value. Above 10x is comfortable; below 3x, jumping
   in DTS movies will feel slow.

1. **Tell the user** the address, `http://<IP address of the NAS>:8780/`, to
   open in Safari on the iPad. If it doesn't load, the DSM firewall may be
   blocking the port; the user can allow it in Control Panel > Security for the
   home network only.

To update, run `git pull && sudo docker compose up -d --build`, then repeat the
checks of the step "Check it".

## Development

```sh
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run ty check
```
