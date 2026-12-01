import math
from collections import Counter

from machinations.config import Config, Rung
from machinations.model import Task
from machinations.store import Store


def available(vendor: str, store: Store, cfg: Config, now: float, running: Counter[str]) -> bool:
    v = cfg.vendors[vendor]
    until = store.cooldown_until(vendor)
    if until is not None and until > now:
        return False
    if running[vendor] >= v.max_concurrent:
        return False
    budget = math.floor(v.max_runs_per_window * (1 - v.reserve_fraction))
    return store.runs_since(vendor, now - v.window_seconds) < budget


def _first(rungs, store, cfg, now, running) -> Rung | None:
    for r in rungs:
        if available(r.vendor, store, cfg, now, running):
            return r
    return None


def pick_worker(task: Task, store: Store, cfg: Config, now: float,
                running: Counter[str]) -> Rung | None:
    ladder = cfg.routing[task.cls]
    start = min(task.ladder_step, len(ladder) - 1)
    order = ladder[start:] + ladder[:start]
    if task.pinned_vendor and task.attempts == 0:
        order = [r for r in order if r.vendor == task.pinned_vendor]
    return _first(order, store, cfg, now, running)


def pick_reviewer(task: Task, store: Store, cfg: Config, now: float,
                  running: Counter[str]) -> Rung | None:
    rungs = [r for r in cfg.routing["review"] if r.vendor != task.author_vendor]
    return _first(rungs, store, cfg, now, running)


def pick_compressor(store: Store, cfg: Config, now: float,
                    running: Counter[str]) -> Rung | None:
    return _first(cfg.routing["compress"], store, cfg, now, running)


def pick_polisher(store: Store, cfg: Config, now: float,
                  running: Counter[str]) -> Rung | None:
    return _first(cfg.routing.get("polish") or cfg.routing["compress"], store, cfg, now, running)
