"""Build a secret-bearing deployment directory from local OCI exports.

The script intentionally never prints OCIDs, keys, tokens, or request bodies.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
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
    source_dir = Path(__file__).resolve().parent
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
    deploy_dir.mkdir(mode=0o700)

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
        "key_file=/opt/oracle-instance-retry/runtime/oci_api_private_key.pem",
        config_text,
    )
    if "key_file=" not in config_text:
        config_text += "\nkey_file=/opt/oracle-instance-retry/runtime/oci_api_private_key.pem\n"
    (deploy_dir / "oci_config").write_text(config_text, encoding="utf-8")
    shutil.copy2(private_key_path, deploy_dir / "oci_api_private_key.pem")
    shutil.copy2(ssh_public_key_path, deploy_dir / "instance_ssh_key.pub")
    if args.telegram_token:
        telegram_token_path = Path(args.telegram_token).resolve()
        if not telegram_token_path.is_file():
            raise FileNotFoundError(telegram_token_path)
        shutil.copy2(telegram_token_path, deploy_dir / "telegram_bot_token")

    ad = str(require(body, "availabilityDomain"))
    env = {
        "OCI_CONFIG": "/opt/oracle-instance-retry/runtime/oci_config",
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
        "SSH_AUTHORIZED_KEYS_FILE": "/opt/oracle-instance-retry/instance_ssh_key.pub",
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
        "RETRY_STATUS_FILE": "/opt/oracle-instance-retry/runtime/retry-status.json",
        "TELEGRAM_BOT_TOKEN_FILE": "/opt/oracle-instance-retry/runtime/telegram_bot_token",
        "TELEGRAM_ALLOWED_CHAT_IDS": "",
    }
    (deploy_dir / "oci.env").write_text(
        "\n".join(f"{key}={env_value(value)}" for key, value in env.items()) + "\n",
        encoding="utf-8",
    )
    for item in deploy_dir.iterdir():
        item.chmod(0o600)
    print("Deployment secrets prepared without disclosure.")


if __name__ == "__main__":
    credentials_dir = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--har", default=credentials_dir / "cloud.oracle.com.har")
    parser.add_argument("--config-preview", default=credentials_dir / "Fingerprint.txt")
    parser.add_argument("--private-key", default=credentials_dir / "oci_api_private_key.pem")
    parser.add_argument("--ssh-public-key", default=credentials_dir / "instance_ssh_key.pub")
    parser.add_argument("--telegram-token")
    parser.add_argument("--output", default=Path(__file__).resolve().parent / ".deploy")
    main(parser.parse_args())
