from __future__ import annotations
import argparse
from datetime import date
from functools import partial
import importlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import unittest

DEFAULTS = [
    "test_api.ReadApi", "test_api.WriteApi.test_bad_body_types_are_400_not_500",
    "test_api.WriteApi.test_csrf_and_body_guards", "test_api.WriteApi.test_edits_go_to_hub_store_only",
    "test_api.WriteApi.test_every_write_route_leaves_bank_data_untouched", "test_api.WriteApi.test_goals",
    "test_api.WriteApi.test_plan_adopt_set_and_rollover", "test_api.WriteApi.test_recurring_marks",
    "test_api.WriteApi.test_rules_apply_and_delete",
    "test_planner_api.PlannerApi", "test_paysuggest.PaySuggestApi", "test_paysuggest.PickPaychecksApi", "test_trials.TrialApi",
    "test_truth.SubscriptionTotalsAgree", "test_truth.CancelledSubscriptions",
    "test_truth.Connections.test_picking_a_plan_on_the_screen_records_it_and_answers_with_the_cost",
    "test_truth.Connections.test_a_bad_plan_or_count_is_refused_and_keeps_the_old_plan",
    "test_truth.Connections.test_plan_changes_are_refused_cross_site",
    "test_truth.Connections.test_an_unknown_plan_still_adds_a_bank_with_the_warning_ticked",
    "test_truth.Connections.test_no_recorded_plan_means_add_a_bank_is_off_and_the_rest_stays_on",
    "test_truth.PlanNeedsSignIn",
    "test_views_ui.ViewsApi", "test_agent_api.Auth", "test_agent_api.Filters", "test_agent_api.ReadTools", "test_agent_api.PaycheckTools",
    "test_agent_api.OwnerStateReads", "test_agent_api.ReceiptCategories", "test_agent_api.PartialScopes",
    "test_agent_api.Writes", "test_agent_api.Untrusted", "test_agent_api.Limits.test_denied_call_shapes_are_audited",
    "test_agent_api.Limits.test_tools_lists_only_what_the_grant_covers",
    "test_agent_api.Limits.test_openapi_lists_exactly_the_tool_table",
    "test_agent_mcp.Stdio", "test_agent_mcp.Http", "test_agent_mcp.Grants", "test_agent_mcp.AuditRows", "test_agent_mcp.Untrusted",
    "test_agent_admin.RateSetting.test_moneyhub_agent_rate_sets_the_per_token_budget",
    "test_agent_admin.Admin.test_the_owner_can_issue_list_and_revoke_a_token",
    "test_agent_admin.Admin.test_issue_rejects_bad_labels_scopes_and_ttls",
    "test_agent_admin.Admin.test_an_agent_bearer_gets_no_owner_route",
    "test_agent_admin.Admin.test_audit_is_newest_first_pages_back_and_reports_the_chain",
]

def native_environment(cfg, reference, port):
    env = {key: value for key, value in os.environ.items() if not key.startswith("MONEYHUB_")}
    values = {
        "MONEYHUB_DATA_DIR": str(cfg.data_dir), "MONEYHUB_BANK_DB": str(cfg.bank_db),
        "MONEYHUB_PORT": str(port), "MONEYHUB_BIND": "127.0.0.1",
        "MONEYHUB_STATIC": str(reference / "moneyhub_oss/static"),
        "MONEYHUB_TODAY": os.environ.get("MONEYHUB_TODAY", date.today().isoformat()),
        "MONEYHUB_ORIGINS": ",".join(cfg.origins), "MONEYHUB_AGENT_RATE": str(cfg.agent_rate),
        "MONEYHUB_AGENT_AUDIT_DAYS": str(cfg.agent_audit_days), "MONEYHUB_PLUGINS": cfg.plugins,
        "MONEYHUB_PLUGIN_PYTHON": os.environ.get("MONEYHUB_PLUGIN_PYTHON"),
        "MONEYHUB_BANK_SOURCE": cfg.bank_source, "MONEYHUB_NO_AUTH": "1" if cfg.no_auth else None,
        "MONEYHUB_LINK_HELPER": cfg.link_helper_env,
    }
    for field in ("password", "password_hash", "pin"):
        values["MONEYHUB_" + field.upper()] = getattr(cfg, field, None)
    env.update({key: value for key, value in values.items() if value is not None})
    return env


def wait_native(process, address):
    until = time.monotonic() + 20
    while True:
        if process.poll() is not None:
            raise RuntimeError("native startup failed: " + process.stderr.read().decode()[-1500:])
        try:
            with socket.create_connection(address, timeout=.2):
                return
        except OSError:
            if time.monotonic() > until:
                raise TimeoutError("native startup")
            time.sleep(.05)


