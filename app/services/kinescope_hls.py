from __future__ import annotations

import logging
import os
from copy import copy
from pathlib import Path
from threading import current_thread

from yt_dlp import YoutubeDL
from yt_dlp.downloader import get_suitable_downloader
from yt_dlp.downloader.hls import HlsFD
from yt_dlp.utils import DownloadError

from app.config import YTDLP_CONCURRENT_FRAGMENTS
from app.services.kinescope_ranges import KinescopeRangeError, is_kinescope_cdn_url


logger = logging.getLogger(__name__)
MAX_BATCH_BYTES = 8 * 1024 * 1024


def is_fragment_timeout(message: str) -> bool:
    error = message.lower().partition("[download] got error:")[2]
    return any(marker in error for marker in ("curl: (28)", "operation too slow", "timed out"))


def _batch_ranges(fragments: list[dict]) -> list[dict]:
    """Объединяет только соседние байты одного объекта, сохраняя исходные номера."""
    batches: list[dict] = []
    for fragment in fragments:
        span = fragment["byte_range"]
        if batches and batches[-1]["url"] == fragment["url"]:
            previous = batches[-1]["byte_range"]
            if previous["end"] == span["start"] and span["end"] - previous["start"] <= MAX_BATCH_BYTES:
                previous["end"] = span["end"]
                batches[-1]["frag_index"] = fragment["frag_index"]
                continue
        batches.append({**fragment, "byte_range": span.copy()})
    return batches


def _can_batch(fragments: list[dict], tmpfilename: str) -> bool:
    if not all(
        item.get("decrypt_info", {}).get("METHOD") == "NONE"
        and is_kinescope_cdn_url(item["url"])
        and (span := item.get("byte_range")) and 0 <= span["start"] < span["end"]
        for item in fragments
    ):
        return False
    # При обновлении продолжаем уже начатые одиночные фрагменты в старом формате.
    path = Path(tmpfilename)
    return not any(path.parent.glob(f"{path.name}-Frag*"))


def _range_prefix_index(fragments: list[dict], size: int) -> int | None:
    """Находит границу сохранённого файла в открытом плейлисте диапазонов."""
    if not all(
        fragment.get("byte_range") and fragment["decrypt_info"]["METHOD"] == "NONE"
        for fragment in fragments
    ):
        return None

    offset = 0
    for fragment in fragments:
        byte_range = fragment["byte_range"]
        offset += byte_range["end"] - byte_range["start"]
        if offset == size:
            return fragment["frag_index"]
        if offset > size:
            break
    return 0


def _account_for_saved_fragment(status: dict) -> None:
    # Для готового фрагмента yt-dlp передаёт только total_bytes. Без этой
    # поправки счётчик докачки не видит блоков, уже полученных вне очереди.
    if status["status"] == "finished" and "downloaded_bytes" not in status and status.get("total_bytes"):
        status["downloaded_bytes"] = status["total_bytes"]


class _AssemblyStream:
    """Записывать и закрывать общую дорожку должен только поток сборки."""

    def __init__(self, stream):
        self._stream = stream
        self._owner = current_thread()

    def close(self):
        # При исчерпании попыток yt-dlp закрывает поток из сетевого потока.
        # Сборщик ещё должен дописать предыдущие блоки и получить саму ошибку.
        if current_thread() is self._owner:
            self._stream.close()

    def __getattr__(self, name):
        return getattr(self._stream, name)


