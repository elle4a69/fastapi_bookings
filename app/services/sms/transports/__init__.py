from typing import Dict
from .base import SmsTransportAdapter
from .fake import FakeTransportAdapter
from .mobilemessage import MobileMessageAdapter
from .android_gateway import AndroidSmsGatewayAdapter

_transports: Dict[str, SmsTransportAdapter] = {
    "simulator": FakeTransportAdapter(),
    "mobilemessage": MobileMessageAdapter(),
    "android_gateway": AndroidSmsGatewayAdapter(),
}

def get_transport_adapter(transport_type: str) -> SmsTransportAdapter:
    """Resolve the transport adapter for the given type name."""
    adapter = _transports.get(transport_type.lower())
    if not adapter:
        raise ValueError(f"Unknown transport type: {transport_type}")
    return adapter
