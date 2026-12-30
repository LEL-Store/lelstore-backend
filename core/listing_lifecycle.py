"""Seller listing lifecycle helpers (Step 6).

The lifecycle is additive: every listing keeps its existing `status` column
and storefront queries keep filtering on that status. Active sellers publish
listings immediately (`published`) unless they save a `draft`. Pausing clears
visibility without deleting the listing/units. Legacy `pending_review` rows
remain supported for admin moderation.

Legacy rows are backfilled to `published`/`paused` by the migration, so the
column is never null at runtime.
"""

from typing import Optional

from fastapi import HTTPException, status

LIFECYCLE_STATES = ("draft", "pending_review", "published", "rejected", "paused")
SELLER_WRITE_STATES = ("published", "paused", "pending_review")


def apply_lifecycle(asset_type: str, asset, lifecycle: str, reason: Optional[str] = None) -> None:
    """Set the lifecycle column and keep the legacy visibility status in sync."""
    if lifecycle not in LIFECYCLE_STATES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unknown listing lifecycle state",
        )
    asset.lifecycle_status = lifecycle
    asset.lifecycle_reason = reason if lifecycle in ("rejected", "paused") else None

    if asset_type == "product":
        if lifecycle == "published":
            asset.status = "active" if (asset.stock_quantity or 0) > 0 else "out_of_stock"
        else:
            asset.status = "inactive"
    elif asset_type == "car":
        if lifecycle == "published":
            asset.status = "available"
        else:
            asset.status = "out_of_stock"
    elif asset_type == "property":
        if lifecycle == "published":
            asset.status = "available"
        else:
            asset.status = "disabled"
    else:  # pragma: no cover - callers validate asset_type
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="asset_type must be product, car or property",
        )


def transition_seller_lifecycle(asset_type: str, asset, action: str) -> str:
    """Validate and compute the next state for a seller's own lifecycle action."""
    current = getattr(asset, "lifecycle_status", None) or "published"
    if action == "submit":
        if current not in ("draft", "rejected"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Only draft or rejected listings can be published",
            )
        return "published"
    if action == "pause":
        if current != "published":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Only published listings can be paused",
            )
        return "paused"
    if action == "resume":
        if current != "paused":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Only paused listings can be resumed",
            )
        return "published"
    if action == "draft":
        if current not in ("pending_review", "rejected"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Only a listing under review or rejected can be moved to drafts",
            )
        return "draft"
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Action must be submit, pause, resume or draft",
    )
