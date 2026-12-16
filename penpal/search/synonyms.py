"""Fixed Chinese / English synonym groups for search keywords (caller requirement R10).

People write the same thing in both languages ("回滚" in chat, "rollback" in code), so a keyword
that is exactly one member of a group also matches the others. The table is fixed and model-free:
the same keyword always expands the same way, whatever data is in the store. Short English forms
(under 4 letters) are left out, because keywords match as substrings and "log" would hit "login".
"""
from __future__ import annotations

_GROUPS: tuple[tuple[str, ...], ...] = (
    ("上下文引擎", "context engine"),
    ("回滚", "rollback", "roll back"),
    ("部署", "deploy", "deployment"),
    ("发布", "发版", "release"),
    ("迁移", "migration", "migrate"),
    ("评审", "审查", "review"),
    ("代码评审", "代码审查", "code review"),
    ("单元测试", "unit test"),
    ("集成测试", "integration test"),
    ("数据库", "database"),
    ("缓存", "cache"),
    ("检索", "retrieval"),
    ("搜索", "search"),
    ("索引", "index"),
    ("权限", "permission"),
    ("授权", "authorization"),
    ("认证", "authentication"),
    ("配置", "configuration", "config"),
    ("依赖", "dependency", "dependencies"),
    ("接口", "interface"),
    ("日志", "logging"),
    ("告警", "报警", "alert"),
    ("监控", "monitoring"),
    ("性能", "performance"),
    ("延迟", "latency"),
    ("吞吐", "吞吐量", "throughput"),
    ("并发", "concurrency"),
    ("重构", "refactor", "refactoring"),
    ("合并", "merge"),
    ("分支", "branch"),
    ("提交", "commit"),
    ("冲突", "conflict"),
    ("需求", "requirement", "requirements"),
    ("文档", "documentation", "docs"),
    ("评测", "evaluation", "eval"),
    ("基线", "baseline"),
    ("回归", "regression"),
    ("门禁", "gate"),
    ("隐私", "privacy"),
    ("脱敏", "redaction", "masking"),
    ("会话", "session"),
    ("提示词", "prompt"),
    ("向量", "vector"),
    ("嵌入", "embedding"),
    ("召回", "recall"),
    ("排序", "ranking"),
    ("去重", "dedup", "deduplication"),
    ("备份", "backup"),
    ("恢复", "restore", "recovery"),
    ("升级", "upgrade"),
    ("降级", "downgrade"),
    ("安装", "install", "installation"),
    ("卸载", "uninstall"),
    ("崩溃", "crash"),
    ("修复", "bugfix"),
    ("漏洞", "vulnerability"),
    ("截图", "screenshot"),
    ("剪贴板", "clipboard"),
    ("快捷键", "shortcut", "hotkey"),
    ("浏览器", "browser"),
    ("终端", "terminal"),
    ("仓库", "repository"),
    ("拉取请求", "pull request"),
    ("里程碑", "milestone"),
    ("路线图", "roadmap"),
)


def _key(text: str) -> str:
    return " ".join(str(text).casefold().split())


_INDEX: dict[str, tuple[str, ...]] = {}
for _group in _GROUPS:
    for _word in _group:
        assert _key(_word) not in _INDEX, f"{_word} is in two synonym groups"
        _INDEX[_key(_word)] = _group


def expand(keyword: str) -> list[str]:
    """The keyword first, then the other members of its group (none when it is in no group)."""
    group = _INDEX.get(_key(keyword))
    if group is None:
        return [keyword]
    return [keyword, *(w for w in group if _key(w) != _key(keyword))]
