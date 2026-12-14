from __future__ import annotations

import json
import re
from pathlib import Path
from uuid import uuid4

from app.models.instagram_details import BundleFile, InstagramBundleState, InstagramParameters
from app.services.instagram import canonical_instagram_url
from app.services.instagram_details import atomic_text, build_details, build_source, empty_details, fenced_json, now_iso, sha256

STATE_NAME = "Состояние.md"
MAX_STATE_BYTES = 2 * 1024 * 1024


def safe_bundle_file(folder: Path, name: str) -> Path:
    if not name or Path(name).name != name or any(character in name for character in ("/", "\\", ":")) or name in {".", ".."}:
        raise ValueError("Некорректное имя файла комплекта")
    path = (folder / name).resolve()
    if not path.is_relative_to(folder.resolve()):
        raise ValueError("Файл находится вне папки комплекта")
    return path


def file_record(path: Path, role: str) -> BundleFile:
    return BundleFile(name=path.name, role=role, size=path.stat().st_size, sha256=sha256(path))


def record_file(state: InstagramBundleState, folder: Path, path: Path, role: str) -> None:
    path = path.resolve()
    if path.parent != folder.resolve() or not path.is_file():
        raise ValueError("Файл не принадлежит комплекту")
    state.files = [item for item in state.files if item.name != path.name]
    state.files.append(file_record(path, role))


def save_state(folder: Path, state: InstagramBundleState, *, write_card: bool = True) -> None:
    state.updated_at = now_iso()
    if write_card and state.parameters.include_details:
        card = safe_bundle_file(folder, "Ролик.md")
        registered = next((item for item in state.files if item.name == card.name and item.role == "metadata"), None)
        if card.exists() and (registered is None or sha256(card) != registered.sha256):
            raise ValueError("Карточка сведений изменена пользователем или создана вне сборки. Файл сохранён без замены")
        atomic_text(card, build_details(state))
        record_file(state, folder, card, "metadata")
    content = (f"# Состояние комплекта Instagram {state.shortcode}\n\n"
               f"Идентификатор сборки: {state.bundle_id}.\n\n"
               "Этот файл сохраняет выполненные этапы и хеши для возобновления. Его собственный хеш не хранится.\n\n"
               + fenced_json(state.model_dump(mode="json")))
    atomic_text(safe_bundle_file(folder, STATE_NAME), content)


def reserve_bundle(output_directory: Path, url: str, parameters: InstagramParameters, *, client_request_id: str | None = None) -> tuple[Path, InstagramBundleState]:
    source = empty_details(url)
    output_directory.mkdir(parents=True, exist_ok=True)
    while True:
        bundle_id = uuid4().hex
        folder = output_directory / f"Ролик Instagram {source.shortcode} {bundle_id}"
        try:
            folder.mkdir()
            break
        except FileExistsError:
            continue
    state = InstagramBundleState(bundle_id=bundle_id, client_request_id=client_request_id, canonical_url=source.canonical_url, shortcode=source.shortcode,
                                 requested_at=now_iso(), updated_at=now_iso(), parameters=parameters,
                                 details=source, stages={"video": "pending"},
                                 details_status="limited" if parameters.include_details else "disabled")
    # До первого DNS/HTTP-запроса. Ответ API уже может ссылаться на эту сборку.
    save_state(folder, state, write_card=False)
    return folder.resolve(), state


def load_state(folder: Path) -> InstagramBundleState:
    path = safe_bundle_file(folder, STATE_NAME)
    if not path.is_file() or path.stat().st_size > MAX_STATE_BYTES:
        raise ValueError("Состояние комплекта отсутствует или слишком большое")
    text = path.read_text(encoding="utf-8-sig")
    match = re.search(r"(?m)^(`{3,})json\n([\s\S]*?)^\1\s*$", text)
    if not match:
        raise ValueError("Не удалось прочитать состояние комплекта")
    state = InstagramBundleState.model_validate(json.loads(match[2]))
    canonical = canonical_instagram_url(state.canonical_url)
    expected_name = f"Ролик Instagram {state.shortcode} {state.bundle_id}"
    if (folder.name != expected_name or canonical != state.canonical_url
            or state.shortcode != canonical.rstrip("/").rsplit("/", 1)[-1]
            or state.details.canonical_url != canonical or state.details.shortcode != state.shortcode):
        raise ValueError("Состояние не соответствует выбранному ролику")
    for item in state.files:
        safe_bundle_file(folder, item.name)
    return state


