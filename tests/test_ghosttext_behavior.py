"""行内补全幽灵文本的仓库内行为测试。

在 15 个契约用例（tests/test_ghosttext.py，仅断言 fn(1) 非 None）之外，
补充真实断言：既验证每个 ``fn(1)`` 确定性演示返回 ``ok=True`` 的证据
字典，也直接驱动核心引擎，对应题目给出的六条修复要求：

补全按请求锚点校验 / 接受按差异合并 / 撤销按分层记录 /
上下文按词边界截断 / 失效按焦点事件清理 / 取消按当前请求。

运行：python -m pytest -q
"""

import json

import pytest

import ai.ghosttext as mod


ENTRIES = [
    "ght_anchor_check", "ght_diff_merge", "ght_undo_layer",
    "ght_word_boundary", "ght_focus_clear", "ght_cancel_current",
    "load_ghosttext", "build_ghosttext", "render_ghosttext",
    "validate_ghosttext", "metrics_ghosttext", "audit_ghosttext",
    "fallback_ghosttext", "determinism_ghosttext", "replay_ghosttext",
]


# ---------------------------------------------------------------- 契约健壮性

@pytest.mark.parametrize("name", ENTRIES)
def test_all_entries_demo_return_ok_dict(name):
    result = getattr(mod, name)(1)
    assert isinstance(result, dict)
    assert result.get("ok") is True


@pytest.mark.parametrize("name", ENTRIES)
def test_all_entries_tolerate_empty_none_and_garbage(name):
    fn = getattr(mod, name)
    assert isinstance(fn(), dict)
    assert isinstance(fn(None), dict)
    assert isinstance(fn({"tracks": [None, 123, {"cues": "bad"}],
                          "value": object()}), dict)


def test_original_contract_smoke_values_are_not_none():
    for name in ENTRIES:
        assert getattr(mod, name)(1) is not None


# ---------------------------------------------------------------- 1. 锚点校验

def test_anchor_scenario_reproduces_race_and_fixes_it():
    r = mod.ght_anchor_check(1)
    assert r["ok"] is True and r["fix_verified"] is True
    assert r["legacy_bug_reproduced"] is True
    fx = r["fixed"]
    assert fx["decision"] == "dropped"
    assert fx["drop_reason"] == "stale-anchor"
    assert fx["anchor_check"]["valid"] is False
    assert {"cursor_matches", "revision_matches"} <= set(
        fx["anchor_check"]["reasons"])
    assert fx["doc_after"] == 'msg = "hello wor'
    assert fx["ghost_present"] is False
    # 旧实现把幽灵挂在过期偏移，覆盖用户刚打的 wor，并在接受时拼错顺序
    assert r["legacy"]["overlay"]["overlaps"] is True
    assert r["legacy"]["overlay"]["overwritten_text"] == "wor"
    assert r["legacy"]["stale_splice_doc"] == 'msg = "hello world"wor'
    # 无竞态对照：锚点未变时响应正常展示
    assert r["control"]["decision"] == "shown"
    assert r["control"]["ghost_text"] == 'world"'


def test_engine_drops_late_response_when_anchor_drifted():
    eng = mod.GhostCompletionEngine({"doc": 'msg = "hello '})
    req = eng.request_completion()
    assert req["anchor"]["cursor"] == len('msg = "hello ')
    eng.type_text("wor")
    out = eng.deliver(req["id"], 'world"')
    assert out["decision"] == "dropped"
    assert out["reason"] == "stale-anchor"
    assert eng.doc == 'msg = "hello wor'
    assert eng.cursor == len('msg = "hello wor')
    assert eng.ghost is None
    assert eng.counters["stale_anchor_dropped"] == 1
    # 锚点保持不变时响应可以展示
    ok = mod.GhostCompletionEngine({"doc": "x = "})
    r2 = ok.request_completion()
    d2 = ok.deliver(r2["id"], "y")
    assert d2["decision"] == "shown"
    assert ok.ghost["text"] == "y"


