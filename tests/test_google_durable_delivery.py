"""Synthetic provider contract checks; never contacts Google."""
import json
import httpx
import pytest
from app.services.calendar.google_event_delivery import create_reserved_event, delete_owned_event, EventDeliveryError

def test_lost_response_retries_same_event_and_rejects_stale_generation():
    events = {}
    first = [True]
    calls = []
    def transport(request):
        calls.append(request.method)
        if request.method == "POST":
            data = json.loads(request.content); ident = data["id"]
            if ident in events: return httpx.Response(409)
            events[ident] = {**data, "etag": "synthetic-revision"}
            if first[0]:
                first[0] = False
                raise httpx.ReadTimeout("synthetic response lost", request=request)
            return httpx.Response(200, json=events[ident])
        ident = request.url.path.rsplit("/",1)[-1]
        if request.method == "GET":
            return httpx.Response(200,json=events[ident]) if ident in events else httpx.Response(404)
        if request.method == "PATCH":
            assert request.headers.get("If-Match") == "synthetic-revision"
            events[ident].update(json.loads(request.content))
            return httpx.Response(200,json=events[ident])
        if request.method == "DELETE":
            assert request.headers.get("If-Match") == "synthetic-revision"
            del events[ident]
            return httpx.Response(204)
        raise AssertionError(request.method)
    kwargs=dict(api_base="https://calendar.example.invalid",calendar_id="synthetic",
        access_token="synthetic",reserved_id="abc12345",booking_id=1,tenant_id=2,
        generation=2,fields={"summary":"test","start":{"dateTime":"2030-01-01T00:00:00+00:00"},
                             "end":{"dateTime":"2030-01-01T01:00:00+00:00"}})
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        with pytest.raises(httpx.ReadTimeout): create_reserved_event(client,**kwargs)
        result = create_reserved_event(client,**kwargs)
        assert result["id"] == "abc12345" and len(events) == 1
        assert calls == ["POST","POST","GET"]  # same event needs no patch
        events["abc12345"]["extendedProperties"]["private"]["fb_generation"]="3"
        with pytest.raises(EventDeliveryError): create_reserved_event(client,**kwargs)
        with pytest.raises(EventDeliveryError):
            delete_owned_event(client,api_base=kwargs["api_base"],calendar_id="synthetic",
                access_token="synthetic",event_id="abc12345",booking_id=1,tenant_id=2,generation=2)
        assert "abc12345" in events
        events["abc12345"]["extendedProperties"]["private"]["fb_generation"]="2"
        delete_owned_event(client,api_base=kwargs["api_base"],calendar_id="synthetic",
            access_token="synthetic",event_id="abc12345",booking_id=1,tenant_id=2,generation=2)
        assert events == {}
