"""Voices that read a line aloud, behind one interface so the provider is a setting.

Each provider is an HTTP call that takes text and gives back audio. The
OpenAI-compatible one also reaches a speech server run on the same machine,
which is how a local install speaks without a paid account.
"""

from __future__ import annotations

import io
import os
import wave
from dataclasses import dataclass
from typing import Protocol

import httpx

from src.core.settings.configuration import Configuration

PROVIDERS = ("none", "openai", "cartesia", "elevenlabs")
TIMEOUT = httpx.Timeout(120.0, connect=10.0)
SAMPLE_RATE = 24000


class VoiceError(RuntimeError):
    pass


@dataclass(frozen=True)
class Speech:
    audio: bytes
    media_type: str
    seconds: float


class Voice(Protocol):
    name: str

    def speak(self, text: str) -> Speech: ...


def _wav(audio: bytes) -> Speech:
    try:
        with wave.open(io.BytesIO(audio)) as read:
            frame = read.getsampwidth() * read.getnchannels()
            rate = float(read.getframerate())
    except (wave.Error, EOFError) as error:
        raise VoiceError(f"The voice answered with audio that is not WAV: {error}")
    # A streamed WAV is sent before its length is known, so its header claims
    # the largest size there is; the samples that arrived are the real length.
    start = audio.find(b"data")
    if start < 0 or not frame:
        raise VoiceError("The voice answered with a WAV that has no samples")
    return Speech(
        audio=audio,
        media_type="audio/wav",
        seconds=(len(audio) - start - 8) / frame / rate,
    )


def _answer(response: httpx.Response, provider: str) -> bytes:
    if response.status_code >= 400:
        detail = response.text[:300].strip()
        raise VoiceError(
            f"{provider} refused the line ({response.status_code}): {detail}"
        )
    return response.content


@dataclass
class OpenAICompatibleVoice:
    """OpenAI's speech API, and any server that answers the same request."""

    base_url: str
    voice: str
    model: str
    key: str = ""
    client: httpx.Client | None = None

    @property
    def name(self) -> str:
        return f"openai:{self.model}:{self.voice}"

    def speak(self, text: str) -> Speech:
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        client = self.client or httpx.Client(timeout=TIMEOUT)
        response = client.post(
            self.base_url.rstrip("/") + "/audio/speech",
            headers=headers,
            json={
                "model": self.model,
                "input": text,
                "voice": self.voice,
                "response_format": "wav",
            },
        )
        return _wav(_answer(response, "The speech server"))


@dataclass
class CartesiaVoice:
    key: str
    voice: str
    model: str = "sonic-3"
    version: str = "2026-08-14"
    base_url: str = "https://api.cartesia.ai"
    client: httpx.Client | None = None

    @property
    def name(self) -> str:
        return f"cartesia:{self.model}:{self.voice}"

    def speak(self, text: str) -> Speech:
        client = self.client or httpx.Client(timeout=TIMEOUT)
        response = client.post(
            self.base_url.rstrip("/") + "/tts/bytes",
            headers={
                "Authorization": f"Bearer {self.key}",
                "Cartesia-Version": self.version,
            },
            json={
                "model_id": self.model,
                "transcript": text,
                "voice": {"id": self.voice},
                "output_format": {
                    "container": "wav",
                    "encoding": "pcm_s16le",
                    "sample_rate": SAMPLE_RATE,
                },
            },
        )
        return _wav(_answer(response, "Cartesia"))


@dataclass
class ElevenLabsVoice:
    key: str
    voice: str
    model: str = "eleven_multilingual_v2"
    base_url: str = "https://api.elevenlabs.io"
    client: httpx.Client | None = None

    @property
    def name(self) -> str:
        return f"elevenlabs:{self.model}:{self.voice}"

    def speak(self, text: str) -> Speech:
        client = self.client or httpx.Client(timeout=TIMEOUT)
        response = client.post(
            self.base_url.rstrip("/") + f"/v1/text-to-speech/{self.voice}",
            params={"output_format": f"wav_{SAMPLE_RATE}"},
            headers={"xi-api-key": self.key},
            json={"text": text, "model_id": self.model},
        )
        return _wav(_answer(response, "ElevenLabs"))


def voice_for(configuration: Configuration) -> Voice | None:
    """The voice settings choose, or None when narration is off."""
    provider = str(configuration.value("narration.provider") or "none")
    voice = str(configuration.value("narration.voice") or "")
    model = str(configuration.value("narration.model") or "")
    base_url = str(configuration.value("narration.base_url") or "")
    key = str(configuration.value("narration.key") or "") or os.getenv(
        "SOURCEANT_NARRATION_KEY", ""
    )
    if provider == "none":
        return None
    if not voice:
        raise VoiceError("Choose a voice in Settings before narrating")
    if provider == "openai":
        if not base_url or not model:
            raise VoiceError("Set the speech server address and model in Settings")
        return OpenAICompatibleVoice(
            base_url=base_url, voice=voice, model=model, key=key
        )
    if not key:
        raise VoiceError(f"Add a {provider} key in Settings before narrating")
    if provider == "cartesia":
        return CartesiaVoice(
            key=key,
            voice=voice,
            model=model or "sonic-3",
            base_url=base_url or "https://api.cartesia.ai",
        )
    if provider == "elevenlabs":
        return ElevenLabsVoice(
            key=key,
            voice=voice,
            model=model or "eleven_multilingual_v2",
            base_url=base_url or "https://api.elevenlabs.io",
        )
    raise VoiceError(f"Unknown voice provider: {provider}")
