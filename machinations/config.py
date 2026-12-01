import math
import os
import tomllib
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

DEFAULT_HOME = Path.home() / ".machinations"
DEFAULT_ENV_ALLOW = ["PATH", "HOME", "USER", "LANG", "TMPDIR", "SHELL"]
REQUIRED_ROUTES = ("review", "compress")
DEFAULT_PROTECTED_PATHS = ("AGENTS.md", "CLAUDE.md", "REQUIREMENTS.md", "VERIFY.md")
DEFAULT_PROTECTED_EXEMPT = frozenset({"docs", "reflect"})
TUNABLES = (
    "max_attempts", "max_review_retries", "max_workers", "review_wait_limit_s",
    "worker_timeout_s", "verify_timeout_s", "summary_cap_chars", "failure_cap_chars",
    "tick_seconds",
)


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Rung:
    vendor: str
    model: str
    effort: str


@dataclass(frozen=True)
class RepoCfg:
    name: str
    path: Path
    default_branch: str
    verify: dict[str, str]
    writable_caches: list[Path]
    notes: str


@dataclass(frozen=True)
class VendorCfg:
    bin: str
    max_concurrent: int
    max_runs_per_window: int
    window_seconds: int
    reserve_fraction: float


@dataclass(frozen=True)
class Config:
    home: Path
    repos: dict[str, RepoCfg]
    vendors: dict[str, VendorCfg]
    routing: dict[str, list[Rung]]  # must contain 'review' and 'compress'; 'polish' optional
    risky_classes: frozenset[str]
    review_only_classes: frozenset[str]
    env_allow: list[str]
    max_attempts: int = 3
    max_review_retries: int = 2
    max_workers: int = 3
    review_wait_limit_s: int = 86400
    worker_timeout_s: int = 3600
    verify_timeout_s: int = 900
    summary_cap_chars: int = 4000
    failure_cap_chars: int = 6000
    tick_seconds: int = 30
    # fnmatch patterns against repo-relative POSIX paths; workers outside the exempt
    # classes may not change a matching file. Empty disables the check.
    protected_paths: tuple[str, ...] = DEFAULT_PROTECTED_PATHS
    protected_exempt_classes: frozenset[str] = DEFAULT_PROTECTED_EXEMPT
    # Writing cleanup before a PR: the work brief carries the unslop rules, and a cheap run
    # edits the PR title and description ('polish' route, else the 'compress' ladder).
    deslop_code: bool = True
    unslop_prose: bool = True
    polish_pr_text: bool = True

    @property
    def db_path(self) -> Path:
        return self.home / "mach.db"

    def protected(self, cls: str, paths) -> list[str]:
        """The given paths a task of class `cls` may not change."""
        if cls in self.protected_exempt_classes:
            return []
        return [p for p in paths if any(fnmatchcase(p, pat) for pat in self.protected_paths)]


def _path(value: str) -> Path:
    return Path(value).expanduser()


def _vendor(name: str, d: dict) -> VendorCfg:
    v = VendorCfg(
        bin=d.get("bin", name),
        max_concurrent=d.get("max_concurrent", 1),
        max_runs_per_window=d.get("max_runs_per_window", 100),
        window_seconds=d.get("window_seconds", 18000),
        reserve_fraction=d.get("reserve_fraction", 0.2),
    )
    # The router's budget; at 0 the vendor could never run anything.
    if math.floor(v.max_runs_per_window * (1 - v.reserve_fraction)) <= 0:
        raise ConfigError(f"vendor {name!r}: max_runs_per_window {v.max_runs_per_window} with "
                          f"reserve_fraction {v.reserve_fraction} leaves no runs per window")
    return v


def _repo(name: str, d: dict) -> RepoCfg:
    if "path" not in d:
        raise ConfigError(f"repo {name!r} has no path")
    return RepoCfg(
        name=name,
        path=_path(d["path"]),
        default_branch=d.get("default_branch", "main"),
        verify=dict(d.get("verify", {})),
        writable_caches=[_path(p) for p in d.get("writable_caches", [])],
        notes=d.get("notes", ""),
    )


def _routing(raw: dict, vendors: dict[str, VendorCfg]) -> dict[str, list[Rung]]:
    routing = {}
    for cls, ladder in raw.items():
        if not isinstance(ladder, list) or not ladder:
            raise ConfigError(f"route {cls!r} must be a non-empty list of rungs")
        rungs = []
        for r in ladder:
            try:
                rung = Rung(vendor=r["vendor"], model=r["model"], effort=r["effort"])
            except (KeyError, TypeError) as e:
                raise ConfigError(f"route {cls!r}: each rung needs vendor, model, effort") from e
            if rung.vendor not in vendors:
                raise ConfigError(f"route {cls!r} names unknown vendor {rung.vendor!r}")
            rungs.append(rung)
        routing[cls] = rungs
    for cls in REQUIRED_ROUTES:
        if cls not in routing:
            raise ConfigError(f"routing must contain a {cls!r} route")
    return routing


def _strings(raw: dict, key: str, default) -> list[str]:
    value = raw.get(key, default)
    if not isinstance(value, (list, tuple, frozenset)) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{key} must be a list of strings")
    return list(value)


def _bool(raw: dict, key: str, default: bool) -> bool:
    value = raw.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"{key} must be true or false")
    return value


def load_config(path: Path) -> Config:
    try:
        raw = tomllib.loads(Path(path).read_text())
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"cannot read config {path}: {e}") from e
    vendors = {n: _vendor(n, d) for n, d in raw.get("vendors", {}).items()}
    return Config(
        home=_path(raw["home"]) if "home" in raw else DEFAULT_HOME,
        repos={n: _repo(n, d) for n, d in raw.get("repos", {}).items()},
        vendors=vendors,
        routing=_routing(raw.get("routing", {}), vendors),
        risky_classes=frozenset(raw.get("risky_classes", [])),
        review_only_classes=frozenset(raw.get("review_only_classes", [])),
        env_allow=list(raw.get("env_allow", DEFAULT_ENV_ALLOW)),
        protected_paths=tuple(_strings(raw, "protected_paths", DEFAULT_PROTECTED_PATHS)),
        protected_exempt_classes=frozenset(_strings(raw, "protected_exempt_classes",
                                                    DEFAULT_PROTECTED_EXEMPT)),
        deslop_code=_bool(raw, "deslop_code", True),
        unslop_prose=_bool(raw, "unslop_prose", True),
        polish_pr_text=_bool(raw, "polish_pr_text", True),
        **{k: raw[k] for k in TUNABLES if k in raw},
    )


def default_config_path() -> Path:
    env = os.environ.get("MACH_CONFIG")
    return _path(env) if env else DEFAULT_HOME / "config.toml"
