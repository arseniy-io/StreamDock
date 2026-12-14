"""Разрешённые сведения одной публикации. Здесь нет cookies и сырых ответов страницы."""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, StrictInt, field_validator, model_validator

FieldStatus = Literal["available", "absent", "hidden", "unavailable", "error"]
FileRole = Literal["transcript", "source", "metadata", "state", "video", "audio", "cover", "other"]


class ObservedField(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: JsonValue = None
    status: FieldStatus = "unavailable"
    source: str = "yt-dlp"
    observed_at: str | None = None
    reason: str | None = "Источник не передал это поле"
    precision: str | None = None

    @model_validator(mode="after")
    def check_status(self):
        if self.status != "available" and self.value is not None:
            raise ValueError("Недоступное значение должно быть null")
        if self.status == "available" and self.value is None:
            raise ValueError("Доступное поле должно содержать значение")
        return self


class InstagramDetails(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: int = 1
    canonical_url: str
    shortcode: str
    fields: dict[str, ObservedField] = Field(default_factory=dict)


class PublicPerson(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    pk: str | None = Field(default=None, max_length=128)
    id: str | None = Field(default=None, max_length=128)
    username: str | None = Field(default=None, max_length=100)
    full_name: str | None = Field(default=None, max_length=300)


class PublicLocation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    pk: str | None = Field(default=None, max_length=128)
    id: str | None = Field(default=None, max_length=128)
    name: str | None = Field(default=None, max_length=300)
    city: str | None = Field(default=None, max_length=300)
    address: str | None = Field(default=None, max_length=1000)


class PublicAudioAsset(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    audio_id: str | None = Field(default=None, max_length=128)
    id: str | None = Field(default=None, max_length=128)
    title: str | None = Field(default=None, max_length=1000)
    display_artist: str | None = Field(default=None, max_length=300)
    original_audio_title: str | None = Field(default=None, max_length=1000)
    duration_in_ms: str | None = Field(default=None, max_length=32)


class PublicAudio(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    music: PublicAudioAsset | None = None
    original_sound: PublicAudioAsset | None = None


class BrowserInstagramDetails(BaseModel):
    """Маленький строго ограниченный контракт расширения, а не JSON всей страницы."""
    model_config = ConfigDict(extra="forbid", strict=True)
    canonical_url: str = Field(max_length=300)
    shortcode: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    observed_at: str = Field(max_length=40)
    post_id: str | None = Field(default=None, max_length=128)
    author_id: str | None = Field(default=None, max_length=128)
    username: str | None = Field(default=None, max_length=100)
    author_name: str | None = Field(default=None, max_length=300)
    verified: StrictBool | None = None
    description: str | None = Field(default=None, max_length=20_000)
    published_at: str | None = Field(default=None, max_length=40)
    like_count: StrictInt | None = Field(default=None, ge=0, le=10**15)
    comment_count: StrictInt | None = Field(default=None, ge=0, le=10**15)
    view_count: StrictInt | None = Field(default=None, ge=0, le=10**15)
    play_count: StrictInt | None = Field(default=None, ge=0, le=10**15)
    like_count_hidden: StrictBool | None = None
    cover_url: str | None = Field(default=None, max_length=4000)
    media_type: str | None = Field(default=None, max_length=60)
    coauthors: list[PublicPerson] | None = Field(default=None, max_length=100)
    tagged_users: list[PublicPerson] | None = Field(default=None, max_length=100)
    location: PublicLocation | Literal[""] | None = None
    audio: PublicAudio | None = None

    @field_validator("observed_at", "published_at")
    @classmethod
    def timezone_required(cls, value):
        if value is not None and datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is None:
            raise ValueError("Для даты необходим часовой пояс")
        return value


class InstagramTextOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    engine: Literal["whisper", "gigaam", "hybrid"] = "hybrid"
    model_name: Literal["tiny", "base", "small", "medium", "large-v3"] = "large-v3"
    language: Literal["auto", "ru", "en"] = "auto"
    formats: tuple[Literal["md", "txt", "srt", "vtt"], ...] = ("md",)
    include_timestamps: bool = True
    paragraphize: bool = True
    remove_short_fragments: bool = True
    custom_terms: tuple[str, ...] = Field(default=(), max_length=64)
    diarize_speakers: bool = False
    speaker_count: int | None = Field(default=None, ge=2, le=10)

    @field_validator("formats")
    @classmethod
    def nonempty_formats(cls, value):
        if not value:
            raise ValueError("Выберите формат текста")
        return tuple(dict.fromkeys(value))


class InstagramParameters(BaseModel):
    model_config = ConfigDict(extra="forbid")
    include_details: bool = False
    include_transcription: bool = False
    height: int | None = Field(default=None, ge=144, le=4320)
    start_seconds: float | None = Field(default=None, ge=0, le=604800)
    end_seconds: float | None = Field(default=None, gt=0, le=604800)
    transcription_options: InstagramTextOptions = Field(default_factory=InstagramTextOptions)

    @model_validator(mode="after")
    def range_pair(self):
        if (self.start_seconds is None) != (self.end_seconds is None):
            raise ValueError("Укажите обе границы фрагмента")
        if self.start_seconds is not None and self.end_seconds - self.start_seconds < 0.5:
            raise ValueError("Фрагмент слишком короткий")
        return self


class BundleFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=240)
    role: FileRole
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    size: int = Field(gt=0)
    user_edited: bool = False


class InstagramBundleState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: int = 1
    bundle_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    client_request_id: str | None = Field(default=None, min_length=8, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    canonical_url: str
    shortcode: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    requested_at: str
    updated_at: str
    parameters: InstagramParameters
    stages: dict[str, str] = Field(default_factory=dict)
    dates: dict[str, str] = Field(default_factory=dict)
    files: list[BundleFile] = Field(default_factory=list)
    details: InstagramDetails
    media: dict[str, JsonValue] = Field(default_factory=dict)
    language_detection: dict[str, JsonValue] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    details_status: Literal["disabled", "available", "limited", "error"] = "disabled"
    perceptual_review: str = "Не проведена"
