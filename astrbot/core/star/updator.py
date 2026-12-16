import asyncio
import contextlib
import os
import shutil
import tempfile
import zipfile
from pathlib import Path

import yaml

from astrbot.core import logger
from astrbot.core.repository import (
    GitUnavailableError,
    normalize_repository_url,
    parse_repository_url,
)
from astrbot.core.utils.astrbot_path import (
    get_astrbot_plugin_path,
    get_astrbot_temp_path,
)
from astrbot.core.utils.io import ensure_dir, remove_dir
from astrbot.core.utils.zip_fix import fix_zip_entry_names

from ..star.star import StarMetadata
from ..updator import RepoZipUpdator
from .plugin_install_cache import resolve_archive, store_archive

PLUGIN_METADATA_FILENAMES = ("metadata.yaml", "metadata.yml")
PLUGIN_METADATA_REQUIRED_FIELDS = ("name", "desc", "version", "author")
PLUGIN_METADATA_MAX_BYTES = 1024 * 1024
PLUGIN_METADATA_TEXT_FIELDS = (
    "name",
    "author",
    "desc",
    "short_desc",
    "version",
    "repo",
    "display_name",
    "astrbot_version",
)


def coerce_plugin_metadata_scalars(metadata: dict) -> None:
    """把 metadata.yaml 中标量字段统一转为字符串（原地修改）。

    PyYAML 会把未加引号的 `version: 1.0` 解析成 float、
    `version: 2025-01-01` 解析成 date，这类写法在插件中很常见，
    不应被判为「必须是非空字符串」。
    """
    for field in PLUGIN_METADATA_TEXT_FIELDS:
        value = metadata.get(field)
        if value is None or isinstance(value, (str, bool, dict, list)):
            continue
        metadata[field] = str(value)


PLUGIN_REPOSITORY_TIMEOUT_SECONDS = 15
PLUGIN_GIT_CLONE_TIMEOUT_SECONDS = 180


class PluginAlreadyExistsError(Exception):
    """安装插件时同名插件已存在（需要用户确认是否覆盖）。

    Attributes:
        dir_name: 插件在插件目录下的目录名。
        existing_version: 已安装插件的版本号（读取失败时为 None）。
        new_version: 待安装插件包的版本号（读取失败时为 None）。
        cache_token: 待安装包在本地缓存中的内容哈希（sha256）。用户确认覆盖后
            带上它复用同一份包，避免重新拉取导致「提示的版本 ≠ 实际安装的包」。
    """

    def __init__(
        self,
        message: str,
        *,
        dir_name: str | None = None,
        existing_version: str | None = None,
        new_version: str | None = None,
        cache_token: str | None = None,
    ) -> None:
        super().__init__(message)
        self.dir_name = dir_name
        self.existing_version = existing_version
        self.new_version = new_version
        self.cache_token = cache_token


