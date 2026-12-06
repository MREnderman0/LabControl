"""Compatibility exports for the existing XMT transport API."""

from lab_control.instruments.common.coremorrow_transport import (
    XmtSerialTransport as XmtSerialTransport,
)
from lab_control.instruments.common.coremorrow_transport import (
    XmtVisaTransport as XmtVisaTransport,
)
from lab_control.instruments.common.coremorrow_transport import (
    create_transport as create_transport,
)
