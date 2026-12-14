"""Дополняет уже полученный ответ yt-dlp, без ещё одного запроса и без комментариев."""
from yt_dlp.extractor.instagram import InstagramIE


def public_product_fields(product):
    if not isinstance(product, dict):
        return {}
    user = product.get("user") or product.get("owner") or {}
    result = {}
    for target, key in (("post_id", "pk"), ("media_type", "product_type"), ("play_count", "play_count"),
                        ("repost_count", "repost_count"), ("share_count", "share_count"),
                        ("like_count_hidden", "like_and_view_counts_disabled")):
        value = product.get(key)
        if isinstance(value, (str, bool, int, float)):
            result[target] = str(value) if target.endswith("_id") else value
    if "verified" not in result and type(user.get("is_verified")) is bool:
        result["verified"] = user["is_verified"]
    if product.get("caption") is None and "caption" in product:
        result["description"] = ""
    for target, key in (("coauthors", "coauthor_producers"), ("tagged_users", "usertags")):
        items = product.get(key)
        if isinstance(items, dict):
            items = items.get("in")
        if isinstance(items, list):
            people = []
            for item in items[:100]:
                if not isinstance(item, dict):
                    continue
                person = item.get("user", item)
                allowed = {name: str(person[name]) for name in ("pk", "id", "username", "full_name")
                           if isinstance(person.get(name), (str, int))}
                if allowed:
                    people.append(allowed)
            result[target] = people
    if "location" in product:
        location = product["location"]
        result["location"] = ({name: str(location[name]) for name in ("pk", "id", "name", "city", "address")
                               if isinstance(location.get(name), (str, int))} if isinstance(location, dict) else "")
    clips = product.get("clips_metadata") or {}
    if isinstance(clips, dict):
        music = clips.get("music_info") or {}
        asset = music.get("music_asset_info") if isinstance(music, dict) else None
        original = clips.get("original_sound_info")
        audio = {}
        for kind, raw in (("music", asset), ("original_sound", original)):
            if isinstance(raw, dict):
                values = {name: str(raw[name]) for name in
                          ("audio_id", "id", "title", "display_artist", "original_audio_title", "duration_in_ms")
                          if isinstance(raw.get(name), (str, int))}
                if values:
                    audio[kind] = values
        if audio:
            result["audio"] = audio
    return result


class DetailedInstagramIE(InstagramIE):
    @classmethod
    def ie_key(cls):
        return "Instagram"

    def _extract_product(self, product_info, video_id=None, get_comments=True):
        # Даже авторизованная ветка не запускает отдельный запрос комментариев.
        info = super()._extract_product(product_info, video_id=video_id, get_comments=False)
        product = product_info[0] if isinstance(product_info, list) and product_info else product_info
        try:
            public = public_product_fields(product)
            info["instagram_public"] = public
            for entry in info.get("entries") or []:
                entry["instagram_public"] = public
        except Exception:
            # Необязательное дополнение не ломает загрузку при изменении ответа Instagram.
            self.report_warning("Дополнительные поля Instagram недоступны")
        return info