class PluginUpdator(RepoZipUpdator):
    def __init__(self, repo_mirror: str = "", verify: str | bool | None = None) -> None:
        super().__init__(repo_mirror, verify=verify)
        self.plugin_store_path = get_astrbot_plugin_path()

    def get_plugin_store_path(self) -> str:
        return self.plugin_store_path

    async def _clone_repository(self, repo_url: str, target_path: str | Path) -> None:
        """浅克隆远程 Git 仓库，不保留 .git 元数据。"""
        git_executable = shutil.which("git")
        if not git_executable:
            raise GitUnavailableError(
                "安装此仓库需要 Git，但当前运行环境中未找到 git 命令。"
            )

        target = Path(target_path)
        if target.exists():
            raise RuntimeError(f"Git clone 目标已存在: {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        process_env = os.environ.copy()
        process_env["GIT_TERMINAL_PROMPT"] = "0"
        process = await asyncio.create_subprocess_exec(
            git_executable,
            "clone",
            "--depth",
            "1",
            "--single-branch",
            "--no-tags",
            "--",
            repo_url,
            str(target),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=process_env,
        )
        try:
            _, stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=PLUGIN_GIT_CLONE_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError as exc:
            process.kill()
            await process.communicate()
            if target.exists():
                remove_dir(str(target))
            raise RuntimeError("Git clone 超时。") from exc

        if process.returncode != 0:
            if target.exists():
                remove_dir(str(target))
            detail = stderr.decode("utf-8", errors="replace").strip()[-2000:]
            raise RuntimeError(f"Git clone 失败: {detail or '未知错误'}")

        git_metadata = target / ".git"
        if git_metadata.exists():
            remove_dir(str(git_metadata))

    async def inspect_repository(
        self,
        repo_url: str,
        proxy: str = "",
    ) -> dict[str, object]:
        """读取并校验仓库中的插件元数据。GitHub HTTP 仓库走加速前缀。"""
        try:
            normalized_url = normalize_repository_url(repo_url)
            repository = parse_repository_url(normalized_url)
        except ValueError as exc:
            raise ValueError("请输入有效的 Git 仓库地址。") from exc

        metadata: object | None = None
        metadata_entry = ""
        metadata_branch = repository.branch or ""
        if repository.transport == "git":
            temp_parent = Path(get_astrbot_temp_path()) / "repository-inspection"
            temp_parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=temp_parent) as temp_dir:
                checkout_path = Path(temp_dir) / repository.name
                await self._clone_repository(normalized_url, checkout_path)
                inspection = self.inspect_plugin_directory(checkout_path)
                metadata = inspection["metadata"]
                metadata_entry = str(inspection.get("metadata_entry") or "")
        else:
            author, repo, branch = await self.resolve_github_source_branch(
                normalized_url,
                proxy=proxy,
            )
            metadata_branch = branch
            proxy = (proxy or "").strip().rstrip("/")
            async with self._create_httpx_client(
                timeout=PLUGIN_REPOSITORY_TIMEOUT_SECONDS
            ) as client:
                for filename in PLUGIN_METADATA_FILENAMES:
                    raw_url = (
                        f"https://raw.githubusercontent.com/"
                        f"{author}/{repo}/{branch}/{filename}"
                    )
                    request_url = self._拼接github加速(raw_url, proxy)
                    async with client.stream("GET", request_url) as response:
                        if response.status_code != 200:
                            continue

                        content_length = response.headers.get("Content-Length")
                        if content_length:
                            try:
                                too_large = (
                                    int(content_length) > PLUGIN_METADATA_MAX_BYTES
                                )
                            except ValueError:
                                too_large = False
                            if too_large:
                                raise ValueError(f"{filename} 超过 1MB。")

                        metadata_bytes = bytearray()
                        async for chunk in response.aiter_bytes():
                            metadata_bytes.extend(chunk)
                            if len(metadata_bytes) > PLUGIN_METADATA_MAX_BYTES:
                                raise ValueError(f"{filename} 超过 1MB。")

                    try:
                        metadata_text = bytes(metadata_bytes).decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise ValueError(f"{filename} 必须使用 UTF-8 编码。") from exc
                    try:
                        metadata = yaml.safe_load(metadata_text)
                    except yaml.YAMLError as exc:
                        raise ValueError(f"{filename} 格式错误。") from exc
                    try:
                        self.validate_plugin_metadata(metadata, filename)
                    except ValueError as exc:
                        raise ValueError(
                            f"插件校验失败：{str(exc).rstrip('。')}。"
                        ) from exc
                    metadata_entry = filename
                    break

        if metadata is None:
            raise ValueError("未在仓库根目录找到 metadata.yaml 或 metadata.yml。")
        normalized_metadata = dict(metadata) if isinstance(metadata, dict) else {}
        if "desc" not in normalized_metadata and "description" in normalized_metadata:
            normalized_metadata["desc"] = normalized_metadata["description"]
        return {
            "valid": True,
            "metadata_entry": metadata_entry,
            "metadata_branch": metadata_branch,
            "name": str(normalized_metadata.get("name") or ""),
            "display_name": normalized_metadata.get("display_name"),
            "desc": str(normalized_metadata.get("desc") or ""),
            "version": str(normalized_metadata.get("version") or ""),
            "author": normalized_metadata.get("author"),
            "repo": str(normalized_metadata.get("repo") or normalized_url),
        }

    async def _stage_pending_archive(
        self,
        *,
        repo_url: str,
        normalized_url: str,
        repository,
        proxy: str,
        download_url: str,
    ) -> tuple[str, str | None]:
        """把待安装的插件包取到本地缓存，返回（内容哈希 token, 包内版本号）。

        版本取自实际要安装的那个包（按 zip 内 metadata 读取，不解压），
        并把同一份字节放进缓存：用户确认覆盖后凭 token 复用，不会再拉一次
        远端内容，从而保证「提示的版本 == 实际安装的包」。

        取包或写缓存失败时不阻断安装流程，token 返回空串，由上层回退为
        重新获取（与改造前行为一致）。
        """
        staging_dir = tempfile.mkdtemp(
            dir=get_astrbot_temp_path(), prefix="plugin_stage_"
        )
        staging_base = os.path.join(staging_dir, "archive")
        zip_path = staging_base + ".zip"
        try:
            try:
                if download_url:
                    logger.info(f"正在下载插件压缩包以读取版本: {download_url}")
                    await self._download_file(download_url, zip_path)
                elif repository.transport == "git":
                    checkout_path = Path(staging_dir) / repository.name
                    await self._clone_repository(normalized_url, checkout_path)
                    shutil.make_archive(
                        staging_base,
                        "zip",
                        root_dir=str(checkout_path.parent),
                        base_dir=checkout_path.name,
                    )
                else:
                    await self.download_from_repo_url(staging_base, repo_url, proxy)
            except Exception as exc:
                # 取包失败不该挡住覆盖确认：交给上层照样弹窗，用户确认后
                # 再走正常下载并在失败时如实报错（与改造前行为一致）。
                logger.warning(
                    f"读取待安装插件包失败，覆盖确认后将重新获取: {exc!s}"
                )
                return "", None

            new_version = None
            try:
                inspection = self.inspect_plugin_archive(zip_path)
                metadata = inspection.get("metadata")
                if isinstance(metadata, dict):
                    version = str(metadata.get("version") or "").strip()
                    new_version = version or None
            except Exception as exc:
                logger.warning(f"读取待安装插件包版本失败: {exc!s}")

            try:
                token = store_archive(zip_path)
            except Exception as exc:
                logger.warning(
                    f"缓存待安装插件包失败，覆盖确认后将重新获取: {exc!s}"
                )
                token = ""
            return token, new_version
        finally:
            with contextlib.suppress(Exception):
                remove_dir(staging_dir)

    async def install(
        self,
        repo_url: str,
        proxy="",
        download_url: str = "",
        cache_token: str = "",
    ) -> str:
        """安装插件包。

        Args:
            repo_url: 插件仓库地址。
            proxy: GitHub 加速前缀。
            download_url: 插件压缩包直链，提供时优先使用。
            cache_token: 覆盖确认前那份包的 sha256。命中时直接解压该包安装，
                不再访问网络；校验失败则回退为重新获取。

        Returns:
            安装后的插件目录路径。
        """
        normalized_url = normalize_repository_url(repo_url)
        repository = parse_repository_url(normalized_url)
        repo_name = self.format_name(repository.name)
        plugin_path = os.path.join(self.plugin_store_path, repo_name)

        if cache_token:
            cached_archive = resolve_archive(cache_token)
            if cached_archive:
                if os.path.exists(plugin_path):
                    # 覆盖前应先由 star_manager 清理旧目录；仍在说明状态异常，
                    # 不擅自删除已有插件，交回上层继续确认。
                    raise PluginAlreadyExistsError(
                        f"安装失败：目录 {repo_name} 已存在。",
                        dir_name=repo_name,
                        cache_token=cache_token,
                    )
                logger.info(
                    f"复用覆盖确认时的插件包安装 {repo_name}: "
                    f"{cache_token[:12]}"
                )
                self.unzip_file(cached_archive, plugin_path, remove_archive=False)
                return plugin_path
            logger.warning(
                f"插件安装缓存已失效，将重新获取插件包: {cache_token[:12]}"
            )

        if os.path.exists(plugin_path):
            # 抓一份待安装包，从真实包内读取「待安装版本」，再抛冲突异常，
            # 供上层转成带版本信息的覆盖确认；包同时留在缓存里待确认后复用。
            token, new_version = await self._stage_pending_archive(
                repo_url=repo_url,
                normalized_url=normalized_url,
                repository=repository,
                proxy=proxy,
                download_url=download_url,
            )
            raise PluginAlreadyExistsError(
                f"安装失败：目录 {repo_name} 已存在。",
                dir_name=repo_name,
                new_version=new_version,
                cache_token=token or None,
            )
        if download_url:
            logger.info(f"正在下载插件压缩包 {repo_name}: {download_url}")
            await self._download_file(download_url, plugin_path + ".zip")
        elif repository.transport == "git":
            try:
                await self._clone_repository(normalized_url, plugin_path)
                self.inspect_plugin_directory(plugin_path)
            except Exception:
                if os.path.exists(plugin_path):
                    remove_dir(plugin_path)
                raise
            return plugin_path
        else:
            await self.download_from_repo_url(plugin_path, repo_url, proxy)
        self.unzip_file(plugin_path + ".zip", plugin_path)

        return plugin_path

    async def update(
        self,
        plugin: StarMetadata,
        proxy="",
        download_url: str = "",
        repo_url: str = "",
    ) -> str:
        repo_url = repo_url or plugin.repo

        if not repo_url and not download_url:
            raise Exception(
                f"插件 {plugin.name} 未指定仓库地址或下载地址。"
            )

        if not plugin.root_dir_name:
            raise Exception(
                f"插件 {plugin.name} 未指定根目录名。"
            )

        plugin_path = os.path.join(self.plugin_store_path, plugin.root_dir_name)

        logger.info(
            f"正在更新插件，路径: {plugin_path}，仓库: {repo_url}",
        )
        normalized_url = normalize_repository_url(repo_url) if repo_url else ""
        repository = parse_repository_url(normalized_url) if normalized_url else None
        if download_url:
            logger.info(
                f"正在下载插件更新压缩包 {plugin.name}: {download_url}"
            )
            await self._download_file(download_url, plugin_path + ".zip")
        elif repository and repository.transport == "git":
            ensure_dir(self.plugin_store_path)
            with tempfile.TemporaryDirectory(
                prefix=".plugin-update-",
                dir=self.plugin_store_path,
            ) as temp_dir:
                checkout_path = Path(temp_dir) / repository.name
                await self._clone_repository(normalized_url, checkout_path)
                self.inspect_plugin_directory(checkout_path)
                remove_dir(plugin_path)
                shutil.move(str(checkout_path), plugin_path)
            return plugin_path
        elif repo_url:
            await self.download_from_repo_url(plugin_path, repo_url, proxy=proxy)

        self.validate_plugin_archive(plugin_path + ".zip")
        try:
            remove_dir(plugin_path)
        except BaseException as e:
            logger.error(
                f"删除旧插件目录 {plugin_path} 失败: {e!s}；改为覆盖安装。",
            )

        self.unzip_file(plugin_path + ".zip", plugin_path)

        return plugin_path

    @classmethod
    def find_plugin_metadata_entry(cls, entries: list[str]) -> str | None:
        """Find AstrBot plugin metadata in archive entries.

        Args:
            entries: Zip archive member names.

        Returns:
            The original archive entry name for plugin metadata, or None.
        """
        update_dir = cls._resolve_archive_root_dir(entries)
        portable_update_dir = os.path.normpath(update_dir).replace("\\", "/")
        if portable_update_dir == ".":
            portable_update_dir = ""

        entries_by_portable_path = {}
        for entry in entries:
            portable_entry = os.path.normpath(entry).replace("\\", "/")
            if portable_entry in ("", "."):
                continue
            entries_by_portable_path[portable_entry] = entry

        metadata_candidates = (
            [
                f"{portable_update_dir}/{filename}"
                for filename in PLUGIN_METADATA_FILENAMES
            ]
            if portable_update_dir
            else list(PLUGIN_METADATA_FILENAMES)
        )
        for candidate in metadata_candidates:
            if candidate in entries_by_portable_path:
                return entries_by_portable_path[candidate]
        return None

    @staticmethod
    def validate_plugin_metadata(metadata: object, metadata_label: str) -> None:
        """Validate AstrBot plugin metadata content.

        Args:
            metadata: Parsed metadata YAML content.
            metadata_label: Metadata filename or archive entry for error messages.

        Raises:
            ValueError: If metadata is malformed or misses required fields.
        """
        if not isinstance(metadata, dict):
            raise ValueError(f"{metadata_label} 格式错误。")

        coerce_plugin_metadata_scalars(metadata)
        normalized_metadata = dict(metadata)
        if "desc" not in normalized_metadata and "description" in normalized_metadata:
            normalized_metadata["desc"] = normalized_metadata["description"]

        missing_fields = [
            field
            for field in PLUGIN_METADATA_REQUIRED_FIELDS
            if field not in normalized_metadata
        ]
        if missing_fields:
            raise ValueError(
                f"{metadata_label} 中缺少必需字段: {', '.join(missing_fields)}。"
            )

        invalid_fields = [
            field
            for field in PLUGIN_METADATA_REQUIRED_FIELDS
            if not isinstance(normalized_metadata[field], str)
            or not normalized_metadata[field].strip()
        ]
        if invalid_fields:
            raise ValueError(
                f"{metadata_label} 中字段 {', '.join(invalid_fields)} 必须是非空字符串。"
            )

    @classmethod
    def inspect_plugin_directory(cls, plugin_path: str | Path) -> dict[str, object]:
        """校验已检出仓库目录中的插件元数据。"""
        root = Path(plugin_path)
        for filename in PLUGIN_METADATA_FILENAMES:
            metadata_path = root / filename
            if not metadata_path.is_file():
                continue
            if metadata_path.stat().st_size > PLUGIN_METADATA_MAX_BYTES:
                raise ValueError(f"{filename} 超过 1MB。")
            try:
                metadata = yaml.safe_load(metadata_path.read_text(encoding="utf-8"))
            except UnicodeDecodeError as exc:
                raise ValueError(f"{filename} 必须使用 UTF-8 编码。") from exc
            except yaml.YAMLError as exc:
                raise ValueError(f"{filename} 格式错误。") from exc
            cls.validate_plugin_metadata(metadata, filename)
            return {"metadata_entry": filename, "metadata": metadata}
        raise ValueError("未在仓库根目录找到 metadata.yaml 或 metadata.yml。")

    @classmethod
    def inspect_plugin_archive(cls, zip_path: str) -> dict[str, object]:
        """Inspect plugin metadata in an AstrBot plugin archive.

        Args:
            zip_path: Path to the plugin archive.

        Returns:
            A dict containing the metadata entry and parsed metadata.

        Raises:
            ValueError: If the archive is not a valid AstrBot plugin.
        """
        try:
            with zipfile.ZipFile(zip_path, "r") as z:
                metadata_entry = cls.find_plugin_metadata_entry(z.namelist())
                if metadata_entry is None:
                    raise ValueError(
                        "压缩包不是合法的 AstrBot 插件：未找到 metadata.yaml 或 metadata.yml。"
                    )

                try:
                    metadata_text = z.read(metadata_entry).decode("utf-8")
                    metadata = yaml.safe_load(metadata_text)
                except UnicodeDecodeError as exc:
                    raise ValueError(f"{metadata_entry} 必须使用 UTF-8 编码。") from exc
                except yaml.YAMLError as exc:
                    raise ValueError(f"{metadata_entry} 格式错误。") from exc

                cls.validate_plugin_metadata(metadata, metadata_entry)
                return {
                    "metadata_entry": metadata_entry,
                    "metadata": metadata,
                }
        except zipfile.BadZipFile as exc:
            raise ValueError("插件压缩包格式错误。") from exc

    @classmethod
    def validate_plugin_archive(cls, zip_path: str) -> str:
        """Validate that an archive contains a valid AstrBot plugin.

        Args:
            zip_path: Path to the plugin archive.

        Returns:
            The archive entry name of the plugin metadata file.

        Raises:
            ValueError: If the archive is not a valid AstrBot plugin.
        """
        inspection = cls.inspect_plugin_archive(zip_path)
        return str(inspection["metadata_entry"])

    def unzip_file(
        self,
        zip_path: str,
        target_dir: str,
        remove_archive: bool = True,
    ) -> None:
        """解压插件包到目标目录。

        Args:
            zip_path: 插件压缩包路径。
            target_dir: 解压目标目录。
            remove_archive: 解压后是否删除压缩包。覆盖确认流程需要在解压后
                保留缓存包，此时传 False。
        """
        self.validate_plugin_archive(zip_path)
        ensure_dir(target_dir)
        logger.info(f"Extracting archive: {zip_path}")
        with zipfile.ZipFile(zip_path, "r") as z:
            fix_zip_entry_names(z)
            update_dir = self._resolve_archive_root_dir(z.namelist())
            z.extractall(target_dir)

        self._finalize_extracted_archive(
            zip_path,
            target_dir,
            update_dir,
            remove_archive=remove_archive,
        )
