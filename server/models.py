from __future__ import annotations

from pydantic import BaseModel


class MetadataResponse(BaseModel):
    title: str
    description: str
    keywords: list[str]
    agency_instruction: str
    editorial: bool
    commercial: bool
    reason: str
