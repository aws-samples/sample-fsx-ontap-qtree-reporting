"""Create ONTAP NFS qtrees, export rules, and tree quotas when the stack is created."""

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
from typing import Any

try:
    import boto3
except ModuleNotFoundError:  # Allows local unit tests without the Lambda SDK.
    boto3 = None


GIB = 1024**3
MAX_PAGES = 100
# Stop ONTAP work this long before the Lambda timeout, so FAILED is sent.
DEADLINE_MARGIN_SECONDS = 60
NAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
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


class OntapApi:
    """ONTAP REST client for the provisioning custom resource."""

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
            "Content-Type": "application/json",
        }
        self.timeout = timeout
        # Always verify the FSx certificate and hostname.
        self.ssl_context = ssl.create_default_context(cadata=ca_pem)
        # Secret values that must never appear in an error message.
        self._secrets = {password}

    def _redact(self, text: str) -> str:
        for secret in self._secrets:
            if secret:
                text = text.replace(secret, "***")
        return SENSITIVE_VALUE.sub(r"\1***", text)

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not path.startswith("/"):
            path = f"/{path}"
        url = f"{self.base_url}{path}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        payload = json.dumps(body).encode() if body is not None else None
        if body:
            self._secrets.update(
                str(value)
                for key, value in body.items()
                if "password" in key.lower() and value
            )
        request = urllib.request.Request(
            _require_https(url), data=payload, headers=self.headers, method=method
        )
        time_left = self.deadline - time.monotonic()
        if time_left <= 0:
            raise TimeoutError("Stopped before the Lambda timeout")
        try:
            with urllib.request.urlopen(  # nosec B310
                request, timeout=min(self.timeout, time_left), context=self.ssl_context
            ) as response:
                content = response.read()
                return json.loads(content) if content else {}
        except urllib.error.HTTPError as error:
            # Only the status and ONTAP's error code and message, never the
            # raw body: it may echo the password-bearing request.
            raise RuntimeError(
                f"ONTAP {method} {urllib.parse.urlsplit(path).path} failed with "
                f"HTTP {error.code}: {self._redact(_ontap_error(error.read()))}"
            ) from error

    def list_all(
        self, path: str, *, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        params = {"max_records": 1000, **(params or {})}
        records: list[dict[str, Any]] = []
        for _ in range(MAX_PAGES):
            page = self.request("GET", path, params=params)
            records.extend(page.get("records", []))
            next_link = page.get("_links", {}).get("next", {}).get("href")
            if not next_link:
                return records
            path, params = self._next_path(next_link), None
        raise RuntimeError(f"ONTAP returned more than {MAX_PAGES} pages")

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

    def request_and_wait(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        response = self.request(method, path, params=params, body=body)
        job_uuid = response.get("job", {}).get("uuid")
        if job_uuid:
            self.wait_for_job(job_uuid)
        return response

    def wait_for_job(self, job_uuid: str, timeout: int = 600) -> None:
        deadline = min(time.monotonic() + timeout, self.deadline)
        while time.monotonic() < deadline:
            job = self.request("GET", f"/api/cluster/jobs/{job_uuid}")
            state = str(job.get("state", "")).lower()
            if state == "success":
                return
            if state in {"failure", "paused"}:
                message = str(job.get("message") or "no ONTAP job detail")[:300]
                raise RuntimeError(
                    f"ONTAP job {job_uuid} ended in {state}: {self._redact(message)}"
                )
            time.sleep(min(5, max(0.0, deadline - time.monotonic())))
        raise TimeoutError(f"ONTAP job {job_uuid} did not finish in time")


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


def _file_system_management_host(file_system_id: str) -> str:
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


def _svm_nfs_host(svm_id: str) -> str:
    response = _aws_client("fsx").describe_storage_virtual_machines(
        StorageVirtualMachineIds=[svm_id]
    )
    svms = response.get("StorageVirtualMachines", [])
    if len(svms) != 1 or svms[0].get("Lifecycle") != "CREATED":
        raise RuntimeError(f"SVM {svm_id} is not ready")
    try:
        return svms[0]["Endpoints"]["Nfs"]["DNSName"]
    except KeyError as error:
        raise RuntimeError(f"SVM {svm_id} has no NFS endpoint") from error


def _definitions(value: Any) -> list[dict[str, Any]]:
    definitions = json.loads(value) if isinstance(value, str) else value
    if not isinstance(definitions, list) or not definitions:
        raise ValueError("At least one qtree definition is required")

    seen_qtrees: set[str] = set()
    normalized = []
    for item in definitions:
        qtree = str(item["qtree"])
        quota_gib = int(item["quota_gib"])
        owner_uid = int(item["owner_uid"])
        owner_gid = int(item["owner_gid"])
        if not NAME_PATTERN.fullmatch(qtree):
            raise ValueError(f"Invalid qtree name: {qtree}")
        if qtree.lower() in seen_qtrees:
            raise ValueError("Qtree names must be unique")
        if quota_gib < 1:
            raise ValueError("Quota must be positive")
        if not 0 <= owner_uid <= 4294967295 or not 0 <= owner_gid <= 4294967295:
            raise ValueError("Qtree owner UID and GID must be valid unsigned 32-bit IDs")
        seen_qtrees.add(qtree.lower())
        normalized.append(
            {
                "qtree": qtree,
                "quota_gib": quota_gib,
                "owner_uid": owner_uid,
                "owner_gid": owner_gid,
            }
        )
    return normalized


def _self_link(record: dict[str, Any]) -> str:
    link = record.get("_links", {}).get("self", {}).get("href")
    if not link:
        raise RuntimeError("ONTAP record did not include a self link")
    return link


def _ensure_export_policy(
    client: OntapApi,
    *,
    svm_name: str,
    policy_name: str,
    client_cidr: str,
    changes: list[str],
) -> None:
    """Create the export policy and one rule if missing; keep existing rules."""
    policies_path = "/api/protocols/nfs/export-policies"
    policies = client.list_all(
        policies_path,
        params={"svm.name": svm_name, "name": policy_name, "fields": "id,name"},
    )
    policy = next(
        (
            record
            for record in policies
            if str(record.get("name", "")).lower() == policy_name.lower()
        ),
        None,
    )
    if policy is None:
        client.request_and_wait(
            "POST",
            policies_path,
            params={"return_records": "true"},
            body={"svm": {"name": svm_name}, "name": policy_name},
        )
        changes.append(f"created NFS export policy {policy_name}")
        policies = client.list_all(
            policies_path,
            params={"svm.name": svm_name, "name": policy_name, "fields": "id,name"},
        )
        policy = next(
            (
                record
                for record in policies
                if str(record.get("name", "")).lower() == policy_name.lower()
            ),
            None,
        )
    if policy is None or policy.get("id") is None:
        raise RuntimeError(f"Unable to resolve NFS export policy {policy_name}")

    policy_id = policy["id"]
    rules_path = (
        f"{policies_path}/{urllib.parse.quote(str(policy_id), safe='')}/rules"
    )
    rules = client.list_all(rules_path, params={"fields": "index"})
    if rules:
        return
    client.request_and_wait(
        "POST",
        rules_path,
        params={"return_records": "true"},
        body={
            "clients": [{"match": client_cidr}],
            "protocols": ["nfs4"],
            "ro_rule": ["sys"],
            "rw_rule": ["sys"],
            "superuser": ["none"],
            "allow_suid": False,
        },
    )
    changes.append(f"created NFS export rule for {client_cidr}")


def reconcile_ontap(
    client: OntapApi,
    *,
    svm_name: str,
    volume_name: str,
    volume_uuid: str,
    export_policy_name: str,
    nfs_client_cidr: str,
    definitions: list[dict[str, Any]],
) -> dict[str, Any]:
    changes: list[str] = []
    _ensure_export_policy(
        client,
        svm_name=svm_name,
        policy_name=export_policy_name,
        client_cidr=nfs_client_cidr,
        changes=changes,
    )

    qtrees = client.list_all(
        "/api/storage/qtrees",
        params={
            "svm.name": svm_name,
            "volume.name": volume_name,
            "fields": "name",
        },
    )
    existing_qtrees = {
        record.get("name", "").lower() for record in qtrees if record.get("name")
    }
    for definition in definitions:
        qtree = definition["qtree"]
        # Create-only: an existing qtree is left as it is.
        if qtree.lower() in existing_qtrees:
            continue
        client.request_and_wait(
            "POST",
            "/api/storage/qtrees",
            params={"return_records": "true"},
            body={
                "svm": {"name": svm_name},
                "volume": {"name": volume_name},
                "name": qtree,
                "security_style": "unix",
                "unix_permissions": 750,
                "export_policy": {"name": export_policy_name},
                "user": {"id": definition["owner_uid"]},
                "group": {"id": definition["owner_gid"]},
            },
        )
        changes.append(f"created qtree {qtree}")

    rules = client.list_all(
        "/api/storage/quota/rules",
        params={
            "svm.name": svm_name,
            "volume.name": volume_name,
            "fields": "*",
        },
    )
    tree_rules = {
        record.get("qtree", {}).get("name", "").lower(): record
        for record in rules
        if record.get("type") == "tree" and record.get("qtree", {}).get("name")
    }
    quota_changed = False
    for definition in definitions:
        qtree = definition["qtree"]
        hard_limit = definition["quota_gib"] * GIB
        desired_space = {
            "hard_limit": hard_limit,
            "soft_limit": int(hard_limit * 0.9),
        }
        current = tree_rules.get(qtree.lower())
        current_space = current.get("space", {}) if current else {}
        if current is None:
            client.request_and_wait(
                "POST",
                "/api/storage/quota/rules",
                params={"return_records": "true"},
                body={
                    "svm": {"name": svm_name},
                    "volume": {"name": volume_name},
                    "type": "tree",
                    "qtree": {"name": qtree},
                    "space": desired_space,
                },
            )
            changes.append(f"created quota rule for {qtree}")
            quota_changed = True
        elif (
            current_space.get("hard_limit"),
            current_space.get("soft_limit"),
        ) != (desired_space["hard_limit"], desired_space["soft_limit"]):
            client.request_and_wait(
                "PATCH", _self_link(current), body={"space": desired_space}
            )
            changes.append(f"updated quota rule for {qtree}")
            quota_changed = True

    volume = client.request(
        "GET",
        f"/api/storage/volumes/{volume_uuid}",
        params={"fields": "quota.state,nas.export_policy"},
    )
    if volume.get("nas", {}).get("export_policy", {}).get("name") != (
        export_policy_name
    ):
        client.request_and_wait(
            "PATCH",
            f"/api/storage/volumes/{volume_uuid}",
            body={"nas": {"export_policy": {"name": export_policy_name}}},
        )
        changes.append(f"assigned export policy {export_policy_name} to volume")
    quota_state = volume.get("quota", {}).get("state")
    if quota_changed and quota_state == "on":
        client.request_and_wait(
            "PATCH",
            f"/api/storage/volumes/{volume_uuid}",
            body={"quota": {"enabled": False}},
        )
        quota_state = "off"
        changes.append("disabled quotas for policy refresh")
    if quota_state != "on":
        client.request_and_wait(
            "PATCH",
            f"/api/storage/volumes/{volume_uuid}",
            body={"quota": {"enabled": True}},
        )
        changes.append("enabled quotas")

    return {"change_count": len(changes), "changes": changes}


READ_ONLY_ROLE = "fsxadmin-readonly"
READ_ONLY_APPLICATIONS = [{"application": "http", "authentication_methods": ["password"]}]


def ensure_read_only_account(
    client: OntapApi, *, username: str, password: str
) -> list[str]:
    """Create the cluster-scoped read-only REST account used by the reporter."""
    accounts = client.list_all(
        "/api/security/accounts",
        params={"name": username, "fields": "name,role,applications"},
    )
    current = next((item for item in accounts if item.get("name") == username), None)
    if current is None:
        client.request_and_wait(
            "POST",
            "/api/security/accounts",
            body={
                "name": username,
                "password": password,
                "role": {"name": READ_ONLY_ROLE},
                "applications": READ_ONLY_APPLICATIONS,
            },
        )
        return [f"created read-only ONTAP account {username}"]
    if current.get("role", {}).get("name") != READ_ONLY_ROLE or not any(
        app.get("application") == "http"
        and "password" in app.get("authentication_methods", [])
        for app in current.get("applications", [])
    ):
        raise RuntimeError(
            f"ONTAP account {username} exists without role {READ_ONLY_ROLE} "
            "and http password access"
        )
    return []


def _runtime_config() -> dict[str, Any]:
    """Read the targets from the function's environment, never from the event."""
    env = os.environ
    return {
        "file_system_id": env["FILE_SYSTEM_ID"],
        "svm_id": env["SVM_ID"],
        "svm_name": env["SVM_NAME"],
        "volume_name": env["VOLUME_NAME"],
        "volume_uuid": env["VOLUME_UUID"],
        "secret_arn": env["ADMIN_SECRET_ARN"],  # checkov:skip=CKV_SECRET_6: secret ARN lookup, not a secret
        "read_only_secret_arn": env["READ_ONLY_SECRET_ARN"],  # checkov:skip=CKV_SECRET_6: secret ARN lookup, not a secret
        "export_policy_name": env["EXPORT_POLICY_NAME"],
        "nfs_client_cidr": env["NFS_CLIENT_CIDR"],
        "definitions": _definitions(env["QTREE_DEFINITIONS"]),
    }


def _client(config: dict[str, Any], deadline: float) -> OntapApi:
    ca_pem = _regional_ca()
    username, password = _load_credentials(config["secret_arn"])
    host = _file_system_management_host(config["file_system_id"])
    return OntapApi(host, username, password, ca_pem, deadline=deadline)


def _physical_id(event: dict[str, Any]) -> str:
    """Reuse the event's ID; a new one names the file system and volume configured."""
    if "PhysicalResourceId" in event:
        return event["PhysicalResourceId"]
    target = f"{os.environ.get('FILE_SYSTEM_ID')}/{os.environ.get('VOLUME_UUID')}"
    return f"{event['StackId']}/{event['LogicalResourceId']}/ontap-config/{target}"


def _check_same_target(event: dict[str, Any]) -> None:
    """Fail an update that replaced the file system or volume.

    The target configured at creation is part of the PhysicalResourceId, so a
    rollback to it succeeds. Older IDs fall back to OldResourceProperties.
    """
    new = event["ResourceProperties"]
    requested = f"{new['FileSystemId']}/{new['VolumeUuid']}"
    _, _, configured = event["PhysicalResourceId"].partition("/ontap-config/")
    if not configured:
        old = event.get("OldResourceProperties", {})
        configured = f"{old.get('FileSystemId')}/{old.get('VolumeUuid')}"
    if requested != configured:
        raise RuntimeError(
            f"File system or volume replaced ({configured} -> {requested}). The "
            "configurator runs only at stack creation, so the new one has no qtrees, "
            "quotas or read-only account. Delete the stack and deploy it again."
        )


def _send_cfn_response(
    event: dict[str, Any],
    context: Any,
    status: str,
    *,
    data: dict[str, Any] | None = None,
    reason: str | None = None,
) -> None:
    body = {
        "Status": status,
        "Reason": reason or f"See CloudWatch Logs: {context.log_stream_name}",
        "PhysicalResourceId": _physical_id(event),
        "StackId": event["StackId"],
        "RequestId": event["RequestId"],
        "LogicalResourceId": event["LogicalResourceId"],
        "NoEcho": False,
        "Data": data or {},
    }
    encoded = json.dumps(body).encode()
    request = urllib.request.Request(
        _require_https(event["ResponseURL"]),
        data=encoded,
        headers={"content-length": str(len(encoded)), "content-type": ""},
        method="PUT",
    )
    with urllib.request.urlopen(request, timeout=30):  # nosec B310
        pass


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    if event.get("RequestType") == "Delete":
        _send_cfn_response(
            event,
            context,
            "SUCCESS",
            data={"Message": "No ONTAP changes; objects are removed with the file system"},
        )
        return {"status": "skipped"}
    if event.get("RequestType") not in {"Create", "Update"}:
        raise ValueError("Configurator accepts only CloudFormation requests")

    try:
        if event["RequestType"] == "Update":
            # Create-only: updates change nothing in ONTAP. The same
            # PhysicalResourceId is returned, and NfsDnsName again so the
            # stack outputs that read it still resolve.
            _check_same_target(event)
            data = {
                "Message": "No ONTAP changes on update; redeploy the stack to apply new settings",
                "NfsDnsName": _svm_nfs_host(str(event["ResourceProperties"]["SvmId"])),
            }
            _send_cfn_response(event, context, "SUCCESS", data=data)
            return data
        deadline = (
            time.monotonic()
            + context.get_remaining_time_in_millis() / 1000
            - DEADLINE_MARGIN_SECONDS
        )
        config = _runtime_config()
        client = _client(config, deadline)
        result = reconcile_ontap(
            client,
            svm_name=config["svm_name"],
            volume_name=config["volume_name"],
            volume_uuid=config["volume_uuid"],
            export_policy_name=config["export_policy_name"],
            nfs_client_cidr=config["nfs_client_cidr"],
            definitions=config["definitions"],
        )
        reader_name, reader_password = _load_credentials(config["read_only_secret_arn"])
        result["changes"] += ensure_read_only_account(
            client, username=reader_name, password=reader_password
        )
        result["change_count"] = len(result["changes"])
        print(json.dumps({"event_type": "ontap_reconcile", **result}, sort_keys=True))
        result["NfsDnsName"] = _svm_nfs_host(config["svm_id"])
        _send_cfn_response(event, context, "SUCCESS", data=result)
        return result
    except Exception as error:
        print(
            json.dumps(
                {
                    "event_type": "ontap_reconcile_error",
                    "error_type": type(error).__name__,
                    "message": str(error),
                }
            )
        )
        _send_cfn_response(
            event,
            context,
            "FAILED",
            reason=f"{type(error).__name__}: {str(error)[:900]}",
        )
        return {"status": "failed", "error_type": type(error).__name__}
