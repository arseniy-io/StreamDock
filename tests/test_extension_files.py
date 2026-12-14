import base64
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app.config import APP_VERSION


PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXTENSION_DIR = PROJECT_ROOT / "browser-extension"


def _extension_id(public_key: str) -> str:
    digest = hashlib.sha256(base64.b64decode(public_key)).digest()[:16]
    alphabet = "abcdefghijklmnop"
    return "".join(alphabet[byte >> 4] + alphabet[byte & 0x0F] for byte in digest)


def test_extension_manifest_uses_stable_streamdock_identity() -> None:
    manifest = json.loads((EXTENSION_DIR / "manifest.json").read_text(encoding="utf-8"))

    assert manifest["manifest_version"] == 3
    assert manifest["name"] == "StreamDock"
    assert manifest["version"] == APP_VERSION
    assert manifest["background"]["service_worker"] == "background.js"
    assert manifest["action"]["default_popup"] == "popup.html"
    assert "nativeMessaging" in manifest["permissions"]
    assert "http://127.0.0.1:8765/*" in manifest["host_permissions"]
    assert _extension_id(manifest["key"]) == "pkodbfmcfgicbhcbmigbdkmkchppgeki"

    for size in (16, 32, 48, 128):
        assert (EXTENSION_DIR / manifest["icons"][str(size)]).is_file()


def test_extension_pages_reference_only_packaged_scripts_and_styles() -> None:
    popup = (EXTENSION_DIR / "popup.html").read_text(encoding="utf-8")
    progress = (EXTENSION_DIR / "progress.html").read_text(encoding="utf-8")

    assert '<script src="popup.js"></script>' in popup
    assert '<link rel="stylesheet" href="popup.css">' in popup
    assert '<script src="progress.js"></script>' in progress
    assert '<link rel="stylesheet" href="progress.css">' in progress
    assert "<script>" not in popup + progress
    assert "https://" not in popup + progress


def test_download_start_lives_in_service_worker_and_progress_page_is_persistent() -> None:
    background = (EXTENSION_DIR / "background.js").read_text(encoding="utf-8")
    popup = (EXTENSION_DIR / "popup.js").read_text(encoding="utf-8")
    progress = (EXTENSION_DIR / "progress.js").read_text(encoding="utf-8")
    queue = (EXTENSION_DIR / "download-queue.js").read_text(encoding="utf-8")

    assert "/api/extension/download" in queue
    assert "/api/extension/download" not in popup
    assert "OPEN_QUEUE" in background
    assert "chrome.storage.session" in background
    assert "chrome.storage.local" in background
    assert "alarms" in json.loads((EXTENSION_DIR / "manifest.json").read_text(encoding="utf-8"))["permissions"]
    assert "CANCEL_JOB" in background
    assert "CANCEL_JOB" in progress
    assert 'method: "POST"' in background
    assert 'method: "DELETE"' not in background
    assert 'method: "DELETE"' not in progress
    assert "/cancel" in queue
    assert "/api/tasks/" in queue


def test_native_host_installer_matches_manifest_extension_id() -> None:
    installer = (PROJECT_ROOT / "scripts" / "install_native_host.ps1").read_text(encoding="utf-8")
    host_source = (PROJECT_ROOT / "scripts" / "native-host" / "StreamDockHost.cs").read_text(encoding="utf-8")

    assert 'extensionId = "pkodbfmcfgicbhcbmigbdkmkchppgeki"' in installer
    assert "com.streamdock.launcher" in installer
    assert 'case "start"' in host_source
    assert 'case "stop"' in host_source
    assert "JobObjectLimitKillOnJobClose" in host_source
    assert "CreateSuspended" in host_source
    assert 'ControlTokenResponseHeader = "X-StreamDock-Control-Token"' in host_source


def test_running_app_always_has_a_safe_stop_action() -> None:
    background = (EXTENSION_DIR / "background.js").read_text(encoding="utf-8")
    popup = (EXTENSION_DIR / "popup.js").read_text(encoding="utf-8")

    assert 'const CONTROL_TOKEN_RESPONSE_HEADER = "X-StreamDock-Control-Token"' in background
    assert "return stopHttpApp(httpStatus)" in background
    assert "stopButton.hidden = !appOnline" in popup


def test_download_click_opens_persistent_progress_page() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js не установлен")

    result = subprocess.run(
        [node, str(PROJECT_ROOT / "tests" / "extension_background_harness.js")],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "background download flow ok" in result.stdout


def test_progress_page_resumes_same_task_and_keeps_saved_progress() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js не установлен")
    result = subprocess.run([node, str(PROJECT_ROOT / "tests" / "stream_resume_progress_harness.js")],
                            cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "stream resume progress flow ok" in result.stdout


def test_extension_keeps_ten_mixed_downloads_in_order_without_progress_tabs() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js не установлен")
    result = subprocess.run([node, str(PROJECT_ROOT / "tests" / "extension_queue_harness.js")],
                            cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=10, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "mixed queue: ten jobs" in result.stdout


def test_extension_recovers_requests_and_telegram_without_stale_sources() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js не установлен")
    result = subprocess.run([node, str(PROJECT_ROOT / "tests" / "extension_recovery_harness.js")],
                            cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=10, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


def test_telegram_discovery_and_range_transfer() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js не установлен")
    result = subprocess.run([node, str(PROJECT_ROOT / "tests" / "telegram_extension_harness.js")],
                            cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=10, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


def test_four_instagram_tabs_have_two_variants_and_isolated_downloads() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js не установлен")
    result = subprocess.run([node, str(PROJECT_ROOT / "tests" / "instagram_extension_harness.js")],
                            cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=10, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


def test_youtube_watch_and_shorts_download_without_captured_streams() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js не установлен")
    result = subprocess.run([node, str(PROJECT_ROOT / "tests" / "youtube_extension_harness.js")],
                            cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=10, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
