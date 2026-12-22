/** Prevent a delayed activation from re-sounding an arrival already acknowledged in this browser session. */
export function rememberArrivalAcknowledgement(eventType: string, alertId: string, acknowledged: Set<string>): void {
  if ((eventType !== "arrival_acknowledged" && eventType !== "arrival_closed") || !/^arrival:\d+$/.test(alertId)) return;
  acknowledged.add(alertId);
  if (acknowledged.size > 5000) {
    const oldest = acknowledged.values().next().value;
    if (oldest !== undefined) acknowledged.delete(oldest);
  }
}

export function isStaleArrivalActivation(eventType: string, alertId: string, acknowledged: ReadonlySet<string>): boolean {
  return (eventType === "arrival_activated" || eventType === "customer_arrival_deferred" || eventType === "arrival_repeat")
    && /^arrival:\d+$/.test(alertId) && acknowledged.has(alertId);
}
