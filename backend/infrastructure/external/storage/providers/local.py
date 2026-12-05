"""Local file system storage provider implementation."""

import contextlib
import hashlib
import mimetypes
import os
import shutil
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, AsyncIterator, Optional

import aiofiles
import aiofiles.os
from anyio import to_thread

from core.logging_config import get_logger

from ..base import AdvancedStorageProvider
from ..config import StorageConfig
from ..exceptions import NotFoundError, StorageError, ValidationError
from ..models import PresignedRequest, StorageMetadata, StorageObject, UploadResult

logger = get_logger(__name__)


def _scan_local_files(
    base_path: Path, clean_prefix: str, limit: int
) -> list[tuple[Path, str, os.stat_result]]:
    """同步目录遍历（须在线程池中执行）：收集 (路径, 相对 key, stat)。"""
    found: list[tuple[Path, str, os.stat_result]] = []
    for path in base_path.rglob("*"):
        if not path.is_file() or path.name.endswith(".meta"):
            continue
        rel_key = str(path.relative_to(base_path))
        if clean_prefix and not rel_key.startswith(clean_prefix):
            continue
        found.append((path, rel_key, path.stat()))
        if len(found) >= limit:
            break
    return found


class LocalProvider(AdvancedStorageProvider):
    """Local file system storage provider."""

    def __init__(self, config: StorageConfig):
        """Initialize local storage provider.

        Args:
            config: Storage configuration
        """
        self.config = config
        self.base_path = Path(config.local_base_path).resolve()

        # Ensure base path exists
        self.base_path.mkdir(parents=True, exist_ok=True)

    async def upload(
        self,
        file: bytes,
        key: str,
        metadata: Optional[dict] = None,
        content_type: Optional[str] = None,
    ) -> UploadResult:
        """Upload file to local storage."""
        try:
            # Validate and build safe path
            file_path = self._safe_path(key)

            # 阻塞的目录创建离开事件循环（与 S3/OSS provider 同纪律）
            await to_thread.run_sync(partial(file_path.parent.mkdir, parents=True, exist_ok=True))

            # Write file
            async with aiofiles.open(file_path, "wb") as f:
                await f.write(file)

            # Store metadata if provided
            if metadata or content_type:
                await self._save_metadata(file_path, metadata, content_type)

            # Calculate ETag（全缓冲 md5 是 CPU-bound，卸载线程池）
            etag = await to_thread.run_sync(
                lambda: hashlib.md5(file, usedforsecurity=False).hexdigest()
            )

            # Build result
            result = UploadResult(
                key=key,
                etag=etag,
                size=len(file),
                content_type=content_type or self._guess_content_type(key),
            )

            # Add public URL if configured
            if self.config.public_base_url:
                result.url = f"{self.config.public_base_url}/{key}"

            logger.info("Uploaded to local storage", key=key, size=len(file))
            return result

        except Exception as e:
            raise StorageError(f"Failed to upload {key}: {e}") from e

    async def download(self, key: str) -> bytes:
        """Download file from local storage."""
        try:
            file_path = self._safe_path(key)

            # 不做 exists 预检：那是多一次线程跳 + TOCTOU，
            # open 本身就会用 FileNotFoundError 给出答案
            async with aiofiles.open(file_path, "rb") as f:
                data = await f.read()

            logger.info("Downloaded from local storage", key=key, size=len(data))
            return data

        except FileNotFoundError as e:
            raise NotFoundError(f"File not found: {key}") from e
        except NotFoundError:
            raise
        except Exception as e:
            raise StorageError(f"Failed to download {key}: {e}") from e

    async def stream_download(self, key: str, chunk_size: int = 8192) -> AsyncIterator[bytes]:
        """Stream download file from local storage."""
        try:
            file_path = self._safe_path(key)

            # 同 download：省掉 exists 预检，由 open 的 FileNotFoundError 判定
            async with aiofiles.open(file_path, "rb") as f:
                while True:
                    chunk = await f.read(chunk_size)
                    if not chunk:
                        break
                    yield chunk

        except FileNotFoundError as e:
            raise NotFoundError(f"File not found: {key}") from e
        except NotFoundError:
            raise
        except Exception as e:
            raise StorageError(f"Failed to stream download {key}: {e}") from e

    async def delete(self, key: str) -> bool:
        """Delete file from local storage."""
        try:
            file_path = self._safe_path(key)

            if await aiofiles.os.path.exists(file_path):
                await aiofiles.os.remove(file_path)

                # Also remove metadata file if exists
                meta_path = self._metadata_path(file_path)
                if await aiofiles.os.path.exists(meta_path):
                    await aiofiles.os.remove(meta_path)

                logger.info("Deleted from local storage", key=key)
                return True

            return False

        except Exception as e:
            raise StorageError(f"Failed to delete {key}: {e}") from e

    async def exists(self, key: str) -> bool:
        """Check if file exists in local storage."""
        try:
            file_path = self._safe_path(key)
            return await aiofiles.os.path.isfile(file_path)
        except (OSError, StorageError) as exc:
            # 非法 key（路径穿越）或文件系统错误都按"不存在"处理，但留痕
            logger.debug("local_exists_check_failed", key=key, error=str(exc))
            return False

    async def list_objects(self, prefix: str = "", limit: int = 1000) -> list[StorageObject]:
        """List objects in local storage."""
        try:
            objects: list[StorageObject] = []

            # Clean prefix for comparison
            clean_prefix = prefix.lstrip("/") if prefix else ""

            # Fast path: exact file
            if clean_prefix:
                candidate = self._safe_path(clean_prefix)
                if await aiofiles.os.path.isfile(candidate):
                    stat = await aiofiles.os.stat(candidate)
                    meta = await self._load_metadata(candidate)
                    key = str(candidate.relative_to(self.base_path))
                    return [
                        StorageObject(
                            key=key,
                            size=stat.st_size,
                            etag=await self._calculate_etag(candidate),
                            last_modified=datetime.fromtimestamp(stat.st_mtime),
                            content_type=(
                                meta.get("content_type") if meta else self._guess_content_type(key)
                            ),
                        )
                    ]

            # General path: rglob 全目录遍历是无界阻塞 IO，整体卸载线程池
            for path, key, stat in await to_thread.run_sync(
                _scan_local_files, self.base_path, clean_prefix, limit
            ):
                meta = await self._load_metadata(path)
                objects.append(
                    StorageObject(
                        key=key,
                        size=stat.st_size,
                        etag=await self._calculate_etag(path),
                        last_modified=datetime.fromtimestamp(stat.st_mtime),
                        content_type=(
                            meta.get("content_type") if meta else self._guess_content_type(key)
                        ),
                    )
                )

            return objects

        except Exception as e:
            raise StorageError(f"Failed to list objects with prefix '{prefix}': {e}") from e

    async def get_metadata(self, key: str) -> StorageMetadata:
        """Get file metadata from local storage."""
        try:
            file_path = self._safe_path(key)

            if not await aiofiles.os.path.exists(file_path):
                raise NotFoundError(f"File not found: {key}")

            stat = await aiofiles.os.stat(file_path)
            meta = await self._load_metadata(file_path)

            return StorageMetadata(
                etag=await self._calculate_etag(file_path),
                content_type=meta.get("content_type") if meta else self._guess_content_type(key),
                size=stat.st_size,
                last_modified=datetime.fromtimestamp(stat.st_mtime),
                custom_metadata=meta.get("metadata", {}) if meta else {},
            )

        except NotFoundError:
            raise
        except Exception as e:
            raise StorageError(f"Failed to get metadata for {key}: {e}") from e

    async def generate_presigned_url(
        self,
        key: str,
        expires_in: int = 3600,
        method: str = "GET",
        content_type: Optional[str] = None,
        response_content_disposition: Optional[str] = None,
        response_content_type: Optional[str] = None,
        content_length: Optional[int] = None,
    ) -> PresignedRequest:
        """Generate presigned URL for local storage.

        For local storage, this returns the public URL directly if configured.
        For secure access, this would need to be integrated with application auth.
        """
        # 本地存储返回的不是签名 URL，无法绑定 Content-Length，忽略该参数（确认期复核兜底）
        _ = (response_content_disposition, response_content_type, content_length)
        if self.config.public_base_url:
            url = f"{self.config.public_base_url}/{key}"
        else:
            # For local storage without public URL, return file:// URL
            file_path = self._safe_path(key)
            url = file_path.as_uri()

        return PresignedRequest(url=url, method=method, expires_in=expires_in)

    async def copy(self, source_key: str, dest_key: str) -> bool:
        """Copy file within local storage."""
        try:
            source_path = self._safe_path(source_key)
            dest_path = self._safe_path(dest_key)

            if not await aiofiles.os.path.exists(source_path):
                raise NotFoundError(f"Source file not found: {source_key}")

            # 整对象拷贝（≤100MB）是阻塞 IO，整体卸载线程池
            def _copy() -> None:
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source_path, dest_path)
                source_meta = self._metadata_path(source_path)
                if source_meta.exists():
                    shutil.copy2(source_meta, self._metadata_path(dest_path))

            await to_thread.run_sync(_copy)

            logger.info("Copied in local storage", source=source_key, dest=dest_key)
            return True

        except NotFoundError:
            raise
        except Exception as e:
            raise StorageError(f"Failed to copy {source_key} to {dest_key}: {e}") from e

    async def move(self, source_key: str, dest_key: str) -> bool:
        """Move file within local storage."""
        try:
            source_path = self._safe_path(source_key)
            dest_path = self._safe_path(dest_key)

            if not await aiofiles.os.path.exists(source_path):
                raise NotFoundError(f"Source file not found: {source_key}")

            # 移动（跨设备退化为拷贝）是阻塞 IO，整体卸载线程池
            def _move() -> None:
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(source_path), str(dest_path))
                source_meta = self._metadata_path(source_path)
                if source_meta.exists():
                    shutil.move(str(source_meta), str(self._metadata_path(dest_path)))

            await to_thread.run_sync(_move)

            logger.info("Moved in local storage", source=source_key, dest=dest_key)
            return True

        except NotFoundError:
            raise
        except Exception as e:
            raise StorageError(f"Failed to move {source_key} to {dest_key}: {e}") from e

    def public_url(self, key: str) -> Optional[str]:
        """Get public URL for file."""
        if self.config.public_base_url:
            return f"{self.config.public_base_url}/{key}"
        # No public base configured; no public URL
        return None

    async def health_check(self) -> bool:
        """Check local storage accessibility."""
        try:
            # Check if base path exists and is writable
            # （readiness 探针会周期性调用，写探测文件的 IO 也不能占事件循环）
            def _probe() -> None:
                test_file = self.base_path / ".health_check"
                test_file.touch()
                test_file.unlink()

            await to_thread.run_sync(_probe)
            logger.info("Local storage health check passed")
            return True
        except Exception as e:
            logger.error("Local storage health check failed", error=str(e))
            return False

    # Advanced methods
    async def multipart_upload_start(self, key: str, content_type: Optional[str] = None) -> str:
        """Start multipart upload (returns key as upload ID)."""
        # For local storage, we use the key as upload ID
        # Create a temp file for accumulating parts
        temp_path = self._multipart_temp_path(key)

        def _prepare() -> None:
            temp_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path.touch()

        await to_thread.run_sync(_prepare)
        return key

    async def multipart_upload_part(
        self, key: str, upload_id: str, part_number: int, data: bytes
    ) -> str:
        """Upload part (append to temp file)."""
        temp_path = self._multipart_temp_path(upload_id)

        # Append data to temp file
        async with aiofiles.open(temp_path, "ab") as f:
            await f.write(data)

        # Return ETag of this part（全缓冲 md5 是 CPU-bound，卸载线程池）
        return await to_thread.run_sync(
            lambda: hashlib.md5(data, usedforsecurity=False).hexdigest()
        )

    async def multipart_upload_complete(
        self, upload_id: str, key: str, parts: list[dict]
    ) -> UploadResult:
        """Complete multipart upload (move temp file to final location)."""
        temp_path = self._multipart_temp_path(upload_id)
        final_path = self._safe_path(key)

        # 落盘移动 + stat 是阻塞 IO，整体卸载线程池
        def _finalize():
            final_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(temp_path), str(final_path))
            return final_path.stat()

        stat = await to_thread.run_sync(_finalize)

        return UploadResult(
            key=key,
            etag=await self._calculate_etag(final_path),
            size=stat.st_size,
            content_type=self._guess_content_type(key),
            url=self.public_url(key) if self.config.public_base_url else None,
        )

    async def multipart_upload_abort(self, upload_id: str, key: str) -> None:
        """Abort multipart upload (remove the accumulating temp file)."""
        temp_path = self._multipart_temp_path(upload_id)
        with contextlib.suppress(FileNotFoundError):
            await aiofiles.os.remove(temp_path)

    async def batch_upload(
        self, files: list[tuple[bytes, str]], metadata: Optional[dict] = None
    ) -> list[UploadResult]:
        """Batch upload multiple files."""
        results = []
        for data, key in files:
            result = await self.upload(data, key, metadata)
            results.append(result)
        return results

    async def batch_delete(self, keys: list[str]) -> dict[str, bool]:
        """Batch delete multiple files."""
        results = {}
        for key in keys:
            try:
                results[key] = await self.delete(key)
            except Exception:
                results[key] = False
        return results

    async def create_directory(self, path: str) -> bool:
        """Create directory in local storage."""
        try:
            dir_path = self._safe_path(path)
            await to_thread.run_sync(partial(dir_path.mkdir, parents=True, exist_ok=True))
            return True
        except Exception as e:
            raise StorageError(f"Failed to create directory {path}: {e}") from e

    async def delete_directory(self, path: str, recursive: bool = False) -> bool:
        """Delete directory from local storage."""
        try:
            dir_path = self._safe_path(path)

            # rmtree 递归删除是阻塞 IO，整体卸载线程池
            def _remove() -> bool:
                if not dir_path.exists():
                    return False
                if recursive and dir_path.is_dir():
                    shutil.rmtree(dir_path)
                elif dir_path.is_dir():
                    dir_path.rmdir()  # Only works if empty
                return True

            return await to_thread.run_sync(_remove)

        except Exception as e:
            raise StorageError(f"Failed to delete directory {path}: {e}") from e

    def _safe_path(self, key: str) -> Path:
        """Build safe path preventing directory traversal.

        Args:
            key: Storage key

        Returns:
            Safe absolute path

        Raises:
            ValidationError: If path is unsafe
        """
        # Remove leading slashes and normalize
        clean_key = key.lstrip("/")

        # Build path
        path = (self.base_path / clean_key).resolve()

        # Ensure path is within base path (avoid traversal)
        try:
            path.relative_to(self.base_path)
        except Exception:
            raise ValidationError(f"Invalid path: {key}")

        return path

    def _multipart_temp_path(self, upload_id: str) -> Path:
        """分片上传的临时文件，只能是 ``.uploads/`` 里面的文件。

        upload_id 就是调用方给的 key；带 ``..`` 的 key 不拦的话，追加、移动、删除会落到
        别的对象上，甚至落到存储根目录之外。只在字符串层面消掉 ``..``，不访问文件系统：
        ``.uploads`` 本身是软链接（比如指到另一块盘）的部署照旧能用。
        """
        staging = self.base_path / ".uploads"
        path = Path(os.path.normpath(staging / upload_id.lstrip("/")))
        if staging not in path.parents:
            raise ValidationError(f"Invalid path: {upload_id}")
        return path

    def _metadata_path(self, file_path: Path) -> Path:
        """Get metadata file path for a file."""
        return file_path.parent / f"{file_path.name}.meta"

    async def _save_metadata(
        self, file_path: Path, metadata: Optional[dict], content_type: Optional[str]
    ) -> None:
        """Save metadata to sidecar file."""
        import json

        meta_path = self._metadata_path(file_path)
        meta_data: dict[str, Any] = {}

        if metadata:
            meta_data["metadata"] = metadata
        if content_type:
            meta_data["content_type"] = content_type

        async with aiofiles.open(meta_path, "w") as f:
            await f.write(json.dumps(meta_data))

    async def _load_metadata(self, file_path: Path) -> dict:
        """Load metadata from sidecar file."""
        import json

        meta_path = self._metadata_path(file_path)

        if not await aiofiles.os.path.exists(meta_path):
            return {}

        try:
            async with aiofiles.open(meta_path, "r") as f:
                content = await f.read()
                meta: dict = json.loads(content)
                return meta
        except (OSError, ValueError) as exc:
            # sidecar 元数据损坏/不可读时降级为空元数据，但留痕（ValueError 覆盖 JSONDecodeError）
            logger.warning("local_metadata_read_failed", path=str(meta_path), error=str(exc))
            return {}

    async def _calculate_etag(self, file_path: Path) -> str:
        """Calculate ETag for file."""
        hasher = hashlib.md5(usedforsecurity=False)

        async with aiofiles.open(file_path, "rb") as f:
            while True:
                chunk = await f.read(8192)
                if not chunk:
                    break
                hasher.update(chunk)

        return hasher.hexdigest()

    def _guess_content_type(self, key: str) -> str:
        """Guess content type from file extension."""
        content_type, _ = mimetypes.guess_type(key)
        return content_type or "application/octet-stream"


async def build_local_provider(config: StorageConfig) -> LocalProvider:
    """Build local storage provider.

    Args:
        config: Storage configuration

    Returns:
        Configured local provider instance
    """
    provider = LocalProvider(config)

    # Check accessibility
    if not await provider.health_check():
        raise StorageError("Failed to access local storage")

    return provider
