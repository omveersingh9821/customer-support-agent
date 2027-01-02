"""Voice notes -> text (Phase 10). WhatsApp voice notes are OGG/Opus audio.

Transcribed through the same LiteLLM gateway (its OpenAI-format /audio/transcriptions),
with a model that handles Hindi, English and Hinglish. The transcript is then handled
exactly like a typed message.
"""

import os

from agent import providers


def model() -> str:
    return os.getenv("TRANSCRIBE_MODEL", "gpt-4o-transcribe")


def transcribe(audio: bytes, mime_type: str) -> str:
    ext = {
        "audio/ogg": "ogg",
        "audio/mpeg": "mp3",
        "audio/mp4": "m4a",
        "audio/webm": "webm",
        "audio/wav": "wav",
        "audio/aac": "aac",
        "audio/amr": "amr",
    }.get(mime_type.split(";")[0].strip(), "ogg")
    result = providers.openai_client().audio.transcriptions.create(
        model=model(),
        file=(f"voice.{ext}", audio, mime_type.split(";")[0]),
        prompt="A shopper talking to an Indian clothing store's support, in English, Hindi "
        "or Hinglish. Order IDs look like ORD-1012.",
    )
    return (result.text or "").strip()