class _ResumableHlsFD(HlsFD):
    batch_ranges = True
    _ranges: dict[int, dict] | None = None
    _sizes: dict[int, int]
    _track_size: int | None = None

    def _hook_progress(self, status, info_dict):
        if self._track_size and status["status"] == "downloading":
            # Оценка по средней длине частей скачет при параллельной загрузке.
            status = {**status, "total_bytes": self._track_size}
        super()._hook_progress(status, info_dict)

    def _download_fragment(self, ctx, *args, **kwargs):
        index = ctx["fragment_index"]
        original = ctx["tmpfilename"]
        if self._ranges is not None:
            # У блока должны быть свои границы даже при совпадении номера с одиночным фрагментом.
            span = self._ranges[index]
            ctx["tmpfilename"] = f'{original}-b{span["start"]}-{span["end"]}'
        try:
            expected = self._sizes.get(index)
            if not expected:
                return super()._download_fragment(ctx, *args, **kwargs)
            # yt-dlp считает любой файл без .part готовым. Проверяем и старый формат
            # до чтения с диска, чтобы повторить только повреждённый фрагмент.
            name = f'{ctx["tmpfilename"]}-Frag{index}'
            if os.path.isfile(name) and os.path.getsize(name) != expected:
                self.try_remove(name)
            partial = self.temp_name(name)
            if partial != name and self.filesize_or_none(partial) >= expected:
                # Смещение уже за концом диапазона. Завершение записи не подтверждено.
                self.try_remove(partial)
            try:
                return super()._download_fragment(ctx, *args, **kwargs)
            except DownloadError as exc:
                # Сервер иногда перестаёт отвечать только на запрос остатка.
                # После обычной докачки делаем один запрос блока с начала.
                if (self._ranges is None or not ctx["dl"].params.get("retries") or not is_fragment_timeout(str(exc))
                        or partial == name or not 0 < self.filesize_or_none(partial) < expected):
                    raise
            logger.info("Kinescope: повторяем зависший блок %d целиком без перезапуска дорожки", index)
            # Сетевой загрузчик общий для всех потоков. Отключаем докачку
            # и дополнительные повторы только у копии для этого запроса.
            shared = ctx["dl"]
            ctx["dl"] = copy(shared)
            ctx["dl"].params = {**shared.params, "continuedl": False, "retries": 0}
            try:
                return super()._download_fragment(ctx, *args, **kwargs)
            finally:
                ctx["dl"] = shared
        finally:
            ctx["tmpfilename"] = original

    def _read_fragment(self, ctx):
        data = super()._read_fragment(ctx)
        expected = self._sizes.get(ctx["fragment_index"])
        if expected and data is not None and len(data) != expected:
            self.try_remove(ctx["fragment_filename_sanitized"])
            self.report_error("Incomplete read of Kinescope fragment")
        return data

    def _start_frag_download(self, ctx, info_dict):
        # Разбираем плейлист с начала: так yt-dlp вычисляет смещения всех
        # диапазонов и один раз учитывает инициализацию дорожки.
        ctx["saved_fragment_index"] = ctx["fragment_index"]
        ctx["fragment_index"] = 0

    def download_and_append_fragments(self, ctx, fragments, info_dict, **kwargs):
        saved_index = ctx.pop("saved_fragment_index")
        stream = ctx["dest_stream"]
        if not fragments or not ctx["total_frags"]:
            stream.close()
            self.report_error("HLS playlist contains no media fragments")
            return False
        size = stream.seek(0, os.SEEK_END)
        index = saved_index if size and 0 < saved_index <= fragments[-1]["frag_index"] else 0
        if size:
            checked_index = _range_prefix_index(fragments, size)
            if checked_index is not None:
                index = checked_index
            if index == 0:
                # Длина не соответствует целому префиксу. Готовые отдельные
                # фрагменты и другая дорожка остаются пригодны к повтору.
                stream.truncate(0)
                size = 0
                logger.warning(
                    "Не удалось подтвердить границу сохранённой дорожки Kinescope. Повторяем сборку дорожки"
                )
            elif index != saved_index:
                logger.info("Восстановили индекс дорожки Kinescope по сохранённым байтам: %s", index)

        ctx["fragment_index"] = index
        ctx["complete_frags_downloaded_bytes"] = size
        ctx["dest_stream"] = _AssemblyStream(stream)
        remaining = [fragment for fragment in fragments if fragment["frag_index"] > index]
        if (self.batch_ranges and remaining and not kwargs and not info_dict.get("is_live")
                and _can_batch(fragments, ctx["tmpfilename"])):
            self._track_size = sum(f["byte_range"]["end"] - f["byte_range"]["start"] for f in fragments)
            remaining = _batch_ranges(remaining)
            self._ranges = {f["frag_index"]: f["byte_range"] for f in remaining}
            # Лимит относится к одному ролику. Остальные загрузчики сохраняют свои настройки.
            self.params = {**self.params, "concurrent_fragment_downloads": YTDLP_CONCURRENT_FRAGMENTS}
            logger.info("Kinescope: %d исходных фрагментов, %d запросов на оставшиеся %d байт",
                        len(fragments), len(remaining), self._track_size - size)
        self._sizes = {
            f["frag_index"]: span["end"] - span["start"]
            for f in remaining
            if (span := f.get("byte_range")) and f["decrypt_info"]["METHOD"] == "NONE"
            and 0 <= span["start"] < span["end"]
        }
        # Прогресс меняют сетевые потоки. Индекс для .ytdl меняется только
        # в потоке, который дописывает готовые фрагменты по порядку.
        progress = ctx.copy()
        progress["total_frags"] = index + len(remaining)
        ctx["dl"].add_progress_hook(_account_for_saved_fragment)
        ctx["started"] = super()._start_frag_download(progress, info_dict)
        try:
            return super().download_and_append_fragments(ctx, remaining, info_dict, **kwargs)
        finally:
            stream.close()


def configure_kinescope_hls_resume(ydl: YoutubeDL) -> None:
    """Подключает продолжение нативного HLS к одной загрузке Kinescope."""
    original_download = ydl.dl

    def download(name, info, subtitle=False, test=False):
        if (subtitle or test or name == "-" or not info.get("url")
                or get_suitable_downloader(info, ydl.params) is not HlsFD):
            return original_download(name, info, subtitle, test)

        for batch_ranges in (True, False):
            downloader = _ResumableHlsFD(ydl, ydl.params)
            downloader.batch_ranges = batch_ranges
            for hook in ydl._progress_hooks:
                downloader.add_progress_hook(hook)
            download_info = ydl._copy_infodict(info)
            if download_info.get("http_headers") is None:
                download_info["http_headers"] = ydl._calc_headers(download_info)
            try:
                return downloader.download(name, download_info)
            except KinescopeRangeError:
                if downloader._ranges is None:
                    raise
                logger.warning("Kinescope отклонил объединённый запрос. Продолжаем по исходным фрагментам")

    ydl.dl = download
