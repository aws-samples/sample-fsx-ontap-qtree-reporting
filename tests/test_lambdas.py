import io
import json
import os
import ssl
import sys
import unittest
import urllib.error
import urllib.parse
from contextlib import redirect_stdout
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import configurator
import reporter

TEST_PASSWORD = "test-only-password"  # nosec B105
TEST_SECRET_ARN = "arn:aws:secretsmanager:eu-central-1:111122223333:secret:test"  # nosec B105
READER_PASSWORD = "reader-only-test-password"  # nosec B105
MGMT_HOST = "management.fs-1.fsx.eu-central-1.amazonaws.com"
RESPONSE_URL = "https://cfn-response.example.invalid/response"


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class FakeHttp:
    """Stands in for urllib.request.urlopen and records every request.

    routes maps (method, path) or (method, path, query) to a list of
    (status, body) answers; the last answer repeats.
    """

    def __init__(self, routes):
        self.routes = {key: list(value) for key, value in routes.items()}
        self.requests = []

    def __call__(self, request, timeout=None, context=None):
        url = urllib.parse.urlsplit(request.full_url)
        method = request.get_method()
        data = json.loads(request.data) if request.data else None
        self.requests.append((method, url.netloc, url.path, url.query, data))
        answers = self.routes.get((method, url.path, url.query)) or self.routes.get(
            (method, url.path)
        )
        if answers is None:
            raise AssertionError(f"unexpected request {method} {request.full_url}")
        status, body = answers.pop(0) if len(answers) > 1 else answers[0]
        content = json.dumps(body).encode() if body is not None else b""
        if status >= 400:
            raise urllib.error.HTTPError(
                request.full_url, status, "error", {}, io.BytesIO(content)
            )
        return FakeResponse(content)

    def cfn_response(self):
        bodies = [data for method, _, path, _, data in self.requests if method == "PUT"]
        if len(bodies) != 1:
            raise AssertionError(f"expected one CloudFormation response, got {bodies}")
        return bodies[0]


def lambda_context(remaining_ms=900_000):
    return type(
        "Context",
        (),
        {
            "log_stream_name": "stream",
            "get_remaining_time_in_millis": lambda self: remaining_ms,
        },
    )()


def ontap_api(module=None):
    with patch.dict(os.environ, {"AWS_REGION": "eu-central-1"}):
        if module is reporter:
            return reporter.OntapReadClient(
                MGMT_HOST, "qtree-reporter", READER_PASSWORD, reporter._regional_ca()
            )
        return configurator.OntapApi(
            MGMT_HOST, "fsxadmin", TEST_PASSWORD, configurator._regional_ca()
        )


class FakeOntap:
    def __init__(self):
        self.calls = []
        self.policy_created = False

    def list_all(self, path, params=None):
        if path == "/api/protocols/nfs/export-policies":
            if self.policy_created:
                return [{"name": "linux-clients", "id": 42}]
            return []
        if path == "/api/protocols/nfs/export-policies/42/rules":
            return []
        if path == "/api/storage/qtrees":
            return [
                {
                    "svm": {"name": "files"},
                    "volume": {"name": "data"},
                    "name": "engineering",
                    "id": 1,
                    "security_style": "ntfs",
                    "unix_permissions": 777,
                    "export_policy": {"name": "default"},
                    "_links": {
                        "self": {"href": "/api/storage/qtrees/volume-uuid/1"}
                    },
                }
            ]
        if path == "/api/storage/quota/rules":
            return []
        if path == "/api/storage/quota/reports":
            return [
                {
                    "type": "tree",
                    "svm": {"name": "files"},
                    "volume": {"name": "data"},
                    "qtree": {"name": "engineering", "id": 1},
                    "space": {
                        "hard_limit": 20 * reporter.GIB,
                        "soft_limit": 18 * reporter.GIB,
                        "used": {
                            "total": 2 * reporter.GIB,
                            "hard_limit_percent": 10,
                        },
                    },
                }
            ]
        raise AssertionError(path)

    def request(self, method, path, params=None, body=None):
        self.calls.append((method, path, params, body))
        if method == "GET" and path.startswith("/api/storage/volumes/"):
            return {
                "quota": {"state": "off"},
                "nas": {"export_policy": {"name": "default"}},
            }
        return {}

    def request_and_wait(self, method, path, params=None, body=None):
        self.calls.append((method, path, params, body))
        if method == "POST" and path == "/api/protocols/nfs/export-policies":
            self.policy_created = True
        return {}


class DefinitionsTest(unittest.TestCase):
    def test_normalizes_valid_definitions(self):
        result = configurator._definitions(
            [
                {
                    "qtree": "engineering",
                    "quota_gib": "20",
                    "owner_uid": "1001",
                    "owner_gid": "1001",
                }
            ]
        )
        self.assertEqual(20, result[0]["quota_gib"])
        self.assertEqual(1001, result[0]["owner_uid"])

    def test_rejects_duplicate_qtrees(self):
        definitions = [
            {"qtree": "team", "quota_gib": 1, "owner_uid": 1001, "owner_gid": 1001},
            {"qtree": "TEAM", "quota_gib": 1, "owner_uid": 1002, "owner_gid": 1002},
        ]
        with self.assertRaisesRegex(ValueError, "unique"):
            configurator._definitions(definitions)

    def test_rejects_invalid_unix_owner_id(self):
        definitions = [
            {"qtree": "team", "quota_gib": 1, "owner_uid": -1, "owner_gid": 1001}
        ]
        with self.assertRaisesRegex(ValueError, "unsigned 32-bit"):
            configurator._definitions(definitions)

    def test_qtrees_may_share_a_unix_owner(self):
        definitions = [
            {"qtree": "one", "quota_gib": 1, "owner_uid": 1001, "owner_gid": 1001},
            {"qtree": "two", "quota_gib": 2, "owner_uid": 1001, "owner_gid": 1001},
        ]
        result = configurator._definitions(definitions)
        self.assertEqual(["one", "two"], [item["qtree"] for item in result])
        self.assertEqual({(1001, 1001)}, {(i["owner_uid"], i["owner_gid"]) for i in result})


SUPPORTED_REGIONS = ["ap-southeast-1", "eu-central-1", "eu-west-1", "us-east-1"]


class CertificateTest(unittest.TestCase):
    def test_supported_regions_match_in_both_handlers(self):
        self.assertEqual(SUPPORTED_REGIONS, sorted(reporter.FSX_CA_BUNDLES))
        self.assertEqual(reporter.FSX_CA_BUNDLES, configurator.FSX_CA_BUNDLES)

    def test_clients_require_certificate_and_hostname_validation(self):
        for region in SUPPORTED_REGIONS:
            with patch.dict(os.environ, {"AWS_REGION": region}, clear=True):
                clients = (
                    reporter.OntapReadClient(
                        "example.invalid", "user", "password", reporter._regional_ca()
                    ),
                    configurator.OntapApi(
                        "example.invalid",
                        "user",
                        "password",
                        configurator._regional_ca(),
                    ),
                )
            for client in clients:
                self.assertTrue(client.ssl_context.check_hostname)
                self.assertEqual(ssl.CERT_REQUIRED, client.ssl_context.verify_mode)

    def test_rejects_non_https_urls(self):
        for module in (reporter, configurator):
            for url in ("http://example.invalid", "file:///etc/passwd"):
                with self.assertRaisesRegex(ValueError, "https"):
                    module._require_https(url)

    def test_rejects_region_without_embedded_fsx_ca_bundle(self):
        with patch.dict(os.environ, {"AWS_REGION": "us-west-2"}, clear=True):
            for module in (reporter, configurator):
                with self.assertRaisesRegex(RuntimeError, "supported Regions"):
                    module._regional_ca()