def test_anchor_validation_detects_each_drift():
    eng = mod.GhostCompletionEngine({"doc": "abc"})
    anchor = eng.make_anchor("req-x")
    assert eng.validate_anchor(anchor)["valid"] is True
    eng.type_text("d")  # 光标移动 + 版本前进
    check = eng.validate_anchor(anchor)
    assert check["valid"] is False
    assert "cursor_matches" in check["reasons"]
    assert "revision_matches" in check["reasons"]
    assert "doc_snapshot_matches" in check["reasons"]


# ---------------------------------------------------------------- 2. 差异合并

def test_merge_suggestion_overlap_strategies():
    full = mod.merge_suggestion("world", "world")
    assert full["strategy"] == "full-overlap"
    assert full["insert_text"] == ""
    assert full["duplicate_avoided"] is True

    prefix = mod.merge_suggestion("wor", 'world")')
    assert prefix["strategy"] == "prefix-overlap"
    assert prefix["overlap_chars"] == 3
    assert prefix["insert_text"] == 'ld")'
    assert prefix["merged_region"] == 'world")'

    empty = mod.merge_suggestion("", "world")
    assert empty["strategy"] == "no-overlap"
    assert empty["insert_text"] == "world"

    extended = mod.merge_suggestion("world!", "world")
    assert extended["strategy"] == "typed-extends-suggestion"
    assert extended["insert_text"] == ""

    diverge = mod.merge_suggestion("word", "world foo")
    assert diverge["strategy"] == "word-boundary-diverge"
    assert diverge["insert_text"] == " foo"
    assert diverge["merged_region"] == "word foo"


def test_diff_merge_scenario_duplicate_word_vs_single():
    r = mod.ght_diff_merge(1)
    assert r["fix_verified"] is True and r["legacy_bug_reproduced"] is True
    full = r["probes"]["full_duplicate_word"]
    assert full["fixed_doc"] == 'print("hello world'
    assert full["fixed_word_count"] == 1
    assert full["fixed_inserted"] == ""
    assert full["legacy_doc"] == 'print("hello worldworld'
    assert full["legacy_word_count"] == 2
    partial = r["probes"]["partial_prefix"]
    assert partial["fixed_doc"] == 'print("hello world")'
    assert partial["fixed_inserted"] == 'ld")'
    assert partial["fixed_strategy"] == "prefix-overlap"
    assert partial["legacy_doc"] == 'print("hello worworld")'


def test_engine_accept_merges_overlap_and_never_duplicates():
    eng = mod.GhostCompletionEngine({"doc": 'print("hello '})
    req = eng.request_completion()
    eng.deliver(req["id"], 'world")')
    eng.type_text("wor")
    acc = eng.accept_ghost()
    assert acc["accepted"] is True
    assert acc["merge"]["strategy"] == "prefix-overlap"
    assert acc["inserted_text"] == 'ld")'
    assert acc["doc"] == 'print("hello world")'
    assert acc["doc"].count("world") == 1
    assert eng.ghost is None
    # 用户已完整打出建议单词时接受为空插入
    eng2 = mod.GhostCompletionEngine({"doc": 'print("hello '})
    r2 = eng2.request_completion()
    eng2.deliver(r2["id"], "world")
    eng2.type_text("world")
    a2 = eng2.accept_ghost()
    assert a2["inserted_text"] == ""
    assert a2["doc"] == 'print("hello world'
    assert a2["doc"].count("world") == 1


# ---------------------------------------------------------------- 3. 分层撤销

