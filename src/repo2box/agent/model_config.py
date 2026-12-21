"""Model credentials belong to the operator, never to the target repository."""

import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from ..settings import user_dir


def _path() -> Path:
    return user_dir() / "model.json"


def _compatible_url(value: str) -> str:
    try:
        url = urlsplit(value)
        if (
            url.scheme in {"https", "http"}
            and url.hostname
            and url.port != 0
            and url.username is None
            and not re.search(r"[\s\\?#{}\x00-\x1f\x7f]", value)
            and not url.path.rstrip("/").lower().endswith(("/chat/completions", "/responses"))
        ):
            return value.rstrip("/")
    except ValueError:
        pass
    raise ValueError("请填写完整的 HTTP(S) Base URL，不含凭据、查询参数或接口名")


def _validate(model: str, key: str, base_url: str | None) -> tuple[str, str, str | None]:
    if not isinstance(key, str) or not key or any(c.isspace() or not c.isprintable() for c in key):
        raise ValueError("请设置有效的模型 API Key")
    if not isinstance(model, str) or not isinstance(base_url, (str, type(None))):
        raise TypeError("请填写模型 ID 和有效的接口地址")
    if base_url is not None:
        if not re.fullmatch(r"[\w.:+-]+(?:/[\w.:+-]+)*", model):
            raise ValueError("请填写服务商提供的模型 ID")
        return model, key, _compatible_url(base_url)
    if not re.fullmatch(r"[\w.-]+/[\w/.:+-]+", model):
        raise ValueError("Set REPO2BOX_MODEL to provider/model or configure an API base URL")
    return model, key, None


@dataclass(frozen=True, kw_only=True)
class ModelConfig:
    """Complete provider settings for a single engine, independent of operator defaults."""

    model: str
    api_key: str = field(repr=False)
    base_url: str | None = None

    def __post_init__(self):
        _, _, url = _validate(self.model, self.api_key, self.base_url)
        object.__setattr__(self, "base_url", url)


def load_model(override: ModelConfig | None = None) -> tuple[str, str, str | None]:
    if override is not None:
        return override.model, override.api_key, override.base_url
    # Never combine an environment-supplied URL with a key stored for another host.
    model = os.getenv("REPO2BOX_MODEL")
    key = os.getenv("REPO2BOX_MODEL_KEY")
    url = os.getenv("REPO2BOX_MODEL_BASE_URL")
    if any(v is not None for v in (model, key, url)):
        return _validate(model or "", key or "", url)
    path = _path()
    if not path.exists():
        raise ValueError("请先运行 repo2box configure-model，或设置模型环境变量")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("模型配置应为当前用户的私有文件，请检查所有者和权限 600")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        fields = (data["model"], data["api_key"], data["base_url"])
        if not all(isinstance(field, str) for field in fields):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise ValueError("模型配置无效，请重新运行 repo2box configure-model") from None
    return _validate(*fields)


def save_model(model: str, key: str, base_url: str) -> Path:
    model, key, base_url = _validate(model, key, base_url)
    path = _path()
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete_on_close=False
    ) as f:
        json.dump({"base_url": base_url, "model": model, "api_key": key}, f)
        f.close()
        os.replace(f.name, path)
    return path
