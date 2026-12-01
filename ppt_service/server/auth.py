from dataclasses import dataclass
import os
from fastapi import Request
from starlette.concurrency import run_in_threadpool

from service_auth import authenticate as authenticate_principal, require_write
from .storage import DEFAULT_UPLOAD_MIN_FREE_BYTES,validate_upload_reserve
@dataclass(frozen=True)
class Identity:
    issuer:str
    sub:str
@dataclass
class Settings:
    database_url:str
    data_root:str
    auth_issuer:str=''
    auth_tokens_file:str=''
    trusted_proxy_cidrs:tuple[str,...]=()
    allowed_origins:tuple[str,...]=()
    max_storage_bytes:int=20*1024**3
    event_retention_days:int=30
    raw_log_retention_days:int=7
    staging_retention_days:int=7
    upload_min_free_bytes:int=DEFAULT_UPLOAD_MIN_FREE_BYTES
    def __post_init__(self):
        validate_upload_reserve(self.upload_min_free_bytes)
    @classmethod
    def env(cls):
        def items(name):
            return tuple(value.strip() for value in os.getenv(name, '').split(',') if value.strip())

        return cls(
            database_url=os.environ['DATABASE_URL'],
            data_root=os.environ['DATA_ROOT'],
            auth_issuer=os.getenv('SERVICE_AUTH_ISSUER', ''),
            auth_tokens_file=os.getenv('SERVICE_AUTH_TOKENS_FILE', ''),
            trusted_proxy_cidrs=items('TRUSTED_PROXY_CIDRS'),
            allowed_origins=items('ALLOWED_ORIGINS'),
            max_storage_bytes=int(os.getenv('MAX_STORAGE_BYTES', str(20 * 1024**3))),
            event_retention_days=int(os.getenv('EVENT_RETENTION_DAYS', '30')),
            raw_log_retention_days=int(os.getenv('RAW_LOG_RETENTION_DAYS', '7')),
            staging_retention_days=int(os.getenv('STAGING_RETENTION_DAYS', '7')),
            upload_min_free_bytes=int(os.getenv('PPT_UPLOAD_MIN_FREE_BYTES', str(DEFAULT_UPLOAD_MIN_FREE_BYTES))),
        )


async def authenticate(request: Request) -> Identity:
    settings = request.app.state.settings
    principal = await run_in_threadpool(
        authenticate_principal,
        request,
        service='ppt-service',
        issuer=settings.auth_issuer,
        token_file=settings.auth_tokens_file,
        trusted_proxy_cidrs=settings.trusted_proxy_cidrs,
    )
    require_write(request, principal, allowed_origins=settings.allowed_origins)
    return Identity(principal.issuer, principal.subject)
