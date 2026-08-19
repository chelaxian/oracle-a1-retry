"""Build a secret-bearing deployment directory from local OCI exports.

Produces per-country secrets under a local .deploy-<country> directory that
mirror the multi-country server layout:

    /opt/oracle-instance-retry/runtime/<country>/oci_config
    /opt/oracle-instance-retry/runtime/<country>/oci_api_private_key.pem
    /opt/oracle-instance-retry/runtime/<country>/instance_ssh_key.pub
    /opt/oracle-instance-retry/runtime/<country>/oci.env

The script intentionally never prints OCIDs, keys, tokens, or request bodies.
"""

from __future__ import annotations

import json
import re
import shutil
import argparse
from pathlib import Path


def env_value(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value).lower()
    return str(value).replace("\n", " ").strip()


def require(data: dict, name: str) -> object:
    value = data.get(name)
    if value in (None, ""):
        raise ValueError(f"HAR does not contain required field: {name}")
    return value


def main(args: argparse.Namespace) -> None:
    country = args.country.strip().lower()
    if not re.fullmatch(r"[a-z0-9]+", country):
        raise ValueError("--country must be a short lowercase code, e.g. uk, it, fr, uae")

    har_path = Path(args.har).resolve()
    config_preview_path = Path(args.config_preview).resolve()
    private_key_path = Path(args.private_key).resolve()
    ssh_public_key_path = Path(args.ssh_public_key).resolve()
    deploy_dir = Path(args.output).resolve()

    for item in (har_path, config_preview_path, private_key_path, ssh_public_key_path):
        if not item.is_file():
            raise FileNotFoundError(item)

    har = json.loads(har_path.read_text(encoding="utf-8"))
    request = next(
        entry["request"] for entry in har["log"]["entries"]
        if entry["request"]["method"] == "POST"
        and "/20160918/instances" in entry["request"]["url"]
    )
    body = json.loads(request["postData"]["text"])
    source = require(body, "sourceDetails")
    if source.get("sourceType") != "bootVolume":
        raise ValueError("HAR request is not a boot-volume launch")
    vnic = require(body, "createVnicDetails")
    shape = require(body, "shapeConfig")

    if deploy_dir.exists():
        shutil.rmtree(deploy_dir)
    deploy_dir.mkdir(mode=0o700, parents=True)

    remote_country_dir = f"/opt/oracle-instance-retry/runtime/{country}"

    config_text = config_preview_path.read_text(encoding="utf-8")
    section_start = re.search(r"(?m)^\[DEFAULT\]\s*$", config_text)
    if not section_start:
        raise ValueError("Config preview does not contain a [DEFAULT] section")
    config_text = config_text[section_start.start():]
    for field in ("user", "fingerprint", "tenancy", "region"):
        if not re.search(rf"(?m)^{field}=.+$", config_text):
            raise ValueError(f"Config preview is missing {field}")
    config_text = re.sub(
        r"(?m)^key_file=.*$",
        f"key_file={remote_country_dir}/oci_api_private_key.pem",
        config_text,
    )
    if "key_file=" not in config_text:
        config_text += f"\nkey_file={remote_country_dir}/oci_api_private_key.pem\n"
    (deploy_dir / "oci_config").write_text(config_text, encoding="utf-8")
    shutil.copy2(private_key_path, deploy_dir / "oci_api_private_key.pem")
    shutil.copy2(ssh_public_key_path, deploy_dir / "instance_ssh_key.pub")

    ad = str(require(body, "availabilityDomain"))
    env = {
        "OCI_CONFIG": f"{remote_country_dir}/oci_config",
        "OCI_COMPARTMENT_ID": require(body, "compartmentId"),
        "OCI_AVAILABILITY_DOMAIN": ad,
        "OCT_FREE_AD": ad.rsplit(":", 1)[-1],
        "OCI_BOOT_VOLUME_ID": require(source, "bootVolumeId"),
        "OCI_SUBNET_ID": require(vnic, "subnetId"),
        "DISPLAY_NAME": require(body, "displayName"),
        "OCI_COMPUTE_SHAPE": require(body, "shape"),
        "OCPUS": require(shape, "ocpus"),
        "MEMORY_GB": require(shape, "memoryInGBs"),
        "REQUEST_WAIT_TIME_SECS": "60",
        "SSH_AUTHORIZED_KEYS_FILE": f"{remote_country_dir}/instance_ssh_key.pub",
        "ASSIGN_PUBLIC_IP": vnic.get("assignPublicIp", False),
        "ASSIGN_PRIVATE_DNS_RECORD": vnic.get("assignPrivateDnsRecord", True),
        "ASSIGN_IPV6_IP": vnic.get("assignIpv6Ip", False),
        "PRIVATE_IP": vnic.get("privateIp", ""),
        "HOSTNAME_LABEL": vnic.get("hostnameLabel", ""),
        "SECOND_MICRO_INSTANCE": "False",
        "OCI_IMAGE_ID": "",
        "OPERATING_SYSTEM": "",
        "OS_VERSION": "",
        "BOOT_VOLUME_SIZE": "50",
        "NOTIFY_EMAIL": "False",
        "EMAIL": "",
        "EMAIL_PASSWORD": "",
        "DISCORD_WEBHOOK": "",
        "RETRY_STATUS_FILE": f"{remote_country_dir}/retry-status.json",
    }
    (deploy_dir / "oci.env").write_text(
        "\n".join(f"{key}={env_value(value)}" for key, value in env.items()) + "\n",
        encoding="utf-8",
    )
    for item in deploy_dir.iterdir():
        item.chmod(0o600)
    print(f"Deployment secrets for '{country}' prepared without disclosure.")


if __name__ == "__main__":
    credentials_dir = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--country", required=True, help="Short lowercase code, e.g. uk, it, fr, uae")
    parser.add_argument("--har", default=credentials_dir / "cloud.oracle.com.har")
    parser.add_argument("--config-preview", default=credentials_dir / "Fingerprint.txt")
    parser.add_argument("--private-key", default=credentials_dir / "oci_api_private_key.pem")
    parser.add_argument("--ssh-public-key", default=credentials_dir / "instance_ssh_key.pub")
    parser.add_argument("--output", default=None, help="Defaults to ./.deploy-<country>")
    parsed = parser.parse_args()
    if parsed.output is None:
        parsed.output = Path(__file__).resolve().parent / f".deploy-{parsed.country.strip().lower()}"
    main(parsed)

