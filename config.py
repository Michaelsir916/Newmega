"""Configuration loaded from environment variables (.env file supported)."""
import os
from dataclasses import dataclass

from dotenv import load_dotenv

MB = 1024 ** 2
GB = 1024 ** 3


def _ids(value: str) -> list[int]:
    out = []
    for part in value.replace(",", " ").split():
        try:
            out.append(int(part))
        except ValueError:
            pass
    return out


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None or not v.strip():
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _num(name: str, default, cast=int):
    v = os.getenv(name)
    if v is None or not v.strip():
        return default
    return cast(v.strip())


def _need(name: str) -> str:
    v = os.getenv(name, "").strip()
    if not v:
        raise SystemExit(f"Missing required setting {name}. See .env.example")
    return v


@dataclass(frozen=True)
class Config:
    api_id: int
    api_hash: str
    bot_token: str
    admin_ids: list
    encryption_key: str
    first_session: str

    data_dir: str
    db_path: str
    download_dir: str

    max_parallel_downloads: int
    uploads_per_session: int
    max_concurrent_transmissions: int
    queue_ahead: int
    retry_limit: int
    min_free_gb: float
    strict_order: bool
    progress_interval: int

    use_anonymous: bool
    mega_cooldown_hours: float
    mega_speed_limit_kib: int
    stall_timeout: int

    free_part_bytes: int
    premium_part_bytes: int
    allow_hevc: bool

    megadl_bin: str
    megals_bin: str
    ffmpeg_bin: str
    ffprobe_bin: str


def load() -> Config:
    load_dotenv()
    data_dir = os.getenv("DATA_DIR", "./data").strip() or "./data"
    download_dir = os.getenv("DOWNLOAD_DIR", "").strip() or os.path.join(data_dir, "downloads")
    admin_ids = _ids(_need("ADMIN_IDS"))
    if not admin_ids:
        raise SystemExit("ADMIN_IDS must contain at least one numeric Telegram user id")

    cfg = Config(
        api_id=int(_need("API_ID")),
        api_hash=_need("API_HASH"),
        bot_token=_need("BOT_TOKEN"),
        admin_ids=admin_ids,
        encryption_key=_need("ENCRYPTION_KEY"),
        first_session=os.getenv("SESSION_STRING", "").strip(),
        data_dir=data_dir,
        db_path=os.path.join(data_dir, "bot.db"),
        download_dir=download_dir,
        max_parallel_downloads=max(1, _num("MAX_PARALLEL_DOWNLOADS", 2)),
        uploads_per_session=max(1, _num("UPLOADS_PER_SESSION", 1)),
        max_concurrent_transmissions=max(1, _num("MAX_CONCURRENT_TRANSMISSIONS", 4)),
        queue_ahead=max(1, _num("QUEUE_AHEAD", 3)),
        retry_limit=max(1, _num("RETRY_LIMIT", 4)),
        min_free_gb=_num("MIN_FREE_GB", 5.0, float),
        strict_order=_bool("STRICT_ORDER", True),
        progress_interval=max(3, _num("PROGRESS_INTERVAL", 5)),
        use_anonymous=_bool("USE_ANONYMOUS_MEGA", True),
        mega_cooldown_hours=_num("MEGA_COOLDOWN_HOURS", 6.0, float),
        mega_speed_limit_kib=max(0, _num("MEGA_SPEED_LIMIT_KIB", 0)),
        stall_timeout=max(60, _num("STALL_TIMEOUT", 300)),
        # Telegram allows 2000 MiB (4000 MiB Premium). Keep a safety margin.
        free_part_bytes=_num("FREE_PART_MB", 1900) * MB,
        premium_part_bytes=_num("PREMIUM_PART_MB", 3800) * MB,
        allow_hevc=_bool("ALLOW_HEVC", True),
        megadl_bin=os.getenv("MEGADL_BIN", "megadl"),
        megals_bin=os.getenv("MEGALS_BIN", "megals"),
        ffmpeg_bin=os.getenv("FFMPEG_BIN", "ffmpeg"),
        ffprobe_bin=os.getenv("FFPROBE_BIN", "ffprobe"),
    )
    os.makedirs(cfg.data_dir, exist_ok=True)
    os.makedirs(cfg.download_dir, exist_ok=True)
    return cfg
