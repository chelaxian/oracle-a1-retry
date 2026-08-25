"""Read-only OCI instance inventory for a single country runtime."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import oci
from dotenv import dotenv_values

ARM_SHAPE = "VM.Standard.A1.Flex"
ACTIVE_STATES = {"PROVISIONING", "STARTING", "RUNNING", "STOPPING", "STOPPED"}


def get_instance_inventory(runtime_dir: Path) -> dict:
    """Return a redacted, read-only summary of instances in one tenancy.

    OCI credentials stay in the country runtime directory. The result contains
    no OCIDs, user identifiers, or private-key details, so it is safe to pass
    to the Telegram formatting layer.
    """
    runtime_dir = Path(runtime_dir).resolve()
    env = dotenv_values(runtime_dir / "oci.env")
    compartment_id = (env.get("OCI_COMPARTMENT_ID") or "").strip()
    config_name = (env.get("OCI_CONFIG") or "oci_config").strip()
    config_path = Path(config_name)
    if not config_path.is_absolute():
        config_path = runtime_dir / config_path
    if not compartment_id:
        raise ValueError("OCI_COMPARTMENT_ID is missing")

    config = oci.config.from_file(str(config_path))
    key_file = config.get("key_file")
    if key_file and not Path(key_file).is_absolute():
        config["key_file"] = str(runtime_dir / key_file)

    instances = oci.core.ComputeClient(config).list_instances(compartment_id).data
    active = [item for item in instances if item.lifecycle_state in ACTIVE_STATES]
    arm = [item for item in active if item.shape == ARM_SHAPE]
    return {
        "checkedAt": datetime.now(timezone.utc).isoformat(),
        "total": len(active),
        "arm": len(arm),
        "armStates": sorted({item.lifecycle_state for item in arm}),
    }
