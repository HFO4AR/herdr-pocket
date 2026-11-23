"""Antigravity CLI (agy) first-class support: transcripts, conversation_summaries.db metadata,
presence lock history resolution, glance, sub-agents, input box, modes, activity, menus,
create/resume, exitAgent, tmux detection, custom skills and secret file refusals.
All fixtures are synthetic and run in temp directories; no live agents are touched."""
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch
from test_bridge import bridge

CONV_ID = "11111111-2222-3333-4444-555555555555"
CHILD_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
REQ_ID = "12345678-1234-4234-8234-123456789012"
RULE = "─" * 64


def agy_screen(draft="", footer="? for shortcuts   auto · Gemini 4 Neon · high", above=(), ansi=False):
    prompt = f"\x1b[0m\x1b[38;5;12m>\x1b[0m" + (f" {draft}" if draft else "") if ansi else (f"> {draft}" if draft else ">")
    rule = f"\x1b[0m\x1b[38;5;8m{RULE}\x1b[0m" if ansi else RULE
    return "\n".join(list(above) + [rule, prompt, rule, footer])


def make_summaries_db(agy_dir, rows):
    db = sqlite3.connect(agy_dir / "conversation_summaries.db")
    try:
        db.execute(
            "CREATE TABLE conversation_summaries ("
            "conversation_id TEXT PRIMARY KEY, title TEXT, workspace_uris TEXT, "
            "parent_conversation_id TEXT, agent_name TEXT, status TEXT)"
        )
        for r in rows:
            db.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)", r)
        db.commit()
    finally:
        db.close()


class AgyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.agy_dir = self.home / ".gemini/antigravity-cli"
        self.brain = self.agy_dir / "brain"
        self.brain.mkdir(parents=True)
        self.project = self.home / "work/demo"
        self.project.mkdir(parents=True)
        self.roots = [("codex", self.home / ".codex/sessions"),
                      ("claude", self.home / ".claude/projects"),
                      ("agy", self.brain)]
        for _, r in self.roots:
            r.mkdir(parents=True, exist_ok=True)
        for target, attr, val in (
            (bridge.Path, "home", self.home),
            (bridge, "transcript_roots", self.roots),
        ):
            p = patch.object(target, attr, return_value=val)
            p.start()
            self.addCleanup(p.stop)

    def write_conv(self, cid, rows):
        p = self.brain / cid / ".system_generated/logs/transcript.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
        # Also create transcript_full.jsonl to prove catalog does not double-count it.
        p.with_name("transcript_full.jsonl").write_text(p.read_text())
        return p

    def test_catalog_db_metadata_and_fallback(self):
        self.write_conv(CONV_ID, [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "created_at": "2026-11-23T10:00:00Z",
             "content": "<USER_REQUEST>\n适配 Antigravity CLI\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nnow\n</ADDITIONAL_METADATA>"},
        ])
        self.write_conv(CHILD_ID, [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "created_at": "2026-11-23T10:01:00Z", "content": "check tests"},
        ])
        make_summaries_db(self.agy_dir, [
            (CONV_ID, "Antigravity CLI 适配", json.dumps(["file://" + str(self.project)]), "", "", "CASCADE_RUN_STATUS_IDLE"),
            (CHILD_ID, "代码检查", json.dumps(["file://" + str(self.project)]), CONV_ID, "research", "CASCADE_RUN_STATUS_IDLE"),
        ])
        entries = bridge.transcript_catalog()
        self.assertEqual(len(entries), 2, "transcript_full.jsonl must not be duplicated")
        root = next(x for x in entries if x["thread"] == CONV_ID)
        child = next(x for x in entries if x["thread"] == CHILD_ID)
        self.assertEqual((root["provider"], root["title"], root["cwd"], root["parent"]),
                         ("agy", "Antigravity CLI 适配", str(self.project), None))
        self.assertEqual((child["parent"], child["role"]), (CONV_ID, "research"))
        page = bridge.history_page({"record_id": root["id"]}, entries)
        self.assertEqual([c["thread"] for c in page["children"]], [CHILD_ID])

        # Fallback without DB uses <USER_REQUEST> text.
        (self.agy_dir / "conversation_summaries.db").unlink()
        entries2 = bridge.transcript_catalog(write_cache=False)
        root2 = next(x for x in entries2 if x["thread"] == CONV_ID)
        self.assertEqual(root2["title"], "适配 Antigravity CLI")

    def test_normalize_hides_thinking_unwraps_args_and_links_results(self):
        rows = [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "created_at": "2026-11-23T10:00:00Z",
             "content": "<USER_REQUEST>\n跑一下测试\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\ntime\n</ADDITIONAL_METADATA>"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
             "created_at": "2026-11-23T10:00:02Z",
             "thinking": "secret private reasoning",
             "content": "我先运行测试。",
             "tool_calls": [
                 {"name": "run_command", "args": {"CommandLine": '"pytest -q"', "WaitMsBeforeAsync": "5000"}},
                 {"name": "edit_file", "args": {"Path": '"/work/a.py"', "Target": '"old"', "Replacement": '"new"'}},
             ]},
            {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE",
             "created_at": "2026-11-23T10:00:03Z", "content": "Command exited with code 0.\n2 passed"},
            {"step_index": 3, "source": "MODEL", "type": "GENERIC", "status": "ERROR",
             "created_at": "2026-11-23T10:00:04Z", "content": "", "error": "target not found"},
            {"step_index": 4, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
             "created_at": "2026-11-23T10:00:05Z", "content": "internal reminder"},
            {"step_index": 5, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE",
             "created_at": "2026-11-23T10:00:06Z", "content": "checkpoint summary"},
            {"step_index": 6, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
             "created_at": "2026-11-23T10:00:07Z", "thinking": "more hidden thought", "content": "测试都过了。"},
        ]
        items = sum((bridge.normalize_record(r, "agy", i * 100) for i, r in enumerate(rows)), [])
        self.assertEqual([x["kind"] for x in items], ["user", "assistant", "tool", "tool", "result", "result", "assistant"])
        self.assertEqual(items[0]["text"], "跑一下测试")
        self.assertEqual(items[1]["phase"], "commentary")
        self.assertEqual(items[2]["text"], "pytest -q")
        self.assertEqual(items[2]["call_id"], "agy:2")
        self.assertEqual(items[4]["call_id"], "agy:2")
        self.assertEqual(items[3]["call_id"], "agy:3")
        self.assertEqual(json.loads(items[3]["text"]), {"Path": "/work/a.py", "Target": "old", "Replacement": "new"})
        self.assertEqual((items[5]["call_id"], items[5]["title"], items[5]["text"]), ("agy:3", "执行失败", "target not found"))
        self.assertEqual((items[6]["text"], items[6]["phase"]), ("测试都过了。", "final_answer"))
        dumped = json.dumps(items, ensure_ascii=False)
        self.assertNotIn("secret private reasoning", dumped)
        self.assertNotIn("internal reminder", dumped)
        self.assertNotIn("checkpoint summary", dumped)

    def test_transcript_image_under_agy_root_and_rejects_outside(self):
        pic = self.agy_dir / "brain" / CONV_ID / ".user_uploaded/pic.png"
        pic.parent.mkdir(parents=True, exist_ok=True)
        # 1x1 PNG
        png = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
               b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
               b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82")
        pic.write_bytes(png)
        outside = self.home / "outside.png"
        outside.write_bytes(png)
        self.write_conv(CONV_ID, [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "created_at": "2026-11-23T10:00:00Z", "content": "<USER_REQUEST>\n看图\n</USER_REQUEST>",
             "media": [{"mime_type": "image/png", "uri": str(pic)}, {"mime_type": "image/png", "uri": str(outside)}]},
        ])
        entries = bridge.transcript_catalog()
        page = bridge.history_page({"record_id": entries[0]["id"]}, entries)
        self.assertEqual(page["messages"][0]["images"], [{"block": 0}, {"block": 1}])
        served = bridge.transcript_image(entries[0], page["messages"][0]["id"], 0, "full")
        self.assertEqual(served["mime"], "image/png")
        with self.assertRaises(bridge.BridgeError):
            bridge.transcript_image(entries[0], page["messages"][0]["id"], 1, "full")

    def test_presence_lock_and_conversation_flag_resolution(self):
        self.write_conv(CONV_ID, [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "created_at": "2026-11-23T10:00:00Z", "content": "<USER_REQUEST>\n测试定位\n</USER_REQUEST>"},
        ])
        self.assertEqual(bridge.explicit_session_ids(["agy", f"--conversation={CONV_ID}"], "agy"), {CONV_ID})
        self.assertEqual(bridge.explicit_session_ids(["agy", "--conversation", CONV_ID], "agy"), {CONV_ID})
        agent = {"agent": "agy", "agent_status": "idle", "pane_id": "w1:p2", "cwd": str(self.project),
                 "terminal_id": "term_agy", "terminal_title": "demo: agy --dangerously-skip-permissions"}
        probe = {"ok": True, "route": None, "relay_route": None, "native": True, "ids": set(),
                 "paths": set(), "active": {CONV_ID}, "cwd": str(self.project), "remote": False, "run": "99:1"}
        ref = bridge.resolve_probed(agent, [], probe, [])
        self.assertEqual((ref["status"], ref["source"], ref["thread"]), ("matched", "native-process", CONV_ID))
        self.assertEqual(ref["record"]["provider"], "agy")

    def test_glance_and_kids(self):
        self.write_conv(CONV_ID, [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "created_at": "2026-11-23T10:00:00Z", "content": "<USER_REQUEST>\n修改配置\n</USER_REQUEST>"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
             "created_at": "2026-11-23T10:00:01Z",
             "tool_calls": [{"name": "edit_file", "args": {"Path": '"/work/cfg.py"', "Target": '"a"', "Replacement": '"b"'}}]},
            {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE",
             "created_at": "2026-11-23T10:00:02Z", "content": "ok"},
            {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
             "created_at": "2026-11-23T10:00:03Z", "content": "配置已经改好了。"},
        ])
        self.write_conv(CHILD_ID, [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "created_at": "2026-11-23T10:00:04Z", "content": "<USER_REQUEST>\n检查代码\n</USER_REQUEST>"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "RUNNING",
             "created_at": "2026-11-23T10:00:05Z",
             "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"pytest"'}}]},
        ])
        make_summaries_db(self.agy_dir, [
            (CONV_ID, "修改配置", json.dumps(["file://" + str(self.project)]), "", "", "CASCADE_RUN_STATUS_IDLE"),
            (CHILD_ID, "代码检查", json.dumps(["file://" + str(self.project)]), CONV_ID, "research", "CASCADE_RUN_STATUS_RUNNING"),
        ])
        entries = bridge.transcript_catalog()
        root = next(x for x in entries if x["thread"] == CONV_ID)
        g = bridge.handle({"v": 1, "op": "glance", "items": [
            {"key": "default/id1", "provider": "agy", "thread": CONV_ID, "record_id": root["id"], "kids": True, "bg": True}
        ]})["previews"]["default/id1"]
        self.assertEqual(g["reply"]["text"], "配置已经改好了。")
        self.assertEqual(g["turn"]["files"], 1)
        self.assertEqual(g["kids"]["total"], 1)
        self.assertEqual(g["kids"]["running"], 1)
        self.assertEqual(g["bg"]["total"], 0)
        self.assertEqual(bridge.glance_tool("ask_question", json.dumps({"questions": [{"question": "用哪个方案？"}]})),
                         {"verb": "ask", "text": "用哪个方案？"})

    def test_screen_modes_activity_draft_and_menus(self):
        # Modes from live agy footers
        self.assertEqual(bridge.screen_modes(agy_screen(footer="? for shortcuts   auto · Gemini 4 Neon · high"), "agy")["permission"], "auto")
        self.assertEqual(bridge.screen_modes(agy_screen(footer="? for shortcuts   plan · Gemini 4 Neon · high"), "agy")["permission"], "plan")
        self.assertEqual(bridge.screen_modes(agy_screen(footer="? for shortcuts   accept-edits · Gemini 4 Carbon · medium"), "agy")["permission"], "acceptEdits")
        self.assertEqual(bridge.screen_modes(agy_screen(footer="? for shortcuts   default · Gemini 4 Neon · high"), "agy")["permission"], "default")
        self.assertEqual(bridge.screen_modes(agy_screen(footer="? for shortcuts   Gemini 4 Neon · high"), "agy")["permission"], "default")

        # Braille spinner activity right above agy input box (skipping Tip line)
        working = agy_screen(
            above=("● Explored 1 file (pocket_bridge.py)", "⣽  Running command...", "└ Tip: Use /feedback to share your experience."),
            footer="esc to cancel   auto · Gemini 4 Neon · high",
        )
        act = bridge.screen_activity(working)
        self.assertIsNotNone(act)
        self.assertEqual(act["verb"], "Running command")

        # Input box draft extraction (empty, dim placeholder, real draft)
        self.assertEqual(bridge.agy_draft(agy_screen(ansi=False), agy_screen(ansi=True)), "")
        dim_ph = agy_screen(draft="\x1b[2mAsk anything...\x1b[0m", ansi=True)
        plain_ph, colored_ph = bridge.screen_pair(dim_ph)
        self.assertEqual(bridge.agy_draft(plain_ph, colored_ph), "")
        real_draft = agy_screen(draft="继续写测试", ansi=True)
        plain_d, colored_d = bridge.screen_pair(real_draft)
        self.assertEqual(bridge.agy_draft(plain_d, colored_d), "继续写测试")

        # tmux state detection for agy
        self.assertEqual(bridge.tmux_screen_state(agy_screen(), "agy"), "idle")
        self.assertEqual(bridge.tmux_screen_state(working, "agy"), "working")

        # ask_question menu with Other text row + /model picker
        q_screen = "\n".join([
            "要怎么处理？",
            "❯ 1. 方案 A",
            "  2. 方案 B",
            "  3. Other",
            "Enter to select · ↑/↓ to navigate · Esc to cancel",
        ])
        m = bridge.parse_menu(q_screen, "agy")
        self.assertIsNotNone(m)
        self.assertTrue(m["options"][2]["input"])
        self.assertTrue(bridge.screen_dialog(m, "agy"))

        picker_screen = "\n".join([
            "Select model",
            "❯ 1. Gemini 4 Neon (High)",
            "  2. Gemini 4 Carbon (Medium)",
            "Enter to confirm · Esc to exit",
        ])
        pm = bridge.parse_menu(picker_screen, "agy")
        self.assertTrue(pm["picker"])
        self.assertTrue(bridge.screen_dialog(pm, "agy"))

    def test_create_resume_exit_commands_and_secrets(self):
        self.write_conv(CONV_ID, [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "created_at": "2026-11-23T10:00:00Z", "content": "<USER_REQUEST>\n老对话\n</USER_REQUEST>"},
        ])
        spec = bridge.resume_spec({"id": CONV_ID}, "agy")
        self.assertEqual(spec, {"kind": "agy", "id": CONV_ID, "args": ["--conversation", CONV_ID]})
        self.assertEqual(bridge.resume_text(spec), f"agy --conversation {CONV_ID}")
        self.assertEqual(bridge.EXIT_COMMANDS["agy"], "/exit")

        # Custom skills and workflows discovery
        (self.project / ".agents/skills/my-skill").mkdir(parents=True)
        (self.project / ".agents/skills/my-skill/SKILL.md").write_text("# skill")
        (self.project / ".agents/workflows").mkdir(parents=True)
        (self.project / ".agents/workflows/deploy.md").write_text("# wf")
        (self.home / ".gemini/config/skills/global-skill").mkdir(parents=True)
        (self.home / ".gemini/config/skills/global-skill/SKILL.md").write_text("# g")
        cmds = bridge.custom_commands({"agent": "agy", "cwd": str(self.project)})
        self.assertEqual(cmds["provider"], "agy")
        self.assertEqual([(c["name"], c["kind"], c["scope"]) for c in cmds["commands"]],
                         [("my-skill", "skill", "project"), ("deploy", "command", "project"), ("global-skill", "skill", "user")])

        # Secrets refusal for Antigravity settings / oauth creds
        self.assertTrue(bridge.view_secret(str(self.agy_dir / "settings.json")))
        self.assertTrue(bridge.view_secret(str(self.agy_dir / "jetski_state.pbtxt")))
        self.assertTrue(bridge.view_secret(str(self.home / ".gemini/oauth_creds.json")))
        self.assertFalse(bridge.view_secret(str(self.project / "README.md")))

    def test_resume_running_skips_non_interactive_agy_and_checks_lock(self):
        spec = bridge.resume_spec({"id": CONV_ID}, "agy")
        with patch.object(bridge, "user_processes", return_value=[(10, ["agy", "--print", "--conversation", CONV_ID])]), \
                patch.object(bridge, "process_snapshot", return_value={"agy_threads": [CONV_ID]}):
            self.assertIsNone(bridge.resume_running(spec))
        with patch.object(bridge, "user_processes", return_value=[(11, ["agy", "--dangerously-skip-permissions"])]), \
                patch.object(bridge, "process_snapshot", return_value={"agy_threads": [CONV_ID]}):
            self.assertEqual(bridge.resume_running(spec), 11)

    def test_herdr_create_and_resume_agy(self):
        self.write_conv(CONV_ID, [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "created_at": "2026-11-23T10:00:00Z", "content": "<USER_REQUEST>\n老对话\n</USER_REQUEST>"},
        ])
        calls = []
        def fake_call(args, timeout=20):
            calls.append(args)
            if args == ["session", "list", "--json"]: return {"sessions": [{"name": "default", "running": True}]}
            cmd = args[2:]
            if cmd == ["workspace", "list"]: return {"workspaces": [{"workspace_id": "w1", "label": "demo", "focused": True}]}
            if cmd[:2] == ["pane", "list"]: return {"panes": [{"pane_id": "w1:p1", "cwd": str(self.project), "agent": "agy"}]}
            if cmd[:2] == ["tab", "create"]: return {"tab": {"tab_id": "w1:t2"}, "root_pane": {"pane_id": "w1:p2", "tab_id": "w1:t2", "workspace_id": "w1"}}
            if cmd[:2] == ["agent", "start"]: return {"type": "agent_started"}
            raise AssertionError("unexpected call " + repr(args))
        state = self.home / "state"
        with patch.object(bridge, "call", side_effect=fake_call), \
                patch.object(bridge, "find_executable", return_value="/usr/bin/agy"), \
                patch.object(bridge, "resume_running", return_value=None):
            res = bridge.handle({"v": 1, "op": "create", "session": "default", "id": REQ_ID,
                                 "kind": "agy", "cwd": str(self.project), "workspace": "auto",
                                 "resume": {"id": CONV_ID}}, state)
        self.assertTrue(res["created"])
        self.assertEqual(res["resume"], {"id": CONV_ID})
        start = [c[2:] for c in calls if c[2:4] == ["agent", "start"]][0]
        self.assertEqual(start[:5], ["agent", "start", "pocket-12345678", "--kind", "agy"])
        self.assertEqual(start[-3:], ["--", "--conversation", CONV_ID])


if __name__ == "__main__":
    unittest.main()
