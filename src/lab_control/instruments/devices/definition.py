"""Pure metadata contract for model packages; no driver or hardware access."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from lab_control.domain.connections import ConnectionConfig, SdkResource
from lab_control.domain.instruments import (
    CapabilitySet,
    DeviceIdentity,
    InstrumentAdapter,
    Measurement,
    MeasurementBatch,
)
from lab_control.domain.metrics import MetricProfile
from lab_control.domain.oscilloscope import ScopeDisplay
from lab_control.domain.processing import ProcessingProfile
from lab_control.instruments.base import Profile, ScpiAdapter


@dataclass(frozen=True)
class DeviceDocumentation:
    title: str
    card: str
    connection: str
    driver: str


@dataclass(frozen=True)
class DeviceModel:
    """Identity and documentation metadata for devices without a SCPI profile."""

    adapter_id: str
    manufacturer: tuple[str, ...]
    models: tuple[str, ...]
    category: str
    source: str
    revision: str
    acquisition: str = ""


@dataclass(frozen=True)
class TimedPhaseDefaults:
    """One set of verified finite-capture defaults for the GUI and source descriptions."""

    points: int
    sample_rate: int
    duration: int


@dataclass(frozen=True)
class DeviceDefinition:
    profile: Profile | None
    adapter_type: type[ScpiAdapter] | None
    documentation: DeviceDocumentation
    root: Path
    socket_port: int | None = None
    deployment_components: tuple[str, ...] = ()
    factory: Callable[[ConnectionConfig], InstrumentAdapter] | None = None
    # Model-owned transport selection keeps framing and serial defaults beside
    # the model protocol while the registry remains the single dispatch point.
    transport_factory: Callable[[ConnectionConfig, Any], Any] | None = None
    capability_schema: Callable[[ConnectionConfig], CapabilitySet] | None = None
    channel_capability_schema: Callable[[ConnectionConfig, int], CapabilitySet] | None = None
    discovery_factory: Callable[[], Any] | None = None
    identity_requires_adapter: bool = False
    # Identity handshake itself changes the instrument's panel/control mode.
    discovery_enumeration_only: bool = False
    discovery_identity: Callable[[Any, ConnectionConfig], DeviceIdentity] | None = None
    # Pure match against a shared protocol's configuration payload. The registered
    # model then performs its own exact, read-only identity verification.
    discovery_config_match: Callable[[bytes], bool] | None = None
    # Model-owned normalization for explicitly saved discovery endpoints.  The
    # common discovery service supplies only the current physical IPv4 sources;
    # transport selection and model-specific routing stay in the device pack.
    discovery_config: Callable[[ConnectionConfig, tuple[str, ...]], ConnectionConfig] | None = None
    # Rebuild only the protocol/resource for a verified asset's current DHCP IP.
    # The caller supplies a fresh config without serial, limits, aliases or options.
    discovery_lan_config: Callable[[ConnectionConfig, str], ConnectionConfig] | None = None
    # Power supplies opt into their management surface. Other categories retain
    # existing routing unless monitoring_surface=False explicitly places a
    # finite-capture model on its management surface only.
    management_surface: bool = False
    monitoring_surface: bool = True
    # Models that expose monitoring/recording without a parameter-control page.
    monitoring_only: bool = False
    # Explicit, model-owned read-only acceptance entry, also usable by frozen CLI.
    readonly_check: Callable[..., dict[str, Any]] | None = None
    model: DeviceModel | None = None
    discovery_enumerator: Callable[[ConnectionConfig], tuple[str | SdkResource, ...]] | None = None
    discovery_transports: tuple[str, ...] = ()
    # Enumeration may publish a candidate, but these transports require an
    # explicit connection before identity probing may construct an adapter.
    # This is independent of identity_requires_adapter (how to probe).
    discovery_connection_only_transports: tuple[str, ...] = ()
    supported_transports: tuple[str, ...] = ()
    acquisition_kinds: tuple[str, ...] = ()
    acquisition_initiate_default: bool = False
    acquisition_initiate_editable: bool = True
    acquisition_requires_confirmation: bool = False
    serial_driver_managed: bool = False
    # Shared workspaces must respect instruments which measure one input at a time.
    acquisition_channel_selection: str = "multiple"
    offline_processing: ProcessingProfile | None = None
    metric_profiles: tuple[MetricProfile, ...] = ()
    # Replace this generated candidate name with the documentation title once identified.
    pending_display_name: str = ""
    # Desktop reconnect policy for serial devices: instrument serial, USB bridge, or protocol.
    serial_autoconnect: str = ""
    manual_connection_only: bool = False
    transport_adapter: Callable[[ConnectionConfig, Any], InstrumentAdapter] | None = None
    manual_connection_label: str = ""
    manual_connection_note: str = ""
    manual_usb_id: tuple[int, int] | None = None
    bound_usb_instance: str = ""
    auto_record_plan: Callable[..., Any] | None = None
    # For these actions a direct manual click provides confirmation; automation still requires authority.
    direct_click_operations: tuple[str, ...] = ()
    # Data-source keys verified to accept a channel subset in one acquisition.
    multi_channel_sources: tuple[str, ...] = ()
    nameable_channels: Callable[[ConnectionConfig], tuple[int, ...]] | None = None

    # Some SDKs know enabled inputs only after explicit configuration in this session.
    recording_channels_from_status: Callable[[dict[str, Any]], tuple[int, ...]] | None = None

    export_recorded_frame: Callable[[Path, dict[str, Any]], None] | None = None

    # Optional fixed edges of the default live dBm viewport (bottom, top).
    spectrum_view_dbm: tuple[float | None, float | None] = (None, None)

    # Additional views of one physical asset (never separate inventory or sessions).
    role_categories: tuple[str, ...] = ()
    role_page_factory: Callable[..., Any] | None = None
    # Model factories import their widgets only when the corresponding category is opened.
    phase_round_panel_factory: Callable[..., Any] | None = None
    draft_scope_controls_factory: Callable[..., Any] | None = None
    timed_phase: TimedPhaseDefaults | None = None
    # Optional display metadata for SDK batches without a standard scope_display entry.
    scope_display: Callable[[Measurement, MeasurementBatch], ScopeDisplay | None] | None = None
    acquisition_initiate_note: str = ""
    canonical_serial: Callable[[str], str] | None = None
    readonly_probe: Callable[[ConnectionConfig], DeviceIdentity] | None = None

    inspect_component: Callable[[dict], tuple[str, str]] | None = None
    # Installation material can be optional or only needed on a local route.
    component_required: Callable[[ConnectionConfig, str], bool] | None = None
    component_executable: Callable[[str], Path] | None = None
    # Local watch rows can consume existing frames without advertising a remote metric.
    watch_only_profiles: tuple[MetricProfile, ...] = ()
    advertised_socket_port: Callable[[str, Callable[[str, str], bytes]], int | None] | None = None
    # A controller/bridge address is not necessarily the instrument's address.
    fixed_endpoint: bool = False

    @property
    def supports_network_relocation(self) -> bool:
        """Only a standard read-only SCPI ID or a model-owned LAN probe may follow a host."""
        if (
            self.fixed_endpoint
            or self.discovery_enumeration_only
            or self.discovery_connection_only_transports
        ):
            return False
        if self.discovery_lan_config or self.readonly_probe:
            return True
        return bool(
            self.profile
            and self.profile.identity_query == "*IDN?"
            and not self.identity_requires_adapter
            and not self.serial_driver_managed
            and not self.factory
            and not self.transport_factory
            and not self.transport_adapter
        )

    def matches_manual_port(self, descriptor: dict[str, Any]) -> bool:
        if self.bound_usb_instance:
            return str(descriptor.get("usb_instance_id") or "").upper() == self.bound_usb_instance.upper()
        return self.manual_usb_id is None or self.manual_usb_id == (
            descriptor.get("vid"),
            descriptor.get("pid"),
        )

    def __post_init__(self) -> None:
        profiles = self.metric_profiles + self.watch_only_profiles
        if len({p.id for p in profiles}) != len(profiles):
            raise ValueError("Duplicate metric profile ID")
        if self.acquisition_channel_selection not in {"single", "multiple"}:
            raise ValueError("Invalid acquisition channel selection")
        if self.profile is None:
            has_factory = self.factory is not None or (
                self.transport_factory is not None and self.transport_adapter is not None
            )
            if self.model is None or not has_factory or self.capability_schema is None:
                raise ValueError("Non-SCPI definitions require model metadata, factory and capability_schema")
            if self.adapter_type is not None:
                raise ValueError("SDK definitions must not declare a SCPI adapter type")
        elif self.adapter_type is None:
            raise ValueError("SCPI definitions require an adapter type")
        elif self.model is not None and self.model.adapter_id != self.profile.adapter_id:
            raise ValueError("Model metadata and profile adapter IDs disagree")

    @property
    def category(self) -> str:
        if self.profile is not None:
            return self.profile.category
        assert self.model is not None
        return self.model.category

    @property
    def adapter_id(self) -> str:
        if self.profile is not None:
            return self.profile.adapter_id
        assert self.model is not None
        return self.model.adapter_id
