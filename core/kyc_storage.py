"""Private storage for seller KYC documents.

Files live outside any static mount under `KYC_STORAGE_DIR`. The database only
stores an opaque key; downloads are streamed by authenticated endpoints after
an ownership/role check, so there is no public or permanent URL.
"""

from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException, UploadFile, status

from core.config import settings

ALLOWED_CONTENT_TYPES = {
    "application/pdf": ".pdf",
    "image/jpeg": ".jpg",
    "image/png": ".png",
}
EXTENSION_CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
}


def storage_root() -> Path:
    root = Path(settings.KYC_STORAGE_DIR).expanduser()
    if not root.is_absolute():
        # Resolve relative to the backend project root, not the process cwd.
        root = Path(__file__).resolve().parents[1] / root
    root.mkdir(parents=True, exist_ok=True)
    return root


def _detect_type(upload: UploadFile) -> tuple[str, str]:
    content_type = (upload.content_type or "").split(";")[0].strip().lower()
    suffix = Path(upload.filename or "").suffix.lower()
    if content_type in ALLOWED_CONTENT_TYPES:
        return content_type, ALLOWED_CONTENT_TYPES[content_type]
    if suffix in EXTENSION_CONTENT_TYPES:
        return EXTENSION_CONTENT_TYPES[suffix], (
            ".jpg" if suffix == ".jpeg" else suffix
        )
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Only PDF, JPEG or PNG files are accepted",
    )


def save_upload(seller_id, upload: UploadFile, *, max_mb: int | None = None) -> dict:
    """Validate and persist an upload, returning metadata for the DB row."""
    content_type, suffix = _detect_type(upload)

    max_mb = int(max_mb if max_mb is not None else settings.KYC_MAX_FILE_MB)
    max_bytes = max_mb * 1024 * 1024
    data = upload.file.read(max_bytes + 1) if max_bytes > 0 else upload.file.read()

    if not data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is empty",
        )
    if max_bytes > 0 and len(data) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File exceeds the {max_mb} MB limit",
        )

    key = f"{seller_id}/{uuid4().hex}{suffix}"
    path = storage_root() / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)

    return {
        "storage_key": key,
        "content_type": content_type,
        "size_bytes": len(data),
        "original_filename": (upload.filename or f"document{suffix}")[:255],
    }


def resolve_path(storage_key: str) -> Path:
    """Resolve a stored key, rejecting traversal and missing files."""
    root = storage_root().resolve()
    candidate = (root / storage_key).resolve()
    if candidate != root and root not in candidate.parents:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
        )
    if not candidate.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
        )
    return candidate


def delete_file(storage_key: str) -> None:
    try:
        (storage_root() / storage_key).unlink(missing_ok=True)
    except OSError:
        # Orphaned files are harmless; the DB row is the source of truth.
        pass
