import io
import json
import threading
import wave
from pathlib import Path

import httpx
import pytest

from src.config import settings
from src.core import narration
from src.core.narration import script
from src.core.narration.voices import (
    CartesiaVoice,
    ElevenLabsVoice,
    OpenAICompatibleVoice,
    VoiceError,
    voice_for,
)
from src.tests.test_local_specs import browser, engine  # noqa: F401

FIXTURES = Path(__file__).parent / "fixtures"
SOURCE = (
    FIXTURES / "flowspec" / "conformance" / "cases" / "shoplite-checkout.flow"
).read_text()
CAPTURED = json.loads(
    (FIXTURES / "narration" / "shoplite-checkout-gemini.json").read_text()
)
WAV = (FIXTURES / "narration" / "kokoro-af_heart.wav").read_bytes()


class CapturedModel:
    """Answers each scenario with what a real model wrote for it."""

    def __init__(self, answers, broken=()):
        self.answers = answers
        self.broken = set(broken)
        self.calls = 0

    def generate_structured(self, prompt, schema, *, purpose="text"):
        assert purpose == "narration"
        self.calls += 1
        beats = json.loads(prompt.split("Beats (JSON):\n", 1)[1])
        title = beats[0]["scenario"]
        scenario = next(
            key for key, value in self.answers.items() if value["title"] == title
        )
        answer = json.loads(json.dumps(self.answers[scenario]["answer"]))
        if scenario in self.broken:
            for line in answer["lines"]:
                if line.get("states_answer") == "no":
                    line["states_answer"] = "yes"
        written = json.dumps(answer)
        schema.model_validate_json(written)
        return written


def captured(compiled):
    titles = {one["id"]: one["title"] for one in compiled["scenarios"]}
    return {
        scenario: {"title": titles[scenario], "answer": answer}
        for scenario, answer in CAPTURED["answers"].items()
    }


class Speaker:
    """A speech server that answers with a real Kokoro WAV, recording what it was asked."""

    def __init__(self):
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, content=WAV, headers={"content-type": "audio/wav"})


@pytest.fixture
def local(browser, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "LOCAL_MODE", True)
    monkeypatch.setenv("SOURCEANT_HOME", str(tmp_path / "home"))
    return browser


def voiced(monkeypatch, model, speaker):
    from src.api.routes import specs

    client = httpx.Client(transport=httpx.MockTransport(speaker))
    voice = OpenAICompatibleVoice(
        "http://127.0.0.1:8880/v1", "af_heart", "kokoro", client=client
    )
    monkeypatch.setattr(narration, "voice_for", lambda configuration: voice)
    monkeypatch.setattr(specs, "model_for", lambda scope: model)


def saved(client):
    put = client.put("/api/specs/library", json={"source": SOURCE})
    assert put.status_code == 200, put.text
    return client.get("/api/specs/library").json()["data"]


