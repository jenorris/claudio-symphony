import tests  # noqa: F401  (first: isolates CLAUDIO_HOME before any app import)
import gzip
import http.client
import json
import random
import threading
import unittest
from http.server import HTTPServer

import event
import hook_adapter
import otlp_adapter
import spans

PRESET = {
    "events": {
        "PreToolUse": {"default": "tap", "by_tool": {"Bash": "knock"}},
        "PostToolUse": {"default": "chime", "on_failure": "thud", "by_tool": {"Bash": "bell"}},
        "Stop": {"default": "bloom"},
        "Notification": {"default": "ping"},
        "SubagentStop": {"default": "bird"},
    }
}


class HookNormalizerTests(unittest.TestCase):
    def span(self, **payload):
        return hook_adapter.to_span(dict({"session_id": "s1", "cwd": "/w"}, **payload))

    def test_pre_tool_is_span_start(self):
        s = self.span(hook_event_name="PreToolUse", tool_name="Bash")
        self.assertEqual((s.kind, s.tool, s.session, s.cwd), (spans.START, "Bash", "s1", "/w"))
        self.assertEqual(spans.slot(s), "PreToolUse")

    def test_post_tool_ok_and_error(self):
        ok = self.span(hook_event_name="PostToolUse", tool_name="Bash")
        bad = self.span(hook_event_name="PostToolUse", tool_name="Bash",
                        tool_response={"exit_code": 2})
        self.assertEqual((ok.kind, ok.status, spans.slot(ok)), (spans.END, spans.OK, "PostToolUse"))
        self.assertEqual((bad.status, spans.slot(bad)), (spans.ERROR, "PostToolUseFailure"))
        self.assertEqual(spans.label(bad), "PostToolUse")    # timeline/activity unchanged

    def test_failure_event_is_error_end(self):
        s = self.span(hook_event_name="PostToolUseFailure", tool_name="Bash")
        self.assertEqual((s.kind, s.status), (spans.END, spans.ERROR))

    def test_stop_is_root_end(self):
        s = self.span(hook_event_name="Stop")
        self.assertTrue(s.is_root)
        self.assertEqual((s.kind, spans.slot(s), s.tool), (spans.END, "Stop", ""))

    def test_other_hooks_are_span_events(self):
        for name in ("SessionStart", "UserPromptSubmit", "Notification", "SubagentStop",
                     "PermissionRequest", "PreCompact", "SessionEnd"):
            s = self.span(hook_event_name=name)
            self.assertEqual((s.kind, spans.slot(s)), (spans.EVENT, name))

    def test_gemini_names_normalize(self):
        s = self.span(hook_event_name="AfterTool", tool_name="run_shell_command")
        self.assertEqual((spans.slot(s), s.tool, s.runtime_tool),
                         ("PostToolUse", "Bash", "run_shell_command"))
        self.assertEqual(spans.slot(self.span(hook_event_name="AfterAgent")), "Stop")

    def test_resolve_voice_parity_with_legacy_signature(self):
        cases = [
            ("PreToolUse", {"tool_name": "Bash"}, "knock"),
            ("PreToolUse", {"tool_name": "Read"}, "tap"),
            ("PostToolUse", {"tool_name": "Bash"}, "bell"),
            ("PostToolUse", {"tool_name": "Bash", "tool_response": {"is_error": True}}, "thud"),
            ("PostToolUseFailure", {"tool_name": "Bash"}, "thud"),
            ("Stop", {}, "bloom"),
            ("PermissionRequest", {}, "ping"),      # falls back to Notification
            ("SubagentStart", {}, "bird"),          # falls back to SubagentStop
            ("SessionStart", {}, None),
        ]
        for name, payload, voice in cases:
            with self.subTest(name=name, payload=payload):
                self.assertEqual(event.resolve_voice(PRESET, name, payload), voice)
                span = hook_adapter.to_span(dict(payload, hook_event_name=name))
                self.assertEqual(event.resolve_voice(PRESET, span), voice)


def otlp_batch(*spans_, service="svc"):
    return {"resourceSpans": [{
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
        "scopeSpans": [{"spans": list(spans_)}],
    }]}


def otlp_span(name, parent="", code=0, attrs=None, start=1_000_000_000, end=1_250_000_000):
    return {
        "traceId": "0af7651916cd43dd8448eb211c80319c", "spanId": "b7ad6b7169203331",
        "parentSpanId": parent, "name": name, "kind": 1,
        "startTimeUnixNano": str(start), "endTimeUnixNano": str(end),
        "attributes": [{"key": k, "value": v} for k, v in (attrs or {}).items()],
        "status": {"code": code} if code else {},
    }