class CredentialsTest(unittest.TestCase):
    def _load(self, module, secret):
        class FakeSecrets:
            def get_secret_value(self, SecretId):
                return {"SecretString": json.dumps(secret)}

        with patch.object(module, "_aws_client", return_value=FakeSecrets()):
            return module._load_credentials(TEST_SECRET_ARN)

    def test_requires_username_and_password(self):
        for module in (reporter, configurator):
            self.assertEqual(
                ("reader", TEST_PASSWORD),
                self._load(module, {"username": "reader", "password": TEST_PASSWORD}),
            )
            for secret in ({"password": TEST_PASSWORD}, {"username": "reader"}):
                with self.assertRaisesRegex(ValueError, "username"):
                    self._load(module, secret)


class ReadOnlyAccountTest(unittest.TestCase):
    class AccountFake:
        def __init__(self, accounts):
            self.accounts = accounts
            self.calls = []

        def list_all(self, path, params=None):
            if path != "/api/security/accounts":
                raise AssertionError(path)
            return self.accounts

        def request_and_wait(self, method, path, params=None, body=None):
            self.calls.append((method, path, body))
            return {}

    def test_creates_read_only_http_password_account(self):
        client = self.AccountFake([])
        changes = configurator.ensure_read_only_account(
            client, username="qtree-reporter", password=TEST_PASSWORD
        )
        self.assertEqual(["created read-only ONTAP account qtree-reporter"], changes)
        self.assertEqual(
            [
                (
                    "POST",
                    "/api/security/accounts",
                    {
                        "name": "qtree-reporter",
                        "password": TEST_PASSWORD,
                        "role": {"name": "fsxadmin-readonly"},
                        "applications": [
                            {"application": "http", "authentication_methods": ["password"]}
                        ],
                    },
                )
            ],
            client.calls,
        )

    def test_existing_read_only_account_is_unchanged(self):
        client = self.AccountFake(
            [
                {
                    "name": "qtree-reporter",
                    "role": {"name": "fsxadmin-readonly"},
                    "applications": configurator.READ_ONLY_APPLICATIONS,
                }
            ]
        )
        self.assertEqual(
            [],
            configurator.ensure_read_only_account(
                client, username="qtree-reporter", password=TEST_PASSWORD
            ),
        )
        self.assertEqual([], client.calls)

    def test_rejects_existing_account_with_other_role(self):
        client = self.AccountFake(
            [{"name": "qtree-reporter", "role": {"name": "fsxadmin"}, "applications": []}]
        )
        with self.assertRaisesRegex(RuntimeError, "fsxadmin-readonly"):
            configurator.ensure_read_only_account(
                client, username="qtree-reporter", password=TEST_PASSWORD
            )


class ReconcileTest(unittest.TestCase):
    def test_creates_missing_objects_and_leaves_existing_qtree(self):
        client = FakeOntap()
        definitions = [
            {
                "qtree": "engineering",
                "quota_gib": 20,
                "owner_uid": 1001,
                "owner_gid": 1001,
            },
            {
                "qtree": "finance",
                "quota_gib": 10,
                "owner_uid": 1002,
                "owner_gid": 1002,
            },
        ]
        with redirect_stdout(io.StringIO()):
            result = configurator.reconcile_ontap(
                client,
                svm_name="files",
                volume_name="data",
                volume_uuid="volume-uuid",
                export_policy_name="linux-clients",
                nfs_client_cidr="10.0.0.0/16",
                definitions=definitions,
            )

        # Policy, rule, finance qtree, 2 quota rules, assignment, quotas on.
        self.assertEqual(7, result["change_count"])
        post_paths = [
            path for method, path, _, _ in client.calls if method == "POST"
        ]
        self.assertIn("/api/protocols/nfs/export-policies", post_paths)
        self.assertIn(
            "/api/protocols/nfs/export-policies/42/rules", post_paths
        )
        self.assertIn("/api/storage/quota/rules", post_paths)
        qtree_posts = [
            body
            for method, path, _, body in client.calls
            if method == "POST" and path == "/api/storage/qtrees"
        ]
        self.assertEqual(
            [
                {
                    "svm": {"name": "files"},
                    "volume": {"name": "data"},
                    "name": "finance",
                    "security_style": "unix",
                    "unix_permissions": 750,
                    "export_policy": {"name": "linux-clients"},
                    "user": {"id": 1002},
                    "group": {"id": 1002},
                }
            ],
            qtree_posts,
        )
        # The existing engineering qtree differs from the template but is
        # not patched: the configurator is create-only.
        self.assertNotIn(
            "/api/storage/qtrees/volume-uuid/1",
            [path for _, path, _, _ in client.calls],
        )
        self.assertIn(
            (
                "PATCH",
                "/api/storage/volumes/volume-uuid",
                None,
                {
                    "nas": {
                        "export_policy": {"name": "linux-clients"}
                    }
                },
            ),
            client.calls,
        )
        self.assertIn(
            (
                "PATCH",
                "/api/storage/volumes/volume-uuid",
                None,
                {"quota": {"enabled": True}},
            ),
            client.calls,
        )

    def _reconcile_with_quotas_on(self, rules):
        class QuotasOnFake(FakeOntap):
            def list_all(self, path, params=None):
                if path == "/api/storage/quota/rules":
                    return rules
                return super().list_all(path, params)

            def request(self, method, path, params=None, body=None):
                if method == "GET" and path.startswith("/api/storage/volumes/"):
                    self.calls.append((method, path, params, body))
                    return {"quota": {"state": "on"},
                            "nas": {"export_policy": {"name": "linux-clients"}}}
                return super().request(method, path, params, body)

        client = QuotasOnFake()
        result = configurator.reconcile_ontap(
            client,
            svm_name="files",
            volume_name="data",
            volume_uuid="volume-uuid",
            export_policy_name="linux-clients",
            nfs_client_cidr="10.0.0.0/16",
            definitions=[{"qtree": "engineering", "quota_gib": 20,
                          "owner_uid": 1000, "owner_gid": 1000}],
        )
        quota_patches = [
            body["quota"] for method, _, _, body in client.calls
            if method == "PATCH" and body and "quota" in body
        ]
        return result, quota_patches

    def test_quotas_already_on_are_reinitialized_after_a_new_rule(self):
        result, quota_patches = self._reconcile_with_quotas_on([])
        self.assertEqual([{"enabled": False}, {"enabled": True}], quota_patches)
        self.assertEqual(
            ["created quota rule for engineering", "disabled quotas for policy refresh",
             "enabled quotas"],
            result["changes"][-3:],
        )

    def test_quotas_already_on_without_new_rules_are_left_on(self):
        rule = {"type": "tree", "qtree": {"name": "engineering"},
                "space": {"hard_limit": 20 * configurator.GIB,
                          "soft_limit": 18 * configurator.GIB}}
        result, quota_patches = self._reconcile_with_quotas_on([rule])
        self.assertEqual([], quota_patches)
        self.assertNotIn("enabled quotas", result["changes"])

    def test_matching_quota_rule_with_extra_space_keys_is_not_patched(self):
        class QuotaFake(FakeOntap):
            def list_all(self, path, params=None):
                if path == "/api/storage/quota/rules":
                    return [
                        {
                            "type": "tree",
                            "qtree": {"name": "engineering"},
                            # ONTAP may echo more than hard_limit/soft_limit.
                            "space": {
                                "hard_limit": 20 * configurator.GIB,
                                "soft_limit": 18 * configurator.GIB,
                                "used": {"total": 0},
                            },
                            "_links": {
                                "self": {
                                    "href": "/api/storage/quota/rules/rule-1"
                                }
                            },
                        }
                    ]
                return super().list_all(path, params)

        client = QuotaFake()
        definitions = [
            {
                "qtree": "engineering",
                "quota_gib": 20,
                "owner_uid": 1001,
                "owner_gid": 1001,
            }
        ]
        with redirect_stdout(io.StringIO()):
            configurator.reconcile_ontap(
                client,
                svm_name="files",
                volume_name="data",
                volume_uuid="volume-uuid",
                export_policy_name="linux-clients",
                nfs_client_cidr="10.0.0.0/16",
                definitions=definitions,
            )
        self.assertNotIn(
            "/api/storage/quota/rules/rule-1",
            [path for _, path, _, _ in client.calls],
        )

    def test_existing_export_rules_are_left_unchanged(self):
        class ExportRuleFake(FakeOntap):
            def list_all(self, path, params=None):
                if path == "/api/protocols/nfs/export-policies":
                    return [{"name": "linux-clients", "id": 42}]
                if path == "/api/protocols/nfs/export-policies/42/rules":
                    return [{"index": 1}, {"index": 2}]
                return super().list_all(path, params)

        client = ExportRuleFake()
        changes = []
        configurator._ensure_export_policy(
            client,
            svm_name="files",
            policy_name="linux-clients",
            client_cidr="10.0.0.0/16",
            changes=changes,
        )
        self.assertEqual([], client.calls)
        self.assertEqual([], changes)


