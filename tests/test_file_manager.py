import errno
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Thread

import pytest

from app.services import file_manager
from app.services.file_manager import (
    append_extension, finished_downloads, publish_outputs, replace_file_with_retry, sanitize_filename, unique_output_stem,
)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('Видео: обзор / тест?*', "Видео_ обзор _ тест__"),
        ("  нормальное   имя.  ", "нормальное имя"),
        ("CON", "_CON"),
        ("<>:\"/\\|?*", "_________"),
    ],
)
def test_sanitize_filename(source: str, expected: str) -> None:
    assert sanitize_filename(source) == expected


def test_sanitize_filename_uses_fallback_for_empty_value() -> None:
    assert sanitize_filename("...", fallback="файл") == "файл"


def test_sanitize_filename_limits_length() -> None:
    assert len(sanitize_filename("а" * 300)) == 180


def test_unique_output_stem_does_not_overwrite_existing_file(tmp_path) -> None:
    (tmp_path / "Видео.mp4").write_bytes(b"existing")
    assert unique_output_stem(tmp_path, "Видео").name == "Видео (2)"


def test_only_finished_container_is_a_download_result(tmp_path):
    for name in ("media.f720.mp4", "media.mp4.part", "media.mp4.ytdl", "media.mp4.part-Frag2",
                 "media.mp4.part-b0-4096-Frag8", "media.temp.mp4", "media.part", "other.mp4"):
        (tmp_path / name).write_bytes(b"partial")
    assert finished_downloads(tmp_path / "media") == []
    path = tmp_path / "media.mp4"
    path.touch()
    assert finished_downloads(tmp_path / "media") == []
    path.write_bytes(b"finished")
    assert finished_downloads(tmp_path / "media") == [path]


def test_dots_in_titles_do_not_remove_the_counter_or_truncate_the_name(tmp_path):
    (tmp_path / "Урок 1.2 - транскрибация.txt").write_text("original", encoding="utf-8")
    stem = unique_output_stem(tmp_path, "Урок 1.2 - транскрибация", (".md", ".txt"))
    assert append_extension(stem, ".md").name == "Урок 1.2 - транскрибация (2).md"
    assert append_extension(stem, ".txt").name == "Урок 1.2 - транскрибация (2).txt"


def test_concurrent_publications_cannot_replace_each_other(tmp_path, monkeypatch):
    rendezvous = Barrier(4)
    original = file_manager._place_exclusive

    def simultaneous(source, destination):
        if destination.name == "Урок 1.2.md":
            rendezvous.wait(timeout=5)
        return original(source, destination)

    def publish(number):
        sources = {ext: tmp_path / f"{number}{ext}" for ext in (".md", ".txt")}
        for path in sources.values():
            path.write_text(str(number), encoding="utf-8")
        with publish_outputs(tmp_path, "Урок 1.2", sources) as files:
            return files

    monkeypatch.setattr(file_manager, "_place_exclusive", simultaneous)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(publish, range(4)))
    assert len({path for files in results for path in files}) == 8
    for number, (md, txt) in enumerate(results):
        assert md.stem == txt.stem
        assert md.read_text(encoding="utf-8") == txt.read_text(encoding="utf-8") == str(number)


def test_late_collision_on_second_file_retries_both_under_same_number(tmp_path, monkeypatch):
    original = file_manager._place_exclusive
    other = tmp_path / "Урок.txt"
    sources = {ext: tmp_path / f"text{ext}" for ext in (".md", ".txt")}
    for source in sources.values():
        source.write_bytes(b"ours")

    def collide(source, destination):
        if destination == other:
            destination.write_bytes(b"existing")
        return original(source, destination)

    monkeypatch.setattr(file_manager, "_place_exclusive", collide)
    with publish_outputs(tmp_path, "Урок", sources) as files:
        assert [p.name for p in files] == ["Урок (2).md", "Урок (2).txt"]
    assert all(p.read_bytes() == b"ours" for p in files)
    assert other.read_bytes() == b"existing"
    assert not (tmp_path / "Урок.md").exists()


