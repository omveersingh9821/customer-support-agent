"""System prompt rendering.

The template lives in system.md so you can read and edit it like a document.
A conversation renders it ONCE at the start and stores the result: the system
prompt must stay byte-identical for the whole conversation (prompt caching and
Opus 5.5's preserved thinking both depend on an unchanged prefix).
"""

from pathlib import Path

TEMPLATE_PATH = Path(__file__).with_name("system.md")

LANGUAGE_NAMES = {"en": "English", "hi": "Hindi", "ta": "Tamil", "te": "Telugu", "bn": "Bengali"}


def describe_languages(codes: list[str]) -> str:
    """['en', 'hi'] -> 'English, Hindi and Hinglish'."""
    names = [LANGUAGE_NAMES.get(code, code) for code in codes]
    if "hi" in codes and "en" in codes:
        names.append("Hinglish")
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " and " + names[-1]


def render_system_prompt(seller: dict) -> str:
    return TEMPLATE_PATH.read_text().format(
        seller_name=seller["name"],
        tone=seller["support_tone"],
        languages=describe_languages(seller["languages"]),
    )
