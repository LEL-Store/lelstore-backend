"""Admin listing moderation schemas."""

from typing import Literal, Optional

from pydantic import BaseModel, Field


class ListingModerationRequest(BaseModel):
    action: Literal["disable", "enable", "remove", "approve", "reject"]
    reason: Optional[str] = Field(None, max_length=2000)