class ReportingTest(unittest.TestCase):
    def test_correlates_qtrees_and_quota_reports(self):
        client = FakeOntap()
        records = reporter.qtree_usage_records(
            client, svm_name="files", volume_name="data"
        )
        self.assertEqual(1, len(records))
        self.assertEqual(2 * reporter.GIB, records[0]["used_bytes"])
        self.assertEqual(2.0, records[0]["used_gib"])
        self.assertTrue(records[0]["quota_report_found"])

    def test_matches_reports_by_qtree_id_not_name(self):
        class CaseFake(FakeOntap):
            def list_all(self, path, params=None):
                if path == "/api/storage/qtrees":
                    return [{"name": "Team", "id": 1}, {"name": "team", "id": 2}]
                if path == "/api/storage/quota/reports":
                    self.report_params = params
                    return [
                        {"type": "tree", "qtree": {"name": "team", "id": 2},
                         "space": {"hard_limit": 2 * reporter.GIB, "used": {"total": 7}}},
                        {"type": "tree", "qtree": {"name": "Team", "id": 1},
                         "space": {"hard_limit": 1 * reporter.GIB, "used": {"total": 5}}},
                    ]
                return super().list_all(path, params)

        client = CaseFake()
        records = reporter.qtree_usage_records(client, svm_name="files", volume_name="data")
        self.assertEqual(
            [("Team", 5, reporter.GIB), ("team", 7, 2 * reporter.GIB)],
            [(r["qtree"], r["used_bytes"], r["hard_limit_bytes"]) for r in records],
        )
        self.assertEqual(reporter.QUOTA_REPORT_FIELDS, client.report_params["fields"])

    def test_report_output_is_structured_json(self):
        client = FakeOntap()
        output = io.StringIO()
        with redirect_stdout(output):
            count = reporter.report_usage(
                client,
                svm_name="files",
                volume_name="data",
                publish_metrics=False,
                metric_namespace=reporter.DEFAULT_METRIC_NAMESPACE,
            )
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(1, count)
        self.assertEqual("qtree_usage", events[0]["event_type"])
        self.assertNotIn("_aws", events[0])
        self.assertEqual("qtree_usage_summary", events[-1]["event_type"])

    def _report(self, qtrees, reports):
        where = {"svm": {"name": "files"}, "volume": {"name": "data"}}
        qtrees = [{**where, **q} for q in qtrees]
        reports = [{**where, **r} for r in reports]

        class Fake(FakeOntap):
            def list_all(self, path, params=None):
                return {"/api/storage/qtrees": qtrees,
                        "/api/storage/quota/reports": reports}[path]

        output = io.StringIO()
        error = None
        with redirect_stdout(output):
            try:
                reporter.report_usage(
                    Fake(),
                    file_system_id="fs-1",
                    svm_name="files",
                    volume_name="data",
                    publish_metrics=True,
                    metric_namespace=reporter.DEFAULT_METRIC_NAMESPACE,
                )
            except RuntimeError as raised:
                error = raised
        return [json.loads(line) for line in output.getvalue().splitlines()], error

    def test_run_without_qtrees_fails(self):
        events, error = self._report([], [])
        self.assertRegex(str(error), "No qtrees found in volume data of SVM files")
        self.assertEqual(
            {"event_type": "qtree_usage_summary", "file_system_id": "fs-1",
             "qtree_count": 0, "quota_report_count": 0,
             "qtrees_without_quota_report_count": 0, "svm": "files",
             "volume": "data", "volume_count": 0, "volumes": [],
             "volumes_omitted": 0, "volumes_without_quota_report_count": 0},
            events[-1],
        )

    def test_run_without_any_quota_report_fails(self):
        # Quotas off: ONTAP lists the qtrees but returns no tree reports.
        events, error = self._report(
            [{"name": "a", "id": 1}, {"name": "b", "id": 2}], []
        )
        self.assertRegex(str(error), "quotas are on")
        self.assertEqual(
            ["a", "b"], events[-1]["volumes"][0]["qtrees_without_quota_report"]
        )
        self.assertEqual(0, events[-1]["quota_report_count"])

    def test_one_missing_report_and_a_soft_only_quota_still_succeed(self):
        events, error = self._report(
            [{"name": "hard", "id": 1}, {"name": "none", "id": 2}, {"name": "soft", "id": 3}],
            [
                {"type": "tree", "qtree": {"name": "hard", "id": 1},
                 "space": {"hard_limit": 10, "soft_limit": 9,
                           "used": {"total": 5, "hard_limit_percent": 50}}},
                {"type": "tree", "qtree": {"name": "soft", "id": 3},
                 "space": {"soft_limit": 9, "used": {"total": 4}}},
            ],
        )
        self.assertIsNone(error)
        by_name = {e["qtree"]: e for e in events if e["event_type"] == "qtree_usage"}
        self.assertFalse(by_name["none"]["quota_report_found"])
        self.assertIsNone(by_name["none"]["used_bytes"])
        self.assertNotIn("_aws", by_name["none"])
        soft = by_name["soft"]
        self.assertTrue(soft["quota_report_found"])
        self.assertIsNone(soft["hard_limit_bytes"])
        self.assertIsNone(soft["hard_limit_percent"])
        self.assertEqual(
            ["UsedBytes", "SoftLimitBytes"],
            [m["Name"] for m in soft["_aws"]["CloudWatchMetrics"][0]["Metrics"]],
        )
        self.assertEqual(
            {"qtree_count": 3, "quota_report_count": 2,
             "qtrees_without_quota_report_count": 1},
            {k: events[-1][k] for k in ("qtree_count", "quota_report_count",
                                        "qtrees_without_quota_report_count")},
        )
        self.assertEqual(["none"], events[-1]["volumes"][0]["qtrees_without_quota_report"])

    def test_report_output_can_publish_cloudwatch_metrics(self):
        client = FakeOntap()
        output = io.StringIO()
        with redirect_stdout(output):
            reporter.report_usage(
                client,
                file_system_id="fs-1",
                svm_name="files",
                volume_name="data",
                publish_metrics=True,
                metric_namespace="Example/FSxONTAP",
            )
        event = json.loads(output.getvalue().splitlines()[0])
        directive = event["_aws"]["CloudWatchMetrics"][0]

        self.assertEqual("Example/FSxONTAP", directive["Namespace"])
        self.assertEqual(
            [["FileSystemId", "SVM", "Volume", "Qtree"]], directive["Dimensions"]
        )
        self.assertEqual(
            ("fs-1", "files", "data", "engineering"),
            (event["FileSystemId"], event["SVM"], event["Volume"], event["Qtree"]),
        )
        self.assertEqual(2 * reporter.GIB, event["UsedBytes"])
        self.assertEqual(10, event["HardLimitPercent"])
        self.assertEqual(
            ["UsedBytes", "HardLimitBytes", "SoftLimitBytes", "HardLimitPercent"],
            [metric["Name"] for metric in directive["Metrics"]],
        )


