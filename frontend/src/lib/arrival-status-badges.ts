export type ArrivalBadgeTone =
  | "arrived"
  | "waiting"
  | "deferred"
  | "acknowledged"
  | "invited"
  | "closed"
  | "expired";

export interface ArrivalBadgeDescriptor {
  key: string;
  label: string;
  tone: ArrivalBadgeTone;
  pulse?: boolean;
}

export interface ArrivalBadgeInput {
  state: string;
  confirmed_arrived?: boolean;
  arrived_at?: string | null;
  acknowledged_at?: string | null;
  deferred_loud_alert_at?: string | null;
}

/**
 * Computes the persistent ARRIVED badge (when customer confirmed arrival)
 * alongside the current arrival session lifecycle badge.
 */
export function getArrivalStatusBadges(
  input: ArrivalBadgeInput,
): ArrivalBadgeDescriptor[] {
  const badges: ArrivalBadgeDescriptor[] = [];

  if (input.confirmed_arrived === true) {
    badges.push({
      key: "confirmed-arrived",
      label: "ARRIVED",
      tone: "arrived",
    });
  }

  const normalizedState = (input.state || "").toLowerCase();

  if (normalizedState === "closed") {
    badges.push({
      key: "lifecycle",
      label: "CLOSED",
      tone: "closed",
    });
  } else if (normalizedState === "expired") {
    badges.push({
      key: "lifecycle",
      label: "EXPIRED",
      tone: "expired",
    });
  } else if (normalizedState === "acknowledged" || Boolean(input.acknowledged_at)) {
    badges.push({
      key: "lifecycle",
      label: "ACKNOWLEDGED",
      tone: "acknowledged",
    });
  } else if (normalizedState === "arrived" || Boolean(input.arrived_at)) {
    if (input.deferred_loud_alert_at) {
      badges.push({
        key: "lifecycle",
        label: "WAITING (IN-ROOM DEFERRED)",
        tone: "deferred",
        pulse: true,
      });
    } else {
      badges.push({
        key: "lifecycle",
        label: "ACTIVE",
        tone: "waiting",
        pulse: true,
      });
    }
  } else {
    badges.push({
      key: "lifecycle",
      label: "INVITED",
      tone: "invited",
    });
  }

  return badges;
}

export function arrivalBadgeClassName(tone: ArrivalBadgeTone): string {
  switch (tone) {
    case "arrived":
      return "bg-emerald-600 hover:bg-emerald-600 text-white border-emerald-700 font-bold";
    case "deferred":
      return "bg-amber-600 hover:bg-amber-600 text-white border-amber-700 font-bold";
    case "waiting":
      return "bg-amber-500 hover:bg-amber-500 text-white border-amber-600 font-bold";
    case "acknowledged":
      return "text-emerald-700 dark:text-emerald-400 border-emerald-300 dark:border-emerald-700 bg-emerald-50 dark:bg-emerald-950/40";
    case "invited":
      return "text-blue-700 dark:text-blue-400 border-blue-300 dark:border-blue-700 bg-blue-50 dark:bg-blue-950/40";
    case "expired":
      return "text-red-700 dark:text-red-400 border-red-300 dark:border-red-700 bg-red-50 dark:bg-red-950/40";
    case "closed":
    default:
      return "text-muted-foreground border-border bg-muted/40";
  }
}
