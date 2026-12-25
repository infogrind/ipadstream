import json

import pytest

from ipadstream import fmp4, mkv, playlist
from ipadstream.media import (
    Audio,
    Media,
    MediaError,
    Subtitle,
    Video,
    check_video,
    external_subtitles,
    parse_ffprobe,
    pick_audio,
    pick_subtitle,
)
from ipadstream.mkv import Index, Keyframe


def media(*audio, subtitles=(), video=None):
    return Media(video, tuple(audio), tuple(subtitles))


def test_index_lists_all_keyframes(movie_file):
    index = mkv.read_index(movie_file)
    assert [round(k.time, 1) for k in index.keyframes] == [0, 2.5, 7, 9, 14, 21.3, 22, 29, 33.7, 41, 47, 48, 55]
    assert index.duration == pytest.approx(60, abs=0.2)
    assert [k.offset for k in index.keyframes] == sorted(k.offset for k in index.keyframes)


@pytest.mark.parametrize("data", [b"", b"not a movie at all", b"\x1a\x45\xdf\xa3\x80", b"\x1a\x45\xdf\xa3\xff\xff"])
def test_damaged_files_are_reported(tmp_path, data):
    path = tmp_path / "bad.mkv"
    path.write_bytes(data)
    with pytest.raises(mkv.MkvError):
        mkv.read_index(path)


def test_segments_start_at_keyframes_and_cover_the_movie():
    index = Index(30.0, tuple(Keyframe(t, int(t * 1000)) for t in (0.0, 2.0, 7.0, 9.0, 13.5, 29.5)))
    segments = playlist.plan(index, 30_000)
    assert segments.starts == (0.0, 7.0, 13.5)  # 29.5 would leave a tiny last segment
    assert sum(segments.durations) == pytest.approx(30.0)
    assert segments.peak_bitrate == 8000


def test_segment_lookup_tolerates_rounded_times():
    segments = playlist.Segments((0.0, 7.007), (7.007, 5.0), 1)
    assert [segments.at(t) for t in (0.0, 6.9, 7.0068, 7.1)] == [0, 0, 1, 1]


def test_playlist_is_complete_from_the_start():
    text = playlist.media(playlist.Segments((0.0, 6.5), (6.5, 3.0), 1), "m4s", init="init.mp4")
    assert "#EXT-X-TARGETDURATION:7\n" in text
    assert text.endswith("#EXTINF:3.000,\n1.m4s\n#EXT-X-ENDLIST\n")


def test_vtt_segment_has_only_visible_lines():
    lines = [playlist.Line(1, 2, "a"), playlist.Line(5, 8, "b"), playlist.Line(3601.5, 3602, "c")]
    text = playlist.vtt(lines, 6, 12)
    assert "00:00:05.000 --> 00:00:08.000\nb" in text
    assert "\na\n" not in text
    assert "01:00:01.500 --> 01:00:02.000\nc" in playlist.vtt(lines, 3600, 3610)


def test_parse_vtt_block():
    assert playlist.parse_vtt_block("01:01.500 --> 01:02.000 align:left\nHi\nthere\n") == (
        playlist.Line(61.5, 62, "Hi\nthere")
    )
    assert playlist.parse_vtt_block("WEBVTT\n") is None


def test_audio_choice():
    dts = Audio(1, "dts", 6, "eng")
    ac3 = Audio(2, "ac3", 6, "eng")
    stereo = Audio(3, "aac", 2, "eng", default=True)
    truehd = Audio(4, "truehd", 8, "eng", default=True)
    comment = Audio(5, "ac3", 6, "eng", commentary=True)
    german = Audio(6, "eac3", 6, "ger", default=True)
    assert pick_audio(media(german, stereo, dts, comment)) == dts
    assert pick_audio(media(truehd, dts, ac3)) == ac3  # same 5.1 without conversion
    assert pick_audio(media(german)) == german
    with pytest.raises(MediaError):
        pick_audio(media())


def test_subtitle_choice():
    pgs = Subtitle("hdmv_pgs_subtitle", "eng", index=2)
    sdh = Subtitle("subrip", "eng", sdh=True, index=3)
    plain = Subtitle("ass", "eng", index=4)
    forced = Subtitle("subrip", "eng", forced=True, index=5)
    german = Subtitle("subrip", "ger", index=6)
    assert pick_subtitle(media(subtitles=(pgs, forced, sdh, plain, german))) == plain
    assert pick_subtitle(media(subtitles=(pgs, sdh))) == sdh
    assert pick_subtitle(media(subtitles=(pgs, forced, german))) is None


