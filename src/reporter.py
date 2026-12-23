"""Report FSx for ONTAP qtree usage to CloudWatch Logs and metrics."""

from __future__ import annotations

import base64
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

try:
    import boto3
except ModuleNotFoundError:  # Allows local unit tests without the Lambda SDK.
    boto3 = None


GIB = 1024**3
MAX_PAGES = 100
MAX_RECORDS = 1000  # per page; with MAX_PAGES, at most 100,000 records per list
# Stop this long before the Lambda timeout, so the run fails with a clear
# error that the Errors alarm counts instead of being killed.
DEADLINE_MARGIN_SECONDS = 30
# The summary is one log event (CloudWatch Logs allows 256 KB per event).
SUMMARY_MAX_BYTES = 200_000
MAX_NAMES_PER_VOLUME = 20
QTREE_FIELDS = "svm.name,volume.name,name,id"
QUOTA_REPORT_FIELDS = (
    "type,svm.name,volume.name,qtree.id,qtree.name,space.hard_limit,"
    "space.soft_limit,space.used.total,space.used.hard_limit_percent"
)
DEFAULT_METRIC_NAMESPACE = "FSxONTAP/Qtrees"
# Values of password-like keys in error text are replaced with ***.
SENSITIVE_VALUE = re.compile(
    r"""((?:password|passwd|secret|token|authorization)["']?\s*[:=]\s*)("[^"]*"|'[^']*'|[^\s,}]+)""",
    re.IGNORECASE,
)
# Official FSx management-endpoint root CAs, one per supported Region.
# Source pattern documented at https://docs.aws.amazon.com/fsx/latest/ONTAPGuide/managing-resources-ontap-apps.html#netapp-ontap-api
FSX_CA_BUNDLES = {
    # https://fsx-aws-certificates.s3.amazonaws.com/bundle-ap-southeast-1.pem
    "ap-southeast-1": """-----BEGIN CERTIFICATE-----
MIICmTCCAh+gAwIBAgIQJEi1ouierZ6U3S2y9pKOvTAKBggqhkjOPQQDAzCBjDEL
MAkGA1UEBhMCVVMxDzANBgNVBAoMBkFtYXpvbjETMBEGA1UECwwKQW1hem9uIEZT
eDETMBEGA1UECAwKV2FzaGluZ3RvbjEwMC4GA1UEAwwnQW1hem9uIEZTeCBSb290
IENBIDEgZm9yIGFwLXNvdXRoZWFzdC0xMRAwDgYDVQQHDAdTZWF0dGxlMCAXDTIx
MDgwOTE0MDAwMFoYDzMwMjEwODA5MTUwMDAwWjCBjDELMAkGA1UEBhMCVVMxDzAN
BgNVBAoMBkFtYXpvbjETMBEGA1UECwwKQW1hem9uIEZTeDETMBEGA1UECAwKV2Fz
aGluZ3RvbjEwMC4GA1UEAwwnQW1hem9uIEZTeCBSb290IENBIDEgZm9yIGFwLXNv
dXRoZWFzdC0xMRAwDgYDVQQHDAdTZWF0dGxlMHYwEAYHKoZIzj0CAQYFK4EEACID
YgAEVXRuYL8yEN4KECmrtn3a1joyBY4ZKLl1ZPwoT0eWclMhYsAcVZp2kHqvXEM/
MDuLtcAPTgxjwtj48phEeKF/OlJ8SgPrctNCxbIcmjFPSwYm8ikKUzWznsZZZo1W
eXh2o0IwQDAPBgNVHRMBAf8EBTADAQH/MB0GA1UdDgQWBBQNPJUNp+EUjBJyKVRD
cfHY3OhQBTAOBgNVHQ8BAf8EBAMCAYYwCgYIKoZIzj0EAwMDaAAwZQIwS5CEXY/e
MR1xD7yBm8njzWp5uJ6PLtkGtRSpBSwAActHmBHcuzXg0nUbsX8AG/T4AjEAkd3K
ROjANjJbQOsra8rw4D7PQxvx2Yr2mVtXOqvtmrouUQjuA29qaWQKHtZuwFkc
-----END CERTIFICATE-----
""",
    # https://fsx-aws-certificates.s3.amazonaws.com/bundle-eu-central-1.pem
    "eu-central-1": """-----BEGIN CERTIFICATE-----
MIIClTCCAhygAwIBAgIRAKFyEe00vCL5/9KUfDLuNEAwCgYIKoZIzj0EAwMwgYox
CzAJBgNVBAYTAlVTMQ8wDQYDVQQKDAZBbWF6b24xEzARBgNVBAsMCkFtYXpvbiBG
U3gxEzARBgNVBAgMCldhc2hpbmd0b24xLjAsBgNVBAMMJUFtYXpvbiBGU3ggUm9v
dCBDQSAxIGZvciBldS1jZW50cmFsLTExEDAOBgNVBAcMB1NlYXR0bGUwIBcNMjEw
ODA5MTQwMDEzWhgPMzAyMTA4MDkxNTAwMTNaMIGKMQswCQYDVQQGEwJVUzEPMA0G
A1UECgwGQW1hem9uMRMwEQYDVQQLDApBbWF6b24gRlN4MRMwEQYDVQQIDApXYXNo
aW5ndG9uMS4wLAYDVQQDDCVBbWF6b24gRlN4IFJvb3QgQ0EgMSBmb3IgZXUtY2Vu
dHJhbC0xMRAwDgYDVQQHDAdTZWF0dGxlMHYwEAYHKoZIzj0CAQYFK4EEACIDYgAE
VyBGEWb28YtRciSS5bq03imlEqHJb3TNLdBEqEbsfRh3NYavRCkF4HzlLsInDi8M
xvyoDsTDp7XCuN+L4flAc+y5kPfowdbKW5ZZWV7kho2x7LfSUF5rXOB/H8pwFNxq
o0IwQDAPBgNVHRMBAf8EBTADAQH/MB0GA1UdDgQWBBSqm5P+veEU69soOYf5gxDr
9ei3qjAOBgNVHQ8BAf8EBAMCAYYwCgYIKoZIzj0EAwMDZwAwZAIwT0toS1fPhFyd
OnGmFpYuNFWmfCaN1JtYPg1ZjjaNzLMByZoAQrsgk0KBXie/aK9VAjAB4NiTgUYN
61mrbD8B2lJGeJK4EW9uzaQJU5z/7hyWvIiUelOEkhLwsVpBMIXTJl4=
-----END CERTIFICATE-----
""",
    # https://fsx-aws-certificates.s3.amazonaws.com/bundle-eu-west-1.pem
    "eu-west-1": """-----BEGIN CERTIFICATE-----
MIICjzCCAhagAwIBAgIRAMcnms0aO4PXRxLsPPDC6kUwCgYIKoZIzj0EAwMwgYcx
CzAJBgNVBAYTAlVTMQ8wDQYDVQQKDAZBbWF6b24xEzARBgNVBAsMCkFtYXpvbiBG
U3gxEzARBgNVBAgMCldhc2hpbmd0b24xKzApBgNVBAMMIkFtYXpvbiBGU3ggUm9v
dCBDQSAxIGZvciBldS13ZXN0LTExEDAOBgNVBAcMB1NlYXR0bGUwIBcNMjEwODA4
MjAxNDQ0WhgPMzAyMTA4MDgyMTE0NDRaMIGHMQswCQYDVQQGEwJVUzEPMA0GA1UE
CgwGQW1hem9uMRMwEQYDVQQLDApBbWF6b24gRlN4MRMwEQYDVQQIDApXYXNoaW5n
dG9uMSswKQYDVQQDDCJBbWF6b24gRlN4IFJvb3QgQ0EgMSBmb3IgZXUtd2VzdC0x
MRAwDgYDVQQHDAdTZWF0dGxlMHYwEAYHKoZIzj0CAQYFK4EEACIDYgAEEMMlnILT
hBbN2f2UrGKQbdAc5EZnm2JNYn4hksIc9A+V7Yhe2MTDOrYlj5ToGeHpmkd+13q5
2jOnAbdW7H/zEeZU+zINs/w+SqadCBm/tnM7em55mIuCEixBlQLCkI7wo0IwQDAP
BgNVHRMBAf8EBTADAQH/MB0GA1UdDgQWBBTJKtdmcndfLHevOllWxqM39qCDdjAO
BgNVHQ8BAf8EBAMCAYYwCgYIKoZIzj0EAwMDZwAwZAIwE3EAddvcaUwMWLUAm/i0
jXVtPBhKp+117F5Mzr5IQCxfWOn+owG0M12L2jgDe3wKAjBVg3x3whWaXhAfMvZ6
b02qofJiq73tZ/U1Ggou7N8du5zg+WSiLWbKzDe7doe+FyE=
-----END CERTIFICATE-----
""",
    # https://fsx-aws-certificates.s3.amazonaws.com/bundle-us-east-1.pem
    "us-east-1": """-----BEGIN CERTIFICATE-----
MIICjzCCAhWgAwIBAgIQP4ZNwXXOV4fymvFRfhIbITAKBggqhkjOPQQDAzCBhzEL
MAkGA1UEBhMCVVMxDzANBgNVBAoMBkFtYXpvbjETMBEGA1UECwwKQW1hem9uIEZT
eDETMBEGA1UECAwKV2FzaGluZ3RvbjErMCkGA1UEAwwiQW1hem9uIEZTeCBSb290
IENBIDEgZm9yIHVzLWVhc3QtMTEQMA4GA1UEBwwHU2VhdHRsZTAgFw0yMTA4MDgy
MDE1MjdaGA8zMDIxMDgwODIxMTUyN1owgYcxCzAJBgNVBAYTAlVTMQ8wDQYDVQQK
DAZBbWF6b24xEzARBgNVBAsMCkFtYXpvbiBGU3gxEzARBgNVBAgMCldhc2hpbmd0
b24xKzApBgNVBAMMIkFtYXpvbiBGU3ggUm9vdCBDQSAxIGZvciB1cy1lYXN0LTEx
EDAOBgNVBAcMB1NlYXR0bGUwdjAQBgcqhkjOPQIBBgUrgQQAIgNiAAQ6yT8Cvpes
p0WLKKx37vpfAmOOWVaw3B3fUllXKi8AbC44eQaDKpuDHssAFRlKdLmupWjSw4HP
Uyh27EcRfXksAP06UisXzS+QnKBLu0vCHTcOitAbuUKotV7Dhw4kxeKjQjBAMA8G
A1UdEwEB/wQFMAMBAf8wHQYDVR0OBBYEFP8lbjcYpMC45/MdDVDbPelmHPXtMA4G
A1UdDwEB/wQEAwIBhjAKBggqhkjOPQQDAwNoADBlAjBce1W0e7QER3PPmoUc4wtX
0ofOqGfEVekqobPqYeAGbfCxphOpwQeFSpftYQX1UyYCMQDOGaAOEv9xOpGlUTOT
BaYbNp6g9+i9WKZfnzzCDqreA9tBIKydBD0uCbSgc5xqvBk=
-----END CERTIFICATE-----
""",
}
METRIC_FIELDS = (
    ("used_bytes", "UsedBytes", "Bytes"),
    ("hard_limit_bytes", "HardLimitBytes", "Bytes"),
    ("soft_limit_bytes", "SoftLimitBytes", "Bytes"),
    ("hard_limit_percent", "HardLimitPercent", "Percent"),
)


