"""
Shared creative-brief schema.

One structured brief drives the whole system: the brief agent produces it
from market research, the video pipeline speaks its script, and the
brief-alignment gate checks the finished clip against it. Keeping one
schema means "alignment with the brief" is a real, testable comparison and
not a vague promise.
"""
from __future__ import annotations

from pydantic import BaseModel, Field


class CreativeBrief(BaseModel):
    title: str
    objective: str = ""
    audience: str = ""
    key_message: str = ""
    tone: str = ""
    # The exact words the creator will read / the finished clip must say.
    script: str
    cta: str = ""
    # Phrases that MUST appear in the finished clip's transcript.
    required_phrases: list[str] = Field(default_factory=list)
    # Phrases that must NOT appear (claims legal or the client forbids).
    banned_phrases: list[str] = Field(default_factory=list)
    # Where the insight came from (URLs or note labels), so a reviewer can
    # check the brief against its evidence.
    sources: list[str] = Field(default_factory=list)
