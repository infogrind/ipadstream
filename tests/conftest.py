import subprocess

import pytest


@pytest.fixture(scope="session")
def library(tmp_path_factory):
    """A folder with a one-minute movie: B-frames, uneven keyframes, DTS 5.1 and subtitles."""
    root = tmp_path_factory.mktemp("library")
    folder = root / "Test Movie (2020)"
    folder.mkdir()
    srt = root / "subs.txt"
    srt.write_text(
        "".join(f"{n + 1}\n00:00:{n * 5 + 1:02},000 --> 00:00:{n * 5 + 3:02},500\nLine {n}\n\n" for n in range(11))
    )
    cmd = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=24:d=60"]
    cmd += ["-f", "lavfi", "-i", "sine=440:r=48000:d=60", "-f", "srt", "-i", str(srt)]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-bf", "3", "-pix_fmt", "yuv420p", "-g", "1000"]
    cmd += ["-force_key_frames", "0,2.5,7,9,14,21.3,22,29,33.7,41,47,48,55"]
    cmd += ["-c:a", "dca", "-strict", "-2", "-ac", "6", "-b:a", "768k", "-c:s", "srt"]
    cmd += ["-metadata:s:a", "language=eng", "-metadata:s:s", "language=eng", str(folder / "movie.mkv")]
    subprocess.run(cmd, check=True)
    return root


@pytest.fixture
def movie_file(library):
    return library / "Test Movie (2020)" / "movie.mkv"