def test_approving_a_spec_narrates_every_scenario_and_its_clips_play(
    local, monkeypatch
):
    spec = saved(local)
    compiled = spec["compiled"]
    model = CapturedModel(captured(compiled))
    speaker = Speaker()
    voiced(monkeypatch, model, speaker)

    approved = local.post(
        "/api/specs/library/approve?narrate=1",
        json={"revision": spec["current_revision"]},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["data"]["narration"] == {
        "state": "running",
        "voice": "openai:kokoro:af_heart",
    }

    ready = local.get("/api/specs/library/narration").json()["data"]
    assert ready["state"] == "ready", ready
    assert ready["voice"] == "openai:kokoro:af_heart"
    assert set(ready["runs"]) == {run["scenario"] for run in compiled["runs"]}
    for run in compiled["runs"]:
        keys = [beat["key"] for beat in script.beats(compiled, run)]
        assert [line["key"] for line in ready["runs"][run["scenario"]]] == keys
    with wave.open(io.BytesIO(WAV)) as read:
        assert read.getnframes() == 2**31 - 1
        frame, rate = read.getsampwidth() * read.getnchannels(), read.getframerate()
    seconds = round((len(WAV) - WAV.find(b"data") - 8) / frame / rate, 3)
    assert 2 < seconds < 4
    lines = [line for lines in ready["runs"].values() for line in lines]
    assert {line["seconds"] for line in lines} == {seconds}
    assert len(speaker.requests) == len(lines)
    asked = json.loads(speaker.requests[0].content)
    assert asked == {
        "model": "kokoro",
        "input": lines[0]["text"],
        "voice": "af_heart",
        "response_format": "wav",
    }
    assert str(speaker.requests[0].url) == "http://127.0.0.1:8880/v1/audio/speech"

    played = local.get(f"/api/specs/library/narration/{lines[0]['clip']}")
    assert played.status_code == 200
    assert played.headers["content-type"] == "audio/wav"
    assert played.content == WAV
    assert local.get("/api/specs/library/narration/not-a-clip").status_code == 404

    again = local.post("/api/specs/library/narration").json()["data"]
    assert again["state"] == "ready"
    assert model.calls == len(compiled["runs"])


def test_a_line_that_states_the_wrong_answer_fails_narration_and_a_retry_reuses_clips(
    local, monkeypatch
):
    spec = saved(local)
    compiled = spec["compiled"]
    speaker = Speaker()
    broken = [run["scenario"] for run in compiled["runs"]][-1]
    voiced(monkeypatch, CapturedModel(captured(compiled), broken=[broken]), speaker)

    local.post(
        "/api/specs/library/approve?narrate=1",
        json={"revision": spec["current_revision"]},
    )
    failed = local.get("/api/specs/library/narration").json()["data"]
    assert failed["state"] == "failed"
    assert "states yes, but the run answered no" in failed["error"]
    spoken = len(speaker.requests)
    assert spoken > 0

    voiced(monkeypatch, CapturedModel(captured(compiled)), speaker)
    retried = local.post("/api/specs/library/narration").json()["data"]
    assert retried["state"] in ("running", "ready")
    ready = local.get("/api/specs/library/narration").json()["data"]
    assert ready["state"] == "ready"
    lines = sum(len(lines) for lines in ready["runs"].values())
    assert len(speaker.requests) - spoken == lines - spoken


def test_approving_narrates_only_when_asked(local, monkeypatch):
    spec = saved(local)
    model = CapturedModel(captured(spec["compiled"]))
    voiced(monkeypatch, model, Speaker())
    approved = local.post(
        "/api/specs/library/approve", json={"revision": spec["current_revision"]}
    )
    assert approved.status_code == 200
    assert "narration" not in approved.json()["data"]
    assert local.get("/api/specs/library/narration").json()["data"]["state"] == "none"
    assert model.calls == 0


def test_narration_is_off_until_a_voice_is_chosen(local, monkeypatch):
    spec = saved(local)
    monkeypatch.setattr(narration, "voice_for", lambda configuration: None)
    approved = local.post(
        "/api/specs/library/approve?narrate=1",
        json={"revision": spec["current_revision"]},
    )
    assert approved.status_code == 200
    assert approved.json()["data"]["narration"] == {
        "state": "off",
        "message": "Narration is off; choose a voice in Settings",
    }
    assert local.get("/api/specs/library/narration").json()["data"]["state"] == "off"
    refused = local.post("/api/specs/library/narration")
    assert refused.status_code == 409
    assert "choose a voice in Settings" in refused.json()["detail"]


def test_approval_says_why_narration_could_not_start(local, monkeypatch):
    spec = saved(local)

    def refused(configuration):
        raise VoiceError("The narration key was refused")

    monkeypatch.setattr(narration, "voice_for", refused)
    approved = local.post(
        "/api/specs/library/approve?narrate=1",
        json={"revision": spec["current_revision"]},
    )

    assert approved.status_code == 200, approved.text
    data = approved.json()["data"]
    assert data["state"] == "approved"
    assert data["narration"] == {
        "state": "failed",
        "error": "The narration key was refused",
    }


class Settings:
    def __init__(self, **values):
        self.values = {f"narration.{key}": value for key, value in values.items()}

    def value(self, key):
        return self.values.get(key)


def test_settings_choose_the_provider(monkeypatch):
    monkeypatch.delenv("SOURCEANT_NARRATION_KEY", raising=False)
    assert voice_for(Settings(provider="none")) is None
    local = voice_for(
        Settings(
            provider="openai",
            voice="af_heart",
            model="kokoro",
            base_url="http://127.0.0.1:8880/v1",
        )
    )
    assert isinstance(local, OpenAICompatibleVoice) and local.key == ""
    cartesia = voice_for(Settings(provider="cartesia", voice="v1", key="k"))
    assert isinstance(cartesia, CartesiaVoice) and cartesia.model == "sonic-3"
    eleven = voice_for(Settings(provider="elevenlabs", voice="v2", key="k"))
    assert (
        isinstance(eleven, ElevenLabsVoice) and eleven.model == "eleven_multilingual_v2"
    )
    with pytest.raises(VoiceError, match="Add a cartesia key"):
        voice_for(Settings(provider="cartesia", voice="v1"))
    with pytest.raises(VoiceError, match="address and model"):
        voice_for(Settings(provider="openai", voice="af_heart"))
    with pytest.raises(VoiceError, match="Choose a voice"):
        voice_for(Settings(provider="cartesia", key="k"))
    monkeypatch.setenv("SOURCEANT_NARRATION_KEY", "deployment")
    assert voice_for(Settings(provider="cartesia", voice="v1")).key == "deployment"


def test_cartesia_and_elevenlabs_are_asked_as_their_docs_describe():
    asked = []

    def answer(request):
        asked.append(request)
        return httpx.Response(200, content=WAV)

    client = httpx.Client(transport=httpx.MockTransport(answer))
    CartesiaVoice("key", "voice-id", client=client).speak("Hello there.")
    ElevenLabsVoice("key", "voice-id", client=client).speak("Hello there.")
    cartesia, eleven = asked
    assert str(cartesia.url) == "https://api.cartesia.ai/tts/bytes"
    assert cartesia.headers["authorization"] == "Bearer key"
    assert cartesia.headers["cartesia-version"] == "2026-08-14"
    assert json.loads(cartesia.content) == {
        "model_id": "sonic-3",
        "transcript": "Hello there.",
        "voice": {"id": "voice-id"},
        "output_format": {
            "container": "wav",
            "encoding": "pcm_s16le",
            "sample_rate": 24000,
        },
    }
    assert (
        str(eleven.url)
        == "https://api.elevenlabs.io/v1/text-to-speech/voice-id?output_format=wav_24000"
    )
    assert eleven.headers["xi-api-key"] == "key"
    assert json.loads(eleven.content) == {
        "text": "Hello there.",
        "model_id": "eleven_multilingual_v2",
    }


def test_a_refusal_names_the_provider_and_what_it_said():
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(401, text="invalid api key")
        )
    )
    with pytest.raises(
        VoiceError, match=r"Cartesia refused the line \(401\): invalid api key"
    ):
        CartesiaVoice("bad", "v", client=client).speak("Hi.")


