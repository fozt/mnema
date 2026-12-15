"""Recognition choices of a node: its installed engines, and OpenAI for whoever has a recognition
key; the check before work needs no network."""

import importlib.util
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from mnema import config, node_settings
from mnema.llm import providers
from mnema.server import create_app

OPENAI_KEY = "sk-proj-node-asr-openai"
NO_KEY = "Нет ключа OpenAI для распознавания. Задайте его в настройках Mnema на Mac"
LOCAL = [
    {"id": "auto", "title": "Автоматически"},
    {"id": "parakeet", "title": "Parakeet"},
    {"id": "gigaam", "title": "GigaAM"},
]
CLOUD = [{"id": "openai/gpt-transcribe", "title": "OpenAI"}]
OLD_CLOUD = ["openai/gpt-4o-transcribe", "openai/gpt-4o-mini-transcribe"]


@pytest.fixture(autouse=True)
def local_packages(monkeypatch):
    find = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda n, *a, **kw: object() if n == "onnxruntime" else find(n, *a, **kw),
    )


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    for name in ("MNEMA_MODEL", "MNEMA_API_KEY", "MNEMA_API_BASE", "MNEMA_ASR_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        providers,
        "TRANSPORT",
        httpx.MockTransport(lambda request: pytest.fail("recognition choices ask no provider")),
    )


def _env(*lines: str) -> None:
    """Lines of the node's ~/.config/mnema/.env."""
    path = config.user_env_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in lines))


def test_openai_is_offered_with_a_recognition_key(tmp_path):
    client = TestClient(create_app(tmp_path))
    assert client.get("/api/node/asr").json() == {"choices": LOCAL}
    _env(f"MNEMA_ASR_API_KEY={OPENAI_KEY}")
    assert client.get("/api/node/asr").json() == {"choices": LOCAL + CLOUD}
    assert node_settings.asr_problem("openai/gpt-transcribe") is None


def test_the_summary_model_key_is_not_a_recognition_key():
    """The recognition key is a key of its own: an OpenAI summary model does not lend its key."""
    _env("MNEMA_MODEL=openai/gpt-5", f"MNEMA_API_KEY={OPENAI_KEY}")
    assert node_settings.asr_choices() == LOCAL
    assert node_settings.asr_problem("openai/gpt-transcribe") == NO_KEY


def test_preflight_checks_packages_and_the_key():
    assert node_settings.asr_problem("auto") is None
    assert node_settings.asr_problem("parakeet") is None
    assert (
        node_settings.asr_problem("missing")
        == "Выбранное распознавание недоступно. Выберите другое"
    )
    _env(f"MNEMA_ASR_API_KEY={OPENAI_KEY}")
    for unknown in ("openai/whisper-1", "openrouter/model", "groq/whisper-large-v3-mini"):
        assert node_settings.asr_problem(unknown) == "Неизвестный способ распознавания"


@pytest.mark.parametrize(
    "saved",
    [
        "whisper",
        "mlx",
        "whisperx",
        "groq/whisper-large-v3",
        "groq/whisper-large-v3-turbo",
    ],
)
def test_a_choice_of_an_earlier_version_is_checked_as_automatic(saved):
    assert node_settings.asr_problem(saved) is None


@pytest.mark.parametrize("saved", OLD_CLOUD)
def test_an_earlier_cloud_model_is_checked_as_the_cloud(saved):
    """It still needs the key, and takes the languages only the cloud has."""
    assert node_settings.asr_problem(saved) == NO_KEY
    _env(f"MNEMA_ASR_API_KEY={OPENAI_KEY}")
    assert node_settings.asr_problem(saved, "ja") is None


def test_a_language_outside_the_local_engine_is_for_the_cloud_only():
    assert node_settings.asr_problem("auto", "ja") == "Этот язык распознаёт только облако"
    assert node_settings.asr_problem("parakeet", "ja") == "Этот язык распознаёт только облако"
    assert node_settings.asr_problem("auto", "uk") is None
    assert node_settings.asr_problem("gigaam", "uk") == (
        "GigaAM не распознаёт этот язык. Выберите другой движок"
    )
    _env(f"MNEMA_ASR_API_KEY={OPENAI_KEY}")
    assert node_settings.asr_problem("openai/gpt-transcribe", "ja") is None


