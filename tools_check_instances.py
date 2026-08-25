"""One-off diagnostic: print a redacted instance count for one runtime."""

import sys

from oci_inventory import get_instance_inventory


def main() -> int:
    runtime = sys.argv[1]
    inventory = get_instance_inventory(runtime)
    print(
        "total={total} arm={arm} arm_states={states}".format(
            total=inventory["total"],
            arm=inventory["arm"],
            states=",".join(inventory["armStates"]) or "none",
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
