"""Explicit appointment references must not silently select another booking."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services.booking.appointment_workflow_service import _mentions_other_appointment


@pytest.mark.parametrize("body,requires_review", [
    ("I am late for my 6pm appointment", True),
    ("I am late for my 10am appointment", False),
    ("I will be there at 6pm", False),
    ("I am asking about someone else's booking", True),
    ("I am late for my appointment tomorrow", True),
])
def test_explicit_reference_is_checked_against_case(body, requires_review):
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(timezone="UTC")
    booking = SimpleNamespace(tenant_id=1, start_time=datetime(2026, 12, 15, 10, tzinfo=timezone.utc))
    assert _mentions_other_appointment(db, body=body, booking=booking) is requires_review