def test_undo_layer_scenario_layered_vs_single_record():
    r = mod.ght_undo_layer(1)
    assert r["fix_verified"] is True and r["legacy_bug_reproduced"] is True
    fx = r["fixed"]
    assert fx["layers_after_accept"] == ["user-typing", "ghost-accept"]
    assert fx["accept_layer_id"] is not None
    assert fx["doc_after_first_undo"] == "x = hel"
    assert fx["first_undo_kind"] == "ghost-accept"
    assert fx["doc_after_second_undo"] == "x = "
    assert fx["second_undo_kind"] == "user-typing"
    assert fx["doc_after_redo"] == "x = hel"
    # 旧实现一次撤销把键入 hel 与接受 lo 一起撤掉
    assert r["legacy"]["accepted_doc"] == "x = hello"
    assert r["legacy"]["doc_after_one_undo"] == "x = "
    assert r["legacy"]["reverted_op_count"] == 4  # h/e/l + ghost lo


def test_engine_undo_pops_layers_individually():
    eng = mod.GhostCompletionEngine({"doc": "x = "})
    for ch in "hel":
        eng.type_text(ch)
    assert len(eng.undo_stack.stack) == 1
    assert len(eng.undo_stack.stack[-1].ops) == 3  # 三键归并一层
    req = eng.request_completion()
    eng.deliver(req["id"], "lo")
    acc = eng.accept_ghost()
    assert acc["layer_id"] == "layer-002"
    assert eng.doc == "x = hello"
    u1 = eng.undo()
    assert u1["kind"] == "ghost-accept"
    assert u1["doc"] == "x = hel"          # 用户输入保留
    u2 = eng.undo()
    assert u2["kind"] == "user-typing"
    assert u2["doc"] == "x = "             # 再撤才回退键入
    assert eng.undo()["undone"] is False


def test_set_doc_resets_undo_layers_between_scenes():
    eng = mod.GhostCompletionEngine({"doc": "a"})
    eng.type_text("x")
    assert len(eng.undo_stack.stack) == 1
    eng.set_doc("b")
    assert len(eng.undo_stack.stack) == 0
    eng.type_text("y")
    assert eng.undo_stack.stack[-1].doc_before == "b"


# ---------------------------------------------------------------- 4. 词边界截断

def test_hard_truncation_splits_cjk_word():
    hard = mod.truncate_context_hard("# 正在加载用户列表", 5)
    assert hard["text"] == "载用户列表"
    assert [t["token"] for t in hard["split_tokens"]] == ["正在加载"]
    assert hard["partial_fragments"] == ["载"]


def test_boundary_truncation_keeps_cjk_words_whole():
    bound = mod.truncate_context_boundary("# 正在加载用户列表", 5)
    assert bound["text"] == "用户列表"
    assert bound["snapped"] is True
    assert bound["tokens"] == ["用户列表"]
    assert bound["within_budget"] is True
    assert bound["char_length"] <= 5
    assert "�" not in bound["text"]
    # 窗口始终是原前缀的后缀，光标侧尾部完整
    assert "# 正在加载用户列表".endswith(bound["text"])


def test_boundary_truncation_english_identifier():
    en = ("def calculate_order_total(order):\n"
          "    total = 0\n"
          "    for item in order:\n"
          "        total += item.price\n"
          "    return total\n"
          "result = calculate_order_")
    hard = mod.truncate_context_hard(en, 28)
    assert hard["text"] == "al\nresult = calculate_order_"
    assert [t["token"] for t in hard["split_tokens"]] == ["total"]
    bound = mod.truncate_context_boundary(en, 28)
    assert bound["text"] == "\nresult = calculate_order_"
    assert bound["snapped"] is True
    assert bound["text"].endswith("calculate_order_")
    assert bound["within_budget"] is True


def test_byte_slice_can_split_cjk_but_boundary_is_codepoint_safe():
    byte_probe = mod.truncate_context_bytes("用户列表", 5)
    assert byte_probe["split_cjk_byte"] is True
    assert byte_probe["replacement_chars"] >= 1
    bound = mod.truncate_context_boundary("用户列表", 2)
    assert bound["text"] == "用户列表"  # 预算不足也不切字，向前保留整词