class OtlpMappingTests(unittest.TestCase):
    def test_child_span_maps_to_tool_end(self):
        (s,) = otlp_adapter.spans_from_otlp(otlp_batch(otlp_span("Bash", parent="00f067aa0ba902b7")))
        self.assertEqual((s.kind, s.status, s.is_root, s.session), (spans.END, spans.UNSET, False, "svc"))
        self.assertEqual((spans.slot(s), s.tool), ("PostToolUse", "Bash"))
        self.assertAlmostEqual(s.duration_s, 0.25)
        self.assertEqual(event.resolve_voice(PRESET, s), "bell")

    def test_tool_name_attribute_beats_span_name(self):
        (s,) = otlp_adapter.spans_from_otlp(otlp_batch(otlp_span(
            "cursor.tool", parent="00f067aa0ba902b7",
            attrs={"tool.name": {"stringValue": "Read"}, "n": {"intValue": "3"}})))
        self.assertEqual((s.tool, s.attributes["n"]), ("Read", 3))

    def test_error_status_plays_failure_voice(self):
        for code in (2, "STATUS_CODE_ERROR"):
            (s,) = otlp_adapter.spans_from_otlp(otlp_batch(otlp_span("Bash", parent="ab", code=code)))
            self.assertTrue(s.failed)
            self.assertEqual(event.resolve_voice(PRESET, s), "thud")

    def test_root_span_end_is_stop(self):
        for parent in ("", "0000000000000000"):
            (s,) = otlp_adapter.spans_from_otlp(otlp_batch(otlp_span("GET /", parent=parent)))
            self.assertTrue(s.is_root)
            self.assertEqual((spans.slot(s), event.resolve_voice(PRESET, s)), ("Stop", "bloom"))

    def test_span_map_overrides_root_rule(self):
        batch = otlp_batch(otlp_span("cursor.tool.pre", attrs={"tool.name": {"stringValue": "Bash"}}),
                           otlp_span("cursor.session.start"))
        pre, start = otlp_adapter.spans_from_otlp(
            batch, {"cursor.tool.pre": "PreToolUse", "cursor.session.start": "SessionStart"})
        self.assertEqual((spans.slot(pre), event.resolve_voice(PRESET, pre)), ("PreToolUse", "knock"))
        self.assertEqual(spans.slot(start), "SessionStart")

    def test_malformed_input_is_ignored(self):
        for body in (None, [], {"resourceSpans": "x"}, {"resourceSpans": [{"scopeSpans": [{"spans": [1]}]}]}):
            self.assertEqual(otlp_adapter.spans_from_otlp(body), [])

    def test_drop_rules_match_attributes_or_resource(self):
        (s,) = otlp_adapter.spans_from_otlp(otlp_batch(otlp_span(
            "cursor.tool", parent="ab", attrs={"agent.host": {"stringValue": "claude-code"}})))
        self.assertTrue(otlp_adapter.dropped(s, [{"agent.host": "claude-code"}]))
        self.assertTrue(otlp_adapter.dropped(s, [{"service.name": "svc"}]))
        self.assertFalse(otlp_adapter.dropped(s, [{"agent.host": "cursor"}, {}]))

    def test_settings_merge_ignores_unknown_keys(self):
        cfg = otlp_adapter.settings({"otel": {"port": 5000, "bogus": 1}})
        self.assertEqual(cfg["port"], 5000)
        self.assertNotIn("bogus", cfg)
        self.assertEqual(otlp_adapter.settings(None)["port"], otlp_adapter.DEFAULTS["port"])