def test_unmarked_forced_subtitles_are_skipped():
    """As in The Return of the King: the first English track has only the Elvish."""
    sparse = Subtitle("subrip", "eng", index=2, lines=6)
    full = Subtitle("subrip", "eng", index=3, lines=1500)
    sdh = Subtitle("subrip", "eng", sdh=True, index=4, lines=1900)
    unknown = Subtitle("subrip", "eng", index=5)
    assert pick_subtitle(media(subtitles=(sparse, full, sdh))) == full
    assert pick_subtitle(media(subtitles=(sparse, sdh))) == sdh
    assert pick_subtitle(media(subtitles=(sparse,))) == sparse
    assert pick_subtitle(media(subtitles=(unknown, full))) == unknown


def test_line_counts_from_mkvmerge_statistics():
    streams = [
        {"index": 1, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"NUMBER_OF_FRAMES-eng": "12"}},
        {"index": 2, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"NUMBER_OF_FRAMES": "900"}},
        {"index": 3, "codec_type": "subtitle", "codec_name": "subrip"},
    ]
    assert [s.lines for s in parse_ffprobe(json.dumps({"streams": streams})).subtitles] == [12, 900, None]


def test_external_subtitles(tmp_path):
    movie = tmp_path / "Movie.mkv"
    for name in ("Movie.srt", "Movie.en.sdh.srt", "Movie.de.srt", "Other.srt"):
        (tmp_path / name).write_text("")
    found = external_subtitles(movie)
    assert {(s.path.name, s.sdh) for s in found if s.path} == {("Movie.srt", False), ("Movie.en.sdh.srt", True)}


def test_ffprobe_parsing_skips_cover_art_and_spots_atmos():
    streams = [
        {"index": 0, "codec_type": "video", "codec_name": "png", "disposition": {"attached_pic": 1}},
        {"index": 1, "codec_type": "video", "codec_name": "hevc", "pix_fmt": "yuv420p10le", "avg_frame_rate": "25/1"},
        {"index": 2, "codec_type": "audio", "codec_name": "eac3", "profile": "Dolby Digital Plus + Dolby Atmos"},
    ]
    info = parse_ffprobe(json.dumps({"streams": streams}))
    assert info.video is not None and info.video.index == 1 and info.video.frame_rate == 25
    assert info.audio[0].atmos


def test_ten_bit_h264_is_refused():
    with pytest.raises(MediaError, match="ipadmp4"):
        check_video(media(video=Video(0, "h264", "yuv420p10le", 1, 1)))


def _box(kind, payload):
    return (len(payload) + 8).to_bytes(4, "big") + kind + payload


@pytest.mark.parametrize(
    ("kind", "config", "expected"),
    [
        (b"avcC", bytes([1, 0x64, 0, 0x29, 0xFF]), "avc1.640029"),
        (b"hvcC", bytes([1, 0x02, 0x20, 0, 0, 0, 0x90, 0, 0, 0, 0, 0, 153, 0]), "hvc1.2.4.L153.90"),
    ],
)
def test_video_codec_names(kind, config, expected):
    data = _box(b"stsd", bytes(8) + _box(b"avc1", bytes(78) + _box(kind, config)))
    for outer in (b"stbl", b"minf", b"mdia", b"trak", b"moov"):
        data = _box(outer, data)
    assert fmp4.video_codec(data) == expected


def test_damaged_boxes_do_not_loop_forever():
    with pytest.raises(fmp4.Fmp4Error):
        list(fmp4.boxes(b"\0\0\0\0moov" + bytes(20)))


def test_master_playlist_declares_sound_and_subtitles():
    segments = playlist.Segments((0.0,), (6.0,), 5000)

    def master(frame_rate=24000 / 1001, subtitles=True):
        return playlist.master(
            segments,
            codecs="avc1.640029,ec-3",
            width=1920,
            height=800,
            frame_rate=frame_rate,
            channels="16/JOC",
            video_range="SDR",
            subtitles=subtitles,
        )

    text = master()
    assert ",FRAME-RATE=23.976" in text and "FRAME-RATE" not in master(frame_rate=0.0)
    assert 'CHANNELS="16/JOC"' in text and 'SUBTITLES="subs"' in text and "CLOSED-CAPTIONS=NONE" in text
    assert "SUBTITLES" not in master(subtitles=False)
