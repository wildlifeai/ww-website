"""
Pydantic schemas for CamtrapDP import/export operations.
"""

from typing import Any, Optional

from pydantic import BaseModel


class PendingArchiveFile(BaseModel):
    """A media file extracted from the zip that the archive (S3) stores."""

    filename: str
    mime_type: str
    file_bytes: bytes  # raw bytes — excluded from JSON serialisation
    media_id: str  # ww media UUID, used to patch file_path to the archived s3:// path
    deployment_id: str
    deployment_start: Optional[str] = None
    deployment_end: Optional[str] = None
    location_name: Optional[str] = None
    project_id: str
    project_name: str

    model_config = {"arbitrary_types_allowed": True}


class CamtrapImportResult(BaseModel):
    project_id: str
    project_name: str
    deployments_imported: int
    media_imported: int
    observations_imported: int
    warnings: list[str]
    # Files inside the zip that the archive stores (stripped before
    # returning to the client — handled inside the router).
    pending_archive: list[PendingArchiveFile] = []
    archive: Optional[dict[str, Any]] = None  # the archive's counts: uploaded, skipped, failed
    ai_job_id: Optional[str] = None  # set when run_ai enqueued a SpeciesNet/Brain job