def test_word_boundary_scenario_and_engine_request_context():
    r = mod.ght_word_boundary(1)
    assert r["fix_verified"] is True and r["legacy_bug_reproduced"] is True
    assert r["zh_probe"]["hard"]["text"] == "载用户列表"
    assert r["zh_probe"]["boundary"]["text"] == "用户列表"
    assert r["en_probe"]["boundary_text"] == "\nresult = calculate_order_"
    eng = mod.GhostCompletionEngine({"context_max_chars": 5})
    eng.set_doc("# 正在加载用户列表")
    req = eng.request_completion()
    assert req["context"]["text"] == "用户列表"
    assert req["context"]["hard_text"] == "载用户列表"


# ---------------------------------------------------------------- 5. 焦点清理

def test_focus_scenario_clears_ghost_and_esc_fails_in_legacy():
    r = mod.ght_focus_clear(1)
    assert r["fix_verified"] is True and r["legacy_bug_reproduced"] is True
    fx = r["fixed"]
    assert fx["blur_visible_ghost"]["ghost_cleared"] is True
    assert fx["focus_return"]["ghost_present_on_return"] is False
    assert fx["blur_inflight"]["cancelled_requests"] == ["req-002"]
    assert fx["late_delivery"]["reason"] == "request-cancelled"
    assert fx["escape_visible"]["ghost_dismissed"] is True
    assert fx["final_ghost_present"] is False
    lg = r["legacy"]
    assert lg["blur"]["ghost_cleared"] is False
    assert lg["ghost_still_present"] is True
    assert lg["escape"]["ghost_dismissed"] is False
    assert lg["escape"]["ghost_still_visible"] is True


def test_engine_focus_events_cleanup_and_no_resurrection():
    eng = mod.GhostCompletionEngine({"doc": "name = "})
    req1 = eng.request_completion()
    eng.deliver(req1["id"], 'alice"')
    assert eng.ghost is not None
    blur = eng.handle_focus(False)
    assert blur["ghost_cleared"] is True
    assert eng.ghost is None
    eng.handle_focus(True)
    assert eng.ghost is None
    # 失焦时在途请求被取消，迟到响应丢弃
    req2 = eng.request_completion()
    eng.handle_focus(False)
    assert eng.requests[req2["id"]]["status"] == "cancelled"
    out = eng.deliver(req2["id"], "bob")
    assert out["decision"] == "dropped"
    # Esc 关闭当前可见幽灵
    req3 = eng.request_completion()
    eng.deliver(req3["id"], "carol")
    esc = eng.press_escape()
    assert esc["ghost_dismissed"] is True
    assert eng.ghost is None
    assert eng.press_escape()["ghost_present"] is False


# ---------------------------------------------------------------- 6. 取消当前请求

def test_cancel_scenario_routes_to_current_only():
    r = mod.ght_cancel_current(1)
    assert r["fix_verified"] is True and r["legacy_bug_reproduced"] is True
    fx = r["fixed"]
    assert fx["req_a"] == "req-001" and fx["req_b"] == "req-002"
    assert fx["cancel_b"]["request_id"] == "req-002"
    assert fx["status_a_after_cancel_b"] == "in-flight"
    assert fx["deliver_b"]["reason"] == "request-cancelled"
    assert fx["deliver_a_decision"] == "shown"
    assert fx["stale_route"]["stale_signal_ignored"] is True
    assert fx["stale_route"]["routed_to"] == "req-002"
    assert fx["esc_c"]["cancelled_request_id"] == "req-003"
    assert fx["deliver_c"]["reason"] == "request-cancelled"
    lg = r["legacy"]
    assert lg["escape"]["cancel_target"] == "req-001"
    assert lg["escape"]["target_cancelled"] is True
    assert lg["second_delivery"]["decision"] == "shown-legacy"


