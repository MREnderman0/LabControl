"""A current SDK or USB observation may expedite an existing attempt, not verify identity."""

from dataclasses import dataclass

from lab_control.domain.connections import canonical_resource


@dataclass(frozen=True)
class EndpointBinding:
    adapter: str
    transport: str
    resource: str
    serial: str
    instance: str

    @classmethod
    def saved(cls, row):
        config = row["config"]
        known = (row.get("identity") or {}).get("serial")
        serial = config.get("expected_serial") or known
        if not serial or (known and serial != known) or config.get("adapter") != row.get("adapterId"):
            return None
        return cls(
            config["adapter"],
            config["transport"],
            canonical_resource(config["resource"]),
            serial,
            config.get("usb_instance_id", ""),
        )

    @classmethod
    def enumerated(cls, row, result, run):
        if (
            not run
            or result.get("reason") != "sdk_identity_requires_explicit_connection"
            or result.get("errorCode")
            or result.get("blockingOwners")
        ):
            return None
        entry = row["candidates"].get(result["resource"], {})
        saved = cls.saved(row)
        if (
            not saved
            or saved.resource != canonical_resource(result["resource"])
            or entry.get("retired")
            or entry.get("presenceState") != "present"
            or entry.get("evidenceScanRunId") != run
        ):
            return None
        for name, evidence in entry.get("sources", {}).items():
            if evidence.get("scanRunId") != run:
                continue
            raw = evidence.get("rawDescriptor", {})
            if name == "usb_pnp" and (
                saved.instance
                and row.get("identityKey")
                and raw.get("PNPDeviceID") == saved.instance
                and raw.get("ConfigManagerErrorCode") == 0
            ):
                # USB descriptors do not prove an instrument serial. A prior
                # verified asset and the original intent must both match.
                return saved
            if name.startswith("sdk:") and (
                raw.get("adapter") == saved.adapter
                and raw.get("transport") == saved.transport
                and raw.get("serial") == saved.serial
                and raw.get("available", True)
            ):
                return saved
        return None