class OntapReadClient:
    """Minimal read-only ONTAP REST client."""

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        ca_pem: str,
        timeout: int = 30,
        deadline: float = float("inf"),
    ) -> None:
        token = base64.b64encode(f"{username}:{password}".encode()).decode()
        self.deadline = deadline  # time.monotonic() value
        self.host = host
        self.base_url = f"https://{host}"
        self.headers = {
            "Accept": "application/hal+json",
            "Authorization": f"Basic {token}",
        }
        self.timeout = timeout
        # Always verify the FSx certificate and hostname.
        self.ssl_context = ssl.create_default_context(cadata=ca_pem)
        self._password = password

    def _redact(self, text: str) -> str:
        if self._password:
            text = text.replace(self._password, "***")
        return SENSITIVE_VALUE.sub(r"\1***", text)

    def get(
        self, path: str, *, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if not path.startswith("/"):
            path = f"/{path}"
        url = f"{self.base_url}{path}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        request = urllib.request.Request(
            _require_https(url), headers=self.headers, method="GET"
        )
        time_left = self.deadline - time.monotonic()
        if time_left <= 0:
            raise TimeoutError(
                "Stopped before the Lambda timeout, before GET "
                f"{urllib.parse.urlsplit(path).path}"
            )
        try:
            with urllib.request.urlopen(  # nosec B310
                request, timeout=min(self.timeout, time_left), context=self.ssl_context
            ) as response:
                content = response.read()
                return json.loads(content) if content else {}
        except urllib.error.HTTPError as error:
            # Only the status and ONTAP's error code and message, never the
            # raw body.
            raise RuntimeError(
                f"ONTAP GET {urllib.parse.urlsplit(path).path} failed with "
                f"HTTP {error.code}: {self._redact(_ontap_error(error.read()))}"
            ) from error

    def list_all(
        self, path: str, *, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        params = {"max_records": MAX_RECORDS, **(params or {})}
        collection = urllib.parse.urlsplit(path).path
        records: list[dict[str, Any]] = []
        for pages in range(MAX_PAGES):
            try:
                page = self.get(path, params=params)
            except TimeoutError as error:
                raise TimeoutError(
                    f"{error}; {len(records)} records on {pages} pages read so far"
                ) from error
            records.extend(page.get("records", []))
            next_link = page.get("_links", {}).get("next", {}).get("href")
            if not next_link:
                return records
            path, params = self._next_path(next_link), None
        raise RuntimeError(
            f"ONTAP returned more than {MAX_PAGES} pages ({len(records)} records) "
            f"for {collection}; narrow the scope with SvmName and VolumeName"
        )

    def _next_path(self, href: str) -> str:
        """Return the path of a next link, which must be on this host."""
        url = urllib.parse.urlsplit(href)
        if url.scheme or url.netloc:
            if url.scheme != "https" or url.hostname != self.host.lower() or (
                url.port not in (None, 443)
            ):
                raise ValueError("ONTAP next link points to another host")
        elif not url.path.startswith("/"):
            raise ValueError("ONTAP next link is not an absolute path")
        return f"{url.path}?{url.query}" if url.query else url.path


def _ontap_error(body: bytes) -> str:
    """Return ONTAP's error code and message from an error response body."""
    try:
        error = json.loads(body).get("error", {})
        code, message = error.get("code", ""), str(error.get("message", ""))[:300]
    except (ValueError, AttributeError):
        return "no ONTAP error detail"
    return f"ONTAP error {code}: {message}" if code or message else "no ONTAP error detail"


def _require_https(url: str) -> str:
    if not url.startswith("https://"):
        raise ValueError("Only https:// URLs are allowed")
    return url


def _aws_client(service: str):
    if boto3 is None:
        raise RuntimeError("boto3 is required when running in AWS")
    return boto3.client(service)


def _regional_ca() -> str:
    region = os.environ["AWS_REGION"]
    try:
        return FSX_CA_BUNDLES[region]
    except KeyError as error:
        supported = ", ".join(sorted(FSX_CA_BUNDLES))
        raise RuntimeError(
            f"No embedded FSx CA for {region}; supported Regions: {supported}"
        ) from error


def _load_credentials(secret_arn: str) -> tuple[str, str]:
    response = _aws_client("secretsmanager").get_secret_value(SecretId=secret_arn)
    secret = json.loads(response["SecretString"])  # checkov:skip=CKV_SECRET_6: secret ARN lookup, not a secret
    username = secret.get("username")
    password = secret.get("password")
    if not username or not password:
        raise ValueError("ONTAP secret must contain non-empty 'username' and 'password'")
    return username, password


def _management_host(file_system_id: str) -> str:
    response = _aws_client("fsx").describe_file_systems(
        FileSystemIds=[file_system_id]
    )
    file_systems = response.get("FileSystems", [])
    if len(file_systems) != 1:
        raise RuntimeError(
            f"Expected one file system for {file_system_id}, "
            f"received {len(file_systems)}"
        )
    file_system = file_systems[0]
    if file_system.get("Lifecycle") != "AVAILABLE":
        raise RuntimeError(
            f"File system {file_system_id} is "
            f"{file_system.get('Lifecycle')}, not AVAILABLE"
        )
    return file_system["OntapConfiguration"]["Endpoints"]["Management"]["DNSName"]


def _client(deadline: float) -> OntapReadClient:
    ca_pem = _regional_ca()
    username, password = _load_credentials(os.environ["ONTAP_SECRET_ARN"])  # checkov:skip=CKV_SECRET_6: secret ARN lookup, not a secret
    return OntapReadClient(
        _management_host(os.environ["FILE_SYSTEM_ID"]),
        username,
        password,
        ca_pem,
        deadline=deadline,
    )


def _scope(file_system_id: str, svm_name: str, volume_name: str) -> str:
    if volume_name:
        return f"volume {volume_name} of SVM {svm_name}"
    if svm_name:
        return f"SVM {svm_name}"
    return f"file system {file_system_id}"


def _volume_key(record: dict[str, Any]) -> tuple[Any, Any]:
    return record.get("svm", {}).get("name"), record.get("volume", {}).get("name")


def qtree_usage_records(
    client: OntapReadClient,
    *,
    svm_name: str,
    volume_name: str,
    file_system_id: str = "",
) -> list[dict[str, Any]]:
    """Return one record per qtree in the scope.

    An empty svm_name means every SVM of the file system, an empty
    volume_name every volume of the scope. Each collection is listed once
    for the whole scope.
    """
    if volume_name and not svm_name:
        raise ValueError(
            "VOLUME_NAME needs SVM_NAME: a volume name is unique only within its SVM"
        )
    scope = {
        key: value
        for key, value in (("svm.name", svm_name), ("volume.name", volume_name))
        if value
    }
    qtrees = client.list_all(
        "/api/storage/qtrees", params={**scope, "fields": QTREE_FIELDS}
    )
    reports = client.list_all(
        "/api/storage/quota/reports",
        params={**scope, "type": "tree", "fields": QUOTA_REPORT_FIELDS},
    )
    # A qtree ID is unique only within its volume, so match by SVM, volume
    # and qtree ID. Names are not used: they can differ only in case.
    reports_by_qtree = {
        (*_volume_key(report), report["qtree"]["id"]): report
        for report in reports
        if report.get("type") == "tree" and "id" in report.get("qtree", {})
    }

    timestamp = datetime.now(timezone.utc).isoformat()
    records = []
    # ID 0 is the volume itself, not a qtree.
    for qtree in sorted(
        (item for item in qtrees if item.get("id") and item.get("name")),
        key=lambda item: (*map(str, _volume_key(item)), item["name"].lower()),
    ):
        svm, volume = _volume_key(qtree)
        report = reports_by_qtree.get((svm, volume, qtree["id"]), {})
        space = report.get("space", {})
        used_bytes = space.get("used", {}).get("total")
        records.append(
            {
                "event_type": "qtree_usage",
                "timestamp": timestamp,
                "file_system_id": file_system_id,
                "svm": svm,
                "volume": volume,
                "qtree": qtree["name"],
                "used_bytes": used_bytes,
                "used_gib": round(used_bytes / GIB, 3)
                if isinstance(used_bytes, int)
                else None,
                "hard_limit_bytes": space.get("hard_limit"),
                "soft_limit_bytes": space.get("soft_limit"),
                "hard_limit_percent": space.get("used", {}).get(
                    "hard_limit_percent"
                ),
                "quota_report_found": bool(report),
            }
        )
    return records


def _emf_record(
    record: dict[str, Any], *, metric_namespace: str
) -> dict[str, Any]:
    output = {
        **record,
        "FileSystemId": record["file_system_id"],
        "SVM": record["svm"],
        "Volume": record["volume"],
        "Qtree": record["qtree"],
    }
    metrics = []
    for source_field, metric_name, unit in METRIC_FIELDS:
        value = record.get(source_field)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            output[metric_name] = value
            metrics.append({"Name": metric_name, "Unit": unit})
    if metrics:
        output["_aws"] = {
            "Timestamp": int(datetime.fromisoformat(record["timestamp"]).timestamp() * 1000),
            "CloudWatchMetrics": [
                {
                    "Namespace": metric_namespace,
                    "Dimensions": [["FileSystemId", "SVM", "Volume", "Qtree"]],
                    "Metrics": metrics,
                }
            ],
        }
    return output


def _summary(
    records: list[dict[str, Any]],
    *,
    file_system_id: str,
    svm_name: str,
    volume_name: str,
) -> dict[str, Any]:
    """Totals plus per-volume counts, kept under SUMMARY_MAX_BYTES."""
    volumes: dict[tuple[Any, Any], dict[str, Any]] = {}
    for record in records:
        volume = volumes.setdefault(
            (record["svm"], record["volume"]),
            {
                "svm": record["svm"],
                "volume": record["volume"],
                "qtree_count": 0,
                "quota_report_count": 0,
                "qtrees_without_quota_report": [],
            },
        )
        volume["qtree_count"] += 1
        if record["quota_report_found"]:
            volume["quota_report_count"] += 1
        else:
            volume["qtrees_without_quota_report"].append(record["qtree"])
    for volume in volumes.values():
        missing = volume["qtrees_without_quota_report"]
        if len(missing) > MAX_NAMES_PER_VOLUME:
            volume["qtrees_without_quota_report"] = missing[:MAX_NAMES_PER_VOLUME]
            volume["qtrees_without_quota_report_omitted"] = (
                len(missing) - MAX_NAMES_PER_VOLUME
            )
    report_count = sum(r["quota_report_found"] for r in records)
    summary: dict[str, Any] = {
        "event_type": "qtree_usage_summary",
        "file_system_id": file_system_id,
        "svm": svm_name or None,
        "volume": volume_name or None,
        "qtree_count": len(records),
        "quota_report_count": report_count,
        "qtrees_without_quota_report_count": len(records) - report_count,
        "volume_count": len(volumes),
        "volumes_without_quota_report_count": sum(
            v["quota_report_count"] == 0 for v in volumes.values()
        ),
        "volumes": [],
        "volumes_omitted": 0,
    }
    size = len(json.dumps(summary))
    for volume in volumes.values():
        size += len(json.dumps(volume)) + 2
        if size > SUMMARY_MAX_BYTES:
            summary["volumes_omitted"] = len(volumes) - len(summary["volumes"])
            break
        summary["volumes"].append(volume)
    return summary


def report_usage(
    client: OntapReadClient,
    *,
    svm_name: str,
    volume_name: str,
    publish_metrics: bool,
    metric_namespace: str,
    file_system_id: str = "",
    deadline: float = float("inf"),
) -> int:
    """Log every qtree and a summary; fail when the run has no usable data."""
    records = qtree_usage_records(
        client,
        svm_name=svm_name,
        volume_name=volume_name,
        file_system_id=file_system_id,
    )
    for logged, record in enumerate(records):
        if time.monotonic() > deadline:
            raise TimeoutError(
                f"Stopped before the Lambda timeout after logging {logged} of "
                f"{len(records)} qtrees"
            )
        output = (
            _emf_record(record, metric_namespace=metric_namespace)
            if publish_metrics
            else record
        )
        print(json.dumps(output, sort_keys=True))
    summary = _summary(
        records,
        file_system_id=file_system_id,
        svm_name=svm_name,
        volume_name=volume_name,
    )
    print(json.dumps(summary, sort_keys=True))
    # Fail so the Errors alarm fires: a wrong SVM or volume, or quotas off
    # everywhere. Volumes with quotas off next to volumes with quotas on
    # only show up in the summary.
    scope = _scope(file_system_id, svm_name, volume_name)
    if not records:
        raise RuntimeError(f"No qtrees found in {scope}")
    if summary["quota_report_count"] == 0:
        raise RuntimeError(
            f"No qtree in {scope} has a tree quota report; check that quotas "
            "are on (volume quota show)"
        )
    return len(records)


def lambda_handler(_event: dict[str, Any], context: Any) -> dict[str, int]:
    deadline = (
        time.monotonic()
        + context.get_remaining_time_in_millis() / 1000
        - DEADLINE_MARGIN_SECONDS
    )
    count = report_usage(
        _client(deadline),
        file_system_id=os.environ["FILE_SYSTEM_ID"],
        svm_name=os.getenv("SVM_NAME", ""),
        volume_name=os.getenv("VOLUME_NAME", ""),
        publish_metrics=os.getenv("ENABLE_CLOUDWATCH_METRICS", "false").lower()
        == "true",
        metric_namespace=os.getenv(
            "CLOUDWATCH_METRIC_NAMESPACE", DEFAULT_METRIC_NAMESPACE
        ),
        deadline=deadline,
    )
    return {"qtree_count": count}