def tree(svm, volume, name, qtree_id, used=None):
    """A qtree record, and its quota report when used is set."""
    where = {"svm": {"name": svm}, "volume": {"name": volume}}
    qtree = {**where, "name": name, "id": qtree_id}
    report = None
    if used is not None:
        report = {**where, "type": "tree", "qtree": {"name": name, "id": qtree_id},
                  "space": {"hard_limit": 100, "used": {"total": used}}}
    return qtree, report


class FleetOntap:
    """Two SVMs, three volumes; qtree ID 1 exists in every volume.

    Quotas are off on archive/cold, so it has qtrees but no reports. Like
    ONTAP, list_all applies the svm.name and volume.name filters.
    """

    TREES = [
        tree("files", "data", "engineering", 1, used=10),
        tree("files", "data", "finance", 2, used=20),
        tree("files", "projects", "alpha", 1, used=30),
        tree("archive", "cold", "old", 1),
        tree("archive", "cold", "older", 2),
        # ID 0 is the volume itself and never reported.
        tree("files", "data", "", 0, used=99),
    ]

    def __init__(self, trees=None):
        self.trees = self.TREES if trees is None else trees
        self.params = {}

    def list_all(self, path, params=None):
        self.params[path] = dict(params)
        records = {
            "/api/storage/qtrees": [q for q, _ in self.trees],
            "/api/storage/quota/reports": [r for _, r in self.trees if r],
        }[path]
        return [
            r for r in records
            if params.get("svm.name", r["svm"]["name"]) == r["svm"]["name"]
            and params.get("volume.name", r["volume"]["name"]) == r["volume"]["name"]
        ]


def run_report(client, svm_name, volume_name, publish_metrics=True, deadline=float("inf")):
    output = io.StringIO()
    error = None
    with redirect_stdout(output):
        try:
            reporter.report_usage(
                client,
                file_system_id="fs-1",
                svm_name=svm_name,
                volume_name=volume_name,
                publish_metrics=publish_metrics,
                metric_namespace=reporter.DEFAULT_METRIC_NAMESPACE,
                deadline=deadline,
            )
        except (RuntimeError, TimeoutError) as raised:
            error = raised
    events = [json.loads(line) for line in output.getvalue().splitlines()]
    return [e for e in events if e["event_type"] == "qtree_usage"], events[-1] if events else None, error


