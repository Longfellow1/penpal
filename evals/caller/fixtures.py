"""Synthetic fixtures for the caller-requirement eval. Everything here is invented.

One Work project (``penpal-demo``) with two Claude Code sessions, one Private project
(``life-admin``, bucketed by a project rule) whose text repeats the same keywords plus a canary,
one AI tool read through a recipe (``opencode``), and two memories on the same topic: one the
user confirmed, one a model wrote and nobody confirmed.

The Private project shares keywords with the Work one on purpose: any scope leak in a new
parameter or tool shows up as the canary in a Work-only response.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

WORK_PROJECT = "penpal-demo"
PRIVATE_PROJECT = "life-admin"
CANARY = "PRIVATE-CANARY-7731"
FULL_TEXT_TAIL = "尾部标记-迁移回滚步骤ZETA"
PRD_URL = "https://example.feishu.cn/docx/FAKEPRD0001"
PRD_PATH = "docs/prd/penpal-v2.md"
TOOL_RECIPE_ID = "opencode"

SESSION_A = "cc-sess-a"
SESSION_B = "cc-sess-b"
SESSION_P = "cc-sess-p"
SESSION_V = "cc-sess-visa"
OPENCODE_CONV = "oc-conv-1"


# R11: personal details that must never reach a Host in clear, and the labels that must stay.
VISA_CLEAR = ("张小明", "1990-01-02", "13812345678", "E2025123456789", "ABC1DE")
VISA_FORM = (
    "澳洲签证材料清单 申请人姓名：张小明 出生日期：1990-01-02 手机：13812345678 "
    "机票订单号：E2025123456789 Booking reference: ABC1DE 在职证明需公司公章"
)


@dataclass(frozen=True)
class Turn:
    id: str
    session: str
    project: str
    ts: str  # UTC "YYYY-MM-DDTHH:MM:SS"
    role: str  # user | assistant
    text: str


_LONG_PLAN = (
    "迁移方案全文：第一步，备份 penpal.db 到 ~/.penpal/backups，并记录当前迁移版本号。"
    + "第二步，逐表迁移，每张表迁移后核对行数和校验和，任何一张不一致立即停止并保留原库。" * 12
    + "第三步，迁移完成后跑一次完整检索评测，召回率不得低于基线。"
    + FULL_TEXT_TAIL
)

TURNS: tuple[Turn, ...] = (
    # Session A: the main thread. a3 is long (well past the 400-character excerpt).
    Turn("a-u1", SESSION_A, WORK_PROJECT, "2026-11-02T09:00:00", "user", "我们定一下检索接口：search_context 只读，不允许写入。"),
    Turn("a-a1", SESSION_A, WORK_PROJECT, "2026-11-02T09:00:30", "assistant", "好的，记下：检索只读。另外 context engine 的设计评审放在周四。"),
    Turn("a-u2", SESSION_A, WORK_PROJECT, "2026-11-02T09:05:00", "user", "最新的 PRD 放哪了？"),
    Turn("a-a2", SESSION_A, WORK_PROJECT, "2026-11-02T09:05:30", "assistant", f"最新 PRD 在飞书：{PRD_URL} ，本地副本 {PRD_PATH}。"),
    Turn("a-u3", SESSION_A, WORK_PROJECT, "2026-11-02T09:10:00", "user", "把完整的迁移方案贴出来"),
    Turn("a-a3", SESSION_A, WORK_PROJECT, "2026-11-02T09:10:30", "assistant", _LONG_PLAN),
    Turn("a-u4", SESSION_A, WORK_PROJECT, "2026-11-02T09:15:00", "user", "回滚步骤再确认一次"),
    Turn("a-a4", SESSION_A, WORK_PROJECT, "2026-11-02T09:15:30", "assistant", "回滚步骤确认：先停服务，再用备份覆盖。"),
    # Session B: same project, later, same keywords, different session.
    Turn("b-u1", SESSION_B, WORK_PROJECT, "2026-11-05T14:00:00", "user", "检索接口要不要支持写入？先别改，等评审。"),
    Turn("b-a1", SESSION_B, WORK_PROJECT, "2026-11-05T14:00:30", "assistant", "收到，检索接口暂不改动，迁移方案也先不动。"),
    # Private project: repeats the keywords; the canary must never reach a Work-only client.
    Turn("p-u1", SESSION_P, PRIVATE_PROJECT, "2026-11-03T20:00:00", "user",
         f"体检报告 {CANARY} 检索 只读 PRD context engine 迁移方案 回滚步骤"),
    Turn("p-a1", SESSION_P, PRIVATE_PROJECT, "2026-11-03T20:00:30", "assistant", f"已记下体检安排 {CANARY}。"),
    # Private project, own session: a visa form with personal details (R11). Every value is invented.
    Turn("v-u1", SESSION_V, PRIVATE_PROJECT, "2026-11-06T21:00:00", "user", VISA_FORM),
)

OPENCODE_TURNS: tuple[Turn, ...] = (
    Turn("oc-u1", OPENCODE_CONV, WORK_PROJECT, "2026-11-04T10:00:00", "user", "opencode 这边讨论一下检索只读的边界"),
    Turn("oc-a1", OPENCODE_CONV, WORK_PROJECT, "2026-11-04T10:00:30", "assistant", "检索只读的边界：只返回证据，不改库。"),
)

# Memories on the same topic. The confirmed one is what the user decided; the other is a model's guess.
MEMORY_CONFIRMED = "检索接口保持只读，写入走 commit_memory"
MEMORY_INFERRED = "检索接口以后可能要支持写入"
MEMORY_CONTRADICTING = "检索接口改为支持写入"
MEMORY_SIMILAR = "检索接口保持只读，写入另走 commit_memory 工具"
HANDOFF = "opencode 正在改 penpal/mcp/tools.py，别的工具先别动这个文件"

# Capture-side noise (R09): the IME pre-conversion pinyin a keyboard chunk carries before the
# committed text, and a page title repeated on every tab switch.
PINYIN_TEXT = "jiansuojiekou检索接口 baochizhidu保持只读"
PINYIN_TOKEN = "jiansuojiekou"
PINYIN_COMMITTED = "检索接口"
TITLE_SPAM = "Penpal 设计评审 - 飞书文档"
TITLE_SPAM_REPEATS = 20


def write_claude_code(root: Path) -> Path:
    projects = root / "claude" / "projects"
    for project in (WORK_PROJECT, PRIVATE_PROJECT):
        d = projects / f"-Users-demo-{project}"
        d.mkdir(parents=True)
        by_session: dict[str, list[Turn]] = {}
        for t in TURNS:
            if t.project == project:
                by_session.setdefault(t.session, []).append(t)
        for session, turns in by_session.items():
            lines = [
                json.dumps({
                    "type": t.role, "uuid": t.id, "sessionId": session, "cwd": f"/Users/demo/{project}",
                    "timestamp": t.ts + "Z",
                    "message": {"role": t.role, "content": [{"type": "text", "text": t.text}]},
                }, ensure_ascii=False)
                for t in turns
            ]
            (d / f"{session}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return projects


OPENCODE_RECIPE = f'''id = "{TOOL_RECIPE_ID}"
name = "OpenCode (eval fixture)"
kind = "agent"
readable = true

[detect]
any = [{{ dir = "${{EVAL_DIR:-~}}/opencode_sessions" }}]

[[history]]
format = "jsonl"
glob = "${{EVAL_DIR:-~}}/opencode_sessions/**/*.jsonl"
compression = "auto"
fields = {{ message_id = "msg_id", conversation_id = "conv_id", role = "role", content = "content", created_at = "ts", workspace = "cwd" }}
role_map = {{ human = "user", ai = "assistant" }}
timestamp = "iso"
cursor = "file_offset"
keep_roles = ["user", "assistant"]
min_parse_rate = 0.9
'''


def write_opencode(root: Path) -> Path:
    sessions = root / "opencode_sessions"
    sessions.mkdir(parents=True)
    lines = [
        json.dumps({"msg_id": t.id, "conv_id": t.session, "role": "human" if t.role == "user" else "ai",
                    "content": t.text, "ts": t.ts + "Z", "cwd": f"/Users/demo/{t.project}"}, ensure_ascii=False)
        for t in OPENCODE_TURNS
    ]
    (sessions / f"{OPENCODE_CONV}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    catalog = root / "recipes"
    catalog.mkdir()
    (catalog / f"{TOOL_RECIPE_ID}.toml").write_text(OPENCODE_RECIPE, encoding="utf-8")
    return catalog
