"""Optional conservative coverage accounting for isolated HUD discovery."""
from contextlib import contextmanager
from contextvars import ContextVar
import os
from pathlib import Path

_budget = ContextVar("candidate_discovery_budget", default=None)


class IncompleteDiscovery(RuntimeError):
    pass


@contextmanager
def discovery_budget(max_entries):
    token = _budget.set([max_entries])
    try:
        yield
    finally:
        _budget.reset(token)


def active():
    return _budget.get() is not None


def partial(_error=None):
    if active():
        raise IncompleteDiscovery("partial discovery")


def consume():
    remaining = _budget.get()
    if remaining is not None:
        remaining[0] -= 1
        if remaining[0] < 0:
            partial()


def entries(root):
    if not active():
        yield from root.iterdir()
        return
    try:
        with os.scandir(root) as scan:
            for item in scan:
                consume()
                yield Path(item.path)
    except FileNotFoundError:
        partial()
    except OSError as exc:
        partial(exc)


def walk(root):
    if not active():
        yield from os.walk(root)
        return
    stack = [Path(root)]
    while stack:
        path = stack.pop()
        dirs, files = [], []
        try:
            with os.scandir(path) as scan:
                for entry in scan:
                    consume()
                    (dirs if entry.is_dir() else files).append(entry.name)
        except OSError as exc:
            partial(exc)
        yield str(path), dirs, files
        for name in reversed(dirs):
            child = path / name
            if not child.is_symlink():
                stack.append(child)
