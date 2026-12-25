import os
import time

import pytest

from ipadstream import library as library_module
from ipadstream.library import Folder, Library, scan
from ipadstream.server import App, folder_page


@pytest.fixture
def tree(tmp_path):
    names = ["Movies/Heat (1995)/heat.1080p.mkv", "Movies/Amélie (2001)/a.mkv", "Movies/@eaDir/x.mkv"]
    names += ["Movies/Heat (1995)/._heat.mkv", "Movies/Empty/notes.txt", "TV/The Shield/Season 10/s10e01.mkv"]
    names += ["TV/The Shield/Season 10/s10e02.mkv", "TV/The Shield/Season 2/s02e10 Pilot.mkv"]
    names += ["TV/The Shield/Season 2/s02e9.avi", "TV/Heat Wave/one.mkv", "TV/Heat Wave/two.mkv"]
    for name in names:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"12345")
    (tmp_path / "Movies/Heat (1995)/sample.mkv").write_bytes(b"1")
    return tmp_path


def ready(*roots, min_bytes=5):
    lib = Library(roots, min_bytes)
    assert lib.scanned.wait(5)
    return lib


def test_a_folder_with_one_video_becomes_that_video(tree):
    movies = scan(tree / "Movies", min_bytes=5)
    assert [(v.title, v.detail) for v in movies.videos] == [
        ("Amélie (2001)", "a.mkv"),
        ("Heat (1995)", "heat.1080p.mkv"),
    ]
    assert movies.folders == []


def test_folders_can_be_entered_and_sort_naturally(tree):
    lib = ready(tree / "Movies", tree / "TV")
    assert [f.name for f in lib.top.folders] == ["Movies", "TV"]
    shield = lib.top.folders[1].folders[1]
    assert [f.name for f in shield.folders] == ["Season 2", "Season 10"]
    season = shield.folders[0]
    assert [(v.title, v.playable) for v in season.videos] == [("s02e9", False), ("s02e10 Pilot", True)]
    assert [f.name for f in season.trail()] == ["Library", "TV", "The Shield", "Season 2"]


def test_a_single_library_folder_is_the_start_page(tree):
    assert ready(tree / "TV").top.name == "TV"


def test_breadcrumbs_start_at_the_top():
    top = Folder("top", "Library", None)
    shows = Folder("1" * 16, "TV Shows", top)
    show = Folder("2" * 16, "Narcos Mexico", shows)
    nav = folder_page(show).decode().split("<nav>")[1].split("</nav>")[0]
    assert nav == f'<a href="/">Library</a> › <a href="/folder/{"1" * 16}">TV Shows</a> › Narcos Mexico'
    assert "<nav></nav>" in folder_page(top).decode()


def test_search_box_only_for_long_lists(tmp_path):
    def page(count):
        folder = Folder("top", "Shows", None)
        folder.folders = [Folder(f"{n:016x}", f"Show {n}", folder) for n in range(count)]
        return folder_page(folder).decode()

    assert "hidden>" in page(20)
    assert "hidden>" not in page(21)


def test_rescans_only_when_asked_and_old(tmp_path, monkeypatch):
    (tmp_path / "one.mkv").write_bytes(b"12345")
    lib = ready(tmp_path)
    (tmp_path / "two.mkv").write_bytes(b"12345")
    lib.refresh()
    time.sleep(0.2)
    assert len(lib.videos) == 1  # the last scan is recent
    monkeypatch.setattr(library_module, "RESCAN_SECONDS", 0)
    lib.refresh()
    time.sleep(0.3)
    assert len(lib.videos) == 2


def test_a_missing_disk_keeps_its_list(tree, monkeypatch):
    lib = ready(tree / "Movies", tree / "TV")
    before = set(lib.videos)
    (tree / "TV").rename(tree / "away")
    monkeypatch.setattr(library_module, "RESCAN_SECONDS", 0)
    time.sleep(0.1)
    lib.refresh()
    time.sleep(0.3)
    assert set(lib.videos) == before


def test_a_replaced_file_is_read_again(library, tmp_path):
    app = App(ready(library, min_bytes=0), tmp_path)
    (entry,) = app.library.videos.values()
    first = app.movie(entry)
    assert app.movie(entry) is first
    stat = entry.path.stat()
    os.utime(entry.path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1))
    assert app.movie(entry) is not first
