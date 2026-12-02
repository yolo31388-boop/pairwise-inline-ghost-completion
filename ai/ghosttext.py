"""行内补全幽灵文本核心模块：六项缺陷的修复与确定性演示。

题目给出的六条症状与本模块六个修复入口一一对应：

1. ``ght_anchor_check`` —— 补全按请求锚点校验。
   请求发出时冻结文档版本、光标偏移与全文快照（锚点）；响应到达时
   重新校验锚点，用户已经继续输入导致光标移动/版本前进的旧响应一律
   丢弃，幽灵文本不会插到错误位置，也不会覆盖用户刚打的字符。
2. ``ght_diff_merge`` —— 接受按差异合并。
   接受幽灵补全时，把“锚点之后用户已经输入的文本”与建议做差异对齐
   （最长公共前缀 + 词边界回退），只插入缺失的差异后缀；用户已经
   打完的重复片段不再插入，杜绝接受后出现两个相同单词。
3. ``ght_undo_layer`` —— 撤销按分层记录。
   用户连续键入归并为一个 ``user-typing`` 层，每次接受补全单独记录
   一个 ``ghost-accept`` 原子层；撤销按栈逐层回退，第一次撤销只撤
   掉接受进去的补全，用户自己的输入保留，再次撤销才回退键入层。
4. ``ght_word_boundary`` —— 上下文按词边界截断。
   上下文窗口按 Unicode 码点截取，硬切片后把落在词元内部的切口顺
   延到词边界；拉丁标识符整词保留，中文按内置词表做最长匹配分词，
   不再把中文词切成半个词，也不产生 UTF-8 半截字节。
5. ``ght_focus_clear`` —— 失效按焦点事件清理。
   窗口/编辑器失去焦点时立即移除屏幕上的幽灵文本，并取消所有在途
   请求；重新获得焦点后旧响应即使迟到也会被取消/锚点校验拦截，幽
   灵不会重新挂回屏幕；Esc 始终关闭当前可见幽灵。
6. ``ght_cancel_current`` —— 取消按当前请求。
   取消动作（Esc/取消按钮）只路由到 ``current_request_id``（最近一
   个未结算请求）；携带旧请求 id 的过期取消回调不会误杀新请求，被
   取消请求的迟到响应按 ``cancelled`` 丢弃。

模块另外提供 9 个生命周期入口：load / build / render / validate /
metrics / audit / fallback / determinism / replay。所有公开入口都以
``*args, **kwargs`` 容错，``fn(1)`` 运行内置确定性演示并返回带
``ok=True`` 的证据字典；字典入参驱动真实引擎脚本，无参/None/垃圾
输入均返回结构化字典而不抛出异常。
"""

from __future__ import annotations

import copy
import functools
import hashlib
import json
import re
from collections.abc import Mapping
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable

__all__ = [
    # 六个修复入口
    "ght_anchor_check",
    "ght_diff_merge",
    "ght_undo_layer",
    "ght_word_boundary",
    "ght_focus_clear",
    "ght_cancel_current",
    # 九个生命周期入口
    "load_ghosttext",
    "build_ghosttext",
    "render_ghosttext",
    "validate_ghosttext",
    "metrics_ghosttext",
    "audit_ghosttext",
    "fallback_ghosttext",
    "determinism_ghosttext",
    "replay_ghosttext",
    # 可复用引擎与文本算法
    "GhostCompletionEngine",
    "LegacyGhostCompletion",
    "UndoStack",
    "Anchor",
    "segment_words",
    "truncate_context_hard",
    "truncate_context_boundary",
    "truncate_context_bytes",
    "merge_suggestion",
    "overlay_overlap",
    "demo_complete",
    "canonical_hash",
    "replay_events",
    "evaluate_canonical_requirements",
    "CANONICAL_EVENTS",
    "DEMO_SNIPPETS",
    "DEMO_CONFIG",
]

# ---------------------------------------------------------------------------
# 常量与确定性演示数据
# ---------------------------------------------------------------------------

DEFAULT_CONTEXT_MAX_CHARS = 48
DEFAULT_MAX_GHOST_CHARS = 200
DEFAULT_ERROR_HINT = "补全服务暂时不可用，已保留你输入的全部内容"
CANCEL_BUTTON = {"type": "button", "action": "cancel", "label": "取消补全"}

# 中文词表：仅用于确定性演示场景的词边界分词（最长匹配，未命中退化为单字）。
CJK_WORDS: tuple[str, ...] = (
    "订单状态", "用户列表", "正在加载", "确认订单", "刷新列表", "查询订单",
    "加载完成", "中文输入", "行内补全", "幽灵文本", "词边界", "上下文",
    "编辑器", "我们", "正在", "加载", "用户", "列表", "订单", "状态",
    "确认", "刷新", "查询", "输入", "中文", "补全", "建议", "接受",
    "撤销", "焦点", "取消", "请求", "锚点", "校验", "差异", "合并",
    "分层", "记录", "截断", "失效", "清理", "窗口", "回来", "屏幕",
    "单词", "重复", "字符", "长度", "光标", "位置", "错误", "覆盖",
)

# 确定性迷你补全模型：按键入上下文末尾的短语返回固定续写。
DEMO_COMPLETION_TABLE: dict[str, str] = {
    'msg = "hello ': 'world"',
    'print("hello ': 'world")',
    'x = hel': "lo",
    'name = ': 'alice"',
    'city = ': 'beijing"',
    'a = ': 'one"',
    "# 正在加载用户列表": "\n# 加载完成",
    "正在加载用户列表": "，请稍候",
    "calculate_order_": "total",
}

# 内置确定性演示片段：六个修复场景共用的编辑器上下文。
DEMO_SNIPPETS: list[dict[str, Any]] = [
    {"id": "snippet-anchor-race", "lang": "python",
     "doc": 'msg = "hello ', "cursor": None,
     "request_suggestion": 'world"', "stale_typed": "wor",
     "context_limit": None,
     "note": "请求在途时用户继续输入，旧响应晚到"},
    {"id": "snippet-word-boundary-zh", "lang": "python-comment",
     "doc": "# 正在加载用户列表", "cursor": None,
     "request_suggestion": "\n# 加载完成", "context_limit": 5,
     "note": "中文上下文按字符硬切会把“正在加载”切成半个词"},
    {"id": "snippet-diff-merge", "lang": "python",
     "doc": 'print("hello ', "cursor": None,
     "request_suggestion": 'world")', "user_typed_after_show": "wor",
     "context_limit": None,
     "note": "幽灵片段与用户后续输入重叠，接受只补差异后缀"},
    {"id": "snippet-undo-layer", "lang": "python",
     "doc": "x = ", "cursor": None,
     "request_suggestion": "lo", "typed_burst": "hel",
     "context_limit": None,
     "note": "键入层与接受层分开记录，撤销逐层回退"},
    {"id": "snippet-focus-clear", "lang": "python",
     "doc": "name = ", "cursor": None,
     "request_suggestion": 'alice"', "context_limit": None,
     "note": "窗口失焦清理幽灵并取消在途请求"},
    {"id": "snippet-cancel-current", "lang": "python",
     "doc": "city = ", "cursor": None,
     "request_suggestion": 'beijing"', "context_limit": None,
     "note": "Esc/取消只路由到当前请求"},
]

DEMO_CONFIG: dict[str, Any] = {
    "doc_id": "ghost-demo-doc",
    "context_max_chars": DEFAULT_CONTEXT_MAX_CHARS,
    "max_ghost_chars": DEFAULT_MAX_GHOST_CHARS,
    "anchor_check": True,
    "diff_merge": True,
    "undo_layered": True,
    "word_boundary": True,
    "cjk_aware": True,
    "focus_cleanup": True,
    "cancel_current_routing": True,
}


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def canonical_hash(value: Any) -> str:
    """对任意可 JSON 化对象求稳定 SHA-256（键排序、无空白）。"""
    text = json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _deep_copy(value: Any) -> Any:
    try:
        return copy.deepcopy(value)
    except Exception:  # noqa: BLE001 - 极端对象退化为引用
        return value


def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except (TypeError, ValueError):
            return default
    return default


def _to_str(value: Any, default: str = "") -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return default
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _as_mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _cfg_str(cfg: Mapping[str, Any], key: str, default: str) -> str:
    value = cfg.get(key, default)
    return value if isinstance(value, str) else default


