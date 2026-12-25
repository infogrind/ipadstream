"""End to end with a real ffmpeg, on a generated movie."""

import os
import subprocess
import threading
import time
import urllib.error
import urllib.request

import pytest

from ipadstream import session as session_module
from ipadstream.library import Library, scan
from ipadstream.server import App, Server
from ipadstream.session import Movie, Session, Unavailable


@pytest.fixture
def movie(movie_file):
    return Movie(movie_file)


@pytest.fixture
def session(movie, tmp_path):
    s = Session(movie, tmp_path)
    yield s
    s.close()


def frames(session, n, tmp_path, stream="v"):
    """Presentation times and checksums of the packets in a segment."""
    path = tmp_path / "check.mp4"
    path.write_bytes(session.init() + session.segment(n).read_bytes())
    cmd = ["ffprobe", "-v", "error", "-select_streams", stream, "-show_packets", "-show_data_hash", "md5"]
    cmd += ["-show_entries", "packet=pts_time,data_hash", "-of", "csv=p=0", str(path)]
    return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.split()


def times(packets):
    return [float(p.split(",")[0]) for p in packets]


def test_segments_join_seamlessly(session, movie, tmp_path):
    video, audio = [], []
    for n in range(len(movie.segments)):
        v = times(frames(session, n, tmp_path))
        assert min(v) == pytest.approx(movie.segments.starts[n] + 10, abs=0.02)
        video += v
        audio += times(frames(session, n, tmp_path, "a"))
    assert len(video) == len(set(video)) == 60 * 24
    steps = [b - a for a, b in zip(audio, audio[1:], strict=False)]
    assert max(steps) < 0.034 and min(steps) > 0.030


@pytest.mark.parametrize("target", [2, 4, 6])
def test_jumping_gives_the_same_pictures(movie, tmp_path, target):
    a, b = Session(movie, tmp_path), Session(movie, tmp_path)
    try:
        for n in range(target):
            a.segment(n)
        assert frames(a, target, tmp_path) == frames(b, target, tmp_path)
        first_sound = times(frames(b, target, tmp_path, "a"))[0]
        assert abs(first_sound - times(frames(b, target, tmp_path))[0]) < 0.2
    finally:
        a.close()
        b.close()


def test_jump_restarts_ffmpeg_only_when_far(session, monkeypatch):
    monkeypatch.setattr(session_module, "AHEAD", 1)
    starts = []
    original = session._start
    monkeypatch.setattr(session, "_start", lambda n: (starts.append(n), original(n)))
    session.init()
    for n in (0, 1, 2, 7, 1):
        session.segment(n)
    assert starts == [0, 7, 1]


def test_pauses_ahead_of_the_player_and_deletes_what_was_watched(session, monkeypatch):
    monkeypatch.setattr(session_module, "AHEAD", 2)
    monkeypatch.setattr(session_module, "BEHIND", 1)
    session.segment(0)
    time.sleep(0.7)
    assert session._ready == {0, 1, 2}
    session.segment(3)
    assert 0 not in session._ready and not session._path(0).exists()


def test_subtitles_follow_the_picture(session, movie):
    session.segment(3)
    text = session.subtitles(3)
    start = movie.segments.starts[3]
    expected = [n for n in range(11) if n * 5 + 1 > start and n * 5 + 1 < start + movie.segments.durations[3]]
    assert expected
    assert all(f"Line {n}\n" in text for n in expected)


@pytest.mark.parametrize("external", [False, True])
def test_unmarked_forced_subtitles_are_found_by_counting(movie_file, tmp_path, external):
    sparse, full = tmp_path / "sparse.txt", tmp_path / ("Movie.srt" if external else "full.txt")
    sparse.write_text("1\n00:00:20,000 --> 00:00:22,000\nElvish\n\n")
    full.write_text("".join(f"{n}\n00:00:{n:02},000 --> 00:00:{n:02},900\nLine {n}\n\n" for n in range(1, 55)))
    path = tmp_path / "Movie.mkv"
    inputs = [sparse] if external else [sparse, full]
    cmd = ["ffmpeg", "-v", "error", "-i", str(movie_file)]
    for srt in inputs:
        cmd += ["-f", "srt", "-i", str(srt)]
    cmd += ["-map", "0:v", "-map", "0:a"]
    for n in range(len(inputs)):
        cmd += ["-map", f"{n + 1}:0", f"-metadata:s:s:{n}", "language=eng"]
    subprocess.run([*cmd, "-c", "copy", str(path)], check=True)
    subtitle = Movie(path).subtitle
    assert subtitle is not None
    assert (subtitle.path, subtitle.index) == ((full, None) if external else (None, 3))


