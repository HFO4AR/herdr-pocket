"""The resident worker (`--serve`): framing, acknowledgement, isolation, crash and idle behaviour.
Runs the real script as a subprocess with an empty home; Herdr is a fake CLI."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zlib

BRIDGE = Path(__file__).parents[1] / "bridge/pocket_bridge.py"
spec = importlib.util.spec_from_file_location("bridge", BRIDGE)
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


class Worker:
    def __init__(self, home, code=None, path=None):
        env = dict(os.environ, HOME=str(home), PATH=(str(path) + ":" if path else "") + os.environ["PATH"])
        args = [sys.executable, str(BRIDGE), "--serve"] if code is None else [sys.executable, "-c", code]
        self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)

    def line(self): return self.proc.stdout.readline().decode().split()

    def send(self, raw): self.proc.stdin.write(raw); self.proc.stdin.flush()

    def ask(self, number, request):
        raw = json.dumps(dict(request, v=1)).encode()
        self.send(b"Q %d %d\n" % (number, len(raw)) + raw)

    def frame(self):
        """('A', n) or ('D', n, response, packed)."""
        head = self.line()
        if head[0] != "D": return tuple([head[0]] + [int(x) for x in head[1:]])
        body = self.proc.stdout.read(int(head[2]))
        return "D", int(head[1]), json.loads(zlib.decompress(body) if head[3] == "1" else body), head[3] == "1"

    def close(self):
        self.proc.stdin.close(); self.proc.wait(10); self.proc.stdout.close()


class ServeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)

    def worker(self, **kw):
        w = Worker(self.home, **kw)
        def stop():
            if w.proc.poll() is None: w.proc.kill()
            w.proc.wait()
            for stream in (w.proc.stdin, w.proc.stdout):
                try: stream.close()
                except OSError: pass
        self.addCleanup(stop)
        self.assertEqual(w.line(), ["H", "1"])
        return w

    def fake_herdr(self, body):
        folder = self.home / "bin"; folder.mkdir()
        tool = folder / "herdr"; tool.write_text("#!%s\n%s" % (sys.executable, body)); tool.chmod(0o755)
        return folder

    def test_ping_ack_and_same_answers_as_one_shot(self):
        w = self.worker()
        w.send(b"P 7\n")
        self.assertEqual(w.frame(), ("A", 7))
        for number, op in enumerate(("hello", "account", "nope"), 1):
            w.ask(number, {"op": op})
            self.assertEqual(w.frame(), ("A", number))
            kind, got, response, _ = w.frame()
            single = subprocess.run([sys.executable, str(BRIDGE)], input=json.dumps({"v": 1, "op": op}).encode() + b"\n",
                                    capture_output=True, env=dict(os.environ, HOME=str(self.home)))
            self.assertEqual((kind, got, response), ("D", number, json.loads(single.stdout)))
        w.close(); self.assertEqual(w.proc.returncode, 0)

    def test_split_and_joined_input(self):
        w = self.worker()
        raw = json.dumps({"v": 1, "op": "hello"}).encode()
        for piece in (b"P 1\nQ 2 ", b"%d\n" % len(raw) + raw[:5], raw[5:] + b"P 3\n"):
            w.send(piece); time.sleep(.05)
        frames = [w.frame() for _ in range(4)]
        self.assertEqual([f[:2] for f in frames if f[0] == "A"], [("A", 1), ("A", 2), ("A", 3)])
        self.assertTrue(next(f for f in frames if f[0] == "D")[2]["ok"])

    def test_requests_run_side_by_side_and_a_slow_one_blocks_nobody(self):
        path = self.fake_herdr("import time\ntime.sleep(1.5)\nprint('{\"result\":{\"sessions\":[]}}')\n")
        w = self.worker(path=path)
        w.ask(1, {"op": "sessions"}); w.ask(2, {"op": "hello"})
        started = time.monotonic(); order = []
        while len(order) < 2:
            frame = w.frame()
            if frame[0] == "D": order.append((frame[1], time.monotonic() - started))
        self.assertEqual([n for n, _ in order], [2, 1])
        self.assertLess(order[0][1], 1.2)

    def test_large_answers_are_packed_and_unchanged(self):
        text = "汉字 and text " * 9000
        w = self.worker(code="import runpy,sys;m=runpy.run_path(%r,run_name='x');g=m['serve_main'].__globals__;"
                             "g['handle']=lambda r,s=None:{'text':r['text']*9000};m['serve_main']()" % str(BRIDGE))
        w.ask(1, {"text": "汉字 and text "}); w.frame()
        _, _, response, packed = w.frame()
        self.assertTrue(packed); self.assertEqual(response["data"]["text"], text)

    def test_a_crashed_request_is_reported_and_the_worker_goes_on(self):
        w = self.worker(code="import os,runpy;m=runpy.run_path(%r,run_name='x');g=m['serve_main'].__globals__;"
                             "g['handle']=lambda r,s=None:os._exit(3) if r['op']=='die' else {'pid':os.getpid()};m['serve_main']()" % str(BRIDGE))
        w.ask(1, {"op": "die"}); w.frame()
        response = w.frame()[2]
        self.assertFalse(response["ok"]); self.assertIn("结果未知", response["error"])
        pids = set()
        for n in (2, 3):
            w.ask(n, {"op": "x"}); w.frame(); pids.add(w.frame()[2]["data"]["pid"])
        self.assertEqual(len(pids), 2); self.assertNotIn(w.proc.pid, pids)

    def test_end_of_input_garbage_and_oversize_stop_it(self):
        for raw in (b"", b"GET / HTTP/1.1\n", b"Q 1 %d\n" % (bridge.LIMIT + 1), b"x" * 300):
            w = self.worker()
            if raw: w.send(raw)
            else: w.proc.stdin.close()
            self.assertEqual(w.proc.wait(10), 0)

    def test_idle_worker_leaves(self):
        w = self.worker(code="import runpy;runpy.run_path(%r,run_name='x')['serve_main'](idle=.3)" % str(BRIDGE))
        self.assertEqual(w.proc.wait(10), 0)

    def test_an_answer_outlives_the_app(self):
        """The phone went away mid-request: the child still finishes what it was doing."""
        done = self.home / "done"
        w = self.worker(code="import runpy,time;m=runpy.run_path(%r,run_name='x');g=m['serve_main'].__globals__;"
                             "g['handle']=lambda r,s=None:(time.sleep(.5),open(%r,'w').close());m['serve_main']()" % (str(BRIDGE), str(done)))
        w.ask(1, {"op": "x"}); w.frame(); w.close()
        deadline = time.monotonic() + 5
        while not done.exists() and time.monotonic() < deadline: time.sleep(.05)
        self.assertTrue(done.exists())


class CatalogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        p = patch.object(bridge.Path, "home", return_value=self.home); p.start(); self.addCleanup(p.stop)
        self.folder = self.home / ".claude/projects/-p"; self.folder.mkdir(parents=True)
        self.write("a", "first")

    def write(self, name, text, folder=None):
        path = (folder or self.folder) / (name + ".jsonl")
        path.write_text(json.dumps({"type": "user", "sessionId": name, "cwd": "/p", "message": {"content": text}}) + "\n")
        return path

    def test_links_are_not_followed(self):
        outside = self.home / "outside"; outside.mkdir(); target = self.write("secret", "no", outside)
        (self.folder / "link.jsonl").symlink_to(target)
        (self.folder / "folder").symlink_to(outside)
        self.assertEqual([x["thread"] for x in bridge.transcript_catalog()], ["a"])

    def test_cache_is_written_only_when_something_changed(self):
        bridge.transcript_catalog()
        cache = self.home / ".local/state/herdr-pocket/catalog-v4.json"
        before = cache.stat().st_ino
        with patch.object(bridge, "record_meta", side_effect=AssertionError("unchanged file read again")):
            self.assertEqual([x["title"] for x in bridge.transcript_catalog()], ["first"])
        self.assertEqual(cache.stat().st_ino, before)
        nested = self.folder / "a/subagents"; nested.mkdir(parents=True)
        self.write("b", "second"); self.write("agent-1", "third", nested)
        self.assertEqual({x["title"] for x in bridge.transcript_catalog()}, {"first", "second", "third"})
        self.assertNotEqual(cache.stat().st_ino, before)


    def test_unchanged_history_is_not_sent_again(self):
        record = bridge.transcript_catalog()[0]["id"]
        ask = lambda **kw: bridge.handle(dict({"v": 1, "op": "history", "record_id": record}, **kw), self.home / "state")
        first = ask()
        self.assertEqual(len(first["messages"]), 1)
        self.assertEqual(ask(known=first["stamp"]), {"unchanged": True, "stamp": first["stamp"]})
        self.assertIn("messages", ask(known="0" * 24))
        self.assertNotIn("unchanged", ask(known=first["stamp"], before=1))
        with open(self.folder / "a.jsonl", "a") as stream:
            stream.write(json.dumps({"type": "user", "uuid": "2", "sessionId": "a", "cwd": "/p", "message": {"content": "more"}}) + "\n")
        later = ask(known=first["stamp"])
        self.assertEqual(len(later["messages"]), 2); self.assertNotEqual(later["stamp"], first["stamp"])


class ProbeTests(unittest.TestCase):
    def test_probes_run_side_by_side_and_keep_their_pane(self):
        gate = threading.Barrier(3, timeout=5)
        def probe(agent, prefix, provider):
            gate.wait(); return {"pane": agent["pane_id"], "provider": provider}
        live = [{"pane_id": "p%d" % i, "agent": "claude"} for i in range(3)]
        with patch.object(bridge, "probe_pane", side_effect=probe):
            found = bridge.probe_panes(live, [])
        self.assertEqual({k: v["pane"] for k, v in found.items()}, {"p0": "p0", "p1": "p1", "p2": "p2"})

    def test_route_session_is_a_ch_id_or_nothing(self):
        sid = "33333333-3333-4333-8333-333333333333"
        self.assertEqual(bridge.ch_route_session({"workspace": "/x/workspaces/" + sid}), sid)
        for route in (None, {}, {"workspace": "/x/project"}, {"workspace": None}):
            self.assertIsNone(bridge.ch_route_session(route))


if __name__ == "__main__":
    unittest.main()
