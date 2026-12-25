from ipadstream.cli import cache_folder


def test_leftovers_are_deleted_but_nothing_else(tmp_path):
    crashed = tmp_path / "ipadstream-crashed"
    (crashed / "session-1").mkdir(parents=True)
    (crashed / "session-1" / "5.m4s").write_bytes(b"x")
    (crashed / "in-use").touch()
    foreign = tmp_path / "ipadstream-notes"
    foreign.mkdir()

    with cache_folder(tmp_path) as running:
        assert not crashed.exists()
        with cache_folder(tmp_path) as second:  # another server, started meanwhile
            assert running.exists() and second != running
        assert running.exists() and not second.exists()
    assert list(tmp_path.iterdir()) == [foreign]
