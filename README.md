# pairwise-inline-ghost-completion

## 领域

应用开发

## 主题

行内补全幽灵文本

## 说明

补全按请求锚点校验、接受按差异合并、撤销按分层记录。

`ai/ghosttext.py` 实现了一个纯标准库的行内补全控制器
`GhostCompletionEngine`（以及复现旧缺陷的 `LegacyGhostCompletion`
对照实现），把题目给出的六条修复落成真实可运行的机制：

1. `ght_anchor_check`：请求冻结锚点（文档快照/光标偏移/版本），
   响应到达时校验，锚点失配的旧响应丢弃，幽灵不插错位置、不覆盖
   用户刚输入的字符。
2. `ght_diff_merge`：接受时对“锚点后用户已输入文本”与建议做差异
   对齐（最长公共前缀 + 词边界回退），只插入缺失后缀，不重复单词。
3. `ght_undo_layer`：连续键入归并为 `user-typing` 层，接受补全单独
   记录 `ghost-accept` 原子层，撤销逐层回退。
4. `ght_word_boundary`：上下文按 Unicode 码点与词边界截断，拉丁
   标识符整词保留，中文按词表最长匹配，不切半个词、不产生半截字节。
5. `ght_focus_clear`：窗口/编辑器失焦即清除幽灵并取消在途请求，
   重新获得焦点后旧响应不复活，Esc 关闭当前幽灵。
6. `ght_cancel_current`：取消动作只路由 `current_request_id`，过期
   回调不误杀新请求，被取消请求的迟到响应按 `cancelled` 丢弃。

每个 `ght_*` 入口的 `fn(1)` 都运行内置确定性场景，返回包含
`fix_verified`、`legacy_bug_reproduced` 与逐项 `checks` 的证据字典；
`load/build/render/validate/metrics/audit/fallback/determinism/replay`
九个生命周期入口驱动同一条 28 事件 canonical 重放脚本。所有 15 个
公开入口均以 `*args, **kwargs` 容错，无参、`None` 与垃圾输入都返回
结构化字典而不抛出异常。

## 目录

- `ai/__init__.py`
- `ai/ghosttext.py`：15 个公开入口 + 可复用引擎与文本算法
- `tests/test_ghosttext.py`：15 个参数化契约用例（`fn(1)` 非 None）
- `tests/test_ghosttext_behavior.py`：59 个行为用例，逐条断言六项
  修复的真实引擎结果、canonical 计数与垃圾输入韧性
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

当前结果：契约 15 例 + 行为 59 例，共 74 例全部通过。

仓库外另有独立的纯标准库行为自检脚本（不依赖 pytest）：

```bash
python3 /home/zhangfeng/feedback/ghosttext_selfcheck/behavior_check.py
```

该脚本输出 77 项 PASS 断言，结尾打印 `ALL PASS` 并以退出码 0 结束。