def test_looking_far_ahead_for_subtitles(session, movie, monkeypatch, tmp_path):
    """The player does this before it starts, if nobody speaks for a while."""
    monkeypatch.setattr(session_module, "AHEAD", 1)
    session.segment(0)
    assert "Line " in session.subtitles(6)
    assert session._ready == {0, 1}  # the video in between isn't kept
    assert times(frames(session, 2, tmp_path))[0] == pytest.approx(movie.segments.starts[2] + 10, abs=0.02)


def test_the_last_line_before_a_silence_is_not_lost(session, monkeypatch):
    monkeypatch.setattr(session_module, "AHEAD", 0)
    session.segment(0)  # 0 to 7 s; ffmpeg pauses here
    assert "Line 0\n" in session.subtitles(0) and "Line 1\n" in session.subtitles(0)


def test_subtitles_with_several_lines(session):
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"WEBVTT\n\n00:01.000 --> 00:02.000\nOne\ntwo\n\n00:03.000 --> 00:04.000\nThree\n")
    os.close(write_fd)
    session._read_subtitles(read_fd)
    assert {line.text for line in session._lines} == {"One\ntwo", "Three"}


def test_a_superseded_request_gives_up(session):
    session.init()
    with session._changed:
        old = session._run
        session._start(5)
        with pytest.raises(Unavailable):
            session._wait(lambda: False, old)


def test_closing_leaves_nothing_behind(movie, tmp_path):
    s = Session(movie, tmp_path)
    s.segment(0)
    assert s._run is not None
    process = s._run.process
    s.close()
    process.wait(5)
    time.sleep(0.2)
    assert not list(tmp_path.iterdir())
    with pytest.raises(Unavailable):
        s.segment(1)


@pytest.fixture
def url(library, tmp_path):
    app = App(Library([library], min_bytes=0), tmp_path)
    server = Server(("127.0.0.1", 0), app)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()
    app.close()


def get(url, **headers):
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as r:
        return r.status, r.read()


def test_ffmpeg_plays_the_whole_stream(url, library):
    (entry,) = scan(library, min_bytes=0).videos
    assert entry.title == "Test Movie (2020)"
    start = get(url)[1].decode()
    assert "Test Movie (2020)" in start
    page = get(f"{url}/watch/{entry.ident}")[1].decode()
    assert "DTS 5.1 (converted to AC-3 5.1) · English subtitles" in page
    master = page.split('data-src="')[1].split('"')[0]
    text = get(url + master)[1].decode()
    assert 'CHANNELS="6"' in text and ",ac-3" in text and "avc1." in text
    cmd = ["ffmpeg", "-v", "error", "-i", url + master, "-map", "0:v", "-map", "0:a", "-f", "null", "-"]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert (result.returncode, result.stderr) == (0, "")
    base = url + master.rsplit("/", 1)[0]
    assert len(get(f"{base}/0.m4s", Range="bytes=0-99")[1]) == 100
    assert get(f"{base}/0.vtt")[1].startswith(b"WEBVTT\nX-TIMESTAMP-MAP")


@pytest.mark.parametrize(
    "path",
    [
        "/nope",
        "/folder/0000000000000000",
        "/search/0000000000000000?q=a",
        "/watch/0000000000000000",
        "/play/0000000000000000/abcdefgh/0.m4s",
        "/../../etc/passwd",
    ],
)
def test_unknown_addresses(url, path):
    with pytest.raises(urllib.error.HTTPError) as e:
        get(url + path)
    assert e.value.code == 404


def test_the_player_page_knows_the_position(url, library):
    (entry,) = scan(library, min_bytes=0).videos

    def post(ident, body):
        with urllib.request.urlopen(f"{url}/position/{ident}", data=body, timeout=5) as r:
            return r.status

    assert 'data-resume="0.0"' in get(f"{url}/watch/{entry.ident}")[1].decode()
    assert post(entry.ident, b"30.5 60.0") == 204
    assert 'data-resume="25.5"' in get(f"{url}/watch/{entry.ident}")[1].decode()
    for ident, body in ((entry.ident, b"x y"), (entry.ident, b"nan 60"), ("0" * 16, b"30 60")):
        with pytest.raises(urllib.error.HTTPError) as e:
            post(ident, body)
        assert e.value.code == 400