class ScopeTest(unittest.TestCase):
    def test_each_scope_filters_the_ontap_calls_and_reports_its_qtrees(self):
        cases = [
            ("files", "data", {"svm.name": "files", "volume.name": "data"},
             [("files", "data", "engineering"), ("files", "data", "finance")]),
            ("files", "", {"svm.name": "files"},
             [("files", "data", "engineering"), ("files", "data", "finance"),
              ("files", "projects", "alpha")]),
            ("", "", {},
             [("archive", "cold", "old"), ("archive", "cold", "older"),
              ("files", "data", "engineering"), ("files", "data", "finance"),
              ("files", "projects", "alpha")]),
        ]
        for svm_name, volume_name, scope, expected in cases:
            with self.subTest(svm=svm_name, volume=volume_name):
                client = FleetOntap()
                usage, summary, error = run_report(client, svm_name, volume_name)
                self.assertIsNone(error)
                self.assertEqual(expected, [(e["svm"], e["volume"], e["qtree"]) for e in usage])
                self.assertEqual(
                    {"/api/storage/qtrees": {**scope, "fields": reporter.QTREE_FIELDS},
                     "/api/storage/quota/reports": {
                         **scope, "type": "tree", "fields": reporter.QUOTA_REPORT_FIELDS}},
                    client.params,
                )
                self.assertEqual(svm_name or None, summary["svm"])
                self.assertEqual(volume_name or None, summary["volume"])
                self.assertEqual("fs-1", summary["file_system_id"])

    def test_same_qtree_id_in_two_volumes_gets_its_own_report(self):
        usage, _, _ = run_report(FleetOntap(), "files", "")
        self.assertEqual(
            {("data", "engineering"): 10, ("data", "finance"): 20, ("projects", "alpha"): 30},
            {(e["volume"], e["qtree"]): e["used_bytes"] for e in usage},
        )

    def test_volume_with_quotas_off_is_listed_but_does_not_fail_the_run(self):
        usage, summary, error = run_report(FleetOntap(), "", "")
        self.assertIsNone(error)
        self.assertEqual(
            {"qtree_count": 5, "quota_report_count": 3,
             "qtrees_without_quota_report_count": 2, "volume_count": 3,
             "volumes_without_quota_report_count": 1, "volumes_omitted": 0},
            {k: summary[k] for k in ("qtree_count", "quota_report_count",
                                     "qtrees_without_quota_report_count", "volume_count",
                                     "volumes_without_quota_report_count", "volumes_omitted")},
        )
        self.assertEqual(
            [{"svm": "archive", "volume": "cold", "qtree_count": 2, "quota_report_count": 0,
              "qtrees_without_quota_report": ["old", "older"]},
             {"svm": "files", "volume": "data", "qtree_count": 2, "quota_report_count": 2,
              "qtrees_without_quota_report": []},
             {"svm": "files", "volume": "projects", "qtree_count": 1, "quota_report_count": 1,
              "qtrees_without_quota_report": []}],
            summary["volumes"],
        )
        cold = [e for e in usage if e["volume"] == "cold"]
        self.assertEqual([False, False], [e["quota_report_found"] for e in cold])
        self.assertTrue(all("_aws" not in e for e in cold))

    def test_scope_without_any_quota_report_fails(self):
        _, summary, error = run_report(FleetOntap(), "archive", "")
        self.assertRegex(str(error), "No qtree in SVM archive has a tree quota report")
        self.assertEqual(2, summary["qtree_count"])
        _, _, error = run_report(FleetOntap(trees=[]), "", "")
        self.assertRegex(str(error), "No qtrees found in file system fs-1")

    def test_volume_without_svm_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "VOLUME_NAME needs SVM_NAME"):
            reporter.qtree_usage_records(FleetOntap(), svm_name="", volume_name="data")

    def test_every_metric_record_has_the_file_system_dimension(self):
        usage, _, _ = run_report(FleetOntap(), "", "")
        for event in (e for e in usage if "_aws" in e):
            directive = event["_aws"]["CloudWatchMetrics"][0]
            self.assertEqual([["FileSystemId", "SVM", "Volume", "Qtree"]], directive["Dimensions"])
            self.assertLessEqual(len(directive["Metrics"]), 100)
            self.assertEqual(
                (event["file_system_id"], event["svm"], event["volume"], event["qtree"]),
                (event["FileSystemId"], event["SVM"], event["Volume"], event["Qtree"]),
            )

    def test_summary_stays_under_the_log_event_budget(self):
        # 3,000 volumes with 30 qtrees each and no quota reports.
        trees = [tree("files", f"vol{v:04}", f"qtree-{q:02}-{'x' * 40}", q + 1)
                 for v in range(3000) for q in range(30)]
        records = reporter.qtree_usage_records(FleetOntap(trees), svm_name="", volume_name="")
        summary = reporter._summary(records, file_system_id="fs-1", svm_name="", volume_name="")
        self.assertLessEqual(len(json.dumps(summary)), reporter.SUMMARY_MAX_BYTES)
        self.assertEqual(3000, summary["volume_count"])
        self.assertEqual(3000, len(summary["volumes"]) + summary["volumes_omitted"])
        self.assertGreater(summary["volumes_omitted"], 0)
        first = summary["volumes"][0]
        self.assertEqual(20, len(first["qtrees_without_quota_report"]))
        self.assertEqual(10, first["qtrees_without_quota_report_omitted"])
        self.assertEqual(90_000, summary["qtrees_without_quota_report_count"])


class ReporterDeadlineTest(unittest.TestCase):
    def test_client_stops_before_a_request_after_the_deadline(self):
        client = ontap_api(reporter)
        client.deadline = 0  # long past
        http = FakeHttp({})
        with self.assertRaisesRegex(
            TimeoutError,
            "Lambda timeout, before GET /api/storage/qtrees; 0 records on 0 pages",
        ):
            list_qtree_names(client, http)
        self.assertEqual([], http.requests)

    def test_request_timeout_never_runs_past_the_deadline(self):
        client = ontap_api(reporter)
        client.deadline = reporter.time.monotonic() + 5
        seen = []

        def urlopen(request, timeout=None, context=None):
            seen.append(timeout)
            return FakeResponse(b'{"records": []}')

        with patch("urllib.request.urlopen", urlopen):
            client.list_all("/api/storage/qtrees")
        self.assertLessEqual(seen[0], 5)

    def test_logging_stops_with_progress_at_the_deadline(self):
        usage, _, error = run_report(FleetOntap(), "", "", deadline=0)
        self.assertIsInstance(error, TimeoutError)
        self.assertRegex(str(error), "after logging 0 of 5 qtrees")
        self.assertEqual([], usage)

    def test_handler_keeps_a_margin_before_the_lambda_timeout(self):
        environment = {"FILE_SYSTEM_ID": "fs-1", "SVM_NAME": "", "VOLUME_NAME": "",
                       "ONTAP_SECRET_ARN": TEST_SECRET_ARN}
        deadlines = []

        def client(deadline):
            deadlines.append(deadline)
            return FleetOntap()

        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(reporter, "_client", client),
            redirect_stdout(io.StringIO()),
        ):
            # 20 s left is inside the 30 s margin: stop before logging.
            with self.assertRaisesRegex(TimeoutError, "Lambda timeout"):
                reporter.lambda_handler({}, lambda_context(remaining_ms=20_000))
            self.assertEqual(
                {"qtree_count": 5},
                reporter.lambda_handler({}, lambda_context(remaining_ms=600_000)),
            )
        self.assertLess(deadlines[0], reporter.time.monotonic())
        self.assertGreater(deadlines[1], reporter.time.monotonic() + 500)


def list_qtree_names(client, http):
    with patch("urllib.request.urlopen", http):
        return [
            record["name"]
            for record in client.list_all("/api/storage/qtrees", params={"fields": "name"})
        ]


