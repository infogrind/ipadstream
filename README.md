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

With ipadstream, you open its web page in Safari, tap a movie, and it plays:

- **Spatial Audio** for movies with surround sound: Dolby Digital, Dolby Digital
  Plus, Atmos, DTS and TrueHD. Where needed, the sound is converted on the fly.
- **Original picture quality**, including 4K and HDR. The video is never
  re-encoded.
- **Starts right away**, and you can jump anywhere in the movie.
- **Continues where you stopped**, even on another device.
- **English subtitles**, from the movie or from an `.srt` file next to it.
- **Light on the server.** A home NAS is enough. Your movie files are never
  changed, and no second copy is kept.
- **Nothing to install on the iPad.**

**Limitations:**

- You can't choose the sound or subtitle track. ipadstream picks the best English
  sound (or another language if there is none) and English subtitles.
- Subtitles stored as images, as on Blu-rays and DVDs, aren't shown.
- The video must be H.264 or HEVC, as in most MKV files. See
  [Supported formats](#supported-formats).
- There is no password. Use it only in your home network, or through a VPN.

To take movies along offline, use its sibling
[ipadmp4](https://github.com/infogrind/ipadmp4), which makes MP4 files.

## Quick start

You need Docker with Compose on the computer that stores your movies.

1. Get ipadstream:

   ```sh
   git clone https://github.com/infogrind/ipadstream.git
   cd ipadstream
   cp compose.override.example.yaml compose.override.yaml
   ```

1. Tell it where your movies are, in `compose.override.yaml`:

   ```yaml
   services:
     ipadstream:
       user: "1000:1000"
       volumes:
         - type: bind
           source: /path/to/movies
           target: /library/Movies
           read_only: true
   ```

   Replace `/path/to/movies` with your folder, and `1000:1000` with your user and
   group ID (run `id -u` and `id -g`). This user must be able to read the movies.
   Add an entry for each further folder, such as `/library/TV Shows`. The name
   after `/library/` is shown on the start page.

1. Start it:

   ```sh
   docker compose up -d --build
   ```

1. Open `http://<address of the server>:8780/` in Safari on the iPad.

To update, run `git pull` and then step 3 again. To use another port, put
`PORT=9000` into a file named `.env`.

## Other ways to install

### On a Synology NAS

Install **Container Manager** from the Package Center, connect with SSH, and
follow the quick start, with these differences:

- Put ipadstream into a folder such as `/volume1/docker/ipadstream`. Your movies
  are in a folder below `/volume1`, too.
- Docker needs `sudo`: `sudo docker compose up -d --build`.
- If the page doesn't load, allow port 8780 for your home network in the
  firewall, in Control Panel > Security.

### Without Docker

You need [uv](https://docs.astral.sh/uv/) and a recent `ffmpeg` (tested with 9.1;
old versions lose Atmos).

```sh
uv tool install git+https://github.com/infogrind/ipadstream.git
mkdir -p ~/.ipadstream
ipadstream /path/to/movies /path/to/tv --host 0.0.0.0 --data ~/.ipadstream
```

`--host 0.0.0.0` lets other devices in your network connect, and `--data` is the
folder where play positions are remembered. `ipadstream --help` lists all
options.

## How it works

Apple devices can play Spatial Audio from streams in Apple's own format, HLS
(HTTP Live Streaming). In HLS, a movie is a series of short pieces that the
player fetches one after the other over HTTP, and a playlist that lists them.

An MKV file usually contains video and sound that Apple devices understand, just
in the wrong packaging. So ipadstream only has to repackage it:

1. **Web page.** It shows your folders. When you tap a movie, Safari's own player
   opens it.
1. **Playlist.** ipadstream looks up in the movie's index where it can be cut, and
   gives Safari the complete playlist. That is why the movie starts right away and
   you can jump anywhere.
1. **Pieces, made on demand.** While you watch, ffmpeg repackages the movie about
   a minute ahead of you. The video is copied as it is. Sound that Safari can't
   play is converted to Dolby Digital. Pieces you have watched are deleted.

MP4 files need no repackaging and are sent as they are.

## Supported formats

| In the movie | What happens |
| --- | --- |
| H.264 (8-bit) and HEVC video | copied |
| Dolby Digital (AC-3), Dolby Digital Plus (E-AC-3), also with Atmos | copied |
| DTS, TrueHD and other surround sound | converted to Dolby Digital 5.1 |
| AAC stereo | copied |
| other stereo sound | converted to AAC |
| other video, such as 10-bit H.264 or VC-1 | not supported; use [ipadmp4](https://github.com/infogrind/ipadmp4) |
| other files, such as AVI | listed, but can't be played |

- Atmos in a TrueHD track is lost in the conversion; it plays as 5.1.
- MP4 files must already contain video and sound that Safari can play.
- HDR movies play without subtitles on a screen that doesn't support HDR.

## Good to know

- **A movie is missing?** New files appear after at most ten minutes, when you
  reload the start page. Files smaller than 50 MB are left out as samples.
- **Play positions** are kept per movie, not per person. Moving or renaming a file
  resets its position.

## Development

```sh
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run ty check
```
