from openbot.store import Store


def make_store(tmp_path):
    return Store(tmp_path / "t.db")


def test_transcript_round_trips_content_blocks(tmp_path):
    s = make_store(tmp_path)
    bot = s.create_bot("B", "sys")
    ses = s.create_session(bot["id"], "t")
    s.append_message(ses["id"], "user", "hi")
    blocks = [{"type": "thinking", "thinking": "", "signature": "sig"}, {"type": "text", "text": "hello"}]
    s.append_message(ses["id"], "assistant", blocks)
    assert s.api_messages(ses["id"]) == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": blocks},
    ]


def test_staged_results_flush_in_tool_use_order(tmp_path):
    s = make_store(tmp_path)
    bot = s.create_bot("B", "sys")
    ses = s.create_session(bot["id"], "t")
    s.stage_result(ses["id"], "tu_b", 1, "second")
    s.stage_result(ses["id"], "tu_a", 0, "first", is_error=True)
    staged = s.pop_staged(ses["id"])
    assert [x["tool_use_id"] for x in staged] == ["tu_a", "tu_b"]
    assert staged[0]["is_error"] == 1
    assert s.pop_staged(ses["id"]) == []


def test_pending_lifecycle(tmp_path):
    s = make_store(tmp_path)
    bot = s.create_bot("B", "sys")
    ses = s.create_session(bot["id"], "t")
    item = s.create_pending(ses["id"], "tu_1", 0, "approval", "bash", {"command": "rm x"}, "not allowlisted")
    assert s.list_pending(ses["id"])[0]["tool_input"] == {"command": "rm x"}
    s.resolve_pending(item["id"], "approved")
    assert s.list_pending(ses["id"]) == []
    assert s.get_pending(item["id"])["status"] == "approved"


def test_due_routines(tmp_path):
    s = make_store(tmp_path)
    bot = s.create_bot("B", "sys")
    r = s.create_routine(bot["id"], "daily", "0 9 * * *", "do it", next_run="2000-01-01T09:00:00")
    assert [x["id"] for x in s.due_routines("2026-01-01T00:00:00")] == [r["id"]]
    s.mark_routine_run(r["id"], "2026-01-01T09:00:00", "2099-01-01T09:00:00")
    assert s.due_routines("2026-01-01T10:00:00") == []
    s.set_routine_enabled(r["id"], False)
    assert s.due_routines("2100-01-01T00:00:00") == []