def test_engine_cancel_current_and_stale_signal():
    eng = mod.GhostCompletionEngine({"doc": "a = "})
    a = eng.request_completion()
    b = eng.request_completion()
    assert eng.current_request_id == b["id"]
    routed = eng.route_cancel_signal(request_id=a["id"], source="old-closure")
    assert routed["stale_signal_ignored"] is True
    assert routed["routed_to"] == b["id"]
    assert eng.requests[b["id"]]["status"] == "cancelled"
    assert eng.requests[a["id"]]["status"] == "in-flight"
    assert eng.deliver(b["id"], "x")["decision"] == "dropped"
    assert eng.deliver(a["id"], "y")["decision"] == "shown"
    # 未知/已结算请求取消是结构化失败而非异常
    assert eng.cancel_request("nope")["cancelled"] is False
    assert eng.cancel_current()["cancelled"] is False


# ---------------------------------------------------------------- 生命周期入口

def test_load_demo_and_json_file(tmp_path):
    r = mod.load_ghosttext(1)
    assert r["ok"] is True and r["loaded"] is True
    assert r["source"] == "builtin-demo"
    assert r["snippet_count"] == 6
    assert all(s["id"] for s in r["snippets"])
    assert r["config"]["anchor_check"] is True
    assert r["config"]["word_boundary"] is True

    feed = tmp_path / "ghost.json"
    feed.write_text(json.dumps({
        "config": {"context_max_chars": 24},
        "snippets": ["直接字符串片段", {"id": "z1", "doc": "x = "}],
    }, ensure_ascii=False), encoding="utf-8")
    fl = mod.load_ghosttext({"path": str(feed)})
    assert fl["ok"] and fl["snippet_count"] == 2
    assert fl["config"]["context_max_chars"] == 24
    assert [s["id"] for s in fl["snippets"]] == ["snippet-001", "z1"]

    missing = mod.load_ghosttext({"path": "/nonexistent/ghosttext_xyz.json"})
    assert missing["ok"] is False and isinstance(missing["error"], str)


def test_build_runs_all_six_and_canonical():
    r = mod.build_ghosttext(1)
    assert r["ok"] is True and r["pipeline_ok"] is True
    assert r["all_requirements_met"] is True
    assert r["summary"]["requirements_met"] == 6
    assert r["summary"]["requirements_total"] == 6
    assert r["summary"]["canonical_events"] == 28
    assert r["summary"]["canonical_requirements_met"] == 6
    assert all(q["met"] for q in r["canonical_checks"])


def test_render_produces_28_frames_with_ghost_timeline():
    r = mod.render_ghosttext(1)
    assert r["ok"] is True
    assert r["frame_count"] == 28
    assert len(r["frames"]) == 28
    # 幽灵出现在第 7（中文建议展示）、11（合并建议展示）、12（用户键入中）、
    # 22（焦点场景建议展示）帧；第 8 帧 Esc、第 13 帧接受、第 23 帧失焦清理。
    assert r["ghost_frame_count"] == 4
    assert [f["index"] for f in r["ghost_frames"]] == [7, 11, 12, 22]
    assert r["focus_blur_frames"] == 2
    assert r["final_view"]["doc"] == "city = "
    assert r["final_view"]["has_ghost"] is False


def test_validate_defaults_and_bad_battery():
    r = mod.validate_ghosttext(1)
    assert r["ok"] is True
    assert r["checks_passed"] == r["checks_total"] == 8
    assert r["bad_config_rejected"] is True
    assert r["bad_probe_count"] == 12
    assert len(r["bad_config_issues"]) >= 12
    # 自定义合法配置
    good = mod.validate_ghosttext({"context_max_chars": 24, "max_ghost_chars": 120})
    assert good["ok"] is True and good["valid_config"] is True
    # 自定义坏配置被拒并带结构化 issues
    bad = mod.validate_ghosttext({"context_max_chars": 0, "anchor_check": False})
    assert bad["ok"] is False and bad["valid_config"] is False
    assert len(bad["issues"]) >= 2


