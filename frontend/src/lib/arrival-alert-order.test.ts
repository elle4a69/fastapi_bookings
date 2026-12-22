// @ts-expect-error Node test types are intentionally excluded from the app build.
import assert from "node:assert/strict";
// @ts-expect-error Node test types are intentionally excluded from the app build.
import test from "node:test";
import { isStaleArrivalActivation, rememberArrivalAcknowledgement } from "./arrival-alert-order.ts";

test("acknowledgement before delayed arrival suppresses the old activation", () => {
  const acknowledged = new Set<string>();
  rememberArrivalAcknowledgement("arrival_acknowledged", "arrival:42", acknowledged);
  assert.equal(isStaleArrivalActivation("arrival_activated", "arrival:42", acknowledged), true);
  assert.equal(isStaleArrivalActivation("customer_arrival_deferred", "arrival:42", acknowledged), true);
  assert.equal(isStaleArrivalActivation("arrival_repeat", "arrival:42", acknowledged), true);
  assert.equal(isStaleArrivalActivation("arrival_activated", "arrival:43", acknowledged), false);
  assert.equal(isStaleArrivalActivation("arrival_message", "arrival:42", acknowledged), false);
  assert.equal(isStaleArrivalActivation("appointment_workflow_alert", "workflow:42", acknowledged), false);
});
test("other silence events do not hide future arrivals", () => {
  const acknowledged = new Set<string>();
  rememberArrivalAcknowledgement("silence", "arrival:42", acknowledged);
  rememberArrivalAcknowledgement("arrival_acknowledged", "workflow:42", acknowledged);
  assert.equal(isStaleArrivalActivation("arrival_activated", "arrival:42", acknowledged), false);
  rememberArrivalAcknowledgement("arrival_closed", "arrival:42", acknowledged);
  assert.equal(isStaleArrivalActivation("arrival_activated", "arrival:42", acknowledged), true);
});
