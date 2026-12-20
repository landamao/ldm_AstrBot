"""日志系统，统一将标准 logging 输出转发到 loguru。"""

import asyncio
import json
import logging
import os
import re
import sys
import threading
import time
from asyncio import Queue
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger as _raw_loguru_logger

from astrbot.core.config.default import VERSION
from astrbot.core.utils.astrbot_path import (
    get_astrbot_config_path,
    get_astrbot_data_path,
    get_astrbot_path,
    get_astrbot_plugin_path,
)

CACHED_SIZE = 500
# 启动横幅期间控制台缓冲，防止极端情况下内存膨胀
_CONSOLE_BUFFER_MAX = 2000
# main 启动横幅时置位；LogManager 初始化时读取，避免 import 窗口日志打穿动画
_CONSOLE_PAUSE_ENV = "LDMBOT_PAUSE_CONSOLE"
# 插件日志级别系统 (#9342)
PLUGIN_LOGGER_PREFIX = "astrbot.plugin."
PLUGIN_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
# WebUI 日志行里的 SGR 颜色转义，以及行首的 `[MM-DD HH:MM:SS.mmm] ` 时间戳
_ANSI_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")
_LOG_PREFIX_TS_RE = re.compile(r"^\[\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}\]\s*")

if TYPE_CHECKING:
    from loguru import Record


