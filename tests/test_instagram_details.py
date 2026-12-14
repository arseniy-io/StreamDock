import json
from datetime import datetime, timezone
from threading import Event

import pytest
from pydantic import ValidationError

from app.models.instagram_details import BrowserInstagramDetails, InstagramParameters, ObservedField
from app.services.instagram_details import build_details, empty_details, merge_browser_details, normalize_ytdlp, sha256
from app.services.instagram_state import find_bundle, load_state, reserve_bundle, safe_bundle_file, save_state

URL = "https://www.instagram.com/reel/ABC_123/"
OBSERVED = "2026-10-14T09:00:00+00:00"


def metadata(**overrides):
    return {"extractor_key": "Instagram", "webpage_url": URL, "id": "ABC_123", "channel": "example",
            "uploader_id": "90071992547409931234", "description": "", "like_count": 0, "comment_count": 0,
            **overrides}


def test_zero_absent_missing_hidden_and_string_ids_remain_distinct():
    details = normalize_ytdlp(metadata(), URL, OBSERVED)
    assert details.fields["like_count"].value == 0
    assert details.fields["comment_count"].value == 0
    assert details.fields["description"].status == "absent"
    assert details.fields["view_count"].value is None
    assert details.fields["view_count"].status == "unavailable"
    assert details.fields["author_id"].value == "90071992547409931234"
    hidden = normalize_ytdlp(metadata(like_count_hidden=True, like_count=10), URL, OBSERVED)
    assert hidden.fields["like_count"].status == "hidden"
    assert hidden.fields["like_count"].value is None


@pytest.mark.parametrize("raw", [metadata(webpage_url=URL.replace("ABC_123", "Neighbour")),
                                metadata(extractor_key="Generic"), {"id": "ABC_123"}])
def test_unrelated_and_cdn_results_cannot_become_instagram_metadata(raw):
    assert normalize_ytdlp(raw, URL, OBSERVED) is None


def test_playlist_selects_exact_publication_and_not_first_entry():
    correct = metadata(like_count=3)
    wrong = metadata(id="Neighbour", webpage_url=URL.replace("ABC_123", "Neighbour"), like_count=50)
    assert normalize_ytdlp({"entries": [wrong, correct]}, URL, OBSERVED).fields["like_count"].value == 3


def test_preview_comments_secrets_and_foreign_data_are_not_exported(tmp_path):
    details = normalize_ytdlp(metadata(comments=[{"text": "private-body", "author": "neighbour"}],
        http_headers={"Cookie": "private-session", "Authorization": "secret-token"},
        raw_json={"other-post": "private-neighbour"}), URL, OBSERVED)
    folder, state = reserve_bundle(tmp_path, URL, InstagramParameters(include_details=True))
    state.details = details
    card = build_details(state)
    for forbidden in ("private-body", "private-session", "secret-token", "private-neighbour"):
        assert forbidden not in card
    assert details.fields["comment_count"].value == 0


def test_markdown_source_is_escaped_and_statistics_time_does_not_change(tmp_path):
    details = normalize_ytdlp(metadata(description='Заголовок | "кавычки"\n```json\n{"x":1}\n```\n# Команда'), URL, OBSERVED)
    folder, state = reserve_bundle(tmp_path, URL, InstagramParameters(include_details=True))
    state.details = details
    state.dates["Транскрибация завершена"] = "2026-10-14T12:00:00+00:00"
    card = build_details(state)
    assert "&#96;&#96;&#96;json" in card
    assert "> # Команда" in card
    assert '"like_count"' in card
    assert state.details.fields["like_count"].observed_at == OBSERVED
    assert "14.10.2026 12:00:00 (Москва)" in card


def test_browser_payload_rejects_numbers_for_ids_and_secret_fields():
    common = {"canonical_url": URL, "shortcode": "ABC_123", "observed_at": datetime.now(timezone.utc).isoformat()}
    for invalid in ({"post_id": 9007199254740993}, {"Cookie": "secret"}, {"like_count": True},
                    {"description": "x" * 20001}):
        with pytest.raises(ValidationError):
            BrowserInstagramDetails(**common, **invalid)
    accepted = BrowserInstagramDetails(**common, author_id="9007199254740993", like_count=0)
    assert accepted.author_id == "9007199254740993"


def test_browser_data_checks_identity_and_never_invents_rounded_count():
    now = datetime.now(timezone.utc).isoformat()
    payload = BrowserInstagramDetails(canonical_url=URL, shortcode="Another", observed_at=now, like_count=3)
    with pytest.raises(ValueError, match="другому"):
        merge_browser_details(empty_details(URL), payload)
    with pytest.raises(ValidationError):
        BrowserInstagramDetails(canonical_url=URL, shortcode="ABC_123", observed_at=now, like_count="1,2 тыс.")


@pytest.mark.parametrize("name", ["../secret.txt", "..\\secret.txt", "C:secret.txt", "nested/file.md"])
def test_manifest_cannot_resolve_paths_outside_bundle(tmp_path, name):
    with pytest.raises(ValueError):
        safe_bundle_file(tmp_path, name)


def test_state_is_persisted_before_network_and_has_no_self_hash(tmp_path):
    folder, state = reserve_bundle(tmp_path, URL, InstagramParameters(include_details=True))
    loaded = load_state(folder)
    assert loaded.bundle_id == state.bundle_id
    assert loaded.stages["video"] == "pending"
    assert loaded.files == []
    assert find_bundle(tmp_path, state.bundle_id)[0] == folder
    assert not any(item.name == "Состояние.md" for item in state.files)
    assert "Ролик.md" not in [path.name for path in folder.iterdir()]


def test_status_value_invariants():
    with pytest.raises(ValidationError):
        ObservedField(status="unavailable", value=0)
    with pytest.raises(ValidationError):
        ObservedField(status="available", value=None)


def test_raw_product_enrichment_only_preserves_public_fields():
    from app.services.instagram_extractor import public_product_fields
    data = public_product_fields({"pk": 90071992547409931234, "play_count": 0, "comments": [{"text": "private"}],
        "user": {"is_verified": True, "session": "private"}, "location": None,
        "coauthor_producers": [{"pk": 90071992547409935555, "username": "person", "token": "private"}]})
    assert data["post_id"] == "90071992547409931234"
    assert data["play_count"] == 0
    assert data["location"] == ""
    assert data["coauthors"][0]["pk"] == "90071992547409935555"
    assert "private" not in json.dumps(data)


def test_rounded_display_is_not_converted_to_exact_number():
    result = normalize_ytdlp(metadata(like_count="1,2 тыс.", comment_count=1.2), URL, OBSERVED)
    likes = result.fields["like_count"]
    assert likes.value == "1,2 тыс."
    assert likes.precision.startswith("Приблизительное")
    assert result.fields["comment_count"].value is None
    assert result.fields["location"].observed_at == OBSERVED
