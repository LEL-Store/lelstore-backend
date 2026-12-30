"""Private storage for dispute and customer-report evidence (phase 10).

Same rules as KYC documents: files live outside any static mount under
``CASE_STORAGE_DIR``, the database keeps an opaque key, and downloads are
streamed by authenticated endpoints after an access check.
"""

from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException, UploadFile, status

from core.config import settings

ALLOWED_CONTENT_TYPES = {
    "application/pdf": ".pdf",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}
EXTENSION_CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
# First bytes of each allowed type, so a renamed file is refused.
SIGNATURES = {
    "application/pdf": (b"%PDF",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/webp": (b"RIFF",),
}


def storage_root() -> Path:
    root = Path(settings.CASE_STORAGE_DIR).expanduser()
    if not root.is_absolute():
        root = Path(__file__).resolve().parents[1] / root
    root.mkdir(parents=True, exist_ok=True)
    return root


def _detect_type(upload: UploadFile) -> tuple[str, str]:
    content_type = (upload.content_type or "").split(";")[0].strip().lower()
    suffix = Path(upload.filename or "").suffix.lower()
    if content_type in ALLOWED_CONTENT_TYPES:
        return content_type, ALLOWED_CONTENT_TYPES[content_type]
    if suffix in EXTENSION_CONTENT_TYPES:
        return EXTENSION_CONTENT_TYPES[suffix], (".jpg" if suffix == ".jpeg" else suffix)
    raise HTTPException(status.HTTP_400_BAD_REQUEST, "Only JPG, PNG, WebP or PDF files are accepted")


def save_upload(case_key: str, upload: UploadFile) -> dict:
    content_type, suffix = _detect_type(upload)
    max_mb = int(settings.CASE_MAX_FILE_MB)
    max_bytes = max_mb * 1024 * 1024
    data = upload.file.read(max_bytes + 1)
    if not data:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Uploaded file is empty")
    if len(data) > max_bytes:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, f"File exceeds the {max_mb} MB limit")
    if not data.startswith(SIGNATURES[content_type]) or (
        content_type == "image/webp" and data[8:12] != b"WEBP"
    ):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The file does not match its type")

    key = f"{case_key}/{uuid4().hex}{suffix}"
    path = storage_root() / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return {
        "storage_key": key,
        "content_type": content_type,
        "size_bytes": len(data),
        "original_filename": (upload.filename or f"evidence{suffix}")[:255],
    }


def resolve_path(storage_key: str) -> Path:
    root = storage_root().resolve()
    candidate = (root / storage_key).resolve()
    if candidate == root or root not in candidate.parents or not candidate.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    return candidate
