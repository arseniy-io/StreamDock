import errno
import os
import re
import shutil
import tempfile
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path


WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
}


def replace_file_with_retry(source: Path, destination: Path) -> None:
    """Обновляет файл атомарно, пережидая короткую блокировку чтения в Windows."""
    for attempt in range(6):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(.05 * (attempt + 1))


def sanitize_filename(name: str, fallback: str = "video", max_length: int = 180) -> str:
    """Возвращает безопасное для Windows имя без пути и запрещённых символов."""
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    clean = re.sub(r"\s+", " ", clean).strip(" .")
    if not clean:
        clean = fallback

    stem = clean.split(".", 1)[0].upper()
    if stem in WINDOWS_RESERVED_NAMES:
        clean = f"_{clean}"

    clean = clean[:max_length].rstrip(" .")
    return clean or fallback


def append_extension(stem: Path, extension: str) -> Path:
    """Точки в названии ролика принадлежат имени, например «Урок 1.2»."""
    return stem.with_name(stem.name + extension)


def finished_downloads(stem: Path) -> list[Path]:
    """Шаблон загрузки выдаёт имя с одним расширением. Дорожки и части имеют дополнительные суффиксы."""
    return [
        path for path in stem.parent.iterdir()
        if path.stem == stem.name and path.suffix not in {"", ".part", ".ytdl", ".tmp"}
        and not path.is_symlink() and path.is_file() and path.stat().st_size > 0
    ]


def _available_stems(directory: Path, stem: str, extensions: tuple[str, ...]) -> Iterator[Path]:
    safe_stem = sanitize_filename(stem)
    counter = 1
    while True:
        candidate = directory / (safe_stem if counter == 1 else f"{safe_stem} ({counter})")
        if not any(os.path.lexists(append_extension(candidate, ext)) for ext in extensions):
            yield candidate
        counter += 1


def unique_output_stem(directory: Path, stem: str, extensions: tuple[str, ...] = (".mp4",)) -> Path:
    """Подбирает имя без резервирования. Для записи нужна проверка при создании."""
    return next(_available_stems(directory, stem, extensions))


def _place_exclusive(source: Path, destination: Path) -> os.stat_result:
    """Показывает готовый файл одним действием, если имя всё ещё свободно."""
    identity = source.stat()
    for attempt in range(10):
        try:
            if os.name == "nt":
                source.rename(destination)  # В Windows rename отказывает при совпадении имён.
            else:
                destination.hardlink_to(source)  # Временный источник удалит вызывающая сторона.
            return identity
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.25)


def _undo_publication(source: Path, destination: Path, identity: os.stat_result) -> None:
    for attempt in range(10):
        try:
            if not os.path.samestat(destination.lstat(), identity):
                return
            if os.name == "nt" and not source.exists():
                # Возвращаем файл в рабочую папку для повтора со следующим номером.
                destination.rename(source)
            else:
                destination.unlink()
            return
        except FileNotFoundError:
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.25)


def _stage_on_destination_disk(source: Path, directory: Path, staging: ExitStack) -> Path:
    """Между дисками перенос неатомарен. Копируем во временную папку рядом с результатом."""
    folder = staging.enter_context(tempfile.TemporaryDirectory(dir=directory, prefix=".save-"))
    local = Path(folder) / source.name
    shutil.copy2(source, local)
    return local


@contextmanager
def publish_outputs(
    directory: Path, stem: str, files: dict[str, Path], *, alternatives: tuple[str, ...] = (),
) -> Iterator[list[Path]]:
    """Сохраняет готовую группу под общим номером, при сбое откатывает только свои файлы."""
    directory = directory.resolve()
    sources = dict(files)
    extensions = tuple(dict.fromkeys((*files, *alternatives)))
    with ExitStack() as staging:
        for candidate in _available_stems(directory, stem, extensions):
            with ExitStack() as rollback:
                published = {}
                try:
                    for extension, source in sources.items():
                        destination = append_extension(candidate, extension)
                        try:
                            identity = _place_exclusive(source, destination)
                        except OSError as exc:
                            if exc.errno != errno.EXDEV:
                                raise
                            source = _stage_on_destination_disk(source, directory, staging)
                            sources[extension] = source
                            identity = _place_exclusive(source, destination)
                        rollback.callback(_undo_publication, source, destination, identity)
                        published[destination] = identity
                except FileExistsError:
                    # Другой процесс успел занять имя после проверки, в том числе у второго формата.
                    continue
                # Сначала проверяем файлы для записи в историю, затем ещё раз перед завершением.
                if any(not os.path.samestat(path.lstat(), stat) for path, stat in published.items()):
                    raise OSError("Итоговый файл заменён во время сохранения")
                yield list(published)
                if any(not os.path.samestat(path.lstat(), stat) for path, stat in published.items()):
                    raise OSError("Итоговый файл заменён во время сохранения")
                rollback.pop_all()
                return
