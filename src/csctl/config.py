"""Configuration loading, validation, initialization, and secret masking."""

from __future__ import annotations

import os
import re
import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class ConfigError(RuntimeError):
    """Raised when csctl configuration is missing or invalid."""


def default_config_path() -> Path:
    env_path = os.environ.get("CSCTL_CONFIG", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return Path.home() / ".config" / "csctl" / "config.toml"


def default_state_dir() -> Path:
    env_dir = os.environ.get("CSCTL_STATE_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".config" / "csctl" / "state"


def mask_secret(text: str) -> str:
    """Redact Bark keys, tokens, passwords, and licenses from log/error strings."""
    if not text:
        return ""
    masked = text
    # Mask Bark URL path segment: https://host/<device_key>/...
    masked = re.sub(
        r"(https?://[^/\s'\"]*day\.app/)([^/\s'\"]+)",
        r"\1***MASKED***",
        masked,
        flags=re.IGNORECASE,
    )
    # Mask generic key/token/password assignments
    masked = re.sub(
        r"((?:password|license|token|api[_-]?key|secret)\s*[:=]\s*['\"]?)([^'\",\s}]+)",
        r"\1***MASKED***",
        masked,
        flags=re.IGNORECASE,
    )
    # Mask Bearer tokens
    masked = re.sub(r"(Bearer\s+)([A-Za-z0-9._\-]+)", r"\1***MASKED***", masked, flags=re.IGNORECASE)
    return masked


def mask_url(url: str) -> str:
    """Mask URL path/query so secret endpoints are never printed verbatim."""
    if not url:
        return ""
    m = re.match(r"^(https?://[^/]+)(/.*)?$", url.strip())
    if not m:
        return "***MASKED***"
    host = m.group(1)
    path = m.group(2) or ""
    if not path or path == "/":
        return host + "/"
    return f"{host}/***MASKED***"


@dataclass
class InstanceConfig:
    base_url: str = "http://localhost:39000"
    email: str = ""
    password: str = ""
    license: str = ""
    timeout: int = 15


@dataclass
class SchedulerConfig:
    disabled_lanes: list[str] = field(default_factory=list)
    default_lane: str = ""


@dataclass
class LaneConfig:
    name: str
    ssh_host: str = ""
    remote_python: str = ""
    local_paths: list[str] = field(default_factory=list)
    shared_paths: list[str] = field(default_factory=list)
    shared_priority: int = 0
    gpus_idle: int = 1
    gpus_busy: int = 1
    max_gpus: int = 1
    mem_cache_gb: float = 64.0


@dataclass
class MicroscopePreset:
    name: str
    extensions: list[str] = field(default_factory=lambda: [".eer", ".tif", ".tiff", ".mrc"])
    gain_extensions: list[str] = field(default_factory=lambda: [".gain", ".mrc"])
    exclude_patterns: list[str] = field(default_factory=lambda: ["*_gain.*", "*gain_ref*"])
    psize_A: float = 1.0
    accel_kv: float = 300.0
    cs_mm: float = 2.7
    total_dose_e_per_A2: float = 50.0


@dataclass
class DefaultsConfig:
    output_f16: bool = False
    compute_use_ssd: bool = True
    num_plots: int | None = None
    output_fcrop_factor: float | None = None
    use_junk_detector: bool = False
    junk_overlap_threshold: float | None = None
    use_denoiser: bool = False
    denoise_cpus: int | None = None
    blob_diam_min: float = 100.0
    blob_diam_max: float = 200.0
    blob_min_dist: float = 0.5
    blob_num_process: int | None = None
    template_diam: float | None = None
    template_min_dist: float = 0.5
    template_use_ctf: bool = True
    extract_cpus: int | None = None
    box_size_pix: int = 256
    bin_size_pix: int | None = None
    dedup_min_dist_A: float = 20.0
    reject_junk_min_dist_A: float | None = None
    curate_ctf_max_A: float | None = None
    curate_max_reject_pct: float = 100.0
    abinit_init_k: int = 1
    abinit_init_iters: int | None = None
    abinit_final_iters: int | None = None
    abinit_init_minisize: int | None = None
    abinit_final_minisize: int | None = None
    abinit_class_similarity: float | None = None
    abinit_batch_target_min: int = 0
    abinit_batch_target_max: int = 0
    nu_do_dynamic_mask: bool | None = None
    nu_refine_scale_min: bool | None = None
    nu_online_anisomag: bool | None = None
    nu_init_res: float | None = None
    nu_init_res_fast: float | None = None
    rebalance_reject_by: str | None = None
    downstream_mask_output: str = "mask"
    recon_bfactor: float | None = None
    rbmc_mem_cache_gb: float | None = None
    voltools_fill_holes: bool | None = None
    voltools_dilation: float | None = None
    voltools_pad: float | None = None
    local_use_prior: bool | None = None
    local_rot_extent: float | None = None
    local_shift_extent: float | None = None
    local_recenter: bool | None = None
    local_half_map_init: bool | None = None
    local_init_res: float | None = None


@dataclass
class NotifyConfig:
    provider: str = "none"  # "bark" | "webhook" | "none"
    bark_url: str = ""
    bark_group: str = "CryoSPARC"
    webhook_url: str = ""
    webhook_headers: dict[str, str] = field(default_factory=dict)


@dataclass
class WatchConfig:
    poll_interval_sec: int = 60
    stall_minutes: int = 60
    queue_stall_minutes: int = 5
    copy_stall_minutes: int = 10
    max_net_errors: int = 5
    heartbeat_sec: int = 0
    bark_on_intermediate_complete: bool = True
    bark_on_fail: bool = False
    bark_on_disconnect: bool = False


@dataclass
class UiConfig:
    lang: str = "en"


@dataclass
class GpuSharingConfig:
    enabled: bool = False
    prefer_free_gpus_first: bool = True
    max_jobs_per_gpu: int = 2
    max_box_pix: int = 0
    allowed_job_types: list[str] = field(default_factory=lambda: ["homo_abinit", "hetero_refine"])


@dataclass
class CsctlConfig:
    instance: InstanceConfig = field(default_factory=InstanceConfig)
    scheduler: SchedulerConfig = field(default_factory=SchedulerConfig)
    lanes: list[LaneConfig] = field(default_factory=list)
    microscopes: dict[str, MicroscopePreset] = field(default_factory=dict)
    defaults: DefaultsConfig = field(default_factory=DefaultsConfig)
    class2d_presets: dict[str, dict[str, Any]] = field(default_factory=dict)
    gpu_sharing: GpuSharingConfig = field(default_factory=GpuSharingConfig)
    notify: NotifyConfig = field(default_factory=NotifyConfig)
    watch: WatchConfig = field(default_factory=WatchConfig)
    ui: UiConfig = field(default_factory=UiConfig)
    source_path: Path | None = None

    def get_lane(self, name: str) -> LaneConfig | None:
        for lane in self.lanes:
            if lane.name == name:
                return lane
        return None

    def enabled_lanes(self) -> list[LaneConfig]:
        disabled = set(self.scheduler.disabled_lanes)
        return [l for l in self.lanes if l.name not in disabled]

    def get_microscope(self, name: str) -> MicroscopePreset:
        if name in self.microscopes:
            return self.microscopes[name]
        raise ConfigError(
            f"Unknown microscope preset {name!r}. Available: {sorted(self.microscopes.keys())}"
        )


def _filter_dataclass(cls: type, data: dict[str, Any]) -> dict[str, Any]:
    valid = set(cls.__dataclass_fields__.keys())
    return {k: v for k, v in data.items() if k in valid}


def load_config(path: str | Path | None = None, *, allow_missing: bool = False) -> CsctlConfig:
    cfg_path = Path(path).expanduser() if path else default_config_path()
    if not cfg_path.exists():
        if allow_missing:
            return CsctlConfig(source_path=None)
        raise ConfigError(
            f"Config file not found: {cfg_path}\n"
            "Run `csctl init` (or pass --config /path/to/config.toml) to create one."
        )

    try:
        with cfg_path.open("rb") as f:
            raw = tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {cfg_path}: {exc}") from exc

    inst_raw = raw.get("instance") or {}
    sched_raw = raw.get("scheduler") or {}
    lanes_raw = raw.get("lanes") or []
    mscopes_raw = raw.get("microscopes") or {}
    defs_raw = raw.get("defaults") or {}
    c2d_raw = raw.get("class2d_presets") or {}
    gshare_raw = raw.get("gpu_sharing") or {}
    notif_raw = raw.get("notify") or {}
    watch_raw = raw.get("watch") or {}
    ui_raw = raw.get("ui") or {}

    instance = InstanceConfig(**_filter_dataclass(InstanceConfig, inst_raw))
    scheduler = SchedulerConfig(**_filter_dataclass(SchedulerConfig, sched_raw))

    lanes: list[LaneConfig] = []
    for item in lanes_raw:
        if not isinstance(item, dict) or not item.get("name"):
            raise ConfigError("Every [[lanes]] entry must be a table with a non-empty 'name'.")
        lanes.append(LaneConfig(**_filter_dataclass(LaneConfig, item)))

    microscopes: dict[str, MicroscopePreset] = {}
    for mname, mdata in mscopes_raw.items():
        if not isinstance(mdata, dict):
            raise ConfigError(f"[microscopes.{mname}] must be a TOML table.")
        filtered = _filter_dataclass(MicroscopePreset, mdata)
        filtered["name"] = mname
        microscopes[mname] = MicroscopePreset(**filtered)

    defaults = DefaultsConfig(**_filter_dataclass(DefaultsConfig, defs_raw))
    class2d_presets: dict[str, dict[str, Any]] = {}
    for pname, pdata in c2d_raw.items():
        if not isinstance(pdata, dict):
            raise ConfigError(f"[class2d_presets.{pname}] must be a TOML table.")
        class2d_presets[pname] = dict(pdata)
    gpu_sharing = GpuSharingConfig(**_filter_dataclass(GpuSharingConfig, gshare_raw))
    notify = NotifyConfig(**_filter_dataclass(NotifyConfig, notif_raw))
    if notify.provider not in ("bark", "webhook", "none"):
        raise ConfigError(
            f"Invalid notify.provider {notify.provider!r}; expected 'bark', 'webhook', or 'none'."
        )
    watch = WatchConfig(**_filter_dataclass(WatchConfig, watch_raw))
    ui = UiConfig(**_filter_dataclass(UiConfig, ui_raw))

    return CsctlConfig(
        instance=instance,
        scheduler=scheduler,
        lanes=lanes,
        microscopes=microscopes,
        defaults=defaults,
        class2d_presets=class2d_presets,
        gpu_sharing=gpu_sharing,
        notify=notify,
        watch=watch,
        ui=ui,
        source_path=cfg_path,
    )


def _find_example_template() -> Path | None:
    here = Path(__file__).resolve()
    candidates = [
        here.parents[2] / "config.example.toml",
        here.parent / "config.example.toml",
    ]
    for c in candidates:
        if c.exists():
            return c
    return None


def chmod_private(path: Path, is_dir: bool = False) -> None:
    if os.name == "posix":
        try:
            os.chmod(path, 0o700 if is_dir else 0o600)
        except OSError:
            pass


def init_config(path: str | Path | None = None, *, overwrite: bool = False) -> Path:
    """Create a starter config.toml with private permissions on POSIX."""
    dst = Path(path).expanduser() if path else default_config_path()
    if dst.exists() and not overwrite:
        raise ConfigError(f"Config already exists at {dst}. Pass --force to overwrite.")
    dst.parent.mkdir(parents=True, exist_ok=True)
    chmod_private(dst.parent, is_dir=True)

    template = _find_example_template()
    if template is not None:
        shutil.copyfile(template, dst)
    else:
        dst.write_text(
            '[instance]\nbase_url = "http://localhost:39000"\n\n'
            '[notify]\nprovider = "none"\n',
            encoding="utf-8",
        )
    chmod_private(dst, is_dir=False)
    return dst
