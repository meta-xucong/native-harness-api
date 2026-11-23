"""Configuration/startup checks do not contact a provider or a real Bridge."""
from contextlib import contextmanager
from dataclasses import replace
import json
from pathlib import Path
from email.message import Message
import tempfile
import unittest
from unittest.mock import Mock, patch

from native_harness_api.contracts import Binding, digest
from native_harness_api.node import NodePolicy, Runner
from native_harness_api.runtime import RuntimeConfig, main, node_tick
from native_harness_api.errors import ChannelError


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = RuntimeConfig("source", "ledger", "http://127.0.0.1:8787",
            Binding("binding", 1, "synthetic-model", "fake-model"), ("tenant", "key"), Path(self.tmp.name))

    def test_defaults_do_not_admit_tasks(self):
        self.config.validate()
        self.assertFalse(self.config.accepting_new)

    def test_configuration_requires_explicit_test_mode_and_adapter(self):
        data = {"source": "source", "ledger_instance": "ledger", "bridge_url": "http://127.0.0.1:8787",
                "binding": self.config.binding.wire(), "owner": ["tenant", "key"], "data_dir": self.tmp.name}
        path = Path(self.tmp.name) / "config.json"
        for extra in ({}, {"mode": "p1b_integration"}, {"mode": "p1b_integration", "adapter": "workbuddy"}):
            path.write_text(json.dumps({**data, **extra}))
            with self.assertRaises(ValueError):
                RuntimeConfig.load(path)
        path.write_text(json.dumps({**data, "mode": "p1b_integration", "adapter": "fake"}))
        self.assertEqual(RuntimeConfig.load(path), self.config)

    def test_non_synthetic_bindings_rejected(self):
        for binding in (Binding("b", 1, "gpt-5", "fake-model"), Binding("b", 1, "synthetic-model", "gpt-5")):
            with self.assertRaises(ValueError):
                replace(self.config, binding=binding).validate()

    def test_distinct_credential_names_no_literal_secrets(self):
        with self.assertRaises(ValueError):
            replace(self.config, node_token_env=self.config.source_token_env).validate()
        with self.assertRaises(ValueError):
            self.config.facade({})
        with self.assertRaises(ValueError):
            self.config.facade({self.config.source_token_env: "test-token-identical", self.config.facade_token_env: "test-token-identical"})

    def test_facade_can_be_built_without_creating_journal_or_contacting_bridge(self):
        self.config.facade({self.config.source_token_env: "test-only-source-token", self.config.facade_token_env: "test-only-facade-token"})
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [])

    def test_unbounded_timing_and_untrusted_origin_rejected(self):
        for change in ({"bridge_url": "http://external.invalid"}, {"wait_seconds": float("nan")},
                       {"poll_seconds": 0}, {"port": True}, {"accepting_new": 1}, {"data_dir": Path("relative")}):
            with self.subTest(change=change), self.assertRaises(Exception):
                replace(self.config, **change).validate()

    def test_single_owner_configuration(self):
        with self.assertRaises(ValueError):
            replace(self.config, owner=(("a", "b"), ("c", "d"))).validate()

    def test_frozen_route_checked_before_bridge_io(self):
        facade = self.config.facade({self.config.source_token_env: "test-only-source-token",
                                     self.config.facade_token_env: "test-only-facade-token"})
        for source, ledger in (("different-source", "ledger"), ("source", "different-ledger")):
            headers = Message()
            headers["Authorization"] = "Bearer test-only-facade-token"
            headers["X-Native-Source"] = source
            headers["X-Native-Ledger"] = ledger
            with self.assertRaises(ChannelError) as caught:
                facade.handle("POST", "/v1/chat/completions", headers, {})
            self.assertEqual(caught.exception.code, "FROZEN_ROUTE_MISMATCH")

    def runner(self, records):
        @contextmanager
        def locked():
            yield

        journal = Mock()
        journal.locked.side_effect = locked
        journal.records.return_value = records
        client = Mock()
        client.next_task.return_value = None
        policy = NodePolicy(self.config.source, self.config.ledger_instance,
                            frozenset({self.config.owner}), (self.config.binding,))
        return Runner(client, journal, None, policy=policy)

    def test_tick_reads_journal_once_before_ready_and_poll(self):
        runner = self.runner([])
        order = []
        runner.journal.records.side_effect = lambda: order.append("recover") or []
        runner.client.heartbeat.side_effect = lambda *_: order.append("ready")
        runner.client.next_task.side_effect = lambda: order.append("poll")
        self.assertEqual(node_tick(runner), {"outcome": "idle"})
        self.assertEqual(order, ["recover", "ready", "poll"])
        runner.journal.locked.assert_called_once_with()
        runner.client.heartbeat.assert_called_once_with("available", [digest(self.config.binding.wire())])

    def test_continuous_tick_only_waits_when_server_offers_support(self):
        for supports in (False, True):
            with self.subTest(supports=supports):
                runner = self.runner([])
                runner.client.task_wait_supported = supports
                self.assertEqual(node_tick(runner, wait_for_task=True), {"outcome": "idle"})
                expected = {"wait": True} if supports else {}
                runner.client.next_task.assert_called_once_with(**expected)

    def test_advertised_wait_returning_early_keeps_configured_delay(self):
        runner = self.runner([])
        runner.client.task_wait_supported = True
        config = Mock(poll_seconds=.25)
        config.runner.return_value = runner
        idle = {"outcome": "idle"}
        with patch.object(RuntimeConfig, "load", return_value=config), \
             patch("native_harness_api.runtime.node_tick", side_effect=[idle, idle, KeyboardInterrupt]), \
             patch("native_harness_api.runtime.time.monotonic", side_effect=[0, .01, .26, 2.27, 2.27]), \
             patch("native_harness_api.runtime.time.sleep") as sleep:
            self.assertEqual(main(["node", "--config", "fixture.json"]), 0)
        sleep.assert_called_once_with(.25)

    def test_heartbeat_does_not_clear_uncertain_journal(self):
        record = {"task": {"ledger_instance": self.config.ledger_instance, "identity": {"source": self.config.source}},
                  "result": {"evidence": "fixture"}, "acknowledged": True, "outcome": "succeeded", "liveness": "unknown"}
        runner = self.runner([record])
        self.assertEqual(node_tick(runner)["code"], "SLOT_QUARANTINED")
        runner.client.heartbeat.assert_called_once_with("attention", [])
        runner.client.next_task.assert_not_called()

    def test_recovery_survives_heartbeat_failure_and_never_admits(self):
        record = {"task": {"ledger_instance": self.config.ledger_instance, "identity": {"source": self.config.source}},
                  "result": {"evidence": "fixture"}, "acknowledged": False}
        runner = self.runner([record])
        runner.client.heartbeat.side_effect = ChannelError("harness_binding_unavailable", 422)
        with patch.object(runner, "_upload", return_value={"outcome": "succeeded"}) as upload:
            self.assertEqual(node_tick(runner)["outcome"], "succeeded")
        upload.assert_called_once_with(record)
        runner.client.heartbeat.assert_called_once_with("attention", [])
        runner.client.next_task.assert_not_called()


if __name__ == "__main__":
    unittest.main()
