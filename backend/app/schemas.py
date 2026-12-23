from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.config import MAX_VIDEO_DURATION_SECONDS


# Request body for fetching metadata and available quality options for a video.
class InfoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(min_length=1, max_length=2048)


# Single selectable video resolution option for a video.
class QualityOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    height: int
    label: str
    estimated_size_bytes: int | None = None


# Response body containing video details and available quality options.
class InfoResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    thumbnail_url: str | None = None
    duration_seconds: int
    qualities: list[QualityOption]


# Request body for starting a video download job with optional clip start and end times.
class JobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(min_length=1, max_length=2048)
    height: int = Field(ge=144, le=2160)
    start_seconds: int | None = Field(
        default=None, ge=0, le=MAX_VIDEO_DURATION_SECONDS
    )
    end_seconds: int | None = Field(
        default=None, ge=0, le=MAX_VIDEO_DURATION_SECONDS
    )

    # Ensure any provided start time comes strictly before the end time.
    @model_validator(mode="after")
    def check_time_range(self) -> "JobRequest":
        if (
            self.start_seconds is not None
            and self.end_seconds is not None
            and self.start_seconds >= self.end_seconds
        ):
            raise ValueError("The start time must be before the end time.")
        return self


# Response body returning the ID of a newly created download job.
class JobCreated(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: str


# Allowed status values for a download job.
JobStatus = Literal["queued", "downloading", "merging", "finished", "failed"]


# Current state and progress details for a download job.
class JobProgress(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: JobStatus
    percent: float = Field(ge=0, le=100)
    message: str | None = None
    filename: str | None = None


# Error response body containing a message explaining what went wrong.
class ErrorResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    detail: str