class Native:
    def __init__(self, reference, binary, original, cfg):
        self.reference = original(cfg)
        self.app = self.reference.app
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.server_address = ("127.0.0.1", port)
        self.proc = subprocess.Popen([str(binary), "serve"], env=native_environment(cfg, reference, port),
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        wait_native(self.proc, self.server_address)

    def serve_forever(self):
        pass

    def shutdown(self):
        self.proc.terminate()
        self.proc.wait(timeout=10)

    def server_close(self):
        self.proc.stderr.close()
        self.reference.server_close()


def native_factory(reference, binary, original):
    return partial(Native, reference, binary, original)


def retarget_mcp(imported, binary, reference):
    def run_stdio(self, messages, token=None, token_file=None, extra=()):
        env = self.stdio_env()
        if token is not None:
            env["MONEYHUB_AGENT_TOKEN"] = token
        if token_file is not None:
            env["MONEYHUB_AGENT_TOKEN_FILE"] = str(token_file)
        return subprocess.run([str(binary), "mcp", "--stdio", *extra], input=messages, text=True,
                              capture_output=True, env=env, cwd=reference, timeout=30)
    imported.McpCase.run_stdio = run_stdio


def selected_suite(names, binary, reference):
    suite = unittest.TestSuite()
    for name in names:
        module, _, label = name.partition(".")
        imported = importlib.import_module("tests." + module)
        if binary and module == "test_agent_mcp":
            retarget_mcp(imported, binary, reference)
        suite.addTests(unittest.defaultTestLoader.loadTestsFromName(label, imported))
    return suite


def atomic_suite():
    from tests.test_agent_api import AgentCase
    class AtomicAudit(AgentCase):
        def test_audit_failure_rolls_back_note_and_feedback(self):
            target=self.hub.execute("SELECT transaction_id FROM txn_overrides LIMIT 1").fetchone()
            tid=target[0] if target else self.api.money.conn.execute("SELECT transaction_id FROM transactions WHERE pending=0 LIMIT 1").fetchone()[0]
            before=[tuple(r) for r in self.hub.execute("SELECT * FROM txn_overrides WHERE transaction_id=?",(tid,))]
            count=self.hub.execute("SELECT count(*) FROM feedback").fetchone()[0]
            tok=self.issue("atomic",[("transactions","write")])
            self.hub.execute("CREATE TRIGGER synthetic_audit_failure BEFORE INSERT ON agent_audit BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
            try:
                status,body,_=self.call(tok["token"],"add_note",{"transaction_id":tid,"note":"synthetic should roll back"})
                self.assertEqual(status,500,body)
                self.assertEqual([tuple(r) for r in self.hub.execute("SELECT * FROM txn_overrides WHERE transaction_id=?",(tid,))],before)
                self.assertEqual(self.hub.execute("SELECT count(*) FROM feedback").fetchone()[0],count)
            finally:self.hub.execute("DROP TRIGGER synthetic_audit_failure")
        def test_audit_failure_rolls_back_saved_view_and_revision(self):
            self.assertEqual(self.req("GET","/api/views")[0],200)
            before=self.hub.execute("SELECT count(*) FROM view_revisions").fetchone()[0]
            tok=self.issue("atomic-view",[("views","write")])
            self.hub.execute("CREATE TRIGGER synthetic_view_audit_failure BEFORE INSERT ON agent_audit BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
            layout={"version":1,"pages":[{"id":"home","title":"Synthetic","cards":[]}]}
            try:
                status,body,_=self.call(tok["token"],"set_view",{"id":"atomic-test","layout":layout})
                self.assertEqual(status,500,body)
                self.assertIsNone(self.hub.execute("SELECT id FROM views WHERE id='atomic-test'").fetchone())
                self.assertEqual(self.hub.execute("SELECT count(*) FROM view_revisions").fetchone()[0],before)
            finally:self.hub.execute("DROP TRIGGER synthetic_view_audit_failure")
    return unittest.defaultTestLoader.loadTestsFromTestCase(AtomicAudit)


def source_suite():
    from tests.test_api import ServerCase
    class PublicSourceTags(ServerCase):
        def test_model_confidence_and_user_sources_keep_public_meaning(self):
            api = self.srv.app.hub
            target = next(t for t in api.data()['txns'] if t['amount_cents'] < 0)
            tid, key = target['transaction_id'], target['merchant_key']
            for source, confidence, confirmed in [('model', .3, 0), ('model', .9, 0),
                                                   ('model', .3, 1), ('user', .3, 0)]:
                with self.subTest(source=source, confidence=confidence, confirmed=confirmed):
                    api.hub.execute('INSERT INTO merchants(merchant_key,category,source,confidence,confirmed,updated_at) '
                                    "VALUES(?,?,?,?,?,'2030-06-15T00:00:00+00:00') ON CONFLICT(merchant_key) DO UPDATE SET "
                                    'category=excluded.category,source=excluded.source,'
                                    'confidence=excluded.confidence,confirmed=excluded.confirmed',
                                    (key, 'dining.coffee', source, confidence, confirmed))
                    api._bump()
                    path = '/api/transactions/' + tid
                    expected_status, expected = api.handle('GET', path, {}, None)
                    status, actual, _ = self.req('GET', path)
                    self.assertEqual(status, expected_status)
                    for field in ('category', 'category_source', 'confirmed', 'amount_cents', 'spend'):
                        self.assertEqual(actual.get(field), expected.get(field), field)
            self.assertEqual(self.money_db.read_bytes(), self.money_sha)
    return unittest.defaultTestLoader.loadTestsFromTestCase(PublicSourceTags)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--rust", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("tests", nargs="*")
    args = parser.parse_args()
    reference = args.reference.resolve()
    binary = args.rust.resolve() if args.rust else None
    sys.path.insert(0, str(reference))
    sys.modules.pop("tests", None)
    from moneyhub_oss import server
    if binary:
        server.make_server = native_factory(reference, binary, server.make_server)
    suite = selected_suite(args.tests or DEFAULTS, binary, reference)
    if not args.tests:
        suite.addTests(atomic_suite())
        suite.addTests(source_suite())
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    payload = {"native": str(binary), "tests": result.testsRun, "failures": len(result.failures),
               "errors": len(result.errors), "skips": len(result.skipped),
               "failed_ids": [test.id() for test, _ in result.failures + result.errors]}
    args.out.write_text(json.dumps(payload, indent=2) + "\n")
    return not result.wasSuccessful()


if __name__ == "__main__":
    raise SystemExit(main())