class GenAiSemconvTests(unittest.TestCase):
    """OpenTelemetry GenAI semantic conventions map without a span_map."""

    def one(self, sp, service="claude-code", resource=None):
        batch = otlp_batch(sp, service=service)
        for k, v in (resource or {}).items():
            batch["resourceSpans"][0]["resource"]["attributes"].append({"key": k, "value": {"stringValue": v}})
        (s,) = otlp_adapter.spans_from_otlp(batch)
        return s

    def test_parentless_execute_tool_is_a_tool_not_stop(self):
        s = self.one(otlp_span("execute_tool Bash", attrs={
            "gen_ai.operation.name": {"stringValue": "execute_tool"},
            "gen_ai.tool.name": {"stringValue": "Bash"}}))
        self.assertTrue(s.is_root)
        self.assertEqual((spans.slot(s), s.tool, event.resolve_voice(PRESET, s)),
                         ("PostToolUse", "Bash", "bell"))

    def test_error_type_marks_failure(self):
        s = self.one(otlp_span("execute_tool Bash", parent="ab", attrs={
            "gen_ai.operation.name": {"stringValue": "execute_tool"},
            "gen_ai.tool.name": {"stringValue": "Bash"},
            "error.type": {"stringValue": "_OTHER"}}))
        self.assertTrue(s.failed)
        self.assertEqual(event.resolve_voice(PRESET, s), "thud")

    def test_invoke_agent_root_is_stop_nested_is_subagent(self):
        root = self.one(otlp_span("invoke_agent", attrs={
            "gen_ai.operation.name": {"stringValue": "invoke_agent"},
            "gen_ai.agent.invocation.root": {"boolValue": True}}))
        nested = self.one(otlp_span("invoke_agent Explore", parent="ab", attrs={
            "gen_ai.operation.name": {"stringValue": "invoke_agent"}}))
        flagged = self.one(otlp_span("invoke_agent", attrs={
            "gen_ai.operation.name": {"stringValue": "invoke_agent"},
            "gen_ai.agent.invocation.root": {"boolValue": False}}))
        self.assertEqual([spans.slot(x) for x in (root, nested, flagged)],
                         ["Stop", "SubagentStop", "SubagentStop"])
        self.assertEqual(nested.tool, "")

    def test_session_key_prefers_conversation_then_session_id(self):
        conv = self.one(otlp_span("x", parent="ab", attrs={
            "gen_ai.conversation.id": {"stringValue": "conv-1"}}), resource={"session.id": "s-9"})
        sess = self.one(otlp_span("x", parent="ab"), resource={"session.id": "s-9"})
        bare = self.one(otlp_span("x", parent="ab"))
        self.assertEqual((conv.session, sess.session, bare.session), ("conv-1", "s-9", "claude-code"))
        self.assertEqual(conv.service, "claude-code")

    def test_rate_limit_is_per_service_not_per_session(self):
        rl = otlp_adapter.RateLimiter(rate_per_s=0, burst=1, clock=FakeClock())
        a = self.one(otlp_span("x", parent="ab", attrs={"gen_ai.conversation.id": {"stringValue": "c1"}}))
        b = self.one(otlp_span("x", parent="ab", attrs={"gen_ai.conversation.id": {"stringValue": "c2"}}))
        self.assertEqual([rl.allow(a), rl.allow(b)], [True, False])

    def test_hook_spans_carry_genai_shape(self):
        pre = hook_adapter.to_span({"hook_event_name": "PreToolUse", "tool_name": "Bash"})
        stop = hook_adapter.to_span({"hook_event_name": "Stop"})
        self.assertEqual((pre.operation, pre.attributes["gen_ai.tool.name"]), ("execute_tool", "Bash"))
        self.assertEqual((stop.operation, spans.slot(stop)), ("invoke_agent", "Stop"))


class AttributeRuleTests(unittest.TestCase):
    def test_attrs_rule_matches_resource_and_needs_a_span(self):
        work = otlp_adapter.spans_from_otlp(otlp_batch(otlp_span("x", parent="ab")))[0]
        work.resource["deployment.environment.name"] = "work"
        rule = {"pattern": "*", "preset": "whittle", "attrs": {"deployment.environment.name": "work"}}
        import datetime
        now = datetime.datetime(2026, 1, 1, 12, 0)
        self.assertTrue(event._rule_match(rule, "", now, work))
        work.resource["deployment.environment.name"] = "home"
        self.assertFalse(event._rule_match(rule, "", now, work))
        self.assertFalse(event._rule_match(rule, "/any", now, None))
        self.assertTrue(event._rule_match({"pattern": "*"}, "", now, None))


class LaunchdTests(unittest.TestCase):
    def test_plist_restarts_only_after_crash_and_logs(self):
        import cli
        d = cli.launchd_plist("/opt/homebrew/bin/python3", "/x/otlp_adapter.py", 4319, "/logs/otel.out")
        self.assertEqual(d["Label"], cli.LAUNCHD_LABEL)
        self.assertEqual(d["ProgramArguments"], ["/opt/homebrew/bin/python3", "/x/otlp_adapter.py", "--port", "4319"])
        self.assertIs(d["RunAtLoad"], True)
        self.assertEqual(d["KeepAlive"], {"SuccessfulExit": False})   # `claudio otel stop` stays stopped
        self.assertEqual(d["StandardErrorPath"], "/logs/otel.out")
        import plistlib
        self.assertEqual(plistlib.loads(plistlib.dumps(d)), d)


