import uuid
from pathlib import Path

from fastapi import UploadFile
from fastapi.responses import FileResponse

from app.core.config import get_settings
from app.core.errors import NotFoundError, ValidationFailed

DOCUMENT_TYPES = {
    ".pdf",
    ".doc",
    ".docx",
    ".ppt",
    ".pptx",
    ".xls",
    ".xlsx",
    ".txt",
    ".png",
    ".jpg",
    ".jpeg",
}
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".webp"}
CHUNK = 1024 * 256


def _root() -> Path:
    root = get_settings().upload_dir
    root.mkdir(parents=True, exist_ok=True)
    return root.resolve()


async def save_upload(file: UploadFile, subdir: str, allowed: set[str]) -> tuple[str, str]:
    original = Path(file.filename or "upload").name
    extension = Path(original).suffix.lower()
    if extension not in allowed:
        raise ValidationFailed(f"File type {extension or 'unknown'} is not allowed")
    limit = get_settings().max_upload_mb * 1024 * 1024
    target_dir = _root() / subdir
    target_dir.mkdir(parents=True, exist_ok=True)
    name = f"{uuid.uuid4().hex}{extension}"
    target = target_dir / name
    size = 0
    try:
        with target.open("wb") as handle:
            while chunk := await file.read(CHUNK):
                size += len(chunk)
                if size > limit:
                    raise ValidationFailed(
                        f"File is larger than {get_settings().max_upload_mb} MB",
                        code="file_too_large",
                    )
                handle.write(chunk)
    except Exception:
        target.unlink(missing_ok=True)
        raise
    if size == 0:
        target.unlink(missing_ok=True)
        raise ValidationFailed("File is empty")
    return f"{subdir}/{name}", original


def file_response(relative_path: str | None, download_name: str | None = None) -> FileResponse:
    if not relative_path:
        raise NotFoundError("No file attached")
    root = _root()
    path = (root / relative_path).resolve()
    if root not in path.parents or not path.is_file():
        raise NotFoundError("File not found")
    return FileResponse(path, filename=download_name or path.name)


def delete_file(relative_path: str | None) -> None:
    if not relative_path:
        return
    root = _root()
    path = (root / relative_path).resolve()
    if root in path.parents and path.is_file():
        path.unlink(missing_ok=True)
