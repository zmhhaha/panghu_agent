"""Local image routes and transport shared with the server-side Gradio callbacks."""
import base64
import hashlib
import io
import os
import re
import secrets
import struct
import zlib
from pathlib import Path
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

JOBS = "/v1/images/jobs"
MAX_REFERENCE = 4 * 1024 * 1024
MAX_PNG = 6 * 1024 * 1024
MAX_PROCESSED_PNG = 24 * 1024 * 1024
MAX_BODY = 6 * 1024 * 1024
Operation = Literal["cutout", "upscale", "depth"]
OUTPUT_MODES = {"cutout": ("RGBA",), "upscale": ("RGB", "RGBA"), "depth": ("L",)}
JOB_ID = r"^[0-9a-f]{32}$"
REQUEST_ID = r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$"
router = APIRouter(prefix=JOBS, tags=["Local GPU"])
bearer = HTTPBearer(auto_error=False)


def validate_png(data: bytes, *, reference: bool, operation: Operation | None = None):
    limit = MAX_REFERENCE if reference else MAX_PROCESSED_PNG if operation else MAX_PNG
    side = 1536 if reference else 3072 if operation else 1344
    try:
        if not 0 < len(data) <= limit:
            raise ValueError
        with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
            if image.n_frames != 1 or max(image.size) > side:
                raise ValueError
            if operation and image.mode not in OUTPUT_MODES[operation]:
                raise ValueError
            if not reference and not operation and not valid_dimensions(*image.size):
                raise ValueError
            image.verify()
        with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
            image.load()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError,
            EOFError, zlib.error, struct.error, OverflowError) as exc:
        raise ValueError("invalid PNG") from exc


def valid_dimensions(width, height):
    return (all(256 <= n <= 1344 and n % 32 == 0 for n in (width, height))
            and width * height <= 1048576)


class ImageRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    request_id: str = Field(pattern=REQUEST_ID)
    prompt: str = Field(min_length=1, max_length=1000)
    width: int = 512
    height: int = 512
    seed: int = Field(42, ge=0, lt=2**31)
    steps: int = Field(25, ge=1, le=40)
    image_base64: str | None = Field(None, max_length=4 * ((MAX_REFERENCE + 2) // 3))

    @model_validator(mode="after")
    def check_input(self):
        if not self.prompt.strip() or "\x00" in self.prompt or not valid_dimensions(self.width, self.height):
            raise ValueError("invalid prompt or dimensions")
        if self.image_base64 is not None:
            validate_png(base64.b64decode(self.image_base64, validate=True), reference=True)
        return self


class ImageProcessRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    request_id: str = Field(pattern=REQUEST_ID)
    operation: Operation
    image_base64: str = Field(min_length=1, max_length=4 * ((MAX_REFERENCE + 2) // 3))

    @model_validator(mode="after")
    def check_input(self):
        validate_png(base64.b64decode(self.image_base64, validate=True), reference=True)
        return self


REQUEST_BODY = TypeAdapter(ImageRequest | ImageProcessRequest)


class ImageJob(BaseModel):
    # Whitelist fields to avoid returning private queue data to callers.
    model_config = ConfigDict(strict=True, allow_inf_nan=False)
    job_id: str = Field(pattern=JOB_ID)
    request_id: str = Field(pattern=REQUEST_ID)
    operation: Operation | None = None
    state: Literal["queued", "running", "completed", "failed"]
    attempts: int = Field(ge=0)
    error: str | None = Field(None, pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    image_sha256: str | None = Field(None, pattern=r"^[0-9a-f]{64}$")
    created_at: float
    updated_at: float


def token_file(name):
    try:
        token = Path(os.environ[name]).read_text(encoding="ascii").strip()
    except (KeyError, OSError, UnicodeError):
        return ""
    return token if token.isprintable() and " " not in token else ""


class ImageClient:
    """Both hops use only configured destinations. Never follow redirects with tokens."""

    def __init__(self, base, token):
        try:
            url = httpx.URL(base)
        except httpx.InvalidURL:
            raise HTTPException(503, "生图地址无效") from None
        internal = url.host in ("localhost", "127.0.0.1", "::1") or url.host.endswith(".svc.cluster.local")
        if (not token or not url.host or url.userinfo or url.query or url.fragment
                or not (url.scheme == "https" or (url.scheme == "http" and internal))):
            raise HTTPException(503, "本地生图未配置")
        self.url = str(url).rstrip("/") + JOBS
        self.headers = {"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"}

    async def _request(self, path="", *, body=None, png=False, operation=None):
        limit = (MAX_PROCESSED_PNG if operation else MAX_PNG) if png else 16384
        expected = "image/png" if png else "application/json"
        try:
            async with httpx.AsyncClient(timeout=20, follow_redirects=False, trust_env=False) as client:
                async with client.stream("GET" if body is None else "POST", self.url + path,
                                         json=body, headers=self.headers) as response:
                    if response.status_code in (404, 409, 413, 422, 429):
                        raise HTTPException(response.status_code, "请求未受理")
                    if response.status_code not in ((200, 202) if body is not None else (200,)):
                        raise ValueError
                    if (response.headers.get("content-type", "").split(";")[0] != expected
                            or response.headers.get("content-encoding", "identity") != "identity"):
                        raise ValueError
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(data) + len(chunk) > limit:
                            raise ValueError
                        data.extend(chunk)
                    if png:
                        validate_png(data, reference=False, operation=operation)
                        return bytes(data)
                    job = ImageJob.model_validate_json(data)
                    if (job.state == "completed" and not job.image_sha256
                            or path and path != "/" + job.job_id
                            or body and body["request_id"] != job.request_id):
                        raise ValueError
                    return job
        except (httpx.HTTPError, ValueError):
            raise HTTPException(502, "本地生图服务不可用或响应无效") from None

    async def submit(self, item: ImageRequest | ImageProcessRequest, *, to_queue=False) -> ImageJob:
        body = item.model_dump()
        if to_queue:
            body = {"request_id": body.pop("request_id"), "task": body}
        job = await self._request(body=body)
        if job.operation != getattr(item, "operation", None):
            raise HTTPException(502, "任务类型校验失败")
        return job

    async def status(self, job_id: str) -> ImageJob:
        if not re.fullmatch(JOB_ID, job_id):
            raise HTTPException(422, "任务编号格式错误")
        return await self._request("/" + job_id)

    async def download(self, job: ImageJob) -> bytes:
        if job.state != "completed":
            raise HTTPException(409, "图片尚未生成")
        data = await self._request(f"/{job.job_id}/image", png=True, operation=job.operation)
        if hashlib.sha256(data).hexdigest() != job.image_sha256:
            raise HTTPException(502, "图片校验失败")
        return data


def queue_client(response: Response,
                 auth: HTTPAuthorizationCredentials | None = Depends(bearer)) -> ImageClient:
    base = os.getenv("GPU_IMAGE_QUEUE_URL")
    api = token_file("GPU_IMAGE_API_TOKEN_FILE")
    producer = token_file("GPU_IMAGE_PRODUCER_TOKEN_FILE")
    if not base or not api or not producer or api == producer:
        raise HTTPException(503, "本地生图未配置")
    if not auth or not secrets.compare_digest(auth.credentials.encode(), api.encode()):
        raise HTTPException(401, "需要有效令牌", headers={"WWW-Authenticate": "Bearer"})
    response.headers["Cache-Control"] = "no-store"
    return ImageClient(base, producer)


@router.post("", status_code=202, response_model_exclude_unset=True, openapi_extra={
    "requestBody": {"required": True, "content": {
        "application/json": {"schema": {"oneOf": [
            ImageRequest.model_json_schema(), ImageProcessRequest.model_json_schema()
        ]}}
    }}
})
async def submit(request: Request, queue: ImageClient = Depends(queue_client)) -> ImageJob:
    # Authenticate and bound the stream before parsing. Never echo input in a 422 response.
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "请使用 application/json")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_BODY:
            raise HTTPException(413, "请求超过 6 MiB")
        data.extend(chunk)
    try:
        item = REQUEST_BODY.validate_json(data)
    except ValueError:
        raise HTTPException(422, "请检查请求编号、操作、PNG 输入或生图参数") from None
    return await queue.submit(item, to_queue=True)


@router.get("/{job_id}", response_model_exclude_unset=True)
async def status(job_id: str, queue: ImageClient = Depends(queue_client)) -> ImageJob:
    return await queue.status(job_id)


@router.get("/{job_id}/image", response_class=Response,
            responses={200: {"content": {"image/png": {}}}})
async def download(job_id: str, queue: ImageClient = Depends(queue_client)):
    data = await queue.download(await queue.status(job_id))
    return Response(data, media_type="image/png",
                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})