def test_metrics_counters_match_canonical_and_legacy_contrast():
    m = mod.metrics_ghosttext(1)
    assert m["ok"] is True and m["all_requirements_met"] is True
    assert m["requirements_met"] == 6
    c = m["counters"]
    assert c["requests_issued"] == 6
    assert c["deliveries_received"] == 6
    assert c["ghosts_shown"] == 3
    assert c["stale_anchor_dropped"] == 1
    assert c["cancelled_dropped"] == 2
    assert c["duplicate_words_prevented"] == 1
    assert c["merge_overlap_chars"] == 3
    assert c["accept_inserted_chars"] == 4
    assert c["undo_performed"] == 2
    assert c["undo_accept_layers_popped"] == 1
    assert c["undo_user_layers_popped"] == 1
    assert c["focus_ghosts_cleared"] == 1
    assert c["focus_requests_cancelled"] == 1
    assert c["escape_presses"] == 2
    assert c["escape_requests_cancelled"] == 1
    assert c["context_windows_built"] == 6
    assert c["boundary_snaps"] == 1
    assert c["legacy_stale_ghost_overwrites"] == 1
    assert c["legacy_duplicate_word_probes"] == 2
    assert c["legacy_undo_reverts_user_input"] == 1
    assert c["legacy_focus_ghosts_left"] == 1
    assert c["legacy_escape_failed_to_close"] == 1
    assert c["legacy_wrong_request_cancelled"] == 1


def test_audit_eight_stages_clean():
    a = mod.audit_ghosttext(1)
    assert a["ok"] is True and a["passed"] is True
    assert a["stage_count"] == 8
    assert a["violations"] == []
    assert [e["stage"] for e in a["events"]] == [
        "load", "build", "anchor_check", "diff_merge", "undo_layer",
        "word_boundary", "focus_clear", "cancel_current"]
    assert all(e["status"] == "ok" for e in a["events"])


def test_fallback_probe_battery_and_error_state():
    f = mod.fallback_ghosttext(1)
    assert f["ok"] is True
    assert f["all_safe"] is True
    assert f["all_errors_structured"] is True
    assert f["probes_ok"] == f["probes_total"] == 18
    assert f["raised_probes"] == [] and f["unsafe_probes"] == []
    e = mod.fallback_ghosttext({"error": "补全服务超时"})
    assert e["ok"] is True
    assert e["fallback_state"]["user_input_lost"] is False
    assert e["fallback_state"]["ghost"] is None
    assert e["fallback_state"]["retry_available"] is True


def test_determinism_hashes_stable():
    d = mod.determinism_ghosttext(1)
    assert d["ok"] is True and d["deterministic"] is True
    assert d["hashes"][0] == d["hashes"][1]
    assert len(d["hash"]) == 64
    assert mod.determinism_ghosttext(1)["hash"] == d["hash"]


def test_replay_canonical_script_and_custom_script():
    r = mod.replay_ghosttext(1)
    assert r["ok"] is True
    assert r["events"] == 28 and r["transitions"] == 28
    assert r["canonical"] is True
    assert r["all_requirements_met"] is True
    assert len(r["transition_records"]) == 28
    assert r["final"]["doc"] == "city = "
    assert r["counters"]["stale_anchor_dropped"] == 1
    assert r["counters"]["cancelled_dropped"] == 2

    custom = [
        {"type": "set_doc", "text": "abc"},
        {"type": "type", "text": "d"},
        {"type": "request"},
        {"type": "deliver", "seq": 1, "text": "ef"},
        {"type": "accept"},
    ]
    cr = mod.replay_ghosttext(custom)
    assert cr["events"] == 5 and cr["transitions"] == 5
    assert cr["canonical"] is False
    assert cr["final"]["doc"] == "abcdef"

    junk = mod.replay_ghosttext([{"type": "weird"}, "junk", None, 123])
    assert isinstance(junk, dict) and junk["events"] == 4


def test_module_public_surface_exports_engine():
    assert callable(mod.GhostCompletionEngine)
    assert callable(mod.LegacyGhostCompletion)
    assert callable(mod.replay_events)
    assert len(mod.CANONICAL_EVENTS) == 28
    assert len(mod.DEMO_SNIPPETS) == 6
