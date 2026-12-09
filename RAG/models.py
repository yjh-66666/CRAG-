from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Dict, Literal, Optional

from pydantic import BaseModel, Field


class DocumentSource(BaseModel):
    file_path: str
    file_name: str
    ext: str
    file_size: int = 0
    file_hash: str = ""
    uploaded_by: Optional[str] = None
    upload_time: datetime = Field(default_factory=datetime.now)
    last_modified: datetime = Field(default_factory=datetime.now)
    department: str = "public"
    custom_metadata: Dict[str, Any] = Field(default_factory=dict)
    document_id: str = Field(default_factory=lambda: str(uuid.uuid4()))

    @property
    def source_file(self) -> str:
        return self.file_path

    @property
    def metadata(self) -> Dict[str, Any]:
        return {
            "document_id": self.document_id,
            "source_file": self.file_path,
            "file_name": self.file_name,
            "ext": self.ext,
            "file_size": self.file_size,
            "file_hash": self.file_hash,
            "uploaded_by": self.uploaded_by or "",
            "upload_time": self.upload_time.isoformat() if hasattr(self.upload_time, "isoformat") else str(self.upload_time),
            "last_modified": self.last_modified.isoformat() if hasattr(self.last_modified, "isoformat") else str(self.last_modified),
            "department": self.department,
            "custom_metadata": self.custom_metadata,
        }


class ApiResponse(BaseModel):
    success: bool
    data: Optional[Dict[str, Any]] = None
    error: Optional[Dict[str, Any]] = None
    request_id: str


class IngestTask(BaseModel):
    task_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    status: Literal["pending", "running", "completed", "failed"] = "pending"
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)
    progress: int = 0
    detail: str = ""
    result: Dict[str, Any] = Field(default_factory=dict)


class LoginRequest(BaseModel):
    username: str
    password: str


class RegisterRequest(BaseModel):
    username: str
    password: str
    department: str


class LoginResponse(BaseModel):
    token: str
    username: str
    department: str


class UserRecord(BaseModel):
    username: str
    password: str
    department: str
    created_at: datetime = Field(default_factory=datetime.now)


class SearchRequest(BaseModel):
    query: str
    k: int = 10
    expr: Optional[str] = None


class QueryRequest(BaseModel):
    question: str
    session_id: str = "default"
    expr: Optional[str] = None


class ChatMessage(BaseModel):
    role: Literal["user", "assistant", "system"]
    content: str