class _RecordEnricherFilter(logging.Filter):
    """为 logging.LogRecord 注入 AstrBot 日志字段。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name.startswith(PLUGIN_LOGGER_PREFIX):
            # 插件专属 logger 的记录直接带上插件名，供 WebUI 按插件筛选
            plugin_name = record.name[len(PLUGIN_LOGGER_PREFIX) :]
            record.plugin_tag = f"[{plugin_name}]"
            record.source = "plugin"
            record.plugin_name = plugin_name
        else:
            is_plugin = _is_plugin_path(record.pathname)
            record.plugin_tag = "[Plug]" if is_plugin else "[Core]"
            record.source = "plugin" if is_plugin else "core"
            record.plugin_name = None
        record.short_levelname = _get_short_level_name(record.levelname)
        record.astrbot_version_tag = (
            f" [v{VERSION}]" if record.levelno >= logging.WARNING else ""
        )
        record.source_file = _build_source_file(record.pathname)
        record.source_line = record.lineno
        record.is_trace = record.name == "astrbot.trace"
        return True


class _QueueAnsiColorFilter(logging.Filter):
    """Attach ANSI color prefix for WebUI console rendering."""

    _LEVEL_COLOR = {
        "DEBUG": "\u001b[1;36m",
        "INFO": "\u001b[32m",
        "WARNING": "\u001b[1;33m",
        "ERROR": "\u001b[31m",
        "CRITICAL": "\u001b[1;31m",
    }

    def filter(self, record: logging.LogRecord) -> bool:
        record.ansi_prefix = self._LEVEL_COLOR.get(record.levelname, "\u001b[0m")
        record.ansi_reset = "\u001b[0m"
        return True


def _is_under_dir(path: str, directory: str) -> bool:
    """Whether normalized realpath ``path`` is ``directory`` or under it."""
    try:
        real_path = os.path.normcase(os.path.realpath(path))
        real_dir = os.path.normcase(os.path.realpath(directory))
    except OSError:
        return False
    return real_path == real_dir or real_path.startswith(real_dir + os.sep)


def _is_plugin_path(pathname: str | None) -> bool:
    if not pathname:
        return False
    try:
        if _is_under_dir(pathname, get_astrbot_plugin_path()):
            return True
        builtin_root = os.path.join(get_astrbot_path(), "astrbot", "builtin_stars")
        return _is_under_dir(pathname, builtin_root)
    except Exception:
        norm_path = os.path.normpath(pathname)
        return ("plugins" in norm_path) or ("builtin_stars" in norm_path)


def _get_short_level_name(level_name: str) -> str:
    level_map = {
        "DEBUG": "DBUG",
        "INFO": "INFO",
        "WARNING": "WARN",
        "ERROR": "ERRO",
        "CRITICAL": "CRIT",
    }
    return level_map.get(level_name, level_name[:4].upper())


def _build_source_file(pathname: str | None) -> str:
    if not pathname:
        return "unknown"
    dirname = os.path.dirname(pathname)
    return (
        os.path.basename(dirname) + "." + os.path.basename(pathname).replace(".py", "")
    )


def _patch_record(record: "Record") -> None:
    extra = record["extra"]
    extra.setdefault("plugin_tag", "[Core]")
    extra.setdefault("short_levelname", _get_short_level_name(record["level"].name))
    level_no = record["level"].no
    extra.setdefault("astrbot_version_tag", f" [v{VERSION}]" if level_no >= 30 else "")
    extra.setdefault("source_file", _build_source_file(record["file"].path))
    extra.setdefault("source_line", record["line"])
    extra.setdefault("is_trace", False)


_loguru = _raw_loguru_logger.patch(_patch_record)


class _LoguruInterceptHandler(logging.Handler):
    """将 logging 记录转发到 loguru。"""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            level: str | int = _loguru.level(record.levelname).name
        except ValueError:
            level = record.levelno

        payload = {
            "plugin_tag": getattr(record, "plugin_tag", "[Core]"),
            "short_levelname": getattr(
                record,
                "short_levelname",
                _get_short_level_name(record.levelname),
            ),
            "astrbot_version_tag": getattr(record, "astrbot_version_tag", ""),
            "source_file": getattr(
                record, "source_file", _build_source_file(record.pathname)
            ),
            "source_line": getattr(record, "source_line", record.lineno),
            "is_trace": getattr(record, "is_trace", record.name == "astrbot.trace"),
        }

        _loguru.bind(**payload).opt(exception=record.exc_info).log(
            level,
            record.getMessage(),
        )


class LogBroker:
    """日志代理类，用于缓存和分发日志消息。"""

    # 去重指纹只比较「去掉行首毫秒时间戳与 ANSI 颜色后的正文」。
    # data 里的时间戳取自 LogRecord.created：同一条记录被多个 handler / 事件重投
    # 连续打印时正文完全一致（毫秒可能相同也可能差 1~2ms），窗口内视为重复。
    _DEDUP_WINDOW_SECONDS = 0.05
    _DEDUP_PRUNE_EVERY = 128

    def __init__(self) -> None:
        self.log_cache = deque(maxlen=CACHED_SIZE)
        self.subscribers: list[Queue] = []
        self._dedup_lock = threading.Lock()
        self._recent_fingerprints: dict[tuple[str, str], float] = {}
        self._dedup_tick = 0

    def register(self) -> Queue:
        q = Queue(maxsize=CACHED_SIZE + 10)
        with self._dedup_lock:
            self.subscribers.append(q)
        return q

    def unregister(self, q: Queue) -> None:
        with self._dedup_lock:
            try:
                self.subscribers.remove(q)
            except ValueError:
                pass

    @staticmethod
    def _fingerprint(log_entry: dict) -> tuple[str, str] | None:
        data = log_entry.get("data")
        if not isinstance(data, str) or not data:
            return None
        normalized = _ANSI_SGR_RE.sub("", data)
        normalized = _LOG_PREFIX_TS_RE.sub("", normalized, count=1).strip()
        if not normalized:
            return None
        return str(log_entry.get("level", "")), normalized

    def publish(self, log_entry: dict) -> None:
        now = time.monotonic()
        with self._dedup_lock:
            fingerprint = self._fingerprint(log_entry)
            if fingerprint is not None:
                self._dedup_tick += 1
                if self._dedup_tick % self._DEDUP_PRUNE_EVERY == 0:
                    cutoff = now - self._DEDUP_WINDOW_SECONDS
                    self._recent_fingerprints = {
                        key: seen_at
                        for key, seen_at in self._recent_fingerprints.items()
                        if seen_at >= cutoff
                    }
                # 同一条日志在极短窗口内重复投递（重复 handler、事件被重复派发、
                # SSE/历史回放与实时流交叠等）只保留第一份，避免 WebUI 与控制台
                # 每条日志显示两三遍
                last_seen = self._recent_fingerprints.get(fingerprint)
                if (
                    last_seen is not None
                    and now - last_seen < self._DEDUP_WINDOW_SECONDS
                ):
                    return
                self._recent_fingerprints[fingerprint] = now
            self.log_cache.append(log_entry)
            subscribers = list(self.subscribers)
        for q in subscribers:
            try:
                q.put_nowait(log_entry)
            except asyncio.QueueFull:
                pass


class LogQueueHandler(logging.Handler):
    """日志处理器，用于将日志消息发送到 LogBroker。"""

    def __init__(self, log_broker: LogBroker) -> None:
        super().__init__()
        self.log_broker = log_broker

    def emit(self, record: logging.LogRecord) -> None:
        # 同一条 LogRecord 可能因 handler 重复挂载、或日志向父级 logger 传播被
        # 多个 LogQueueHandler 处理；标记后只入队一次，避免 WebUI 每条日志显示两遍
        if getattr(record, "_astrbot_broker_published", False):
            return
        record._astrbot_broker_published = True
        log_entry = self.format(record)
        # source/plugin_name 由 _RecordEnricherFilter 注入；getattr 兜底防止
        # 未经该过滤器的记录（如子 logger 传播）导致字段缺失
        plugin_name = getattr(record, "plugin_name", None)
        if plugin_name is None and record.name.startswith(PLUGIN_LOGGER_PREFIX):
            plugin_name = record.name[len(PLUGIN_LOGGER_PREFIX) :]
        source = getattr(record, "source", None)
        if not source:
            source = (
                "plugin"
                if plugin_name or _is_plugin_path(record.pathname)
                else "core"
            )
        self.log_broker.publish(
            {
                "level": record.levelname,
                "time": time.time(),
                "data": log_entry,
                "source": source,
                "plugin_name": plugin_name,
            },
        )


class _AsyncioConnLostSpamFilter(logging.Filter):
    """限频丢弃 asyncio 对死连接的重复写失败告警。

    对端断开后，向已关闭 transport 的每一次 write 都会产生一条
    "socket.send() raised exception."。当流式响应（备份下载、日志 SSE 等）
    被持续泵入死连接时，该告警每秒可达数百条，足以打爆 journald 与日志
    文件并拖垮内存（2026-09 备份导出冻结事故的放大器）。
    同一消息 10 秒内只放行第一条，其余在 logging 层直接丢弃，
    不再进入 loguru / 控制台 / 文件日志。
    """

    _MESSAGE_MARK = "socket.send() raised exception"
    _WINDOW_SECONDS = 10.0

    def __init__(self) -> None:
        super().__init__()
        self._last_allowed = 0.0

    def filter(self, record: logging.LogRecord) -> bool:
        if self._MESSAGE_MARK not in record.getMessage():
            return True
        now = time.monotonic()
        if now - self._last_allowed < self._WINDOW_SECONDS:
            return False
        self._last_allowed = now
        return True


class LogManager:
    _LOGGER_HANDLER_FLAG = "_astrbot_loguru_handler"
    _ENRICH_FILTER_FLAG = "_astrbot_enrich_filter"
    # 多线程（插件加载 / 日志代理解析）并发调用 set_queue_handler 时串行化，
    # 防止两个线程同时通过「尚无 LogQueueHandler」检查而各挂一个 handler
    _queue_handler_lock = threading.Lock()

    _configured = False
    _console_sink_id: int | None = None
    _file_sink_id: int | None = None
    _trace_sink_id: int | None = None
    _plugin_logger_names: set[str] = set()
    _plugin_level_overrides: dict[str, str] | None = None
    _log_broker: "LogBroker | None" = None
    # 启动横幅期间挂起控制台输出：日志仍写文件/WebUI，只暂存终端行
    _console_lock = threading.Lock()
    _console_paused = False
    _console_buffer: deque[str] = deque(maxlen=_CONSOLE_BUFFER_MAX)
    _NOISY_LOGGER_LEVELS: dict[str, int] = {
        "aiosqlite": logging.WARNING,
        "filelock": logging.WARNING,
        "asyncio": logging.WARNING,
        "tzlocal": logging.WARNING,
        "apscheduler": logging.WARNING,
    }

    @classmethod
    def _default_log_path(cls) -> str:
        return os.path.join(get_astrbot_data_path(), "logs", "ldmbot.log")

    @classmethod
    def _plugin_log_levels_path(cls) -> Path:
        return Path(get_astrbot_config_path()) / "plugin_log_levels.json"

    @classmethod
    def _resolve_log_path(cls, configured_path: str | None) -> str:
        if not configured_path:
            return cls._default_log_path()
        if os.path.isabs(configured_path):
            return configured_path
        return os.path.join(get_astrbot_data_path(), configured_path)

    @classmethod
    def _console_stream(cls):
        """控制台真实输出流。

        优先 ``sys.__stdout__``，避免进程内 ``redirect_stdout``（例如 pip 安装
        把 stdout 接到 logger）时，loguru sink 再写回同一流形成递归。
        """
        return sys.__stdout__ or sys.stdout

    @classmethod
    def _console_sink(cls, message) -> None:
        """可暂停的控制台 sink：横幅动画期间缓冲，结束后一次性刷出。"""
        text = str(message)
        with cls._console_lock:
            if cls._console_paused:
                cls._console_buffer.append(text)
                return
            out = cls._console_stream()
            out.write(text)
            out.flush()

    @classmethod
    def pause_console(cls) -> None:
        """挂起控制台日志输出（文件 / WebUI 队列不受影响）。"""
        with cls._console_lock:
            cls._console_paused = True
        os.environ[_CONSOLE_PAUSE_ENV] = "1"

    @classmethod
    def resume_console(cls) -> None:
        """恢复控制台输出，并冲刷挂起期间缓冲的日志。"""
        with cls._console_lock:
            cls._console_paused = False
            os.environ.pop(_CONSOLE_PAUSE_ENV, None)
            if not cls._console_buffer:
                return
            buffered = "".join(cls._console_buffer)
            cls._console_buffer.clear()
        # 锁外写，避免与横幅线程长时间互斥
        try:
            out = cls._console_stream()
            out.write(buffered)
            out.flush()
        except Exception:
            pass

    @classmethod
    def is_console_paused(cls) -> bool:
        with cls._console_lock:
            return cls._console_paused

    @classmethod
    def _setup_loguru(cls) -> None:
        if cls._configured:
            return

        _loguru.remove()
        # 若 main 已因横幅置位，初始化即挂起，覆盖 import 窗口
        if os.environ.get(_CONSOLE_PAUSE_ENV, "").strip() in ("1", "true", "True", "yes"):
            cls._console_paused = True
        # 用可暂停 sink 替代直接写 sys.stdout，便于启动横幅零阻塞
        cls._console_sink_id = _loguru.add(
            cls._console_sink,
            level="DEBUG",
            colorize=True,
            filter=lambda record: not record["extra"].get("is_trace", False),
            format=(
                "<green>[{time:HH:mm:ss.SSS}]</green> {extra[plugin_tag]} "
                "<level>[{extra[short_levelname]}]</level>{extra[astrbot_version_tag]} "
                "[{extra[source_file]}:{extra[source_line]}]: <level>{message}</level>"
            ),
        )
        cls._configured = True

    @classmethod
    def _setup_root_bridge(cls) -> None:
        root_logger = logging.getLogger()

        has_handler = any(
            getattr(handler, cls._LOGGER_HANDLER_FLAG, False)
            for handler in root_logger.handlers
        )
        if not has_handler:
            handler = _LoguruInterceptHandler()
            setattr(handler, cls._LOGGER_HANDLER_FLAG, True)
            root_logger.addHandler(handler)
        root_logger.setLevel(logging.DEBUG)
        for name, level in cls._NOISY_LOGGER_LEVELS.items():
            logging.getLogger(name).setLevel(level)

        # 死连接泵送期间 asyncio 的 conn_lost 告警会刷爆日志系统，源头限频
        asyncio_logger = logging.getLogger("asyncio")
        if not any(
            isinstance(item, _AsyncioConnLostSpamFilter)
            for item in asyncio_logger.filters
        ):
            asyncio_logger.addFilter(_AsyncioConnLostSpamFilter())

    @classmethod
    def _ensure_logger_enricher_filter(cls, logger: logging.Logger) -> None:
        has_filter = any(
            getattr(existing_filter, cls._ENRICH_FILTER_FLAG, False)
            for existing_filter in logger.filters
        )
        if not has_filter:
            enrich_filter = _RecordEnricherFilter()
            setattr(enrich_filter, cls._ENRICH_FILTER_FLAG, True)
            logger.addFilter(enrich_filter)

    @classmethod
    def _ensure_logger_intercept_handler(cls, logger: logging.Logger) -> None:
        has_handler = any(
            getattr(handler, cls._LOGGER_HANDLER_FLAG, False)
            for handler in logger.handlers
        )
        if not has_handler:
            handler = _LoguruInterceptHandler()
            setattr(handler, cls._LOGGER_HANDLER_FLAG, True)
            logger.addHandler(handler)

    @classmethod
    def GetLogger(cls, log_name: str = "default") -> logging.Logger:
        cls._setup_loguru()
        cls._setup_root_bridge()

        logger = logging.getLogger(log_name)
        cls._ensure_logger_enricher_filter(logger)
        cls._ensure_logger_intercept_handler(logger)
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        return logger

    @classmethod
    def _load_plugin_level_overrides(cls) -> dict[str, str]:
        """Lazily load persisted per-plugin log level overrides from disk."""
        if cls._plugin_level_overrides is None:
            cls._plugin_level_overrides = {}
            try:
                with cls._plugin_log_levels_path().open(encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    cls._plugin_level_overrides = {
                        str(name): str(level).upper()
                        for name, level in data.items()
                        if str(level).upper() in PLUGIN_LOG_LEVELS
                    }
            except (OSError, ValueError):
                pass
        return cls._plugin_level_overrides

    @classmethod
    def get_plugin_log_level(cls, plugin_name: str) -> str | None:
        """Get the log level override of a plugin.

        Args:
            plugin_name: The plugin name.

        Returns:
            The configured level name, or None if the plugin follows the global level.
        """
        return cls._load_plugin_level_overrides().get(plugin_name)

    @classmethod
    def set_plugin_log_level(cls, plugin_name: str, level: str | None) -> None:
        """Persist and apply a per-plugin log level override.

        Args:
            plugin_name: The plugin name.
            level: The level name to apply, or None to follow the global level.

        Raises:
            ValueError: If the level name is not valid.
        """
        import tempfile

        overrides = dict(cls._load_plugin_level_overrides())
        if level is None:
            overrides.pop(plugin_name, None)
        else:
            level = level.upper()
            if level not in PLUGIN_LOG_LEVELS:
                raise ValueError(f"Invalid log level: {level}")
            overrides[plugin_name] = level

        config_path = cls._plugin_log_levels_path()
        config_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=config_path.parent,
                prefix=f".{config_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as f:
                temp_path = Path(f.name)
                json.dump(overrides, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            temp_path.replace(config_path)
        except Exception:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
            raise

        cls._plugin_level_overrides = overrides

        if plugin_name in cls._plugin_logger_names:
            logging.getLogger(f"{PLUGIN_LOGGER_PREFIX}{plugin_name}").setLevel(
                cls._effective_plugin_log_level(plugin_name)
            )

    @classmethod
    def _effective_plugin_log_level(cls, plugin_name: str) -> int:
        override = cls.get_plugin_log_level(plugin_name)
        if override:
            return logging.getLevelName(override)
        base_level = logging.getLogger("astrbot").level
        return base_level if base_level > 0 else logging.INFO

    @classmethod
    def get_plugin_logger(cls, plugin_name: str) -> logging.Logger:
        """Get or create the dedicated logger for a plugin.

        The logger is isolated from the global ``astrbot`` logger so its level
        can be tuned independently. Its level defaults to the persisted
        per-plugin override, falling back to the current global level.

        Args:
            plugin_name: The plugin name.

        Returns:
            The plugin's dedicated logger.
        """
        plugin_logger = cls.GetLogger(f"{PLUGIN_LOGGER_PREFIX}{plugin_name}")
        if plugin_name not in cls._plugin_logger_names:
            cls._plugin_logger_names.add(plugin_name)
            if cls._log_broker is not None:
                cls.set_queue_handler(plugin_logger, cls._log_broker)
        # GetLogger() resets the level to DEBUG, so re-apply the effective level.
        plugin_logger.setLevel(cls._effective_plugin_log_level(plugin_name))
        return plugin_logger

    @classmethod
    def set_queue_handler(cls, logger: logging.Logger, log_broker: LogBroker) -> None:
        cls._log_broker = log_broker
        targets = [logger]
        if logger.name == "astrbot":
            targets.extend(
                logging.getLogger(f"{PLUGIN_LOGGER_PREFIX}{name}")
                for name in cls._plugin_logger_names
            )
        for target in targets:
            cls._ensure_logger_enricher_filter(target)

            with cls._queue_handler_lock:
                existing = [
                    h for h in target.handlers if isinstance(h, LogQueueHandler)
                ]
                if existing:
                    # 自愈：历史上并发挂载或插件热重载可能在同一 logger 上留下
                    # 多个 LogQueueHandler，只保留第一个，多余的摘掉
                    for extra in existing[1:]:
                        target.removeHandler(extra)
                    continue

                handler = LogQueueHandler(log_broker)
                handler.setLevel(logging.DEBUG)
                handler.addFilter(_QueueAnsiColorFilter())
                handler.setFormatter(
                    logging.Formatter(
                        "%(ansi_prefix)s[%(asctime)s.%(msecs)03d] %(plugin_tag)s [%(short_levelname)s]%(astrbot_version_tag)s "
                        "[%(source_file)s:%(source_line)d]: %(message)s%(ansi_reset)s",
                        # WebUI 面板日志：年份几乎无用还占宽，只保留 月-日 时:分:秒
                        datefmt="%m-%d %H:%M:%S",
                    ),
                )
                target.addHandler(handler)

    @classmethod
    def _remove_sink(cls, sink_id: int | None) -> None:
        if sink_id is None:
            return
        try:
            _loguru.remove(sink_id)
        except ValueError:
            pass

    @classmethod
    def _add_file_sink(
        cls,
        *,
        file_path: str,
        level: int,
        max_mb: int | None,
        backup_count: int,
        trace: bool,
    ) -> int:
        os.makedirs(os.path.dirname(file_path) or ".", exist_ok=True)
        rotation = f"{max_mb} MB" if max_mb and max_mb > 0 else None
        retention = (
            backup_count if rotation and backup_count and backup_count > 0 else None
        )
        if trace:
            return _loguru.add(
                file_path,
                level="INFO",
                format="[{time:YYYY-MM-DD HH:mm:ss.SSS}] {message}",
                encoding="utf-8",
                rotation=rotation,
                retention=retention,
                enqueue=True,
                filter=lambda record: record["extra"].get("is_trace", False),
            )

        logging_level_name = logging.getLevelName(level)
        if isinstance(logging_level_name, int):
            logging_level_name = "INFO"
        return _loguru.add(
            file_path,
            level=logging_level_name,
            format=(
                "[{time:YYYY-MM-DD HH:mm:ss.SSS}] {extra[plugin_tag]} "
                "[{extra[short_levelname]}]{extra[astrbot_version_tag]} "
                "[{extra[source_file]}:{extra[source_line]}]: {message}"
            ),
            encoding="utf-8",
            rotation=rotation,
            retention=retention,
            enqueue=True,
            filter=lambda record: not record["extra"].get("is_trace", False),
        )

    @classmethod
    def configure_logger(
        cls,
        logger: logging.Logger,
        config: dict | None,
        override_level: str | None = None,
    ) -> None:
        if not config:
            return

        level = override_level or config.get("log_level")
        if level:
            try:
                logger.setLevel(level)
            except Exception:
                logger.setLevel(logging.INFO)

            # Plugin loggers without an explicit override follow the global level.
            plugin_level = logger.level
            overrides = cls._load_plugin_level_overrides()
            for name in cls._plugin_logger_names:
                if name not in overrides:
                    logging.getLogger(f"{PLUGIN_LOGGER_PREFIX}{name}").setLevel(
                        plugin_level
                    )

        if "log_file" in config:
            file_conf = config.get("log_file") or {}
            enable_file = bool(file_conf.get("enable", False))
            file_path = file_conf.get("path")
            max_mb = file_conf.get("max_mb")
        else:
            enable_file = bool(config.get("log_file_enable", False))
            file_path = config.get("log_file_path")
            max_mb = config.get("log_file_max_mb")

        cls._remove_sink(cls._file_sink_id)
        cls._file_sink_id = None

        if not enable_file:
            return

        try:
            cls._file_sink_id = cls._add_file_sink(
                file_path=cls._resolve_log_path(file_path),
                level=logger.level,
                max_mb=max_mb,
                backup_count=3,
                trace=False,
            )
        except Exception as e:
            logger.error(f"Failed to add file sink: {e}")

    @classmethod
    def configure_trace_logger(cls, config: dict | None) -> None:
        if not config:
            return

        enable = bool(
            config.get("trace_log_enable")
            or (config.get("log_file", {}) or {}).get("trace_enable", False)
        )
        path = config.get("trace_log_path")
        max_mb = config.get("trace_log_max_mb")
        if "log_file" in config:
            legacy = config.get("log_file") or {}
            path = path or legacy.get("trace_path")
            max_mb = max_mb or legacy.get("trace_max_mb")

        trace_logger = logging.getLogger("astrbot.trace")
        cls._ensure_logger_enricher_filter(trace_logger)
        cls._ensure_logger_intercept_handler(trace_logger)
        trace_logger.setLevel(logging.INFO)
        trace_logger.propagate = False

        cls._remove_sink(cls._trace_sink_id)
        cls._trace_sink_id = None

        if not enable:
            return

        cls._trace_sink_id = cls._add_file_sink(
            file_path=cls._resolve_log_path(path or "logs/ldmbot.trace.log"),
            level=logging.INFO,
            max_mb=max_mb,
            backup_count=3,
            trace=True,
        )
