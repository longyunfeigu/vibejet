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
from anyio import CancelScope, to_thread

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
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue  # is_file 之后被并发删除：不在结果里
        found.append((path, rel_key, stat))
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
            file_path = await self._resolve_key(key)

            # 阻塞的目录创建离开事件循环（与 S3/OSS provider 同纪律）
            await to_thread.run_sync(partial(file_path.parent.mkdir, parents=True, exist_ok=True))

            opened = False
            try:
                # Write file
                async with aiofiles.open(file_path, "wb") as f:
                    opened = True
                    await f.write(file)

                # Store metadata if provided
                if metadata or content_type:
                    await self._save_metadata(file_path, metadata, content_type)
            except BaseException:
                # 失败的上传不留东西。数据文件一旦被本次调用创建（或截断），之后的任何失败
                # ——写不完、sidecar 写不下（文件名加 ".meta" 超过文件系统的名字长度上限）、
                # 请求被取消——都把数据文件和 sidecar 清掉；open 本身失败时没动过任何东西，不清。
                # shield：取消作用域会把清理里的 await 接着取消掉，清到一半就停
                if opened:
                    with CancelScope(shield=True):
                        await self._discard_failed_upload(file_path)
                raise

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
            file_path = await self._resolve_key(key)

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
            file_path = await self._resolve_key(key)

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
            file_path = await self._resolve_key(key)

            if await aiofiles.os.path.exists(file_path):
                try:
                    await aiofiles.os.remove(file_path)
                except FileNotFoundError:
                    # 预检之后被并发删除先拿走了：和"本来就不存在"同样作答
                    return False

                # Also remove metadata file if exists（可能本来就没有，也可能被并发删除先拿走）
                with contextlib.suppress(FileNotFoundError):
                    await aiofiles.os.remove(self._metadata_path(file_path))

                logger.info("Deleted from local storage", key=key)
                return True

            return False

        except Exception as e:
            raise StorageError(f"Failed to delete {key}: {e}") from e

    async def exists(self, key: str) -> bool:
        """Check if file exists in local storage."""
        try:
            file_path = await self._resolve_key(key)
            return await aiofiles.os.path.isfile(file_path)
        except (OSError, ValueError, StorageError) as exc:
            # 非法 key（路径穿越、含 NUL 时 resolve 抛 ValueError）或文件系统错误
            # 都按"不存在"处理，但留痕
            logger.debug("local_exists_check_failed", key=key, error=str(exc))
            return False

    async def list_objects(self, prefix: str = "", limit: int = 1000) -> list[StorageObject]:
        """List objects in local storage."""
        try:
            objects: list[StorageObject] = []

            # Clean prefix for comparison
            clean_prefix = prefix.lstrip("/") if prefix else ""

            # 前缀按 key 的规则校验（越出存储根的前缀照旧拒绝）。前缀恰好是某个对象的 key 时
            # 不单独返回它：同前缀的其他 key（"ab" 之于 "abc"）也得列出来
            if clean_prefix:
                await self._resolve_key(clean_prefix)

            # rglob 全目录遍历是无界阻塞 IO，整体卸载线程池
            for path, key, stat in await to_thread.run_sync(
                _scan_local_files, self.base_path, clean_prefix, limit
            ):
                meta = await self._load_metadata(path)
                try:
                    etag = await self._calculate_etag(path)
                except FileNotFoundError:
                    continue  # 扫描之后被并发删除：不在结果里
                objects.append(
                    StorageObject(
                        key=key,
                        size=stat.st_size,
                        etag=etag,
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
            file_path = await self._resolve_key(key)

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

        except FileNotFoundError as e:
            # 预检之后对象被并发删除（stat / 读内容时才发现）：和"本来就不存在"同样作答
            raise NotFoundError(f"File not found: {key}") from e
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
            file_path = await self._resolve_key(key)
            url = file_path.as_uri()

        return PresignedRequest(url=url, method=method, expires_in=expires_in)

    async def copy(self, source_key: str, dest_key: str) -> bool:
        """Copy file within local storage."""
        try:
            source_path = await self._resolve_key(source_key)
            dest_path = await self._resolve_key(dest_key)

            if not await aiofiles.os.path.exists(source_path):
                raise NotFoundError(f"Source file not found: {source_key}")

            # 整对象拷贝（≤100MB）是阻塞 IO，整体卸载线程池
            def _copy() -> None:
                # 源对象可能在拷贝途中被并发删除（先删数据、后删 sidecar）。结果只能是两种：
                # "源不存在"且目标原封不动，或者数据和 sidecar 都到位。所以 sidecar 先读进内存；
                # copyfile 先打开源再建目标（打不开就什么都不写），打开之后内容走文件描述符，
                # 源被删掉也能拷完；属性（mtime 等）随后尽力而为
                try:
                    meta = self._metadata_path(source_path).read_bytes()
                except FileNotFoundError:
                    meta = None
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source_path, dest_path)
                with contextlib.suppress(FileNotFoundError):
                    shutil.copystat(source_path, dest_path)
                if meta is not None:
                    self._metadata_path(dest_path).write_bytes(meta)

            await to_thread.run_sync(_copy)

            logger.info("Copied in local storage", source=source_key, dest=dest_key)
            return True

        except FileNotFoundError as e:
            # 预检之后源对象被并发删除：和"本来就不存在"同样作答
            raise NotFoundError(f"Source file not found: {source_key}") from e
        except NotFoundError:
            raise
        except Exception as e:
            raise StorageError(f"Failed to copy {source_key} to {dest_key}: {e}") from e

    async def move(self, source_key: str, dest_key: str) -> bool:
        """Move file within local storage."""
        try:
            source_path = await self._resolve_key(source_key)
            dest_path = await self._resolve_key(dest_key)

            if not await aiofiles.os.path.exists(source_path):
                raise NotFoundError(f"Source file not found: {source_key}")

            # 移动（跨设备退化为拷贝）是阻塞 IO，整体卸载线程池
            def _move() -> None:
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(source_path), str(dest_path))
                source_meta = self._metadata_path(source_path)
                if source_meta.exists():
                    # 源对象被并发删除时，sidecar 可能在上面这次检查之后消失
                    with contextlib.suppress(FileNotFoundError):
                        shutil.move(str(source_meta), str(self._metadata_path(dest_path)))

            await to_thread.run_sync(_move)

            logger.info("Moved in local storage", source=source_key, dest=dest_key)
            return True

        except FileNotFoundError as e:
            # 预检之后源对象被并发删除：和"本来就不存在"同样作答
            raise NotFoundError(f"Source file not found: {source_key}") from e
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
        final_path = await self._resolve_key(key)

        # 大小和 etag 在移动之前从临时文件取：落盘之后对象随时可能被并发删除，
        # 那时再去读最终路径会以 FileNotFoundError 收场
        etag = await self._calculate_etag(temp_path)

        # stat + 落盘移动是阻塞 IO，整体卸载线程池
        def _finalize() -> int:
            size = temp_path.stat().st_size
            final_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(temp_path), str(final_path))
            return size

        size = await to_thread.run_sync(_finalize)

        return UploadResult(
            key=key,
            etag=etag,
            size=size,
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
            dir_path = await self._resolve_key(path)
            await to_thread.run_sync(partial(dir_path.mkdir, parents=True, exist_ok=True))
            return True
        except Exception as e:
            raise StorageError(f"Failed to create directory {path}: {e}") from e

    async def delete_directory(self, path: str, recursive: bool = False) -> bool:
        """Delete directory from local storage."""
        try:
            dir_path = await self._resolve_key(path)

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

    async def _resolve_key(self, key: str) -> Path:
        """``_safe_path`` 的异步入口，协程里一律走这里。

        ``resolve()`` 对路径的每一级做 lstat，是阻塞 IO，放到线程池里做；
        校验本身不变（解析软链接后仍须落在存储根之内）。
        """
        return await to_thread.run_sync(self._safe_path, key)

    async def _discard_failed_upload(self, file_path: Path) -> None:
        """Best-effort 清掉一次失败上传写下的数据文件和 sidecar；清不掉只告警，不掩盖原始异常。"""
        for leftover in (file_path, self._metadata_path(file_path)):
            try:
                await aiofiles.os.remove(leftover)
            except FileNotFoundError:
                continue
            except Exception as exc:
                logger.warning("local_upload_cleanup_failed", path=str(leftover), error=str(exc))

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