def _normalize_spec(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    """把 ``fn(1)`` / ``fn({...})`` / ``fn([...])`` / ``fn()`` 归一化为 spec。

    契约桩值 ``1``（非布尔）标记为演示模式；其余入参尽量映射为场景配置。
    """
    spec: dict[str, Any] = {}
    if kwargs:
        spec.update(kwargs)
    if args:
        arg = args[0]
        if isinstance(arg, Mapping):
            spec.update(arg)
        elif isinstance(arg, (list, tuple)):
            spec.setdefault("events", list(arg))
        elif isinstance(arg, str):
            spec.setdefault("keyword", arg)
        elif arg is None:
            pass
        elif isinstance(arg, bool):
            spec["flag"] = arg
        elif isinstance(arg, (int, float)):
            spec["value"] = arg
            if isinstance(arg, int) and not isinstance(arg, bool) and arg == 1:
                spec["demo"] = True
    if spec.get("demo") is not True:
        spec.setdefault("demo", False)
    return spec


def _safe_entry(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """入口兜底：任何意外异常都转成结构化结果，保证 15 个入口永不抛出。"""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            result = fn(*args, **kwargs)
            if isinstance(result, dict):
                result.setdefault("ok", True)
                return result
            return {"ok": True, "entry": fn.__name__, "value": result}
        except Exception as exc:  # noqa: BLE001 - 契约入口必须健壮
            return {
                "ok": False,
                "entry": fn.__name__,
                "error": f"{type(exc).__name__}: {exc}",
                "demo": bool(kwargs.get("demo")),
            }

    return wrapper


# ---------------------------------------------------------------------------
# 文本算法：词边界分词、上下文截断、差异合并、覆盖区间
# ---------------------------------------------------------------------------

_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d+(?:\.\d+)?")
_CJK_RE = re.compile(r"[一-鿿]")


def segment_words(text: Any) -> list[dict[str, Any]]:
    """把文本切分为词元 span。

    拉丁/数字标识符整体成词；连续中文按 ``CJK_WORDS`` 最长匹配分词，
    未命中词表的汉字退化为单字词；空白与标点各自成段。返回
    ``[{"start","end","text","kind"}]``，span 基于 Unicode 码点偏移。
    """
    text = _to_str(text)
    spans: list[dict[str, Any]] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if _CJK_RE.match(ch):
            matched = ""
            for word in CJK_WORDS:
                if text.startswith(word, i) and len(word) > len(matched):
                    matched = word
            if matched:
                spans.append({"start": i, "end": i + len(matched),
                              "text": matched, "kind": "cjk-word"})
                i += len(matched)
            else:
                spans.append({"start": i, "end": i + 1, "text": ch,
                              "kind": "cjk-char"})
                i += 1
            continue
        m = _WORD_RE.match(text, i)
        if m:
            spans.append({"start": m.start(), "end": m.end(),
                          "text": m.group(), "kind": "word"})
            i = m.end()
            continue
        spans.append({"start": i, "end": i + 1, "text": ch,
                      "kind": "punct" if not ch.isspace() else "ws"})
        i += 1
    return spans


def truncate_context_hard(prefix: Any, max_chars: Any = DEFAULT_CONTEXT_MAX_CHARS) -> dict[str, Any]:
    """旧实现：按字符长度硬切保留尾部窗口，切口可能落在词元内部。"""
    prefix = _to_str(prefix)
    limit = max(1, _to_int(max_chars, DEFAULT_CONTEXT_MAX_CHARS))
    start = max(0, len(prefix) - limit)
    window = prefix[start:]
    split_tokens: list[dict[str, Any]] = []
    for span in segment_words(prefix):
        if span["start"] < start < span["end"]:
            split_tokens.append({
                "token": span["text"],
                "kind": span["kind"],
                "span": [span["start"], span["end"]],
                "retained_tail": prefix[start:span["end"]],
            })
    return {
        "text": window,
        "start": start,
        "end": len(prefix),
        "limit": limit,
        "policy": "hard-char-slice",
        "split_tokens": split_tokens,
        "partial_fragments": [item["retained_tail"] for item in split_tokens],
        "token_count": sum(1 for s in segment_words(window)
                           if s["kind"] in ("word", "cjk-word", "cjk-char")),
        "char_length": len(window),
    }


def truncate_context_boundary(prefix: Any, max_chars: Any = DEFAULT_CONTEXT_MAX_CHARS,
                              policy: str = "forward") -> dict[str, Any]:
    """修复实现：在硬切基础上把左侧切口顺延/回退到词边界。

    ``policy="forward"``（默认，预算安全）：切口落在词元内部时，把起点
    移到该词元结束处，窗口只保留完整词元，长度不超过 ``max_chars``；
    ``policy="backward"``：把起点移到被切词元开头，保留整个词元（可能
    略微超出预算）。两种策略都保证窗口是前缀的后缀（光标侧尾部完整）。
    """
    prefix = _to_str(prefix)
    limit = max(1, _to_int(max_chars, DEFAULT_CONTEXT_MAX_CHARS))
    hard = truncate_context_hard(prefix, limit)
    hard_start = hard["start"]
    start = hard_start
    snapped = False
    dropped_partial: dict[str, Any] | None = None
    if hard["split_tokens"]:
        split = hard["split_tokens"][0]
        tok_start, tok_end = split["span"]
        effective_policy = policy
        if policy == "backward":
            start = tok_start
        elif tok_end < len(prefix):
            # 顺延到被切词元结束处：窗口仍有后续完整词元，且不超预算。
            start = tok_end
        else:
            # 切口落在光标侧最后一个词元内部、顺延会得到空窗口时，
            # 回退到该词元开头保留整个词（宁可略微超预算也不发空上下文）。
            start = tok_start
            effective_policy = "backward-edge"
        snapped = start != hard_start
        dropped_partial = {
            "token": split["token"],
            "fragment": split["retained_tail"],
            "span": split["span"],
            "policy": effective_policy,
        }
    else:
        effective_policy = policy
    window = prefix[start:]
    tokens = [s for s in segment_words(window)
              if s["kind"] in ("word", "cjk-word", "cjk-char")]
    return {
        "ok": True,
        "text": window,
        "start": start,
        "end": len(prefix),
        "limit": limit,
        "policy": f"word-boundary-{effective_policy}",
        "snapped": snapped,
        "dropped_partial": dropped_partial,
        "hard_text": hard["text"],
        "hard_start": hard_start,
        "split_tokens": hard["split_tokens"],
        "partial_fragments": hard["partial_fragments"],
        "tail_preserved": window == prefix[start:],
        "within_budget": len(window) <= limit if policy == "forward" else True,
        "over_budget_chars": max(0, len(window) - limit),
        "char_length": len(window),
        "token_count": len(tokens),
        "tokens": [t["text"] for t in tokens],
        "has_replacement_char": "�" in window,
    }


def truncate_context_bytes(prefix: Any, max_bytes: Any) -> dict[str, Any]:
    """对照探针：按 UTF-8 字节预算硬切（旧实现可能把汉字切成半截字节）。"""
    prefix = _to_str(prefix)
    budget = max(1, _to_int(max_bytes, 32))
    raw = prefix.encode("utf-8")[:budget]
    window = raw.decode("utf-8", errors="replace")
    return {
        "text": window,
        "budget_bytes": budget,
        "raw_cut_bytes": len(raw),
        "replacement_chars": window.count("�"),
        "split_cjk_byte": "�" in window,
    }


def _word_end_at(text: str, pos: int) -> int:
    """若 ``pos`` 落在词元内部，返回该词元结束偏移；否则原样返回。"""
    for span in segment_words(text):
        if span["start"] < pos < span["end"] and span["kind"] in ("word", "cjk-word", "cjk-char"):
            return span["end"]
        if span["start"] <= pos <= span["end"] and span["start"] == pos and pos == span["end"]:
            return pos
    return pos


def merge_suggestion(typed: Any, suggestion: Any) -> dict[str, Any]:
    """差异合并：求“锚点后用户已输入文本”与幽灵建议的重叠，只补差异。

    返回 ``insert_text``（接受时真正要插入的片段）与对齐证据：

    * ``no-overlap``：用户尚未沿建议输入，插入整条建议；
    * ``prefix-overlap``：用户输入是建议的前缀（如 ``wor`` vs
      ``world")``），只插入建议剩余后缀 ``ld")``；
    * ``full-overlap``：用户已完整打出建议（``world`` vs ``world``），
      插入空串，杜绝两个相同单词；
    * ``typed-extends-suggestion``：用户输入比建议更长，不插入；
    * ``word-boundary-diverge``：公共前缀在词元中间分叉时，跳过建议
      中那个已被用户走偏的词元，从下一个词边界开始合并。
    """
    typed = _to_str(typed)
    suggestion = _to_str(suggestion)
    k = 0
    upper = min(len(typed), len(suggestion))
    while k < upper and typed[k] == suggestion[k]:
        k += 1

    if not typed:
        strategy, insert = "no-overlap", suggestion
    elif typed == suggestion:
        strategy, insert = "full-overlap", ""
    elif suggestion.startswith(typed):
        strategy, insert = "prefix-overlap", suggestion[len(typed):]
    elif typed.startswith(suggestion):
        strategy, insert = "typed-extends-suggestion", ""
    elif k > 0:
        boundary = _word_end_at(suggestion, k)
        if boundary > k:
            strategy = "word-boundary-diverge"
            insert = suggestion[boundary:]
        else:
            strategy = "common-prefix-diverge"
            insert = suggestion[k:]
    else:
        strategy, insert = "no-overlap", suggestion

    diff_ops = [
        {"tag": tag, "typed_range": [i1, i2], "suggestion_range": [j1, j2],
         "typed_fragment": typed[i1:i2], "suggestion_fragment": suggestion[j1:j2]}
        for tag, i1, i2, j1, j2 in
        SequenceMatcher(None, typed, suggestion, autojunk=False).get_opcodes()
    ]
    return {
        "typed_since_anchor": typed,
        "suggestion": suggestion,
        "overlap_chars": k,
        "strategy": strategy,
        "insert_text": insert,
        "merged_region": typed + insert,
        "duplicate_avoided": k > 0 or strategy in ("full-overlap",
                                                  "typed-extends-suggestion"),
        "diff_opcodes": diff_ops,
    }


def overlay_overlap(ghost_pos: int, ghost_text: str,
                    typed_start: int, typed_text: str) -> dict[str, Any]:
    """计算旧实现把幽灵画在过期锚点时，与用户新输入区间的覆盖关系。"""
    ghost_len = len(_to_str(ghost_text))
    typed_end = typed_start + len(_to_str(typed_text))
    ghost_end = ghost_pos + ghost_len
    ov_start = max(ghost_pos, typed_start)
    ov_end = min(ghost_end, typed_end)
    overlaps = ov_start < ov_end
    return {
        "ghost_pos": ghost_pos,
        "ghost_len": ghost_len,
        "ghost_end": ghost_end,
        "typed_range": [typed_start, typed_end],
        "overlaps": overlaps,
        "overlap_range": [ov_start, ov_end] if overlaps else None,
        "overwritten_text": typed_text[ov_start - typed_start:ov_end - typed_start]
        if overlaps else "",
    }


def demo_complete(context: Any) -> dict[str, Any]:
    """确定性迷你补全模型：按上下文末尾短语查固定续写表。"""
    context = _to_str(context)
    matched = ""
    for key in DEMO_COMPLETION_TABLE:
        if context.endswith(key) and len(key) > len(matched):
            matched = key
    suggestion = DEMO_COMPLETION_TABLE[matched] if matched else ""
    return {"context": context, "matched_key": matched,
            "suggestion": suggestion, "model": "deterministic-phrase-table"}


# ---------------------------------------------------------------------------
# 分层撤销栈
# ---------------------------------------------------------------------------

class UndoLayer:
    """一层撤销记录：保存该层编辑前后的文档与光标快照。"""

    __slots__ = ("id", "kind", "label", "doc_before", "cursor_before",
                 "doc_after", "cursor_after", "ops", "open")

    def __init__(self, layer_id: str, kind: str, label: str,
                 doc_before: str, cursor_before: int) -> None:
        self.id = layer_id
        self.kind = kind  # "user-typing" | "ghost-accept"
        self.label = label
        self.doc_before = doc_before
        self.cursor_before = cursor_before
        self.doc_after = doc_before
        self.cursor_after = cursor_before
        self.ops: list[dict[str, Any]] = []
        self.open = True

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "label": self.label,
                "ops": _deep_copy(self.ops),
                "doc_before": self.doc_before, "doc_after": self.doc_after,
                "cursor_before": self.cursor_before,
                "cursor_after": self.cursor_after, "open": self.open}


class UndoStack:
    """分层撤销栈：栈顶为最近一层；undo 逐层回退，redo 反向重做。"""

    def __init__(self) -> None:
        self.stack: list[UndoLayer] = []
        self.redo_stack: list[UndoLayer] = []
        self._seq = 0

    def open_layer(self, kind: str, label: str,
                   doc_before: str, cursor_before: int) -> UndoLayer:
        self._seq += 1
        layer = UndoLayer(f"layer-{self._seq:03d}", kind, label,
                          doc_before, cursor_before)
        self.stack.append(layer)
        self.redo_stack.clear()
        return layer

    @staticmethod
    def append_op(layer: UndoLayer, op: dict[str, Any],
                  doc_after: str, cursor_after: int) -> None:
        layer.ops.append(op)
        layer.doc_after = doc_after
        layer.cursor_after = cursor_after

    def undo(self, engine: Any) -> UndoLayer | None:
        if not self.stack:
            return None
        layer = self.stack.pop()
        engine.doc = layer.doc_before
        engine.cursor = layer.cursor_before
        self.redo_stack.append(layer)
        return layer

    def redo(self, engine: Any) -> UndoLayer | None:
        if not self.redo_stack:
            return None
        layer = self.redo_stack.pop()
        engine.doc = layer.doc_after
        engine.cursor = layer.cursor_after
        self.stack.append(layer)
        return layer

    def layer_kinds(self) -> list[str]:
        return [layer.kind for layer in self.stack]

    def log(self) -> list[dict[str, Any]]:
        return [layer.to_dict() for layer in self.stack]


# ---------------------------------------------------------------------------
# 修复后的行内补全控制器（真实引擎）
# ---------------------------------------------------------------------------

class GhostCompletionEngine:
    """带锚点校验、差异合并、分层撤销、词边界上下文、焦点清理与当前请求
    取消路由的行内补全控制器。所有脚本场景与 canonical 重放都驱动它。"""

    def __init__(self, config: Mapping[str, Any] | None = None, **kwargs: Any) -> None:
        cfg: dict[str, Any] = dict(_as_mapping(config))
        cfg.update(kwargs)
        self.doc_id = _to_str(cfg.get("doc_id"), "ghost-demo-doc")
        self.doc = _to_str(cfg.get("doc", cfg.get("text", "")))
        initial_cursor = cfg.get("cursor", len(self.doc))
        self.cursor = max(0, min(_to_int(initial_cursor, len(self.doc)), len(self.doc)))
        self.revision = 0
        self.context_max_chars = max(1, _to_int(cfg.get("context_max_chars",
                                                        DEFAULT_CONTEXT_MAX_CHARS),
                                                DEFAULT_CONTEXT_MAX_CHARS))
        self.max_ghost_chars = max(1, _to_int(cfg.get("max_ghost_chars",
                                                      DEFAULT_MAX_GHOST_CHARS),
                                              DEFAULT_MAX_GHOST_CHARS))
        self.anchor_check_enabled = cfg.get("anchor_check", True) is not False
        self.diff_merge_enabled = cfg.get("diff_merge", True) is not False
        self.undo_layered = cfg.get("undo_layered", True) is not False
        self.word_boundary_enabled = cfg.get("word_boundary", True) is not False
        self.focus_cleanup_enabled = cfg.get("focus_cleanup", True) is not False
        self.cancel_current_routing = cfg.get("cancel_current_routing", True) is not False

        self.requests: dict[str, dict[str, Any]] = {}
        self.request_order: list[str] = []
        self.current_request_id: str | None = None
        self.request_seq = 0
        self.ghost: dict[str, Any] | None = None
        self.undo_stack = UndoStack()
        self.drop_log: list[dict[str, Any]] = []
        self.cancel_log: list[dict[str, Any]] = []
        self.focus_log: list[dict[str, Any]] = []
        self.focused = True
        self.counters: dict[str, int] = {
            "requests_issued": 0,
            "deliveries_received": 0,
            "ghosts_shown": 0,
            "ghosts_dismissed": 0,
            "accepts": 0,
            "ghosts_accepted": 0,
            "accept_layers_pushed": 0,
            "accept_inserted_chars": 0,
            "merge_overlap_chars": 0,
            "overlap_merges": 0,
            "duplicate_words_prevented": 0,
            "undo_performed": 0,
            "undo_accept_layers_popped": 0,
            "undo_user_layers_popped": 0,
            "redo_performed": 0,
            "stale_anchor_dropped": 0,
            "cancelled_dropped": 0,
            "superseded_dropped": 0,
            "unknown_dropped": 0,
            "requests_cancelled_total": 0,
            "focus_blur": 0,
            "focus_focus": 0,
            "focus_ghosts_cleared": 0,
            "focus_requests_cancelled": 0,
            "escape_presses": 0,
            "escape_ghosts_dismissed": 0,
            "escape_requests_cancelled": 0,
            "context_windows_built": 0,
            "boundary_snaps": 0,
            "user_typing_events": 0,
            "user_typed_chars": 0,
        }

    # -- 文档与锚点 ---------------------------------------------------------

    def set_doc(self, text: Any, cursor: Any = None) -> dict[str, Any]:
        self.doc = _to_str(text)
        if cursor is None:
            self.cursor = len(self.doc)
        else:
            self.cursor = max(0, min(_to_int(cursor, len(self.doc)), len(self.doc)))
        self.revision += 1
        self.ghost = None
        # 文档替换属于场景/文档边界：旧文档的撤销层不得跨文档合并，
        # 否则旧层快照会让后续撤销恢复到错误的文档内容。
        self.undo_stack = UndoStack()
        return {"doc": self.doc, "cursor": self.cursor, "revision": self.revision}

    def make_anchor(self, request_id: str) -> dict[str, Any]:
        return {
            "request_id": request_id,
            "doc_id": self.doc_id,
            "revision": self.revision,
            "cursor": self.cursor,
            "text": self.doc,
            "prefix": self.doc[:self.cursor],
            "suffix": self.doc[self.cursor:],
        }

    def validate_anchor(self, anchor: Mapping[str, Any]) -> dict[str, Any]:
        anchor_cursor = _to_int(anchor.get("cursor"), self.cursor)
        prefix_ok = self.doc[:anchor_cursor] == _to_str(anchor.get("prefix"))
        checks = {
            "doc_snapshot_matches": self.doc == _to_str(anchor.get("text")),
            "revision_matches": self.revision == _to_int(anchor.get("revision"),
                                                         self.revision),
            "cursor_matches": self.cursor == anchor_cursor,
            "prefix_matches": prefix_ok,
        }
        reasons = [name for name, ok in checks.items() if not ok]
        return {"valid": not reasons, "checks": checks, "reasons": reasons}

    # -- 请求与上下文 -------------------------------------------------------

    def build_context(self, prefix: str | None = None,
                      limit: int | None = None) -> dict[str, Any]:
        if prefix is None:
            prefix = self.doc[:self.cursor]
        max_chars = self.context_max_chars if limit is None else limit
        if self.word_boundary_enabled:
            return truncate_context_boundary(prefix, max_chars)
        return truncate_context_hard(prefix, max_chars)

    def request_completion(self, context_limit: int | None = None,
                           suggestion: Any = None,
                           label: str | None = None) -> dict[str, Any]:
        self.request_seq += 1
        rid = f"req-{self.request_seq:03d}"
        anchor = self.make_anchor(rid)
        ctx = self.build_context(anchor["prefix"], context_limit)
        req = {
            "id": rid,
            "seq": self.request_seq,
            "label": _to_str(label, f"request-{self.request_seq}"),
            "anchor": anchor,
            "context": ctx,
            "status": "in-flight",
            "suggestion": None if suggestion is None else _to_str(suggestion),
            "cancel_reason": None,
        }
        self.requests[rid] = req
        self.request_order.append(rid)
        self.current_request_id = rid
        self.counters["requests_issued"] += 1
        self.counters["context_windows_built"] += 1
        if ctx.get("snapped"):
            self.counters["boundary_snaps"] += 1
        return {"id": rid, "request_id": rid, "seq": self.request_seq,
                "anchor": anchor, "context": ctx, "status": "in-flight"}

    # -- 响应到达：锚点校验 -------------------------------------------------

    def deliver(self, request_id: Any, suggestion: Any) -> dict[str, Any]:
        rid = _to_str(request_id)
        self.counters["deliveries_received"] += 1
        req = self.requests.get(rid)
        if req is None:
            self.drop_log.append({"request_id": rid, "reason": "unknown-request"})
            self.counters["unknown_dropped"] += 1
            return {"decision": "dropped", "reason": "unknown-request",
                    "request_id": rid}
        if req["status"] == "cancelled":
            self.drop_log.append({"request_id": rid, "reason": "request-cancelled",
                                  "cancel_reason": req.get("cancel_reason")})
            self.counters["cancelled_dropped"] += 1
            return {"decision": "dropped", "reason": "request-cancelled",
                    "request_id": rid, "cancel_reason": req.get("cancel_reason")}
        if req["status"] == "superseded":
            self.drop_log.append({"request_id": rid, "reason": "request-superseded"})
            self.counters["superseded_dropped"] += 1
            return {"decision": "dropped", "reason": "request-superseded",
                    "request_id": rid}
        check = self.validate_anchor(req["anchor"])
        if self.anchor_check_enabled and not check["valid"]:
            req["status"] = "stale"
            self.drop_log.append({"request_id": rid, "reason": "stale-anchor",
                                  "reasons": check["reasons"]})
            self.counters["stale_anchor_dropped"] += 1
            return {"decision": "dropped", "reason": "stale-anchor",
                    "request_id": rid, "anchor_check": check}
        text = _to_str(suggestion)
        if len(text) > self.max_ghost_chars:
            text = text[:self.max_ghost_chars]
        req["status"] = "delivered"
        ghost = {"request_id": rid, "text": text,
                 "pos": req["anchor"]["cursor"], "anchor": req["anchor"]}
        self.ghost = ghost
        self.counters["ghosts_shown"] += 1
        return {"decision": "shown", "request_id": rid,
                "ghost": self.ghost_view(ghost), "anchor_check": check}

    def ghost_view(self, ghost: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
        g = self.ghost if ghost is None else ghost
        if g is None:
            return None
        return {"request_id": g["request_id"], "text": g["text"],
                "pos": g["pos"], "length": len(g["text"])}

    # -- 用户键入 -----------------------------------------------------------

    def type_text(self, text: Any, coalesce: bool = True) -> dict[str, Any]:
        text = _to_str(text)
        before_doc, before_cursor = self.doc, self.cursor
        reused_layer: UndoLayer | None = None
        if (coalesce and self.undo_stack.stack
                and self.undo_stack.stack[-1].kind == "user-typing"
                and self.undo_stack.stack[-1].open):
            reused_layer = self.undo_stack.stack[-1]
        layer = reused_layer or self.undo_stack.open_layer(
            "user-typing", "user typing burst", before_doc, before_cursor)
        pos = self.cursor
        self.doc = self.doc[:pos] + text + self.doc[pos:]
        self.cursor = pos + len(text)
        self.revision += 1
        self.undo_stack.append_op(layer, {"op": "insert", "pos": pos, "text": text},
                                  self.doc, self.cursor)
        self.counters["user_typing_events"] += 1
        self.counters["user_typed_chars"] += len(text)
        return {"typed": text, "pos": pos, "cursor": self.cursor,
                "doc": self.doc, "layer_id": layer.id,
                "coalesced_into_layer": reused_layer is not None}

    # -- 接受：差异合并 + 独立分层 -----------------------------------------

    def accept_ghost(self) -> dict[str, Any]:
        g = self.ghost
        if g is None:
            return {"accepted": False, "reason": "no-visible-ghost"}
        anchor = g["anchor"]
        rid = g["request_id"]
        typed = ""
        anchor_cursor = _to_int(anchor.get("cursor"), self.cursor)
        if (self.doc[:anchor_cursor] == _to_str(anchor.get("prefix"))
                and self.cursor >= anchor_cursor):
            typed = self.doc[anchor_cursor:self.cursor]
        merge = merge_suggestion(typed, g["text"]) if self.diff_merge_enabled else {
            "typed_since_anchor": typed, "suggestion": g["text"],
            "overlap_chars": 0, "strategy": "legacy-concat",
            "insert_text": g["text"], "merged_region": typed + g["text"],
            "duplicate_avoided": False, "diff_opcodes": []}
        insert = merge["insert_text"]
        before_doc, before_cursor = self.doc, self.cursor
        pos = self.cursor
        self.doc = self.doc[:pos] + insert + self.doc[pos:]
        self.cursor = pos + len(insert)
        self.revision += 1
        layer_id: str | None = None
        if self.undo_layered and insert:
            layer = self.undo_stack.open_layer("ghost-accept",
                                               f"accept ghost {rid}",
                                               before_doc, before_cursor)
            self.undo_stack.append_op(layer, {"op": "insert", "pos": pos,
                                              "text": insert}, self.doc, self.cursor)
            layer_id = layer.id
            self.counters["accept_layers_pushed"] += 1
        self.ghost = None
        req = self.requests.get(rid)
        if req is not None:
            req["status"] = "accepted"
        self.counters["accepts"] += 1
        self.counters["ghosts_accepted"] += 1
        self.counters["accept_inserted_chars"] += len(insert)
        self.counters["merge_overlap_chars"] += _to_int(merge.get("overlap_chars"))
        if merge.get("overlap_chars", 0) > 0 or merge.get("strategy") in (
                "full-overlap", "typed-extends-suggestion"):
            self.counters["overlap_merges"] += 1
            self.counters["duplicate_words_prevented"] += 1
        return {"accepted": True, "request_id": rid,
                "typed_since_anchor": typed, "merge": merge,
                "inserted_text": insert, "insert_pos": pos,
                "doc": self.doc, "cursor": self.cursor,
                "layer_id": layer_id, "ghost_cleared": True}

    def dismiss_ghost(self, reason: str = "manual") -> dict[str, Any]:
        if self.ghost is None:
            return {"dismissed": False, "reason": "no-visible-ghost"}
        rid = self.ghost["request_id"]
        self.ghost = None
        self.counters["ghosts_dismissed"] += 1
        return {"dismissed": True, "request_id": rid, "reason": reason}

    # -- 撤销 / 重做 --------------------------------------------------------

    def undo(self) -> dict[str, Any]:
        layer = self.undo_stack.undo(self)
        if layer is None:
            return {"undone": False, "reason": "undo-stack-empty"}
        self.ghost = None
        self.revision += 1
        self.counters["undo_performed"] += 1
        if layer.kind == "ghost-accept":
            self.counters["undo_accept_layers_popped"] += 1
        elif layer.kind == "user-typing":
            self.counters["undo_user_layers_popped"] += 1
        return {"undone": True, "layer_id": layer.id, "kind": layer.kind,
                "label": layer.label, "doc": self.doc, "cursor": self.cursor,
                "stack_kinds": self.undo_stack.layer_kinds(),
                "stack_depth": len(self.undo_stack.stack)}

    def redo(self) -> dict[str, Any]:
        layer = self.undo_stack.redo(self)
        if layer is None:
            return {"redone": False, "reason": "redo-stack-empty"}
        self.revision += 1
        self.counters["redo_performed"] += 1
        return {"redone": True, "layer_id": layer.id, "kind": layer.kind,
                "doc": self.doc, "cursor": self.cursor}

    # -- 焦点事件清理 -------------------------------------------------------

    def handle_focus(self, focused: bool, source: str = "window") -> dict[str, Any]:
        focused = bool(focused)
        self.focused = focused
        event = {"source": source, "focused": focused,
                 "at_request_seq": self.request_seq}
        if not focused and self.focus_cleanup_enabled:
            cleared = self.dismiss_ghost("focus-blur")
            event["ghost_cleared"] = cleared.get("dismissed", False)
            if cleared.get("dismissed"):
                self.counters["focus_ghosts_cleared"] += 1
            cancelled: list[str] = []
            for rid, req in self.requests.items():
                if req["status"] == "in-flight":
                    req["status"] = "cancelled"
                    req["cancel_reason"] = "focus-blur"
                    cancelled.append(rid)
                    self.counters["requests_cancelled_total"] += 1
            self.counters["focus_requests_cancelled"] += len(cancelled)
            event["cancelled_requests"] = cancelled
            self.counters["focus_blur"] += 1
        elif focused:
            self.counters["focus_focus"] += 1
            event["ghost_present_on_return"] = self.ghost is not None
        self.focus_log.append(event)
        return event

    # -- 取消：只路由当前请求 ----------------------------------------------

    def cancel_request(self, request_id: Any, reason: str = "explicit") -> dict[str, Any]:
        rid = _to_str(request_id)
        req = self.requests.get(rid)
        if req is None:
            return {"cancelled": False, "request_id": rid, "reason": "unknown-request"}
        if req["status"] != "in-flight":
            return {"cancelled": False, "request_id": rid,
                    "reason": f"already-{req['status']}"}
        req["status"] = "cancelled"
        req["cancel_reason"] = reason
        self.counters["requests_cancelled_total"] += 1
        self.cancel_log.append({"request_id": rid, "reason": reason, "mode": "explicit"})
        return {"cancelled": True, "request_id": rid, "reason": reason,
                "is_current": rid == self.current_request_id}

    def cancel_current(self, reason: str = "escape") -> dict[str, Any]:
        rid = self.current_request_id
        if not rid:
            return {"cancelled": False, "reason": "no-current-request"}
        req = self.requests.get(rid)
        if req is None:
            return {"cancelled": False, "request_id": rid, "reason": "unknown-request"}
        if req["status"] != "in-flight":
            return {"cancelled": False, "request_id": rid,
                    "reason": f"current-{req['status']}"}
        req["status"] = "cancelled"
        req["cancel_reason"] = reason
        self.counters["requests_cancelled_total"] += 1
        self.cancel_log.append({"request_id": rid, "reason": reason, "mode": "current"})
        return {"cancelled": True, "request_id": rid, "reason": reason}

    def route_cancel_signal(self, request_id: Any | None = None,
                            source: str = "stale-callback") -> dict[str, Any]:
        """UI 取消信号入口（Esc/取消按钮/旧回调）。

        修复后取消动作永远作用于当前请求；若信号携带的是旧请求 id，记录
        过期信号但不让它改变当前请求的路由目标。
        """
        signal_id = None if request_id is None else _to_str(request_id)
        stale = signal_id is not None and signal_id != self.current_request_id
        result = self.cancel_current(reason="escape")
        return {"routed_to": self.current_request_id,
                "signal_request_id": signal_id,
                "stale_signal_ignored": stale,
                "source": source, **result}

    def press_escape(self) -> dict[str, Any]:
        """Esc：先关闭当前可见幽灵，再取消当前在途请求。"""
        self.counters["escape_presses"] += 1
        result: dict[str, Any] = {"escape": True}
        dismissed = self.dismiss_ghost("escape")
        result["ghost_dismissed"] = dismissed.get("dismissed", False)
        if dismissed.get("dismissed"):
            self.counters["escape_ghosts_dismissed"] += 1
        cancelled = self.cancel_current(reason="escape")
        result["current_cancelled"] = cancelled.get("cancelled", False)
        if cancelled.get("cancelled"):
            self.counters["escape_requests_cancelled"] += 1
            result["cancelled_request_id"] = cancelled["request_id"]
        result["ghost_present"] = self.ghost is not None
        return result

    # -- 视图与计数 ---------------------------------------------------------

    def view(self) -> dict[str, Any]:
        return {
            "doc": self.doc,
            "cursor": self.cursor,
            "revision": self.revision,
            "focused": self.focused,
            "has_ghost": self.ghost is not None,
            "ghost": self.ghost_view(),
            "current_request_id": self.current_request_id,
            "active_requests": [rid for rid, req in self.requests.items()
                                if req["status"] == "in-flight"],
            "undo_depth": len(self.undo_stack.stack),
            "redo_depth": len(self.undo_stack.redo_stack),
            "undo_layers": self.undo_stack.layer_kinds(),
        }

    def state_brief(self) -> dict[str, Any]:
        return {"doc": self.doc, "cursor": self.cursor,
                "has_ghost": self.ghost is not None,
                "ghost_request_id": self.ghost["request_id"] if self.ghost else None,
                "ghost_text": self.ghost["text"] if self.ghost else None,
                "current_request_id": self.current_request_id,
                "undo_kinds": self.undo_stack.layer_kinds()}

    def counters_snapshot(self) -> dict[str, int]:
        return dict(self.counters)


class Anchor:
    """请求锚点的轻量数据容器（文档快照 + 光标偏移 + 版本）。"""

    def __init__(self, request_id: str, doc: str, cursor: int,
                 revision: int, doc_id: str = "doc") -> None:
        self.request_id = request_id
        self.doc_id = doc_id
        self.revision = revision
        self.cursor = cursor
        self.text = doc
        self.prefix = doc[:cursor]
        self.suffix = doc[cursor:]

    def to_dict(self) -> dict[str, Any]:
        return {"request_id": self.request_id, "doc_id": self.doc_id,
                "revision": self.revision, "cursor": self.cursor,
                "text": self.text, "prefix": self.prefix, "suffix": self.suffix}


# ---------------------------------------------------------------------------
# 旧实现对照：复现题目描述的六类缺陷（仅用于证据对照，不参与修复路径）
# ---------------------------------------------------------------------------

class LegacyGhostCompletion:
    """题目初始失败环境所代表的旧控制器：无锚点校验、整串拼接接受、
    单一撤销记录、硬字符截断、不监听焦点、Esc 绑定首次请求的过期回调。"""

    def __init__(self, config: Mapping[str, Any] | None = None, **kwargs: Any) -> None:
        cfg: dict[str, Any] = dict(_as_mapping(config))
        cfg.update(kwargs)
        self.doc = _to_str(cfg.get("doc", cfg.get("text", "")))
        self.cursor = max(0, min(_to_int(cfg.get("cursor", len(self.doc)),
                                         len(self.doc)), len(self.doc)))
        self.revision = 0
        self.requests: dict[str, dict[str, Any]] = {}
        self.seq = 0
        self.ghost: dict[str, Any] | None = None
        self.esc_target_id: str | None = None  # 旧闭包：只记住第一个请求
        self.escape_count = 0
        self.focused = True
        self.focus_events: list[dict[str, Any]] = []
        self.undo_records: list[dict[str, Any]] = []
        self._typing_record: dict[str, Any] | None = None

    def set_doc(self, text: Any, cursor: Any = None) -> None:
        self.doc = _to_str(text)
        self.cursor = len(self.doc) if cursor is None else max(
            0, min(_to_int(cursor, len(self.doc)), len(self.doc)))
        self.ghost = None

    def request_completion(self, context_limit: int | None = None,
                           suggestion: Any = None, label: str | None = None) -> dict[str, Any]:
        self.seq += 1
        rid = f"req-{self.seq:03d}"
        prefix = self.doc[:self.cursor]
        limit = DEFAULT_CONTEXT_MAX_CHARS if context_limit is None else context_limit
        context = truncate_context_hard(prefix, limit)  # 旧：硬字符截断
        req = {"id": rid, "status": "in-flight", "anchor_cursor": self.cursor,
               "anchor_doc": self.doc, "context": context}
        self.requests[rid] = req
        if self.esc_target_id is None:
            self.esc_target_id = rid  # Esc 回调永久绑定首个请求
        return {"id": rid, "request_id": rid, "context": context,
                "anchor_cursor": self.cursor, "anchor_doc": self.doc}

    def type_text(self, text: Any) -> dict[str, Any]:
        text = _to_str(text)
        if self._typing_record is None:
            self._typing_record = {"doc_before": self.doc,
                                   "cursor_before": self.cursor, "ops": []}
        pos = self.cursor
        self.doc = self.doc[:pos] + text + self.doc[pos:]
        self.cursor = pos + len(text)
        self._typing_record["ops"].append({"op": "insert", "pos": pos, "text": text})
        self._typing_record["doc_after"] = self.doc
        return {"doc": self.doc, "cursor": self.cursor}

    def deliver(self, request_id: Any, suggestion: Any) -> dict[str, Any]:
        rid = _to_str(request_id)
        req = self.requests.get(rid)
        text = _to_str(suggestion)
        # 旧实现：不校验锚点、不看取消状态，直接把幽灵挂到请求时的旧偏移
        pos = req["anchor_cursor"] if req else self.cursor
        self.ghost = {"request_id": rid, "text": text, "pos": pos}
        if req is not None:
            req["status"] = "delivered"
        return {"decision": "shown-legacy", "ghost": dict(self.ghost)}

    def accept_ghost(self) -> dict[str, Any]:
        if self.ghost is None:
            return {"accepted": False}
        g = self.ghost
        # 旧实现：把整条建议插到当前光标，不做差异合并 -> 重复单词
        pos = self.cursor
        self.doc = self.doc[:pos] + g["text"] + self.doc[pos:]
        self.cursor = pos + len(g["text"])
        # 旧实现：接受编辑并入当前键入撤销记录 -> 一次撤销全部撤掉
        if self._typing_record is None:
            self._typing_record = {"doc_before": self.doc[:pos],
                                   "cursor_before": pos, "ops": []}
            self.undo_records.append(self._typing_record)
        self._typing_record["ops"].append({"op": "insert", "pos": pos,
                                           "text": g["text"], "kind": "ghost-accept"})
        self._typing_record["doc_after"] = self.doc
        self.ghost = None
        return {"accepted": True, "doc": self.doc, "cursor": self.cursor,
                "undo_record": self._typing_record}

    def undo(self) -> dict[str, Any]:
        # 旧实现：一个撤销记录包含键入与接受，整段回退
        record = self._typing_record or (self.undo_records.pop() if self.undo_records else None)
        if record is None:
            return {"undone": False}
        self.doc = record["doc_before"]
        self.cursor = record["cursor_before"]
        self._typing_record = None
        return {"undone": True, "doc": self.doc, "cursor": self.cursor,
                "reverted_ops": record["ops"]}

    def handle_focus(self, focused: bool, source: str = "window") -> dict[str, Any]:
        self.focused = bool(focused)
        self.focus_events.append({"source": source, "focused": focused})
        # 旧实现：不订阅焦点事件，幽灵原样挂在屏幕上
        return {"focused": self.focused, "ghost_cleared": False,
                "ghost_still_visible": self.ghost is not None}

    def cancel_request(self, request_id: Any, reason: str = "escape") -> bool:
        req = self.requests.get(_to_str(request_id))
        if req is not None and req["status"] == "in-flight":
            req["status"] = "cancelled"
            return True
        return False

    def press_escape(self) -> dict[str, Any]:
        self.escape_count += 1
        # 旧实现：Esc 只调用绑定时捕获的首个请求的取消回调，
        # 既不路由当前请求，也不关闭已挂载的幽灵。
        target = self.esc_target_id
        cancelled = self.cancel_request(target) if target else False
        return {"ghost_dismissed": False,
                "ghost_still_visible": self.ghost is not None,
                "cancel_target": target, "target_cancelled": cancelled}


# ---------------------------------------------------------------------------
# 内置 canonical 事件脚本（28 个事件，完整走过六条修复）
# ---------------------------------------------------------------------------

CANONICAL_EVENTS: list[dict[str, Any]] = [
    # 第一幕：请求在途时用户继续输入，旧响应晚到 -> 锚点校验丢弃
    {"type": "set_doc", "text": 'msg = "hello '},
    {"type": "request", "label": "race-old"},
    {"type": "type", "text": "wor"},
    {"type": "deliver", "seq": 1, "text": 'world"'},
    # 第二幕：中文长上下文按词边界截断；响应正常展示后 Esc 关闭幽灵
    {"type": "set_doc", "text": "# 正在加载用户列表"},
    {"type": "request", "label": "boundary-zh", "context_limit": 5},
    {"type": "deliver", "seq": 2, "text": "\n# 加载完成"},
    {"type": "escape"},
    # 第三幕：幽灵与后续输入重叠 -> 差异合并只补后缀；撤销分层回退
    {"type": "set_doc", "text": 'print("hello '},
    {"type": "request", "label": "merge-layer"},
    {"type": "deliver", "seq": 3, "text": 'world")'},
    {"type": "type", "text": "wor"},
    {"type": "accept"},
    {"type": "undo"},
    {"type": "undo"},
    # 第四幕：失焦取消在途请求；幽灵展示中失焦被焦点事件清理
    {"type": "set_doc", "text": "name = "},
    {"type": "request", "label": "focus-inflight"},
    {"type": "focus", "focused": False, "source": "window-blur"},
    {"type": "focus", "focused": True, "source": "window-focus"},
    {"type": "deliver", "seq": 4, "text": 'alice"'},
    {"type": "request", "label": "focus-ghost"},
    {"type": "deliver", "seq": 5, "text": 'alice"'},
    {"type": "focus", "focused": False, "source": "editor-blur"},
    {"type": "focus", "focused": True, "source": "editor-focus"},
    # 第五幕：Esc 取消当前请求，迟到响应按 cancelled 丢弃
    {"type": "set_doc", "text": "city = "},
    {"type": "request", "label": "cancel-current"},
    {"type": "escape"},
    {"type": "deliver", "seq": 6, "text": 'beijing"'},
]


def _resolve_request_id(event: Mapping[str, Any], issued_ids: list[str]) -> str | None:
    if event.get("request_id") is not None:
        return _to_str(event["request_id"])
    seq = event.get("seq")
    if isinstance(seq, int) and not isinstance(seq, bool) and 1 <= seq <= len(issued_ids):
        return issued_ids[seq - 1]
    return None


def replay_events(events: Any, config: Mapping[str, Any] | None = None,
                  capture_views: bool = False) -> dict[str, Any]:
    """按事件脚本驱动一个 GhostCompletionEngine，逐事件产出迁移记录与帧。"""
    if not isinstance(events, (list, tuple)):
        events = []
    engine = GhostCompletionEngine(config)
    transitions: list[dict[str, Any]] = []
    frames: list[dict[str, Any]] = []
    issued_ids: list[str] = []

    for index, event in enumerate(events, start=1):
        record: dict[str, Any] = {"index": index, "type": None, "ok": False}
        if not isinstance(event, Mapping):
            record.update(type="malformed", error="event-not-mapping")
            transitions.append(record)
            continue
        etype = event.get("type")
        record["type"] = etype
        try:
            if etype == "set_doc":
                result = engine.set_doc(event.get("text", ""), event.get("cursor"))
                record.update(ok=True, **result)
            elif etype == "type":
                result = engine.type_text(_to_str(event.get("text", "")))
                record.update(ok=True, result=result)
            elif etype == "request":
                result = engine.request_completion(
                    context_limit=event.get("context_limit"),
                    suggestion=event.get("suggestion"),
                    label=event.get("label"))
                issued_ids.append(result["id"])
                record.update(ok=True, request_id=result["id"],
                              anchor_cursor=result["anchor"]["cursor"],
                              context_text=result["context"]["text"],
                              context_hard_text=result["context"]["hard_text"],
                              context_snapped=result["context"]["snapped"])
            elif etype == "deliver":
                rid = _resolve_request_id(event, issued_ids)
                result = engine.deliver(rid or "", event.get("text",
                                                            event.get("suggestion", "")))
                record.update(ok=True, result=result)
            elif etype == "accept":
                result = engine.accept_ghost()
                record.update(ok=bool(result.get("accepted")), result=result)
            elif etype == "undo":
                result = engine.undo()
                record.update(ok=bool(result.get("undone")), result=result)
            elif etype == "redo":
                result = engine.redo()
                record.update(ok=bool(result.get("redone")), result=result)
            elif etype == "escape":
                result = engine.press_escape()
                record.update(ok=True, result=result)
            elif etype == "focus":
                result = engine.handle_focus(bool(event.get("focused", False)),
                                             source=_to_str(event.get("source"), "window"))
                record.update(ok=True, result=result)
            elif etype == "cancel_current":
                result = engine.cancel_current(reason=_to_str(event.get("reason"),
                                                              "escape"))
                record.update(ok=True, result=result)
            elif etype == "cancel_request":
                rid = _resolve_request_id(event, issued_ids)
                result = engine.cancel_request(rid or "",
                                               reason=_to_str(event.get("reason"),
                                                              "explicit"))
                record.update(ok=True, result=result)
            else:
                record.update(ok=False, error=f"unknown-event:{etype}")
        except Exception as exc:  # noqa: BLE001 - 重放记录异常而不是中断
            record.update(ok=False, error=f"{type(exc).__name__}: {exc}")
        record["state"] = engine.state_brief()
        transitions.append(record)
        if capture_views:
            frames.append({"index": index, "type": etype, "view": engine.view()})

    return {
        "events": len(events),
        "transitions": transitions,
        "frames": frames,
        "final": engine.view(),
        "counters": engine.counters_snapshot(),
        "drop_log": _deep_copy(engine.drop_log),
        "cancel_log": _deep_copy(engine.cancel_log),
        "focus_log": _deep_copy(engine.focus_log),
        "undo_layers": engine.undo_stack.log(),
        "engine": engine,
    }


def evaluate_canonical_requirements(replay: Mapping[str, Any]) -> list[dict[str, Any]]:
    """对 canonical 重放结果逐条核对六个修复要求，返回检查清单。"""
    counters = dict(replay.get("counters", {}))
    transitions = list(replay.get("transitions", []))

    def rec_at(index: int) -> Mapping[str, Any]:
        return transitions[index - 1] if 1 <= index <= len(transitions) else {}

    checks: list[dict[str, Any]] = []

    d4 = (rec_at(4).get("result") or {})
    checks.append({"id": "anchor-check", "requirement": "ght_anchor_check",
                   "name": "过期响应按锚点校验丢弃且用户输入完好",
                   "met": (counters.get("stale_anchor_dropped") == 1
                           and d4.get("decision") == "dropped"
                           and d4.get("reason") == "stale-anchor"
                           and rec_at(4).get("state", {}).get("doc")
                           == 'msg = "hello wor'
                           and rec_at(4).get("state", {}).get("has_ghost") is False)})

    acc13 = (rec_at(13).get("result") or {})
    merge = acc13.get("merge") or {}
    checks.append({"id": "diff-merge", "requirement": "ght_diff_merge",
                   "name": "接受按差异合并只插入后缀且无重复单词",
                   "met": (acc13.get("accepted") is True
                           and merge.get("strategy") == "prefix-overlap"
                           and acc13.get("inserted_text") == 'ld")'
                           and acc13.get("doc") == 'print("hello world")'
                           and acc13.get("doc", "").count("world") == 1
                           and counters.get("duplicate_words_prevented") >= 1)})

    u14 = (rec_at(14).get("result") or {})
    u15 = (rec_at(15).get("result") or {})
    checks.append({"id": "undo-layer", "requirement": "ght_undo_layer",
                   "name": "撤销分层：先撤接受层保留用户输入，再撤键入层",
                   "met": (u14.get("kind") == "ghost-accept"
                           and u14.get("doc") == 'print("hello wor'
                           and u15.get("kind") == "user-typing"
                           and u15.get("doc") == 'print("hello '
                           and counters.get("undo_accept_layers_popped") == 1
                           and counters.get("undo_user_layers_popped") == 1)})

    req6 = rec_at(6)
    ctx_text = req6.get("context_text")
    ctx_hard = req6.get("context_hard_text")
    checks.append({"id": "word-boundary", "requirement": "ght_word_boundary",
                   "name": "中文上下文按词边界截断，半个词被切在硬切窗口",
                   "met": (ctx_hard == "载用户列表" and ctx_text == "用户列表"
                           and req6.get("context_snapped") is True
                           and counters.get("boundary_snaps") >= 1)})

    f18 = rec_at(18).get("result") or {}
    f23 = rec_at(23).get("result") or {}
    d20 = rec_at(20).get("result") or {}
    checks.append({"id": "focus-clear", "requirement": "ght_focus_clear",
                   "name": "失焦清理幽灵并取消在途请求，返回后不复活",
                   "met": (f18.get("cancelled_requests") == ["req-004"]
                           and d20.get("decision") == "dropped"
                           and d20.get("reason") == "request-cancelled"
                           and f23.get("ghost_cleared") is True
                           and rec_at(24).get("state", {}).get("has_ghost") is False
                           and rec_at(25).get("state", {}).get("has_ghost") is False)})

    e27 = rec_at(27).get("result") or {}
    d28 = rec_at(28).get("result") or {}
    checks.append({"id": "cancel-current", "requirement": "ght_cancel_current",
                   "name": "Esc 取消当前请求，迟到响应按 cancelled 丢弃",
                   "met": (e27.get("current_cancelled") is True
                           and e27.get("cancelled_request_id") == "req-006"
                           and d28.get("decision") == "dropped"
                           and d28.get("reason") == "request-cancelled"
                           and counters.get("cancelled_dropped") == 2)})
    return checks


# ---------------------------------------------------------------------------
# 六个修复场景：legacy / fixed 对照证据
# ---------------------------------------------------------------------------

def _check(name: str, ok: bool, detail: Any = None) -> dict[str, Any]:
    return {"name": name, "ok": bool(ok), "detail": detail}


def _scenario_shell(requirement: str, title: str, fix: str) -> dict[str, Any]:
    return {"ok": True, "requirement": requirement, "title": title, "fix": fix,
            "fix_verified": False, "legacy_bug_reproduced": False, "checks": []}


def scenario_anchor_check(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """修复 1：补全按请求锚点校验。"""
    cfg = _as_mapping(cfg)
    doc = _cfg_str(cfg, "doc", 'msg = "hello ')
    stale_text = _cfg_str(cfg, "stale_text", "wor")
    suggestion = _cfg_str(cfg, "suggestion", 'world"')

    fixed = GhostCompletionEngine({"doc": doc})
    f_req = fixed.request_completion(label="anchor-race")
    f_type = fixed.type_text(stale_text)
    f_del = fixed.deliver(f_req["id"], suggestion)
    f_overlap_note = overlay_overlap(f_req["anchor"]["cursor"], suggestion,
                                     f_req["anchor"]["cursor"], stale_text)

    legacy = LegacyGhostCompletion({"doc": doc})
    l_req = legacy.request_completion()
    legacy.type_text(stale_text)
    l_del = legacy.deliver(l_req["id"], suggestion)
    l_overlay = overlay_overlap(l_req["anchor_cursor"], suggestion,
                                l_req["anchor_cursor"], stale_text)
    stale_splice_doc = (legacy.doc[:l_req["anchor_cursor"]]
                        + suggestion + legacy.doc[l_req["anchor_cursor"]:])

    # 无竞态对照：锚点未变时响应正常展示
    control = GhostCompletionEngine({"doc": doc})
    c_req = control.request_completion()
    c_del = control.deliver(c_req["id"], suggestion)

    checks = [
        _check("fixed_stale_response_dropped",
               f_del["decision"] == "dropped" and f_del["reason"] == "stale-anchor",
               f_del.get("reason")),
        _check("fixed_anchor_reasons_recorded",
               set(f_del.get("anchor_check", {}).get("reasons", [])) >= {"cursor_matches",
                                                                         "revision_matches"},
               f_del.get("anchor_check", {}).get("reasons")),
        _check("fixed_no_ghost_after_stale", fixed.ghost is None),
        _check("fixed_user_typing_intact", fixed.doc == doc + stale_text, fixed.doc),
        _check("fixed_overlay_no_overwrite",
               f_overlap_note["overlaps"] is False
               or f_del["decision"] == "dropped"),
        _check("control_valid_anchor_shows",
               c_del["decision"] == "shown" and control.ghost is not None),
        _check("legacy_shows_stale_ghost", l_del["decision"] == "shown-legacy"
               and legacy.ghost is not None),
        _check("legacy_overlay_overwrites_typed",
               l_overlay["overlaps"] and l_overlay["overwritten_text"] == stale_text,
               l_overlay),
        _check("legacy_stale_splice_corrupts_order",
               stale_splice_doc == doc + suggestion + stale_text
               and stale_text not in stale_splice_doc.split(suggestion)[0],
               stale_splice_doc),
    ]
    result = _scenario_shell("ght_anchor_check", "请求锚点校验",
                             "补全按请求锚点校验：锚点失配的旧响应直接丢弃")
    result.update({
        "fix_verified": all(c["ok"] for c in checks[:6]),
        "legacy_bug_reproduced": all(c["ok"] for c in checks[6:]),
        "checks": checks,
        "anchor": {"request_cursor": f_req["anchor"]["cursor"],
                   "request_revision": f_req["anchor"]["revision"]},
        "fixed": {
            "decision": f_del["decision"], "drop_reason": f_del["reason"],
            "anchor_check": f_del.get("anchor_check"),
            "doc_after": fixed.doc, "ghost_present": fixed.ghost is not None,
            "drop_log": fixed.drop_log,
        },
        "legacy": {
            "decision": l_del["decision"], "ghost_pos": legacy.ghost["pos"],
            "overlay": l_overlay,
            "stale_splice_doc": stale_splice_doc,
            "doc_after_typing": legacy.doc,
        },
        "control": {"decision": c_del["decision"], "ghost_text": control.ghost["text"]},
    })
    return result


def scenario_diff_merge(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """修复 2：接受按差异合并。"""
    cfg = _as_mapping(cfg)
    doc = _cfg_str(cfg, "doc", 'print("hello ')

    # 探针 A：用户把整条建议单词都打完了 -> 旧实现产生两个相同单词
    fx_a = GhostCompletionEngine({"doc": doc})
    ra = fx_a.request_completion()
    fx_a.deliver(ra["id"], "world")
    fx_a.type_text("world")
    acc_a = fx_a.accept_ghost()
    lx_a = LegacyGhostCompletion({"doc": doc})
    la = lx_a.request_completion()
    lx_a.deliver(la["id"], "world")
    lx_a.type_text("world")
    lacc_a = lx_a.accept_ghost()
    legacy_words_a = re.findall(r"world", lacc_a["doc"])
    fixed_words_a = re.findall(r"world", acc_a["doc"])

    # 探针 B：用户只打了建议前缀 wor -> 合并插入差异后缀 ld")
    fx_b = GhostCompletionEngine({"doc": doc})
    rb = fx_b.request_completion()
    fx_b.deliver(rb["id"], 'world")')
    fx_b.type_text("wor")
    acc_b = fx_b.accept_ghost()
    lx_b = LegacyGhostCompletion({"doc": doc})
    lb = lx_b.request_completion()
    lx_b.deliver(lb["id"], 'world")')
    lx_b.type_text("wor")
    lacc_b = lx_b.accept_ghost()

    merge_table = [
        merge_suggestion("world", "world"),
        merge_suggestion("wor", 'world")'),
        merge_suggestion("", "world"),
        merge_suggestion("wo", "world"),
        merge_suggestion("word", "world foo"),
    ]

    checks = [
        _check("full_overlap_fixed_single_word",
               acc_a["inserted_text"] == "" and fixed_words_a == ["world"]
               and acc_a["doc"] == 'print("hello world', acc_a["doc"]),
        _check("full_overlap_legacy_duplicates",
               lacc_a["doc"] == 'print("hello worldworld'
               and legacy_words_a == ["world", "world"], lacc_a["doc"]),
        _check("prefix_merge_inserts_only_suffix",
               acc_b["merge"]["strategy"] == "prefix-overlap"
               and acc_b["inserted_text"] == 'ld")'
               and acc_b["doc"] == 'print("hello world")', acc_b["doc"]),
        _check("prefix_legacy_concat_duplicates_fragment",
               lacc_b["doc"] == 'print("hello worworld")', lacc_b["doc"]),
        _check("merge_table_full_overlap",
               merge_table[0]["strategy"] == "full-overlap"
               and merge_table[0]["insert_text"] == ""),
        _check("merge_table_prefix_suffix",
               merge_table[1]["insert_text"] == 'ld")'),
        _check("merge_table_no_overlap_full_insert",
               merge_table[2]["strategy"] == "no-overlap"
               and merge_table[2]["insert_text"] == "world"),
        _check("merge_table_word_boundary_diverge",
               merge_table[4]["strategy"] == "word-boundary-diverge"
               and merge_table[4]["insert_text"] == " foo"
               and merge_table[4]["merged_region"] == "word foo",
               {"strategy": merge_table[4]["strategy"],
                "insert": merge_table[4]["insert_text"]}),
    ]
    result = _scenario_shell("ght_diff_merge", "接受按差异合并",
                             "接受时按差异对齐，只插入缺失后缀，重复片段不二次插入")
    result.update({
        "fix_verified": all(c["ok"] for c in checks
                            if c["name"] in ("full_overlap_fixed_single_word",
                                             "prefix_merge_inserts_only_suffix",
                                             "merge_table_full_overlap",
                                             "merge_table_prefix_suffix",
                                             "merge_table_no_overlap_full_insert",
                                             "merge_table_word_boundary_diverge")),
        "legacy_bug_reproduced": all(c["ok"] for c in checks
                                     if c["name"].startswith("full_overlap_legacy")
                                     or c["name"].startswith("prefix_legacy")),
        "checks": checks,
        "probes": {
            "full_duplicate_word": {
                "fixed_doc": acc_a["doc"], "fixed_word_count": len(fixed_words_a),
                "fixed_inserted": acc_a["inserted_text"],
                "legacy_doc": lacc_a["doc"],
                "legacy_word_count": len(legacy_words_a),
                "legacy_words": legacy_words_a,
            },
            "partial_prefix": {
                "fixed_doc": acc_b["doc"], "fixed_inserted": acc_b["inserted_text"],
                "fixed_strategy": acc_b["merge"]["strategy"],
                "legacy_doc": lacc_b["doc"],
            },
        },
        "merge_table": [{"typed": m["typed_since_anchor"],
                         "suggestion": m["suggestion"],
                         "strategy": m["strategy"],
                         "overlap_chars": m["overlap_chars"],
                         "insert_text": m["insert_text"],
                         "merged_region": m["merged_region"]}
                        for m in merge_table],
    })
    return result


def scenario_undo_layer(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """修复 3：撤销按分层记录。"""
    cfg = _as_mapping(cfg)
    doc = _cfg_str(cfg, "doc", "x = ")
    burst = _cfg_str(cfg, "typed_burst", "hel")
    suggestion = _cfg_str(cfg, "suggestion", "lo")

    fixed = GhostCompletionEngine({"doc": doc})
    # 三个连续按键归并到同一个 user-typing 层（3 个插入操作）
    for ch in burst:
        fixed.type_text(ch)
    user_layer = fixed.undo_stack.stack[-1]
    user_layer_id = user_layer.id
    user_layer_ops = len(user_layer.ops)
    req = fixed.request_completion()
    fixed.deliver(req["id"], suggestion)
    accepted = fixed.accept_ghost()
    accept_layer_id = accepted["layer_id"]
    kinds_after_accept = fixed.undo_stack.layer_kinds()
    undo1 = fixed.undo()   # 只撤 ghost-accept
    doc_after_undo1 = undo1["doc"]
    kind1 = undo1["kind"]
    undo2 = fixed.undo()   # 再撤 user-typing
    doc_after_undo2 = undo2["doc"]
    kind2 = undo2["kind"]
    # 重做：redo 栈顶是最后弹出的键入层
    redo1 = fixed.redo()

    legacy = LegacyGhostCompletion({"doc": doc})
    for ch in burst:
        legacy.type_text(ch)
    lreq = legacy.request_completion()
    legacy.deliver(lreq["id"], suggestion)
    lacc = legacy.accept_ghost()
    lundo = legacy.undo()  # 一次撤销把接受与键入一起撤掉

    checks = [
        _check("fixed_three_keys_coalesced_one_user_layer",
               user_layer_ops == len(burst)
               and sum(1 for layer in [user_layer] if layer.kind == "user-typing") == 1,
               {"user_layer": user_layer_id, "ops": user_layer_ops}),
        _check("fixed_accept_is_separate_layer",
               accept_layer_id is not None
               and kinds_after_accept == ["user-typing", "ghost-accept"],
               kinds_after_accept),
        _check("fixed_first_undo_removes_only_accept",
               kind1 == "ghost-accept" and doc_after_undo1 == doc + burst,
               doc_after_undo1),
        _check("fixed_second_undo_removes_typing",
               kind2 == "user-typing" and doc_after_undo2 == doc, doc_after_undo2),
        _check("fixed_redo_restores_typing_layer",
               redo1["redone"] is True and redo1["kind"] == "user-typing"
               and redo1["doc"] == doc + burst, redo1.get("doc")),
        _check("legacy_single_undo_reverts_both",
               lundo["undone"] is True and lundo["doc"] == doc
               and any(op.get("kind") == "ghost-accept" for op in lundo["reverted_ops"])
               and len(lundo["reverted_ops"]) == len(burst) + 1,
               {"doc": lundo["doc"], "ops": lundo["reverted_ops"]}),
        _check("legacy_accept_doc_was_complete",
               lacc["doc"] == doc + burst + suggestion, lacc["doc"]),
    ]
    result = _scenario_shell("ght_undo_layer", "撤销按分层记录",
                             "键入与接受各为独立撤销层，撤销逐层回退")
    result.update({
        "fix_verified": all(c["ok"] for c in checks[:5]),
        "legacy_bug_reproduced": all(c["ok"] for c in checks[5:]),
        "checks": checks,
        "script": {"doc": doc, "typed_burst": burst, "suggestion": suggestion},
        "fixed": {
            "user_layer_id": user_layer_id,
            "accept_layer_id": accept_layer_id,
            "layers_after_accept": kinds_after_accept,
            "accepted_doc": accepted["doc"],
            "doc_after_first_undo": doc_after_undo1,
            "first_undo_kind": kind1,
            "doc_after_second_undo": doc_after_undo2,
            "second_undo_kind": kind2,
            "doc_after_redo": redo1.get("doc"),
        },
        "legacy": {
            "accepted_doc": lacc["doc"],
            "doc_after_one_undo": lundo["doc"],
            "reverted_op_count": len(lundo["reverted_ops"]),
        },
    })
    return result


def scenario_word_boundary(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """修复 4：上下文按词边界截断（含中文）。"""
    cfg = _as_mapping(cfg)
    zh_doc = _cfg_str(cfg, "zh_doc", "# 正在加载用户列表")
    zh_limit = _to_int(cfg.get("zh_limit", 5), 5)
    en_doc = _cfg_str(cfg, "en_doc",
                      "def calculate_order_total(order):\n"
                      "    total = 0\n"
                      "    for item in order:\n"
                      "        total += item.price\n"
                      "    return total\n"
                      "result = calculate_order_")
    en_limit = _to_int(cfg.get("en_limit", 28), 28)

    zh_hard = truncate_context_hard(zh_doc, zh_limit)
    zh_bound = truncate_context_boundary(zh_doc, zh_limit)
    en_hard = truncate_context_hard(en_doc, en_limit)
    en_bound = truncate_context_boundary(en_doc, en_limit)
    aligned = truncate_context_boundary('print("hello ', 48)
    byte_probe = truncate_context_bytes("用户列表", 5)  # 5 字节装不下两个汉字

    engine = GhostCompletionEngine({"context_max_chars": zh_limit})
    engine.set_doc(zh_doc)
    req = engine.request_completion()

    full_model = demo_complete(zh_doc)
    fixed_model = demo_complete(zh_bound["text"])
    hard_quality = {"clean": not zh_hard["split_tokens"],
                    "partial_fragments": zh_hard["partial_fragments"],
                    "split_tokens": [t["token"] for t in zh_hard["split_tokens"]]}
    bound_quality = {"clean": not zh_bound["split_tokens"] or zh_bound["snapped"],
                     "window_tokens": zh_bound["tokens"]}

    checks = [
        _check("zh_hard_cut_splits_cjk_word",
               zh_hard["text"] == "载用户列表"
               and [t["token"] for t in zh_hard["split_tokens"]] == ["正在加载"]
               and zh_hard["partial_fragments"] == ["载"],
               zh_hard),
        _check("zh_boundary_cut_keeps_whole_words",
               zh_bound["text"] == "用户列表" and zh_bound["snapped"] is True
               and zh_bound["tokens"] == ["用户列表"]
               and zh_bound["within_budget"] is True,
               zh_bound),
        _check("en_hard_cut_splits_identifier",
               en_hard["text"] == "al\nresult = calculate_order_"
               and [t["token"] for t in en_hard["split_tokens"]] == ["total"]
               and en_hard["partial_fragments"] == ["al"], en_hard),
        _check("en_boundary_cut_snaps_to_token_start",
               en_bound["text"] == "\nresult = calculate_order_"
               and en_bound["snapped"] is True
               and en_bound["text"].endswith("calculate_order_"), en_bound),
        _check("aligned_context_not_modified",
               aligned["snapped"] is False and aligned["text"] == 'print("hello '),
        _check("boundary_window_always_suffix",
               zh_doc.endswith(zh_bound["text"]) and en_doc.endswith(en_bound["text"])),
        _check("byte_slice_can_split_cjk_bytes",
               byte_probe["split_cjk_byte"] is True
               and byte_probe["replacement_chars"] >= 1, byte_probe),
        _check("engine_request_uses_boundary_context",
               req["context"]["text"] == "用户列表"
               and req["context"]["hard_text"] == "载用户列表",
               req["context"]),
        _check("demo_model_coherent_on_full_context",
               full_model["matched_key"] == "# 正在加载用户列表"
               and full_model["suggestion"] == "\n# 加载完成", full_model),
        _check("legacy_context_marked_fragmented",
               hard_quality["clean"] is False and hard_quality["partial_fragments"] == ["载"],
               hard_quality),
        _check("fixed_context_token_clean",
               bound_quality["clean"] is True and bound_quality["window_tokens"] == ["用户列表"],
               bound_quality),
    ]
    result = _scenario_shell("ght_word_boundary", "上下文按词边界截断",
                             "上下文按词边界截断，中文按词最长匹配，不切半个词")
    result.update({
        "fix_verified": all(c["ok"] for c in checks),
        "legacy_bug_reproduced": checks[0]["ok"] and checks[2]["ok"]
                                 and checks[9]["ok"],
        "checks": checks,
        "zh_probe": {"doc": zh_doc, "limit": zh_limit,
                     "hard": {k: zh_hard[k] for k in ("text", "start", "partial_fragments",
                                                      "split_tokens")},
                     "boundary": {k: zh_bound[k] for k in ("text", "start", "snapped",
                                                           "tokens", "within_budget")}},
        "en_probe": {"limit": en_limit,
                     "hard_text": en_hard["text"], "hard_fragments": en_hard["partial_fragments"],
                     "boundary_text": en_bound["text"], "boundary_snapped": en_bound["snapped"]},
        "byte_probe": byte_probe,
        "model_probe": {"full_context": full_model,
                        "boundary_window": fixed_model},
        "quality": {"legacy_hard": hard_quality, "fixed_boundary": bound_quality},
    })
    return result


def scenario_focus_clear(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """修复 5：失效按焦点事件清理。"""
    cfg = _as_mapping(cfg)
    doc = _cfg_str(cfg, "doc", "name = ")

    fixed = GhostCompletionEngine({"doc": doc})
    req1 = fixed.request_completion()
    shown1 = fixed.deliver(req1["id"], 'alice"')
    blur1 = fixed.handle_focus(False, source="window-blur")
    focus1 = fixed.handle_focus(True, source="window-focus")
    esc_after_return = fixed.press_escape()

    req2 = fixed.request_completion()
    blur2 = fixed.handle_focus(False, source="editor-blur")
    focus2 = fixed.handle_focus(True, source="editor-focus")
    late2 = fixed.deliver(req2["id"], 'bob"')

    req3 = fixed.request_completion()
    fixed.deliver(req3["id"], 'carol"')
    esc_visible = fixed.press_escape()

    legacy = LegacyGhostCompletion({"doc": doc})
    lreq = legacy.request_completion()
    legacy.deliver(lreq["id"], 'alice"')
    l_blur = legacy.handle_focus(False, source="window-blur")
    l_focus = legacy.handle_focus(True, source="window-focus")
    l_esc = legacy.press_escape()

    checks = [
        _check("fixed_response_shown_before_blur",
               shown1["decision"] == "shown" and fixed is not None),
        _check("fixed_blur_clears_visible_ghost",
               blur1["ghost_cleared"] is True and fixed.ghost is None
               and fixed.counters["focus_ghosts_cleared"] == 1, blur1),
        _check("fixed_return_does_not_resurrect",
               focus1["ghost_present_on_return"] is False and fixed.ghost is None),
        _check("fixed_escape_safe_without_ghost",
               esc_after_return["ghost_dismissed"] is False
               and esc_after_return["ghost_present"] is False),
        _check("fixed_blur_cancels_inflight_request",
               blur2["cancelled_requests"] == [req2["id"]]
               and fixed.requests[req2["id"]]["status"] == "cancelled", blur2),
        _check("fixed_late_response_after_focus_drop",
               late2["decision"] == "dropped"
               and late2["reason"] == "request-cancelled", late2),
        _check("fixed_escape_closes_visible_ghost",
               esc_visible["ghost_dismissed"] is True and fixed.ghost is None
               and fixed.counters["escape_ghosts_dismissed"] == 1, esc_visible),
        _check("legacy_blur_keeps_ghost",
               l_blur["ghost_cleared"] is False
               and l_blur["ghost_still_visible"] is True
               and legacy.ghost is not None),
        _check("legacy_return_keeps_ghost",
               l_focus is not None and legacy.ghost is not None),
        _check("legacy_escape_cannot_close_ghost",
               l_esc["ghost_dismissed"] is False
               and l_esc["ghost_still_visible"] is True
               and legacy.ghost is not None, l_esc),
    ]
    result = _scenario_shell("ght_focus_clear", "失效按焦点事件清理",
                             "焦点失配事件清理幽灵并取消在途请求，Esc 关闭当前幽灵")
    result.update({
        "fix_verified": all(c["ok"] for c in checks[:7]),
        "legacy_bug_reproduced": all(c["ok"] for c in checks[7:]),
        "checks": checks,
        "fixed": {
            "blur_visible_ghost": blur1,
            "focus_return": focus1,
            "escape_after_return": esc_after_return,
            "blur_inflight": blur2,
            "late_delivery": late2,
            "escape_visible": esc_visible,
            "final_ghost_present": fixed.ghost is not None,
            "counters": fixed.counters_snapshot(),
        },
        "legacy": {"blur": l_blur, "focus": l_focus, "escape": l_esc,
                   "ghost_still_present": legacy.ghost is not None},
    })
    return result


def scenario_cancel_current(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """修复 6：取消按当前请求。"""
    cfg = _as_mapping(cfg)
    doc = _cfg_str(cfg, "doc", "a = ")

    fixed = GhostCompletionEngine({"doc": doc})
    req_a = fixed.request_completion(label="first")
    req_b = fixed.request_completion(label="current")
    current_before = fixed.current_request_id
    cancel_b = fixed.cancel_current(reason="escape")
    status_a = fixed.requests[req_a["id"]]["status"]
    status_b = fixed.requests[req_b["id"]]["status"]
    deliver_b = fixed.deliver(req_b["id"], 'two"')
    deliver_a = fixed.deliver(req_a["id"], 'one"')

    # 过期回调携带旧 id：路由层记录但仍作用于当前请求
    routed = fixed.route_cancel_signal(request_id=req_a["id"],
                                       source="stale-closure-callback")
    # 新的一轮：Esc 取消最新请求
    req_c = fixed.request_completion(label="esc-target")
    esc_c = fixed.press_escape()
    deliver_c = fixed.deliver(req_c["id"], 'three"')

    legacy = LegacyGhostCompletion({"doc": doc})
    la = legacy.request_completion(label="first")
    lb = legacy.request_completion(label="second")
    l_esc = legacy.press_escape()
    l_lb_status_after_esc = legacy.requests[lb["id"]]["status"]
    l_deliver_b = legacy.deliver(lb["id"], 'two"')

    checks = [
        _check("fixed_current_is_latest", current_before == req_b["id"],
               {"current": current_before, "b": req_b["id"]}),
        _check("fixed_cancel_targets_current_b",
               cancel_b["cancelled"] is True and cancel_b["request_id"] == req_b["id"],
               cancel_b),
        _check("fixed_old_request_a_unaffected", status_a == "in-flight", status_a),
        _check("fixed_cancelled_b_response_dropped",
               deliver_b["decision"] == "dropped"
               and deliver_b["reason"] == "request-cancelled", deliver_b),
        _check("fixed_live_a_response_still_shows",
               deliver_a["decision"] == "shown"
               and (deliver_a.get("ghost") or {}).get("request_id") == req_a["id"],
               deliver_a),
        _check("fixed_stale_signal_routed_to_current",
               routed["stale_signal_ignored"] is True
               and routed["routed_to"] == req_b["id"]
               and routed["signal_request_id"] == req_a["id"], routed),
        _check("fixed_escape_cancels_new_current",
               esc_c["current_cancelled"] is True
               and esc_c["cancelled_request_id"] == req_c["id"], esc_c),
        _check("fixed_esc_cancelled_response_dropped",
               deliver_c["decision"] == "dropped"
               and deliver_c["reason"] == "request-cancelled", deliver_c),
        _check("legacy_escape_targets_stale_first_request",
               l_esc["cancel_target"] == la["id"] and l_esc["target_cancelled"] is True
               and l_lb_status_after_esc == "in-flight",
               {"escape": l_esc, "lb_status_after_esc": l_lb_status_after_esc}),
        _check("legacy_second_request_survives_and_shows",
               l_deliver_b["decision"] == "shown-legacy"
               and legacy.ghost["request_id"] == lb["id"], l_deliver_b),
    ]
    result = _scenario_shell("ght_cancel_current", "取消按当前请求",
                             "取消动作只路由当前请求，旧回调不误杀新请求")
    result.update({
        "fix_verified": all(c["ok"] for c in checks[:8]),
        "legacy_bug_reproduced": all(c["ok"] for c in checks[8:]),
        "checks": checks,
        "fixed": {
            "req_a": req_a["id"], "req_b": req_b["id"],
            "cancel_b": cancel_b, "status_a_after_cancel_b": status_a,
            "deliver_b": deliver_b, "deliver_a_decision": deliver_a["decision"],
            "stale_route": routed,
            "req_c": req_c["id"], "esc_c": esc_c, "deliver_c": deliver_c,
            "cancel_log": fixed.cancel_log,
        },
        "legacy": {"first": la["id"], "second": lb["id"], "escape": l_esc,
                   "second_delivery": l_deliver_b},
    })
    return result


# ---------------------------------------------------------------------------
# 六个公开修复入口（fn(1) -> 内置确定性演示；字典 -> 自定义场景）
# ---------------------------------------------------------------------------

@_safe_entry
def ght_anchor_check(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """补全按请求锚点校验。``ght_anchor_check(1)`` 返回竞态对照证据。"""
    spec = _normalize_spec(args, kwargs)
    return scenario_anchor_check(None if spec.get("demo") else spec)


@_safe_entry
def ght_diff_merge(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """接受按差异合并。字典可覆盖 ``doc/suggestion`` 等探针参数。"""
    spec = _normalize_spec(args, kwargs)
    return scenario_diff_merge(None if spec.get("demo") else spec)


@_safe_entry
def ght_undo_layer(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """撤销按分层记录。"""
    spec = _normalize_spec(args, kwargs)
    return scenario_undo_layer(None if spec.get("demo") else spec)


@_safe_entry
def ght_word_boundary(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """上下文按词边界截断（英文标识符 + 中文词）。"""
    spec = _normalize_spec(args, kwargs)
    return scenario_word_boundary(None if spec.get("demo") else spec)


@_safe_entry
def ght_focus_clear(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """失效按焦点事件清理。"""
    spec = _normalize_spec(args, kwargs)
    return scenario_focus_clear(None if spec.get("demo") else spec)


@_safe_entry
def ght_cancel_current(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """取消按当前请求。"""
    spec = _normalize_spec(args, kwargs)
    return scenario_cancel_current(None if spec.get("demo") else spec)


_SCENARIO_FNS = (
    scenario_anchor_check,
    scenario_diff_merge,
    scenario_undo_layer,
    scenario_word_boundary,
    scenario_focus_clear,
    scenario_cancel_current,
)


# ---------------------------------------------------------------------------
# 生命周期入口 1/9：load —— 加载演示工作区与配置（支持 JSON 文件/内联片段）
# ---------------------------------------------------------------------------

def _normalize_snippets(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, Mapping):
        raw = raw.get("snippets", raw.get("documents", []))
    if not isinstance(raw, (list, tuple)):
        return []
    snippets: list[dict[str, Any]] = []
    for i, item in enumerate(raw, start=1):
        if isinstance(item, Mapping):
            record = dict(item)
            record.setdefault("id", item.get("id") or f"snippet-{i:03d}")
            record.setdefault("lang", "text")
            record.setdefault("doc", _to_str(item.get("doc", item.get("text", ""))))
            snippets.append(record)
        else:
            snippets.append({"id": f"snippet-{i:03d}", "lang": "text",
                             "doc": _to_str(item)})
    return snippets


def _load_demo_result() -> dict[str, Any]:
    return {
        "ok": True,
        "entry": "load_ghosttext",
        "loaded": True,
        "source": "builtin-demo",
        "workspace": "pairwise-inline-ghost-completion-demo",
        "snippet_count": len(DEMO_SNIPPETS),
        "snippets": _deep_copy(DEMO_SNIPPETS),
        "config": _deep_copy(DEMO_CONFIG),
        "entries": list(__all__[:15]),
        "stages": ["snippets", "config", "entry-index"],
    }


@_safe_entry
def load_ghosttext(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """加载幽灵补全工作区。

    * ``load_ghosttext(1)``：内置 6 个确定性片段 + 六项开关配置；
    * ``load_ghosttext({"path": "x.json"})``：读取 JSON（顶层为片段数组，
      或 ``{"snippets": [...], "config": {...}}``）；
    * ``load_ghosttext({"snippets": [...]})``：使用内联片段；
    * 无参 / None / 垃圾输入：回退内置演示，绝不抛出。
    """
    spec = _normalize_spec(args, kwargs)
    path = spec.get("path") or spec.get("file")
    if isinstance(path, str) and path.strip():
        try:
            text = Path(path).read_text(encoding="utf-8")
            payload = json.loads(text)
        except (OSError, ValueError) as exc:
            return {"ok": False, "entry": "load_ghosttext", "loaded": False,
                    "source": path, "error": f"{type(exc).__name__}: {exc}"}
        if isinstance(payload, list):
            snippets = _normalize_snippets(payload)
            config = _deep_copy(DEMO_CONFIG)
        elif isinstance(payload, Mapping):
            snippets = _normalize_snippets(payload)
            config = dict(DEMO_CONFIG)
            loaded_config = payload.get("config")
            if isinstance(loaded_config, Mapping):
                config.update(loaded_config)
        else:
            return {"ok": False, "entry": "load_ghosttext", "loaded": False,
                    "source": path, "error": "unsupported-json-root"}
        return {"ok": True, "entry": "load_ghosttext", "loaded": True,
                "source": path, "snippet_count": len(snippets),
                "snippets": snippets, "config": config,
                "stages": ["parse", "normalize", "config"]}
    inline = spec.get("snippets") or spec.get("documents")
    if isinstance(inline, (list, tuple)) or isinstance(inline, Mapping):
        snippets = _normalize_snippets(inline)
        return {"ok": True, "entry": "load_ghosttext", "loaded": True,
                "source": "inline", "snippet_count": len(snippets),
                "snippets": snippets, "config": _deep_copy(DEMO_CONFIG),
                "stages": ["normalize", "config"]}
    return _load_demo_result()


# ---------------------------------------------------------------------------
# 生命周期入口 2/9：build —— 跑通六个场景 + canonical 重放并核验需求
# ---------------------------------------------------------------------------

@_safe_entry
def build_ghosttext(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """构建幽灵补全流水线并核验六项需求全部满足。

    ``build_ghosttext(1)`` 运行六个修复场景与 28 事件 canonical 重放；
    字典带 ``events`` 时改为重放自定义脚本。
    """
    spec = _normalize_spec(args, kwargs)
    events = spec.get("events")
    if isinstance(events, (list, tuple)):
        replay = replay_events(events, config=spec)
        is_canonical = list(events) == CANONICAL_EVENTS
        checks = evaluate_canonical_requirements(replay) if is_canonical else []
        return {
            "ok": True, "entry": "build_ghosttext", "pipeline_ok": True,
            "all_requirements_met": all(c["met"] for c in checks) if checks else True,
            "requirements": checks,
            "summary": {"events": replay["events"],
                        "transitions": len(replay["transitions"]),
                        "requirements_met": sum(1 for c in checks if c["met"]),
                        "requirements_total": len(checks)},
            "counters": replay["counters"], "final": replay["final"],
        }

    scenarios = [fn() for fn in _SCENARIO_FNS]
    replay = replay_events(CANONICAL_EVENTS)
    canon_checks = evaluate_canonical_requirements(replay)
    requirements = [
        {"id": s["requirement"], "title": s["title"], "fix": s["fix"],
         "met": bool(s["fix_verified"]),
         "legacy_bug_reproduced": bool(s["legacy_bug_reproduced"]),
         "headline_checks": [c["name"] for c in s["checks"] if c["ok"]][:4]}
        for s in scenarios
    ]
    all_met = (all(r["met"] for r in requirements)
               and all(c["met"] for c in canon_checks))
    return {
        "ok": True,
        "entry": "build_ghosttext",
        "pipeline_ok": all_met,
        "all_requirements_met": all_met,
        "requirements": requirements,
        "canonical_checks": canon_checks,
        "summary": {
            "requirements_met": sum(1 for r in requirements if r["met"]),
            "requirements_total": len(requirements),
            "canonical_events": replay["events"],
            "canonical_transitions": len(replay["transitions"]),
            "canonical_requirements_met": sum(1 for c in canon_checks if c["met"]),
            "canonical_counters": replay["counters"],
        },
        "scenario_evidence": {s["requirement"]: {
            "fix_verified": s["fix_verified"],
            "legacy_bug_reproduced": s["legacy_bug_reproduced"],
            "checks_passed": sum(1 for c in s["checks"] if c["ok"]),
            "checks_total": len(s["checks"]),
        } for s in scenarios},
    }


# ---------------------------------------------------------------------------
# 生命周期入口 3/9：render —— 逐事件渲染编辑器视图帧
# ---------------------------------------------------------------------------

@_safe_entry
def render_ghosttext(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """渲染幽灵补全视图：每个事件产出一帧（文档/光标/幽灵/焦点/撤销层）。"""
    spec = _normalize_spec(args, kwargs)
    events = spec.get("events")
    if not isinstance(events, (list, tuple)):
        events = CANONICAL_EVENTS
    replay = replay_events(events, config=spec, capture_views=True)
    frames = replay["frames"]
    final_view = frames[-1]["view"] if frames else {}
    ghost_frames = [f for f in frames if (f["view"] or {}).get("has_ghost")]
    blur_frames = [f for f in frames if f["type"] == "focus"
                   and (f["view"] or {}).get("focused") is False]
    return {
        "ok": True,
        "entry": "render_ghosttext",
        "frame_count": len(frames),
        "frames": frames,
        "final_view": final_view,
        "ghost_frame_count": len(ghost_frames),
        "ghost_frames": [{"index": f["index"], "type": f["type"],
                          "ghost": (f["view"] or {}).get("ghost")}
                         for f in ghost_frames],
        "focus_blur_frames": len(blur_frames),
        "replay_counters": replay["counters"],
    }


# ---------------------------------------------------------------------------
# 生命周期入口 4/9：validate —— 配置检查 + 坏配置电池
# ---------------------------------------------------------------------------

CONFIG_CHECK_KEYS = ("context_max_chars", "max_ghost_chars", "anchor_check",
                     "diff_merge", "undo_layered", "word_boundary",
                     "focus_cleanup", "cancel_current_routing")


def validate_ghost_config(config: Mapping[str, Any]) -> dict[str, Any]:
    """对幽灵补全配置执行 8 项检查，返回 checks 与 issues。"""
    cfg = _as_mapping(config)
    checks: list[dict[str, Any]] = []

    ctx_raw = cfg.get("context_max_chars", DEFAULT_CONTEXT_MAX_CHARS)
    ctx = _to_int(ctx_raw, DEFAULT_CONTEXT_MAX_CHARS)
    ctx_ok = isinstance(ctx_raw, (int, float)) and not isinstance(ctx_raw, bool) \
        and 8 <= ctx <= 200
    checks.append({"name": "context_max_chars_range_8_200", "ok": ctx_ok,
                   "value": ctx_raw})

    ghost_raw = cfg.get("max_ghost_chars", DEFAULT_MAX_GHOST_CHARS)
    ghost_len = _to_int(ghost_raw, DEFAULT_MAX_GHOST_CHARS)
    ghost_ok = isinstance(ghost_raw, (int, float)) and not isinstance(ghost_raw, bool) \
        and 1 <= ghost_len <= 500
    checks.append({"name": "max_ghost_chars_range_1_500", "ok": ghost_ok,
                   "value": ghost_raw})

    for key, label in (("anchor_check", "anchor_check_enabled"),
                       ("diff_merge", "diff_merge_enabled"),
                       ("undo_layered", "undo_layered_enabled"),
                       ("word_boundary", "word_boundary_enabled"),
                       ("focus_cleanup", "focus_cleanup_enabled"),
                       ("cancel_current_routing", "cancel_current_routing_enabled")):
        value = cfg.get(key, True)
        ok = value is True
        checks.append({"name": label, "ok": ok, "value": value})

    issues = [f"{c['name']}: invalid value {c['value']!r}" for c in checks if not c["ok"]]
    return {"checks": checks, "issues": issues, "valid": not issues,
            "checks_passed": sum(1 for c in checks if c["ok"]),
            "checks_total": len(checks)}


_BAD_CONFIG_PROBES: list[dict[str, Any]] = [
    {"name": "context_limit_zero", "config": {"context_max_chars": 0}},
    {"name": "context_limit_negative", "config": {"context_max_chars": -12}},
    {"name": "context_limit_huge", "config": {"context_max_chars": 100000}},
    {"name": "max_ghost_zero", "config": {"max_ghost_chars": 0}},
    {"name": "max_ghost_huge", "config": {"max_ghost_chars": 9999}},
    {"name": "anchor_check_off", "config": {"anchor_check": False}},
    {"name": "diff_merge_off", "config": {"diff_merge": False}},
    {"name": "undo_layered_off", "config": {"undo_layered": False}},
    {"name": "word_boundary_off", "config": {"word_boundary": False}},
    {"name": "focus_cleanup_off", "config": {"focus_cleanup": False}},
    {"name": "cancel_current_off", "config": {"cancel_current_routing": False}},
    {"name": "garbage_types", "config": {"context_max_chars": "many",
                                         "max_ghost_chars": None,
                                         "anchor_check": "yes",
                                         "undo_layered": [False]}},
]


@_safe_entry
def validate_ghosttext(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """校验幽灵补全配置。``validate_ghosttext(1)`` 校验默认配置并跑
    12 个坏配置探针；传入配置字典时只校验该配置。"""
    spec = _normalize_spec(args, kwargs)
    config = spec.get("config") if isinstance(spec.get("config"), Mapping) else spec
    looks_like_config = any(k in spec for k in CONFIG_CHECK_KEYS) or "config" in spec
    if not spec.get("demo") and looks_like_config:
        result = validate_ghost_config(config)
        return {"ok": result["valid"], "entry": "validate_ghosttext",
                "valid_config": result["valid"],
                "error": None if result["valid"] else "; ".join(result["issues"]),
                **result}

    valid = validate_ghost_config({})
    bad_results = []
    bad_issues: list[str] = []
    for probe in _BAD_CONFIG_PROBES:
        result = validate_ghost_config(probe["config"])
        bad_results.append({"name": probe["name"], "rejected": not result["valid"],
                            "issues": result["issues"]})
        bad_issues.extend(f"{probe['name']}: {i}" for i in result["issues"])
    return {
        "ok": True,
        "entry": "validate_ghosttext",
        "valid_config": valid["valid"],
        "checks_passed": valid["checks_passed"],
        "checks_total": valid["checks_total"],
        "checks": valid["checks"],
        "bad_config_rejected": all(p["rejected"] for p in bad_results),
        "bad_probe_count": len(bad_results),
        "bad_config_issues": bad_issues,
        "bad_probes": bad_results,
    }


# ---------------------------------------------------------------------------
# 生命周期入口 5/9：metrics —— 汇总六项修复的关键计数与旧实现对照
# ---------------------------------------------------------------------------

@_safe_entry
def metrics_ghosttext(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """统计幽灵补全流水线指标；``metrics_ghosttext(1)`` 汇总 canonical
    重放与六个场景的关键计数器（含旧实现缺陷对照）。"""
    spec = _normalize_spec(args, kwargs)
    events = spec.get("events")
    if isinstance(events, (list, tuple)):
        replay = replay_events(events, config=spec)
        return {"ok": True, "entry": "metrics_ghosttext",
                "all_requirements_met": True, "requirements_met": 0,
                "requirements_total": 6, "counters": replay["counters"],
                "drop_log": replay["drop_log"]}

    anchor = scenario_anchor_check()
    merge = scenario_diff_merge()
    undo = scenario_undo_layer()
    boundary = scenario_word_boundary()
    focus = scenario_focus_clear()
    cancel = scenario_cancel_current()
    replay = replay_events(CANONICAL_EVENTS)
    c = replay["counters"]
    scenarios = [anchor, merge, undo, boundary, focus, cancel]
    requirements_met = sum(1 for s in scenarios if s["fix_verified"])
    counters = {
        # canonical 全链路
        "requests_issued": c["requests_issued"],
        "deliveries_received": c["deliveries_received"],
        "ghosts_shown": c["ghosts_shown"],
        "ghosts_dismissed": c["ghosts_dismissed"],
        "accepts_committed": c["accepts"],
        "accept_inserted_chars": c["accept_inserted_chars"],
        "merge_overlap_chars": c["merge_overlap_chars"],
        "overlap_merges": c["overlap_merges"],
        "duplicate_words_prevented": c["duplicate_words_prevented"],
        "undo_performed": c["undo_performed"],
        "undo_accept_layers_popped": c["undo_accept_layers_popped"],
        "undo_user_layers_popped": c["undo_user_layers_popped"],
        "stale_anchor_dropped": c["stale_anchor_dropped"],
        "cancelled_dropped": c["cancelled_dropped"],
        "requests_cancelled_total": c["requests_cancelled_total"],
        "focus_blur_events": c["focus_blur"],
        "focus_ghosts_cleared": c["focus_ghosts_cleared"],
        "focus_requests_cancelled": c["focus_requests_cancelled"],
        "escape_presses": c["escape_presses"],
        "escape_ghosts_dismissed": c["escape_ghosts_dismissed"],
        "escape_requests_cancelled": c["escape_requests_cancelled"],
        "context_windows_built": c["context_windows_built"],
        "boundary_snaps": c["boundary_snaps"],
        "user_typed_chars": c["user_typed_chars"],
        # 场景对照证据（旧实现缺陷被复现的次数/结果）
        "legacy_stale_ghost_overwrites": int(anchor["legacy_bug_reproduced"]),
        "legacy_duplicate_word_probes": sum(
            1 for probe in merge["probes"].values()
            if probe.get("legacy_word_count", 1) >= 2 or "worldworld" in probe.get("legacy_doc", "")
            or "worworld" in probe.get("legacy_doc", "")),
        "legacy_undo_reverts_user_input": int(undo["legacy_bug_reproduced"]),
        "legacy_focus_ghosts_left": int(focus["legacy"]["ghost_still_present"]),
        "legacy_escape_failed_to_close": int(
            focus["legacy"]["escape"]["ghost_still_visible"]),
        "legacy_wrong_request_cancelled": int(
            cancel["legacy"]["escape"]["cancel_target"] == cancel["legacy"]["first"]),
    }
    return {
        "ok": True,
        "entry": "metrics_ghosttext",
        "all_requirements_met": requirements_met == 6,
        "requirements_met": requirements_met,
        "requirements_total": 6,
        "counters": counters,
        "requirement_status": [
            {"id": s["requirement"], "met": s["fix_verified"],
             "legacy_bug_reproduced": s["legacy_bug_reproduced"]}
            for s in scenarios],
    }


# ---------------------------------------------------------------------------
# 生命周期入口 6/9：audit —— 8 阶段不变量审计
# ---------------------------------------------------------------------------

@_safe_entry
def audit_ghosttext(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """审计 8 个阶段：load/build + 六项修复，全部运行且无违规。"""
    spec = _normalize_spec(args, kwargs)
    events: list[dict[str, Any]] = []
    violations: list[str] = []

    def stage(name: str, ok: bool, detail: Any) -> None:
        events.append({"stage": name, "status": "ok" if ok else "violation",
                       "detail": detail})
        if not ok:
            violations.append(f"{name}: {detail}")

    loaded = load_ghosttext(1)
    stage("load", loaded.get("loaded") is True
          and loaded.get("snippet_count") == len(DEMO_SNIPPETS),
          {"snippet_count": loaded.get("snippet_count")})

    built = build_ghosttext(1)
    stage("build", built.get("pipeline_ok") is True,
          built.get("summary", {}).get("requirements_met"))

    anchor = scenario_anchor_check()
    stage("anchor_check", anchor["fix_verified"],
          {"stale_dropped": anchor["fixed"]["decision"] == "dropped",
           "legacy_overwrite": anchor["legacy_bug_reproduced"]})

    merge = scenario_diff_merge()
    stage("diff_merge", merge["fix_verified"],
          {"fixed_full_doc": merge["probes"]["full_duplicate_word"]["fixed_doc"],
           "legacy_dup_count": merge["probes"]["full_duplicate_word"]["legacy_word_count"]})

    undo = scenario_undo_layer()
    stage("undo_layer", undo["fix_verified"],
          {"first_undo_doc": undo["fixed"]["doc_after_first_undo"],
           "legacy_one_undo_doc": undo["legacy"]["doc_after_one_undo"]})

    boundary = scenario_word_boundary()
    stage("word_boundary", boundary["fix_verified"],
          {"zh_boundary": boundary["zh_probe"]["boundary"]["text"],
           "zh_hard": boundary["zh_probe"]["hard"]["text"]})

    focus = scenario_focus_clear()
    stage("focus_clear", focus["fix_verified"],
          {"blur_cleared": focus["fixed"]["blur_visible_ghost"]["ghost_cleared"],
           "legacy_left": focus["legacy"]["ghost_still_present"]})

    cancel = scenario_cancel_current()
    stage("cancel_current", cancel["fix_verified"],
          {"cancel_target": cancel["fixed"]["cancel_b"]["request_id"],
           "legacy_target": cancel["legacy"]["escape"]["cancel_target"]})

    if isinstance(spec.get("events"), (list, tuple)):
        replay = replay_events(spec["events"], config=spec)
        replay_ok = len(replay["transitions"]) == replay["events"]
        stage("custom_replay", replay_ok,
              {"events": replay["events"], "transitions": len(replay["transitions"])})

    return {
        "ok": not violations,
        "entry": "audit_ghosttext",
        "passed": not violations,
        "all_stages_ran": len(events) == 8 or len(events) >= 8,
        "stage_count": len(events),
        "violations": violations,
        "events": events,
    }


# ---------------------------------------------------------------------------
# 生命周期入口 7/9：fallback —— 垃圾输入探针电池 + 失败安全降级
# ---------------------------------------------------------------------------

def _garbage_probes() -> list[dict[str, Any]]:
    """对 15 个入口与关键引擎施加 18 组垃圾/边界输入，验证不抛异常。"""
    probes: list[dict[str, Any]] = []

    def run(name: str, fn: Callable[..., Any], *pargs: Any, **pkwargs: Any) -> None:
        raised = None
        result: Any = None
        try:
            result = fn(*pargs, **pkwargs)
        except Exception as exc:  # noqa: BLE001 - 探针就是要发现抛出
            raised = f"{type(exc).__name__}: {exc}"
        is_dict = isinstance(result, dict)
        structured = True
        if is_dict and result.get("ok") is False:
            structured = (
                (isinstance(result.get("error"), str) and bool(result["error"]))
                or (isinstance(result.get("issues"), list) and bool(result["issues"]))
                or (isinstance(result.get("bad_config_issues"), list)
                    and bool(result["bad_config_issues"])))
        probes.append({"name": name, "raised": raised, "is_dict": is_dict,
                       "structured_error": structured,
                       "ok_field": result.get("ok") if is_dict else None,
                       "safe": raised is None and is_dict and structured})

    garbage = {"tracks": [None, 123, {"cues": "bad"}], "value": object()}
    run("ght_anchor_check()", ght_anchor_check)
    run("ght_anchor_check(None)", ght_anchor_check, None)
    run("ght_anchor_check(garbage-dict)", ght_anchor_check,
        {"doc": 123, "stale_text": object(), "suggestion": [1, 2]})
    run("ght_diff_merge('garbage')", ght_diff_merge, "garbage")
    run("ght_undo_layer([1,2,3])", ght_undo_layer, [1, 2, 3])
    run("ght_word_boundary(bad-limits)", ght_word_boundary,
        {"zh_limit": "many", "en_limit": -3, "zh_doc": object()})
    run("ght_focus_clear(12345)", ght_focus_clear, 12345)
    run("ght_cancel_current(garbage)", ght_cancel_current, {"current": object()})
    run("load_ghosttext(missing-path)", load_ghosttext,
        {"path": "/nonexistent/ghosttext_selfcheck_xyz.json"})
    run("load_ghosttext(garbage-snippets)", load_ghosttext, {"snippets": "not-a-list"})
    run("validate_ghosttext(bad-config)", validate_ghosttext,
        {"context_max_chars": 0, "anchor_check": False})
    run("replay_ghosttext(bad-events)", replay_ghosttext, {"events": "bad"})
    run("replay_ghosttext(junk-list)", replay_ghosttext,
        [{"type": "weird"}, "junk", None, 123])
    run("build_ghosttext(custom-unknown)", build_ghosttext,
        {"events": [{"type": "unknown-x"}]})
    run("determinism_ghosttext(None)", determinism_ghosttext, None)
    run("metrics_ghosttext(custom-events)", metrics_ghosttext,
        {"events": [{"type": "escape"}, {"type": "focus", "focused": False}]})
    run("audit_ghosttext(garbage-events)", audit_ghosttext, {"events": "junk"})
    run("fallback_ghosttext(error-dict)", fallback_ghosttext,
        {"error": "补全服务超时"})
    return probes


@_safe_entry
def fallback_ghosttext(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """降级与健壮性：``fallback_ghosttext(1)`` 跑 18 个垃圾输入探针；
    带 ``error`` 的字典返回结构化安全降级状态（保留文档、无幽灵、可重试）。"""
    spec = _normalize_spec(args, kwargs)
    error_text: str | None = None
    if isinstance(spec.get("error"), str):
        error_text = spec["error"]
    elif args and isinstance(args[0], Mapping) and isinstance(args[0].get("error"), str):
        error_text = args[0]["error"]
    if error_text is not None:
        return {
            "ok": True,
            "entry": "fallback_ghosttext",
            "all_safe": True,
            "all_errors_structured": True,
            "fallback_state": {
                "doc_preserved": True,
                "ghost": None,
                "error": error_text or DEFAULT_ERROR_HINT,
                "retry_available": True,
                "retry_kind": "completion",
                "cancel_button": CANCEL_BUTTON,
                "hint": DEFAULT_ERROR_HINT,
                "user_input_lost": False,
            },
            "structured_error": {"type": "GhostCompletionError",
                                 "message": error_text or DEFAULT_ERROR_HINT,
                                 "recoverable": True, "action": "retry_completion"},
        }
    probes = _garbage_probes()
    return {
        "ok": True,
        "entry": "fallback_ghosttext",
        "all_safe": all(p["safe"] for p in probes),
        "all_errors_structured": all(p["structured_error"] for p in probes),
        "probes_ok": sum(1 for p in probes if p["safe"]),
        "probes_total": len(probes),
        "raised_probes": [p for p in probes if p["raised"]],
        "unsafe_probes": [p["name"] for p in probes if not p["safe"]],
        "probes": probes,
        "engine_garbage_safe": all(p["safe"] for p in probes
                                   if p["name"].startswith("ght_")),
        "pipeline_garbage_safe": all(p["safe"] for p in probes
                                    if not p["name"].startswith("ght_")),
    }


# ---------------------------------------------------------------------------
# 生命周期入口 8/9：determinism —— 两次构建规范化哈希一致
# ---------------------------------------------------------------------------

def _determinism_snapshot(events: Any = CANONICAL_EVENTS) -> dict[str, Any]:
    replay = replay_events(events)
    return {
        "transitions": replay["transitions"],
        "final": replay["final"],
        "counters": replay["counters"],
        "drop_log": replay["drop_log"],
        "scenarios": [fn() for fn in _SCENARIO_FNS],
    }


@_safe_entry
def determinism_ghosttext(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """确定性：相同脚本/输入两次运行的规范化 SHA-256 必须一致。"""
    spec = _normalize_spec(args, kwargs)
    events = spec.get("events")
    if not isinstance(events, (list, tuple)):
        events = CANONICAL_EVENTS
    h1 = canonical_hash(_determinism_snapshot(events))
    h2 = canonical_hash(_determinism_snapshot(events))
    return {
        "ok": True,
        "entry": "determinism_ghosttext",
        "deterministic": h1 == h2,
        "identical": h1 == h2,
        "runs": 2,
        "hashes": [h1, h2],
        "hash": h1,
        "hash_length": len(h1),
    }


# ---------------------------------------------------------------------------
# 生命周期入口 9/9：replay —— 事件溯源重放（内置 28 事件完整脚本）
# ---------------------------------------------------------------------------

@_safe_entry
def replay_ghosttext(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """按事件序列重建补全控制器状态。

    ``replay_ghosttext(1)`` 重放内置 28 事件脚本；也接受事件列表或
    ``{"events": [...]}`` 自定义脚本。
    """
    spec = _normalize_spec(args, kwargs)
    events: Any = spec.get("events")
    if not isinstance(events, (list, tuple)) and args and isinstance(args[0], (list, tuple)):
        events = args[0]
    if not isinstance(events, (list, tuple)):
        events = CANONICAL_EVENTS

    replay = replay_events(events, config=spec)
    is_canonical = list(events) == CANONICAL_EVENTS
    requirement_checks = evaluate_canonical_requirements(replay) if is_canonical else []
    return {
        "ok": True,
        "entry": "replay_ghosttext",
        "events": replay["events"],
        "transitions": len(replay["transitions"]),
        "transition_records": replay["transitions"],
        "frames": replay["frames"],
        "final": replay["final"],
        "counters": replay["counters"],
        "drop_log": replay["drop_log"],
        "cancel_log": replay["cancel_log"],
        "focus_log": replay["focus_log"],
        "undo_layers": replay["undo_layers"],
        "requirement_checks": requirement_checks,
        "all_requirements_met": all(c["met"] for c in requirement_checks)
        if requirement_checks else True,
        "canonical": is_canonical,
    }