class KeepAndGlobTests(unittest.TestCase):
    def just(self, name, code=0):
        (s,) = otlp_adapter.spans_from_otlp(otlp_batch(otlp_span(name, code=code), service="workbench-just"),
                                            {"just forge push": "Notification", "just pkg *": "PostToolUse"})
        return s

    def test_keep_exempts_from_service_drop(self):
        drop = [{"service.name": "workbench-just"}]
        keep = [{"span.name": "just forge push"}, {"span.name": "just pkg *"}]
        self.assertFalse(otlp_adapter.dropped(self.just("just forge push"), drop, keep))
        self.assertFalse(otlp_adapter.dropped(self.just("just pkg composer"), drop, keep))
        self.assertTrue(otlp_adapter.dropped(self.just("just telemetry status"), drop, keep))

    def test_span_map_globs_and_exact_wins(self):
        self.assertEqual(spans.slot(self.just("just forge push")), "Notification")
        self.assertEqual(spans.slot(self.just("just pkg composer")), "PostToolUse")
        self.assertEqual(spans.slot(self.just("just pkg composer", code=2)), "PostToolUseFailure")
        self.assertEqual(otlp_adapter.map_name({"a*": "X", "ab": "Y"}, "ab"), "Y")
        self.assertIsNone(otlp_adapter.map_name({"a*": "X"}, "b"))

    def test_rule_values_glob_and_missing_attrs_never_match(self):
        s = self.just("just forge push")
        self.assertTrue(otlp_adapter.rule_matches(s, {"service.name": "workbench-*"}))
        self.assertFalse(otlp_adapter.rule_matches(s, {"no.such.attr": "None"}))
        self.assertFalse(otlp_adapter.rule_matches(s, {}))

    def test_settings_accept_keep(self):
        self.assertEqual(otlp_adapter.settings({"otel": {"keep": [{"span.name": "x"}]}})["keep"], [{"span.name": "x"}])


def otlp_logs(*records, service="claude-code"):
    return {"resourceLogs": [{
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
        "scopeLogs": [{"logRecords": list(records)}],
    }]}


def log_record(event, severity=9, **attrs):
    kv = [{"key": "event.name", "value": {"stringValue": event}}]
    for k, v in attrs.items():
        val = {"boolValue": v} if isinstance(v, bool) else {"stringValue": str(v)}
        kv.append({"key": k, "value": val})
    return {"timeUnixNano": "1", "severityNumber": severity, "body": {"stringValue": "claude_code." + event},
            "attributes": kv}


class OtlpLogsTests(unittest.TestCase):
    LOG_MAP = {"api_error": "PostToolUse", "tool_decision": "Notification"}

    def test_only_mapped_events_play(self):
        evs = otlp_adapter.logs_from_otlp(otlp_logs(log_record("api_request"), log_record("tool_decision")),
                                          self.LOG_MAP)
        self.assertEqual([(e.name, spans.slot(e)) for e in evs], [("tool_decision", "Notification")])
        self.assertEqual(otlp_adapter.logs_from_otlp(otlp_logs(log_record("tool_decision")), {}), [])

    def test_error_records_play_failure_voice(self):
        (sev,) = otlp_adapter.logs_from_otlp(otlp_logs(log_record("api_error", severity=17)), self.LOG_MAP)
        (flag,) = otlp_adapter.logs_from_otlp(otlp_logs(log_record("api_error", success=False)), self.LOG_MAP)
        for e in (sev, flag):
            self.assertEqual(spans.slot(e), "PostToolUseFailure")
            self.assertEqual(event.resolve_voice(PRESET, e), "thud")

    def test_session_and_tool_attrs(self):
        (e,) = otlp_adapter.logs_from_otlp(otlp_logs(log_record("tool_decision", **{"session.id": "s1",
                                                                                      "tool_name": "Bash"})),
                                           self.LOG_MAP)
        self.assertEqual((e.session, e.tool), ("s1", "Bash"))

    def test_explicit_failure_mapping_plays_failure_voice(self):
        (e,) = otlp_adapter.logs_from_otlp(otlp_logs(log_record("api_retries_exhausted")),
                                           {"api_retries_exhausted": "PostToolUseFailure"})
        self.assertFalse(e.failed)
        self.assertEqual(event.resolve_voice(PRESET, e), "thud")

    def test_event_name_falls_back_to_body(self):
        rec = log_record("x")
        rec["attributes"] = []
        (e,) = otlp_adapter.logs_from_otlp(otlp_logs(rec), {"claude_code.*": "Notification"})
        self.assertEqual(e.name, "claude_code.x")