class PaginationTest(unittest.TestCase):
    QTREES = "/api/storage/qtrees"

    def test_follows_root_relative_and_absolute_next_links(self):
        for module in (reporter, configurator):
            http = FakeHttp(
                {
                    ("GET", self.QTREES, "max_records=1000&fields=name"): [
                        (200, {"records": [{"name": "a"}],
                               "_links": {"next": {"href": f"{self.QTREES}?start=b"}}})
                    ],
                    ("GET", self.QTREES, "start=b"): [
                        (200, {"records": [{"name": "b"}],
                               "_links": {"next": {"href": f"https://{MGMT_HOST}{self.QTREES}?start=c"}}})
                    ],
                    ("GET", self.QTREES, "start=c"): [(200, {"records": [{"name": "c"}]})],
                }
            )
            self.assertEqual(["a", "b", "c"], list_qtree_names(ontap_api(module), http))
            self.assertEqual(
                [(MGMT_HOST, self.QTREES, "max_records=1000&fields=name"),
                 (MGMT_HOST, self.QTREES, "start=b"),
                 (MGMT_HOST, self.QTREES, "start=c")],
                [(host, path, query) for _, host, path, query, _ in http.requests],
            )

    def test_rejects_next_link_to_another_host_or_scheme(self):
        for module in (reporter, configurator):
            for href in (
                f"https://other.example.invalid{self.QTREES}?start=b",
                f"http://{MGMT_HOST}{self.QTREES}?start=b",
                f"https://{MGMT_HOST}:8443{self.QTREES}?start=b",
                "api/storage/qtrees?start=b",
            ):
                http = FakeHttp(
                    {("GET", self.QTREES): [(200, {"records": [], "_links": {"next": {"href": href}}})]}
                )
                with self.assertRaisesRegex(ValueError, "next link"):
                    list_qtree_names(ontap_api(module), http)
                self.assertEqual(1, len(http.requests))

    def test_reads_many_full_pages(self):
        pages = 5
        routes = {}
        for page in range(pages):
            query = "max_records=1000&fields=name" if page == 0 else f"start={page}"
            body = {"records": [{"name": f"q{page}-{i}"} for i in range(1000)]}
            if page < pages - 1:
                body["_links"] = {"next": {"href": f"{self.QTREES}?start={page + 1}"}}
            routes[("GET", self.QTREES, query)] = [(200, body)]
        http = FakeHttp(routes)
        names = list_qtree_names(ontap_api(reporter), http)
        self.assertEqual(5000, len(names))
        self.assertEqual(5000, len(set(names)))
        self.assertEqual(pages, len(http.requests))

    def test_page_cap_error_names_the_collection_and_the_fix(self):
        http = FakeHttp(
            {("GET", self.QTREES): [
                (200, {"records": [{"name": "x"}],
                       "_links": {"next": {"href": f"{self.QTREES}?start=x"}}})
            ]}
        )
        with self.assertRaisesRegex(
            RuntimeError,
            r"more than 100 pages \(100 records\) for /api/storage/qtrees; narrow the scope",
        ):
            list_qtree_names(ontap_api(reporter), http)

    def test_stops_after_the_page_cap(self):
        for module in (reporter, configurator):
            http = FakeHttp(
                {("GET", self.QTREES): [
                    (200, {"records": [{"name": "x"}],
                           "_links": {"next": {"href": f"{self.QTREES}?start=x"}}})
                ]}
            )
            with self.assertRaisesRegex(RuntimeError, "more than 100 pages"):
                list_qtree_names(ontap_api(module), http)
            self.assertEqual(100, len(http.requests))


class ErrorRedactionTest(unittest.TestCase):
    ECHO_BODY = {
        "error": {
            "code": "1263",
            "message": f'invalid "password": "{READER_PASSWORD}" for qtree-reporter',
        },
        "request": {"password": READER_PASSWORD, "name": "qtree-reporter"},
    }

    def test_http_error_keeps_status_and_ontap_error_only(self):
        http = FakeHttp({("GET", "/api/storage/qtrees"): [(401, self.ECHO_BODY)]})
        reader, admin = ontap_api(reporter), ontap_api(configurator)
        for call in (reader.get, lambda *a, **k: admin.request("GET", *a, **k)):
            with patch("urllib.request.urlopen", http):
                with self.assertRaises(RuntimeError) as raised:
                    call("/api/storage/qtrees", params={"fields": "name"})
            message = str(raised.exception)
            self.assertIn("HTTP 401", message)
            self.assertIn("ONTAP error 1263", message)
            self.assertNotIn(READER_PASSWORD, message)
            self.assertNotIn('"request"', message)
            self.assertNotIn("fields=name", message)

    def test_non_json_error_body_is_not_copied(self):
        client = ontap_api(configurator)
        http = FakeHttp({("GET", "/api/cluster"): [(500, "<html>secret page</html>")]})
        with patch("urllib.request.urlopen", http):
            with self.assertRaisesRegex(RuntimeError, "no ONTAP error detail"):
                client.request("GET", "/api/cluster")

    def test_failed_account_create_hides_the_password_from_reason_and_log(self):
        client = ontap_api(configurator)
        http = FakeHttp(
            {
                ("GET", "/api/security/accounts"): [(200, {"records": []})],
                ("POST", "/api/security/accounts"): [(400, self.ECHO_BODY)],
                ("PUT", "/response"): [(200, None)],
            }
        )
        event = {
            "RequestType": "Create",
            "ResponseURL": RESPONSE_URL,
            "StackId": "stack",
            "RequestId": "request",
            "LogicalResourceId": "config",
            "ResourceProperties": {},
        }
        config = {"read_only_secret_arn": TEST_SECRET_ARN, "svm_id": "svm-1"}
        for key in ("svm_name", "volume_name", "volume_uuid", "export_policy_name",
                    "nfs_client_cidr", "definitions", "file_system_id"):
            config.setdefault(key, None)
        output = io.StringIO()
        with (
            patch("urllib.request.urlopen", http),
            patch.object(configurator, "_runtime_config", return_value=config),
            patch.object(configurator, "_client", return_value=client),
            patch.object(
                configurator,
                "reconcile_ontap",
                return_value={"change_count": 0, "changes": []},
            ),
            patch.object(
                configurator,
                "_load_credentials",
                return_value=("qtree-reporter", READER_PASSWORD),
            ),
            redirect_stdout(output),
        ):
            configurator.lambda_handler(event, lambda_context())
        response = http.cfn_response()
        self.assertEqual("FAILED", response["Status"])
        self.assertIn("HTTP 400", response["Reason"])
        self.assertNotIn(READER_PASSWORD, response["Reason"])
        self.assertNotIn(READER_PASSWORD, output.getvalue())
        self.assertNotIn(READER_PASSWORD, json.dumps(response))


