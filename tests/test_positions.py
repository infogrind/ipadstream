import pytest

from ipadstream.positions import Positions


def test_positions_survive_a_restart(tmp_path):
    file = tmp_path / "positions.json"
    Positions(file).update("a", 100, 1000)
    again = Positions(file)
    assert again.resume_at("a") == 95
    assert again.resume_at("b") == 0


def test_start_and_end_are_not_remembered():
    positions = Positions()
    for seconds in (3, 960, 1000):
        positions.update("a", 500, 1000)
        positions.update("a", seconds, 1000)
        assert positions.resume_at("a") == 0


@pytest.mark.parametrize(("seconds", "duration"), [(float("nan"), 10), (5, float("inf")), (-1, 10), (50, 10)])
def test_nonsense_is_refused(seconds, duration):
    with pytest.raises(ValueError):
        Positions().update("a", seconds, duration)


@pytest.mark.parametrize("content", ["{", "[]", '{"a": "x"}', '{"a": null}'])
def test_a_damaged_file_is_set_aside(tmp_path, content):
    file = tmp_path / "positions.json"
    file.write_text(content)
    positions = Positions(file)
    positions.update("a", 100, 1000)
    assert Positions(file).resume_at("a") == 95
    assert (tmp_path / "positions.damaged").read_text() == content


def test_works_without_a_writable_folder(tmp_path):
    positions = Positions(tmp_path / "missing" / "positions.json")
    positions.update("a", 100, 1000)
    assert positions.resume_at("a") == 95