def test_uninstalled_engines_are_not_offered(monkeypatch):
    find = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda n, *a, **kw: None if n == "onnxruntime" else find(n, *a, **kw),
    )
    assert node_settings.asr_choices() == []
    assert node_settings.asr_problem("auto")


@pytest.mark.parametrize("asr", ["openai/gpt-transcribe", *OLD_CLOUD])
def test_a_cloud_job_without_a_key_is_refused_before_the_uploads(tmp_path, monkeypatch, asr):
    """No recognition key: the job is refused before it claims the uploads, and no other engine
    takes its place."""
    import litellm

    monkeypatch.setattr(
        litellm, "transcription", lambda **kw: pytest.fail("nothing goes to the cloud")
    )
    app = create_app(tmp_path)
    client = TestClient(app)
    upload = client.post("/api/upload", files={"file": ("mic.wav", b"audio")}).json()["path"]
    response = client.post(
        "/api/jobs",
        json={
            "op": "recording",
            "tracks": {"mic": upload},
            "params": {
                "started": "2026-10-23T10:00:00+03:00",
                "name": "2026-10-23_10-00",
                "asr": asr,
            },
        },
    )
    assert response.status_code == 422
    assert response.json()["detail"] == NO_KEY
    app.state.uploads.claim(upload)  # the job did not claim the upload
    app.state.uploads.release(upload, delete=False)


def _transcribe_job(tmp_path, monkeypatch, params: dict):
    """A transcribe job through the API; the recognition process is the boundary."""
    from mnema.core import worker

    payloads: list[dict] = []
    monkeypatch.setattr(
        worker,
        "run",
        lambda op, payload, *, on: payloads.append(payload) or {"text": "", "segments": []},
    )
    source = tmp_path / "call.wav"
    source.write_bytes(b"audio")
    client = TestClient(create_app(tmp_path))
    response = client.post(
        "/api/jobs", json={"op": "transcribe", "path": str(source), "params": params}
    )
    if response.status_code == 200:
        job = response.json()
        for _ in range(250):
            job = client.get(f"/api/jobs/{job['id']}").json()
            if job["status"] in ("done", "error"):
                break
            time.sleep(0.02)
        assert job["status"] == "done", job
    return response, payloads


def test_an_old_cli_job_with_a_retired_engine_recognizes_automatically(tmp_path, monkeypatch):
    """An earlier CLI sends its engine and model: the job runs automatically, the model is
    dropped."""
    params = {"backend": "whisperx", "model": "large-v3", "lang": "ru"}
    response, [payload] = _transcribe_job(tmp_path, monkeypatch, params)
    assert response.status_code == 200
    assert (payload["backend"], payload["model"], payload["lang"]) == ("auto", None, "ru")


def test_a_language_parakeet_lacks_is_refused_unless_the_cloud_is_chosen(tmp_path, monkeypatch):
    response, payloads = _transcribe_job(tmp_path, monkeypatch, {"lang": "ja"})
    assert response.status_code == 422 and payloads == []
    assert response.json()["detail"] == "Этот язык распознаёт только облако"
    _env(f"MNEMA_ASR_API_KEY={OPENAI_KEY}")
    for backend in ("openai/gpt-transcribe", *OLD_CLOUD):  # an earlier client's choice too
        cloud = {"lang": "ja", "backend": backend}
        response, [payload] = _transcribe_job(tmp_path, monkeypatch, cloud)
        assert response.status_code == 200 and payload["backend"] == "openai/gpt-transcribe"
        assert payload["key"] == OPENAI_KEY


def test_a_phones_recording_with_an_earlier_cloud_model_goes_to_the_current_one():
    from mnema.ops import RecordingParams

    sent = {"started": "2026-10-23T10:00:00+03:00", "name": "2026-10-23_10-00"}
    for asr in OLD_CLOUD:
        assert RecordingParams(**sent, asr=asr).asr == "openai/gpt-transcribe"