class FakeClock:
    """Replaces the configurator's time module; sleep advances the clock."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


DEMO_CONFIG = {
    "file_system_id": "fs-1",
    "svm_id": "svm-1",
    "svm_name": "files",
    "volume_name": "data",
    "volume_uuid": "volume-uuid",
    "secret_arn": TEST_SECRET_ARN,
    "read_only_secret_arn": TEST_SECRET_ARN,
    "export_policy_name": "linux-clients",
    "nfs_client_cidr": "10.0.0.0/16",
    "definitions": [
        {"qtree": "engineering", "quota_gib": 20, "owner_uid": 1000, "owner_gid": 1000}
    ],
}


def create_event():
    return {
        "RequestType": "Create",
        "ResponseURL": RESPONSE_URL,
        "StackId": "stack",
        "RequestId": "request",
        "LogicalResourceId": "config",
        "ResourceProperties": {},
    }


DEMO_ENVIRONMENT = {
    "AWS_REGION": "eu-central-1",
    "FILE_SYSTEM_ID": "fs-1",
    "SVM_ID": "svm-1",
    "SVM_NAME": "files",
    "VOLUME_NAME": "data",
    "VOLUME_UUID": "volume-uuid",
    "ADMIN_SECRET_ARN": TEST_SECRET_ARN,
    "READ_ONLY_SECRET_ARN": TEST_SECRET_ARN + "-reader",
    "EXPORT_POLICY_NAME": "linux-clients",
    "NFS_CLIENT_CIDR": "10.0.0.0/16",
    "QTREE_DEFINITIONS": json.dumps(DEMO_CONFIG["definitions"]),
}


class RuntimeConfigTest(unittest.TestCase):
    def test_create_uses_the_environment_and_ignores_event_targets(self):
        event = create_event()
        event["ResourceProperties"] = {
            "FileSystemId": "fs-other",
            "SvmId": "svm-other",
            "VolumeUuid": "other-volume",
            "NfsClientCidr": "0.0.0.0/0",
            "AdminSecretArn": "arn:aws:secretsmanager:eu-central-1:111122223333:secret:other",
            "QtreeDefinitions": [
                {"qtree": "other", "quota_gib": 1, "owner_uid": 0, "owner_gid": 0}
            ],
        }
        with (
            patch.dict(os.environ, DEMO_ENVIRONMENT, clear=True),
            patch.object(configurator, "_client") as client,
            patch.object(
                configurator,
                "reconcile_ontap",
                return_value={"change_count": 0, "changes": []},
            ) as reconcile,
            patch.object(configurator, "_load_credentials", return_value=("r", "p")),
            patch.object(configurator, "ensure_read_only_account", return_value=[]),
            patch.object(configurator, "_svm_nfs_host", return_value="nfs") as nfs_host,
            patch.object(configurator, "_send_cfn_response"),
            redirect_stdout(io.StringIO()),
        ):
            configurator.lambda_handler(event, lambda_context())
        config = client.call_args.args[0]
        self.assertEqual("fs-1", config["file_system_id"])
        self.assertEqual(TEST_SECRET_ARN, config["secret_arn"])
        self.assertEqual(
            {
                "svm_name": "files",
                "volume_name": "data",
                "volume_uuid": "volume-uuid",
                "export_policy_name": "linux-clients",
                "nfs_client_cidr": "10.0.0.0/16",
                "definitions": DEMO_CONFIG["definitions"],
            },
            reconcile.call_args.kwargs,
        )
        nfs_host.assert_called_once_with("svm-1")


class FakeAws:
    """Secrets Manager and FSx clients for the configurator."""

    def __init__(self, lifecycle="AVAILABLE"):
        self.lifecycle = lifecycle

    def __call__(self, service):
        return self

    def get_secret_value(self, SecretId):
        secrets = {
            DEMO_ENVIRONMENT["ADMIN_SECRET_ARN"]: ("fsxadmin", TEST_PASSWORD),
            DEMO_ENVIRONMENT["READ_ONLY_SECRET_ARN"]: ("qtree-reporter", READER_PASSWORD),
        }
        username, password = secrets[SecretId]
        return {"SecretString": json.dumps({"username": username, "password": password})}

    def describe_file_systems(self, FileSystemIds):
        return {"FileSystems": [{
            "FileSystemId": FileSystemIds[0],
            "Lifecycle": self.lifecycle,
            "OntapConfiguration": {"Endpoints": {"Management": {"DNSName": MGMT_HOST}}},
        }]}

    def describe_storage_virtual_machines(self, StorageVirtualMachineIds):
        return {"StorageVirtualMachines": [{
            "Lifecycle": "CREATED",
            "Endpoints": {"Nfs": {"DNSName": "nfs.svm-1.example.invalid"}},
        }]}


class CreateHandlerTest(unittest.TestCase):
    POLICIES = "/api/protocols/nfs/export-policies"
    VOLUME = "/api/storage/volumes/volume-uuid"

    def _create(self, aws, routes):
        http = FakeHttp({("PUT", "/response"): [(200, None)], **routes})
        output = io.StringIO()
        with (
            patch.dict(os.environ, DEMO_ENVIRONMENT, clear=True),
            patch.object(configurator, "_aws_client", aws),
            patch.object(configurator.time, "sleep"),
            patch("urllib.request.urlopen", http),
            redirect_stdout(output),
        ):
            configurator.lambda_handler(create_event(), lambda_context())
        return http, output.getvalue()

    def test_create_configures_ontap_and_sends_success(self):
        routes = {
            ("GET", self.POLICIES): [
                (200, {"records": []}),
                (200, {"records": [{"name": "linux-clients", "id": 42}]}),
            ],
            ("POST", self.POLICIES): [(201, {})],
            ("GET", f"{self.POLICIES}/42/rules"): [(200, {"records": []})],
            ("POST", f"{self.POLICIES}/42/rules"): [(202, {"job": {"uuid": "job-1"}})],
            ("GET", "/api/cluster/jobs/job-1"): [
                (200, {"state": "running"}), (200, {"state": "success"})
            ],
            ("GET", "/api/storage/qtrees"): [(200, {"records": []})],
            ("POST", "/api/storage/qtrees"): [(201, {})],
            ("GET", "/api/storage/quota/rules"): [(200, {"records": []})],
            ("POST", "/api/storage/quota/rules"): [(201, {})],
            ("GET", self.VOLUME): [(200, {
                "quota": {"state": "off"}, "nas": {"export_policy": {"name": "default"}}
            })],
            ("PATCH", self.VOLUME): [(200, {})],
            ("GET", "/api/security/accounts"): [(200, {"records": []})],
            ("POST", "/api/security/accounts"): [(201, {})],
        }
        http, log = self._create(FakeAws(), routes)

        response = http.cfn_response()
        self.assertEqual("SUCCESS", response["Status"])
        self.assertEqual("stack/config/ontap-config/fs-1/volume-uuid", response["PhysicalResourceId"])
        self.assertEqual("nfs.svm-1.example.invalid", response["Data"]["NfsDnsName"])
        self.assertEqual(7, response["Data"]["change_count"])
        self.assertEqual("created read-only ONTAP account qtree-reporter", response["Data"]["changes"][-1])
        ontap = [r for r in http.requests if r[0] != "PUT"]
        self.assertEqual({MGMT_HOST}, {host for _, host, _, _, _ in ontap})
        account = [d for m, _, p, _, d in ontap if m == "POST" and p == "/api/security/accounts"]
        self.assertEqual(READER_PASSWORD, account[0]["password"])
        self.assertEqual(
            [{"nas": {"export_policy": {"name": "linux-clients"}}}, {"quota": {"enabled": True}}],
            [d for m, _, p, _, d in ontap if m == "PATCH"],
        )
        self.assertNotIn(READER_PASSWORD, log)
        self.assertNotIn(TEST_PASSWORD, log)
        self.assertEqual(7, json.loads(log.splitlines()[0])["change_count"])

    def test_create_error_sends_failed_with_reason(self):
        http, log = self._create(FakeAws(lifecycle="CREATING"), {})
        response = http.cfn_response()
        self.assertEqual("FAILED", response["Status"])
        self.assertEqual(
            "RuntimeError: File system fs-1 is CREATING, not AVAILABLE", response["Reason"]
        )
        self.assertEqual("stack/config/ontap-config/fs-1/volume-uuid", response["PhysicalResourceId"])
        self.assertEqual(["PUT"], [r[0] for r in http.requests])
        self.assertEqual("ontap_reconcile_error", json.loads(log)["event_type"])


class ReconcileLogTest(unittest.TestCase):
    def test_one_reconcile_event_after_the_account_step(self):
        output = io.StringIO()
        with (
            patch.dict(os.environ, DEMO_ENVIRONMENT, clear=True),
            patch.object(configurator, "_client"),
            patch.object(
                configurator,
                "reconcile_ontap",
                return_value={"change_count": 1, "changes": ["created qtree a"]},
            ),
            patch.object(configurator, "_load_credentials", return_value=("r", "p")),
            patch.object(
                configurator,
                "ensure_read_only_account",
                return_value=["created read-only ONTAP account r"],
            ),
            patch.object(configurator, "_svm_nfs_host", return_value="nfs"),
            patch.object(configurator, "_send_cfn_response"),
            redirect_stdout(output),
        ):
            configurator.lambda_handler(create_event(), lambda_context())
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(
            [
                {
                    "event_type": "ontap_reconcile",
                    "change_count": 2,
                    "changes": ["created qtree a", "created read-only ONTAP account r"],
                }
            ],
            events,
        )


class DeadlineTest(unittest.TestCase):
    def test_job_wait_stops_before_the_lambda_timeout_and_sends_failed(self):
        clock = FakeClock()
        http = FakeHttp(
            {
                ("GET", "/api/protocols/nfs/export-policies"): [(200, {"records": []})],
                ("POST", "/api/protocols/nfs/export-policies"): [
                    (202, {"job": {"uuid": "job-1"}})
                ],
                ("GET", "/api/cluster/jobs/job-1"): [(200, {"state": "running"})],
                ("PUT", "/response"): [(200, None)],
            }
        )

        def client(config, deadline):
            api = ontap_api(configurator)
            api.deadline = deadline
            return api

        # 90 s left: the configurator must give up 60 s before the timeout.
        with (
            patch("urllib.request.urlopen", http),
            patch.object(configurator, "time", clock),
            patch.object(configurator, "_runtime_config", return_value=DEMO_CONFIG),
            patch.object(configurator, "_client", side_effect=client),
            redirect_stdout(io.StringIO()),
        ):
            configurator.lambda_handler(create_event(), lambda_context(90_000))

        response = http.cfn_response()
        self.assertEqual("FAILED", response["Status"])
        self.assertIn("TimeoutError", response["Reason"])
        self.assertLessEqual(clock.now, 1000.0 + 30)
        job_polls = [r for r in http.requests if r[2] == "/api/cluster/jobs/job-1"]
        self.assertEqual(6, len(job_polls))

    def test_requests_stop_once_the_deadline_has_passed(self):
        client = ontap_api(configurator)
        client.deadline = 0.0
        with patch("urllib.request.urlopen", FakeHttp({})):
            with self.assertRaisesRegex(TimeoutError, "Lambda timeout"):
                client.request("GET", "/api/cluster")


class HandlerTest(unittest.TestCase):
    def test_delete_does_not_connect_to_ontap(self):
        event = {
            "RequestType": "Delete",
            "ResponseURL": "https://example.invalid",
            "StackId": "stack",
            "RequestId": "request",
            "LogicalResourceId": "config",
        }
        context = type("Context", (), {"log_stream_name": "stream"})()
        with patch.object(configurator, "_send_cfn_response") as response:
            result = configurator.lambda_handler(event, context)
        self.assertEqual({"status": "skipped"}, result)
        response.assert_called_once()

    PHYSICAL_ID = "stack/config/ontap-config/fs-1/volume-uuid"

    def _update(self, physical_id, new, old):
        event = {
            "RequestType": "Update",
            "ResponseURL": RESPONSE_URL,
            "StackId": "stack",
            "RequestId": "request",
            "LogicalResourceId": "config",
            "PhysicalResourceId": physical_id,
            "ResourceProperties": {"SvmId": "svm-1", **new},
            "OldResourceProperties": {"SvmId": "svm-1", **old},
        }
        http = FakeHttp({("PUT", "/response"): [(200, None)]})
        with (
            patch.object(configurator, "_client") as ontap_client,
            patch.object(
                configurator, "_svm_nfs_host", return_value="svm.example.invalid"
            ),
            patch("urllib.request.urlopen", http),
            redirect_stdout(io.StringIO()),
        ):
            configurator.lambda_handler(event, lambda_context())
        ontap_client.assert_not_called()
        response = http.cfn_response()
        self.assertEqual(physical_id, response["PhysicalResourceId"])
        return response

    def test_update_makes_no_ontap_changes(self):
        same = {"FileSystemId": "fs-1", "VolumeUuid": "volume-uuid"}
        response = self._update(self.PHYSICAL_ID, same, same)
        self.assertEqual("SUCCESS", response["Status"])
        self.assertEqual("svm.example.invalid", response["Data"]["NfsDnsName"])

    def test_update_that_replaced_the_file_system_fails(self):
        old = {"FileSystemId": "fs-1", "VolumeUuid": "volume-uuid"}
        for new in (
            {"FileSystemId": "fs-2", "VolumeUuid": "volume-2"},
            {"FileSystemId": "fs-1", "VolumeUuid": "volume-2"},
        ):
            response = self._update(self.PHYSICAL_ID, new, old)
            self.assertEqual("FAILED", response["Status"])
            self.assertIn("replaced", response["Reason"])
            self.assertIn("Delete the stack and deploy it again", response["Reason"])

    def test_rollback_to_the_configured_file_system_succeeds(self):
        # CloudFormation's rollback update swaps new and old properties.
        configured = {"FileSystemId": "fs-1", "VolumeUuid": "volume-uuid"}
        failed = {"FileSystemId": "fs-2", "VolumeUuid": "volume-2"}
        response = self._update(self.PHYSICAL_ID, configured, failed)
        self.assertEqual("SUCCESS", response["Status"])

    def test_update_without_target_in_id_compares_old_properties(self):
        old = {"FileSystemId": "fs-1", "VolumeUuid": "volume-uuid"}
        self.assertEqual(
            "SUCCESS", self._update("stack/config/ontap-config", old, old)["Status"]
        )
        new = {"FileSystemId": "fs-2", "VolumeUuid": "volume-2"}
        self.assertEqual(
            "FAILED", self._update("stack/config/ontap-config", new, old)["Status"]
        )

    def test_create_names_the_configured_target_in_the_physical_id(self):
        with patch.dict(os.environ, DEMO_ENVIRONMENT, clear=True):
            self.assertEqual(
                "stack/config/ontap-config/fs-1/volume-uuid",
                configurator._physical_id(create_event()),
            )

    def test_configurator_rejects_scheduled_event(self):
        with self.assertRaisesRegex(ValueError, "CloudFormation"):
            configurator.lambda_handler({}, object())

    def test_reporter_handler_uses_only_reporting_configuration(self):
        environment = {
            "FILE_SYSTEM_ID": "fs-1",
            "SVM_NAME": "files",
            "VOLUME_NAME": "data",
            "ONTAP_SECRET_ARN": TEST_SECRET_ARN,
            "ENABLE_CLOUDWATCH_METRICS": "false",
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(reporter, "_client", return_value=FakeOntap()),
            redirect_stdout(io.StringIO()),
        ):
            result = reporter.lambda_handler({}, lambda_context())
        self.assertEqual({"qtree_count": 1}, result)


if __name__ == "__main__":
    unittest.main()