def find_bundle(root: Path, bundle_id: str) -> tuple[Path, InstagramBundleState]:
    if not re.fullmatch(r"[a-f0-9]{32}", bundle_id):
        raise ValueError("Некорректный идентификатор сборки")
    folders = [folder.resolve() for folder in root.glob(f"Ролик Instagram * {bundle_id}")
               if folder.is_dir() and folder.resolve().parent == root.resolve()]
    if len(folders) != 1:
        raise FileNotFoundError("Комплект не найден")
    return folders[0], load_state(folders[0])


def verify_resume(folder: Path, state: InstagramBundleState) -> None:
    """Отсутствующий файл не доказывает этап; изменённый пользователем текст сохраняется."""
    valid_files = []
    for item in state.files:
        path = safe_bundle_file(folder, item.name)
        if not path.is_file() or not path.stat().st_size:
            state.stages[item.role] = "pending"
            continue
        digest = sha256(path)
        if digest != item.sha256 or path.stat().st_size != item.size:
            if item.role != "transcript":
                raise ValueError(f"Файл {item.name} изменён. Сборка сохранена; автоматическое возобновление остановлено")
            item.sha256 = digest
            item.size = path.stat().st_size
            item.user_edited = True
            state.perceptual_review = "Устарела после изменения транскрибации"
            warning = "Сохранена изменённая пользователем транскрибация; автоматическая замена отключена"
            if warning not in state.warnings:
                state.warnings.append(warning)
        valid_files.append(item)
    state.files = valid_files


def find_request_bundle(root: Path, client_request_id: str):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{8,64}", client_request_id):
        raise ValueError("Некорректный идентификатор запроса")
    matches = []
    for folder in root.glob("Ролик Instagram *"):
        if not folder.is_dir() or folder.resolve().parent != root.resolve() or not (folder / STATE_NAME).is_file():
            continue
        try:
            state = load_state(folder)
        except (OSError, ValueError):
            continue
        if state.client_request_id == client_request_id:
            matches.append((folder.resolve(), state))
    if len(matches) > 1:
        raise ValueError("Найдено несколько сборок одного запроса. Автоматический повтор остановлен")
    return matches[0] if matches else None


def find_media_bundles(root: Path, digest: str, size: int) -> list[dict]:
    """Ищет исходную папку загруженного файла по содержимому, не по имени."""
    matches = []
    for folder in root.glob("Ролик Instagram *"):
        if not folder.is_dir() or folder.resolve().parent != root.resolve():
            continue
        try:
            state = load_state(folder)
            for item in state.files:
                if item.role not in {"video", "audio"} or item.sha256 != digest or item.size != size:
                    continue
                path = safe_bundle_file(folder, item.name)
                if not path.is_file() or path.stat().st_size != size or sha256(path) != digest:
                    continue
                matches.append({"bundle_id": state.bundle_id, "folder_name": folder.name,
                                "filename": path.name, "modified_ms": path.stat().st_mtime_ns // 1_000_000})
        except (OSError, ValueError):
            continue
    return matches


def bundle_files(folder: Path, state: InstagramBundleState) -> list[Path]:
    # Первым остаётся медиа для совместимости с открытием папки и старым UI.
    priority = {"video": 0, "source": 1, "metadata": 2, "cover": 3, "audio": 4, "transcript": 5}
    files = [safe_bundle_file(folder, item.name) for item in sorted(state.files, key=lambda item: priority.get(item.role, 9))]
    return [path for path in files if path.is_file()] + [safe_bundle_file(folder, STATE_NAME)]


def transcript_edited(folder: Path, path: Path) -> None:
    state = load_state(folder)
    for item in state.files:
        if item.name == path.name and item.role == "transcript":
            item.sha256 = sha256(path)
            item.size = path.stat().st_size
            item.user_edited = True
            state.perceptual_review = "Устарела после изменения транскрибации"
            state.dates["Изменение транскрибации"] = now_iso()
            save_state(folder, state)
            return
    raise ValueError("Транскрибация не зарегистрирована в состоянии комплекта")
