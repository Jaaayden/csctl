from pathlib import Path

import pytest

from csctl.config import ConfigError, CsctlConfig, init_config, load_config, mask_secret, mask_url


def test_default_config_is_neutral() -> None:
    cfg = CsctlConfig()
    assert cfg.gpu_sharing.enabled is False
    assert cfg.defaults.use_junk_detector is False
    assert cfg.defaults.use_denoiser is False
    assert cfg.defaults.downstream_mask_output == "mask"
    assert cfg.defaults.abinit_batch_target_max == 0
    assert cfg.defaults.output_f16 is False
    assert cfg.class2d_presets == {}
    assert cfg.ui.lang == "en"


def test_load_config_and_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_file = tmp_path / "custom.toml"
    cfg_file.write_text(
        """
[instance]
base_url = "http://cs.local:39000"
timeout = 20

[scheduler]
disabled_lanes = ["bad-lane"]

[[lanes]]
name = "node-a"
ssh_host = "u@node-a"
local_paths = ["/local"]
shared_paths = ["/shared"]
shared_priority = 1

[microscopes.scope_a]
extensions = [".tif", ".tiff"]
psize_A = 1.05

[class2d_presets.fast]
class2D_K = 50
class2D_max_res = 6.0

[notify]
provider = "bark"
bark_url = "https://api.day.app/SECRETKEY123/"
bark_group = "CryoSPARC"

[ui]
lang = "zh"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("CSCTL_CONFIG", str(cfg_file))
    cfg = load_config()
    assert cfg.instance.base_url == "http://cs.local:39000"
    assert cfg.instance.timeout == 20
    assert cfg.scheduler.disabled_lanes == ["bad-lane"]
    assert cfg.get_microscope("scope_a").psize_A == 1.05
    assert cfg.class2d_presets["fast"] == {"class2D_K": 50, "class2D_max_res": 6.0}
    assert cfg.notify.provider == "bark"
    assert cfg.ui.lang == "zh"
    with pytest.raises(ConfigError):
        cfg.get_microscope("unknown")


def test_secret_masking() -> None:
    assert "SECRETKEY123" not in mask_secret("POST https://api.day.app/SECRETKEY123/ failed")
    assert "my_pw" not in mask_secret('password="my_pw"')
    assert "tok999" not in mask_secret("Authorization: Bearer tok999")
    assert mask_url("https://api.day.app/SECRETKEY123/") == "https://api.day.app/***MASKED***"


def test_init_config_creates_private_file(tmp_path: Path) -> None:
    dst = tmp_path / "sub" / "config.toml"
    created = init_config(dst)
    assert created == dst and dst.exists()
    with pytest.raises(ConfigError):
        init_config(dst, overwrite=False)
    init_config(dst, overwrite=True)