def test_replaced_file_is_not_returned_or_deleted_as_our_output(tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"our file")
    with pytest.raises(OSError, match="заменён"):
        with publish_outputs(tmp_path, "Урок", {".mp4": source}) as files:
            files[0].rename(tmp_path / "renamed.mp4")
            files[0].write_bytes(b"replacement")
    assert files[0].read_bytes() == b"replacement"
    assert (tmp_path / "renamed.mp4").read_bytes() == b"our file"


@pytest.mark.skipif(os.name != "nt", reason="В Windows читатель временно блокирует переименование")
def test_rollback_waits_for_temporary_windows_read_lock(tmp_path, monkeypatch):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"our file")
    with pytest.raises(RuntimeError, match="cancel"):
        with publish_outputs(tmp_path, "Урок", {".mp4": source}) as files:
            reader = files[0].open("rb")
            monkeypatch.setattr(file_manager.time, "sleep", lambda _: reader.close())
            raise RuntimeError("cancel")
    assert reader.closed
    assert not files[0].exists()


@pytest.mark.parametrize("interrupt", [True, False])
def test_cross_volume_copy_is_staged_before_publication(tmp_path, monkeypatch, interrupt):
    source = tmp_path / "work.mp4"
    source.write_bytes(b"finished")
    destination = tmp_path / "Видео.mp4"
    original = file_manager._place_exclusive

    def other_volume(path, target):
        if path == source:
            raise OSError(errno.EXDEV, "different volume")
        return original(path, target)

    def copy(path, target):
        target.write_bytes(b"partial")
        assert not destination.exists()
        if interrupt:
            raise OSError(errno.ENOSPC, "disk full")
        target.write_bytes(path.read_bytes())

    monkeypatch.setattr(file_manager, "_place_exclusive", other_volume)
    monkeypatch.setattr(file_manager.shutil, "copy2", copy)
    if interrupt:
        with pytest.raises(OSError), publish_outputs(tmp_path, "Видео", {".mp4": source}):
            pytest.fail("Incomplete file was published")
        assert list(tmp_path.iterdir()) == [source]
    else:
        with publish_outputs(tmp_path, "Видео", {".mp4": source}) as paths:
            assert paths == [destination]
        assert destination.read_bytes() == b"finished"
        assert set(tmp_path.iterdir()) == {source, destination}


@pytest.mark.skipif(os.name != "nt", reason="Проверяет блокировку переименования в Windows")
def test_atomic_replace_waits_for_a_real_windows_reader(monkeypatch, tmp_path):
    destination = tmp_path / "state.json"
    source = tmp_path / "state.json.tmp"
    destination.write_text("old")
    source.write_text("new")
    opened, release, closed = Event(), Event(), Event()

    def reader():
        with destination.open("rb"):
            opened.set()
            assert release.wait(3)
        closed.set()

    worker = Thread(target=reader, daemon=True)
    worker.start()
    assert opened.wait(3)
    pauses = []

    def pause(seconds):
        pauses.append(seconds)
        release.set()
        assert closed.wait(3)

    monkeypatch.setattr("app.services.file_manager.time.sleep", pause)
    try:
        replace_file_with_retry(source, destination)
    finally:
        release.set()
        worker.join(timeout=3)
    assert pauses
    assert destination.read_text() == "new"
    assert not source.exists()


def test_atomic_replace_keeps_previous_state_when_access_remains_denied(monkeypatch, tmp_path):
    destination = tmp_path / "state.json"
    source = tmp_path / "state.json.tmp"
    destination.write_text("old")
    source.write_text("new")
    calls = []

    def denied(*args):
        calls.append(args)
        raise PermissionError("locked")

    monkeypatch.setattr("app.services.file_manager.os.replace", denied)
    monkeypatch.setattr("app.services.file_manager.time.sleep", lambda _: None)
    with pytest.raises(PermissionError):
        replace_file_with_retry(source, destination)
    assert len(calls) == 6
    assert source.read_text() == "new"
    assert destination.read_text() == "old"