def test_narration_whose_worker_died_can_be_tried_again(local, monkeypatch):
    from src.api.routes import specs
    from src.core.narration import service

    spec = saved(local)
    speaker = Speaker()
    voiced(monkeypatch, CapturedModel(captured(spec["compiled"])), speaker)
    add_task = specs.BackgroundTasks.add_task
    monkeypatch.setattr(specs.BackgroundTasks, "add_task", lambda *_, **__: None)

    started = local.post("/api/specs/library/narration").json()["data"]
    assert started["state"] == "running"

    later = service.time.time() + service.ABANDONED_AFTER + 1
    monkeypatch.setattr(service.time, "time", lambda: later)
    stopped = local.get("/api/specs/library/narration").json()["data"]
    assert stopped["state"] == "failed"
    assert stopped["error"] == "Narration stopped before it finished"

    monkeypatch.setattr(specs.BackgroundTasks, "add_task", add_task)
    local.post("/api/specs/library/narration")
    assert local.get("/api/specs/library/narration").json()["data"]["state"] == "ready"


def test_narrating_a_revision_that_does_not_exist_leaves_nothing_running(
    local, monkeypatch
):
    spec = saved(local)
    voiced(monkeypatch, CapturedModel(captured(spec["compiled"])), Speaker())

    missing = local.post("/api/specs/library/narration", params={"revision": "nope"})
    assert missing.status_code == 404
    assert (
        local.get("/api/specs/library/narration", params={"revision": "nope"}).json()[
            "data"
        ]["state"]
        == "none"
    )


def test_two_requests_to_narrate_together_start_one_run(local, monkeypatch):
    from src.api.routes import specs
    from src.core.storage import filesystem

    spec = saved(local)
    voiced(monkeypatch, CapturedModel(captured(spec["compiled"])), Speaker())
    runs = []
    monkeypatch.setattr(
        specs.BackgroundTasks, "add_task", lambda *args, **_: runs.append(args)
    )
    together = threading.Barrier(2, timeout=5)
    exists = filesystem.Path.exists
    passed = []

    def checked(path, *args, **kwargs):
        found = exists(path, *args, **kwargs)
        if (
            path.name == "metadata.json"
            and path.parent.name.endswith(".started")
            and len(passed) < 2
        ):
            passed.append(path)
            together.wait()
        return found

    monkeypatch.setattr(filesystem.Path, "exists", checked)
    answers = []
    requests = [
        threading.Thread(
            target=lambda: answers.append(local.post("/api/specs/library/narration"))
        )
        for _ in range(2)
    ]
    for request in requests:
        request.start()
    for request in requests:
        request.join(10)

    assert [answer.status_code for answer in answers] == [200, 200]
    assert [answer.json()["data"]["state"] for answer in answers] == [
        "running",
        "running",
    ]
    assert len(runs) == 1