class FakeClock:
    def __init__(self): self.t = 100.0
    def __call__(self): return self.t


def child(service="svc", code=0):
    (s,) = otlp_adapter.spans_from_otlp(otlp_batch(otlp_span("Bash", parent="ab", code=code), service=service))
    return s


class RateLimiterTests(unittest.TestCase):
    def test_burst_then_refill_per_service(self):
        clock = FakeClock()
        rl = otlp_adapter.RateLimiter(rate_per_s=2, burst=3, clock=clock)
        self.assertEqual([rl.allow(child()) for _ in range(5)], [True, True, True, False, False])
        self.assertTrue(rl.allow(child("other")))           # separate bucket
        clock.t += 0.5                                       # +1 token at 2/s
        self.assertEqual([rl.allow(child()) for _ in range(2)], [True, False])

    def test_errors_and_stop_always_pass(self):
        rl = otlp_adapter.RateLimiter(rate_per_s=0, burst=1, sample=0.0, clock=FakeClock())
        (root,) = otlp_adapter.spans_from_otlp(otlp_batch(otlp_span("turn")))
        self.assertTrue(all(rl.allow(child(code=2)) for _ in range(10)))
        self.assertTrue(all(rl.allow(root) for _ in range(10)))
        self.assertFalse(rl.allow(child()))                 # sample=0 drops the rest

    def test_sampling_thins_ordinary_spans(self):
        rl = otlp_adapter.RateLimiter(rate_per_s=1e9, burst=1e9, sample=0.25,
                                      rng=random.Random(7), clock=FakeClock())
        kept = sum(rl.allow(child()) for _ in range(2000))
        self.assertTrue(350 < kept < 650, kept)


class ReceiverHttpTests(unittest.TestCase):
    def setUp(self):
        self.played = []
        cfg = otlp_adapter.settings({"otel": {"max_body_bytes": 4096, "rate_per_s": 1000, "burst": 1000}})
        self.receiver = otlp_adapter.Receiver(cfg, self.played.append)
        self.server = HTTPServer(("127.0.0.1", 0), otlp_adapter.make_handler(self.receiver))
        self.receiver.port = self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def post(self, body, headers=None, path="/v1/traces"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        conn.request("POST", path, body=body, headers=h)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read() or b"{}")

    def test_json_batch_is_played(self):
        body = json.dumps(otlp_batch(otlp_span("Bash", parent="ab"), otlp_span("turn"))).encode()
        status, out = self.post(body)
        self.assertEqual(status, 200)
        self.assertIn("partialSuccess", out)
        self.assertEqual([spans.slot(s) for s in self.played], ["PostToolUse", "Stop"])

    def test_gzip_body_is_accepted(self):
        body = gzip.compress(json.dumps(otlp_batch(otlp_span("Bash", parent="ab"))).encode())
        self.assertEqual(self.post(body, {"Content-Encoding": "gzip"})[0], 200)
        self.assertEqual(len(self.played), 1)

    def test_guards(self):
        ok = json.dumps(otlp_batch(otlp_span("Bash", parent="ab"))).encode()
        self.assertEqual(self.post(ok, {"Content-Type": "application/x-protobuf"})[0], 415)
        self.assertEqual(self.post(ok, {"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.post(ok, {"Host": "evil.example"})[0], 421)
        self.assertEqual(self.post(ok, path="/v1/metrics")[0], 404)
        self.assertEqual(self.post(b"x" * 5000)[0], 413)
        bomb = gzip.compress(b" " * 100_000)
        self.assertEqual(self.post(bomb, {"Content-Encoding": "gzip"})[0], 413)
        self.assertEqual(self.post(b"{not json")[0], 400)
        self.assertEqual(self.played, [])

    def test_logs_endpoint_plays_mapped_events(self):
        self.receiver.cfg["log_map"] = {"tool_decision": "Notification"}
        body = json.dumps(otlp_logs(log_record("tool_decision"), log_record("api_request"))).encode()
        self.assertEqual(self.post(body, path="/v1/logs")[0], 200)
        self.assertEqual([spans.slot(s) for s in self.played], ["Notification"])

    def test_docker_host_name_is_allowed(self):
        ok = json.dumps(otlp_batch(otlp_span("Bash", parent="ab"))).encode()
        self.assertEqual(self.post(ok, {"Host": f"host.docker.internal:{self.port}"})[0], 200)


if __name__ == "__main__":
    unittest.main()
