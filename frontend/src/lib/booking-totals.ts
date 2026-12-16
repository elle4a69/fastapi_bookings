export type AdminBookingStatus =
  | "scheduled"
  | "arrived"
  | "not_arrived"
  | "no_show"
  | "cancelled";

export const ADMIN_BOOKING_STATUS_OPTIONS: Array<{
  value: AdminBookingStatus;
  label: string;
}> = [
  { value: "scheduled", label: "Scheduled" },
  { value: "arrived", label: "Arrived" },
  { value: "not_arrived", label: "Not Arrived" },
  { value: "no_show", label: "No-Show" },
  { value: "cancelled", label: "Cancelled" },
];

const VALID_ADMIN_STATUSES = new Set<AdminBookingStatus>([
  "scheduled",
  "arrived",
  "not_arrived",
  "no_show",
  "cancelled",
]);

export function deriveAdminBookingStatus(booking: {
  admin_status?: string | null;
  status?: string | null;
  arrived?: boolean;
}): AdminBookingStatus {
  const rawAdmin = (booking.admin_status || "").toLowerCase() as AdminBookingStatus;
  if (VALID_ADMIN_STATUSES.has(rawAdmin)) {
    return rawAdmin;
  }

  const rawStatus = (booking.status || "").toLowerCase();
  if (rawStatus === "cancelled") return "cancelled";
  if (rawStatus === "no_show") return "no_show";
  if (rawStatus === "pending") return "not_arrived";
  if (rawStatus === "in_progress" || rawStatus === "completed") return "arrived";
  return booking.arrived ? "arrived" : "scheduled";
}

export interface BookingAmountInput {
  basePrice?: number | string | null;
  extras?: number | string | null;
}

export interface BookingAmounts {
  basePrice: number;
  extras: number;
  gross: number;
  net: number;
  fortyPercentNet: number;
}

export interface BookingTotalsSummary {
  count: number;
  gross: number;
  extras: number;
  net: number;
  fortyPercentNet: number;
}

function parseFiniteNonNegative(val: number | string | null | undefined): number {
  if (val === null || val === undefined || val === "") return 0;
  const num = typeof val === "number" ? val : Number(val);
  if (!Number.isFinite(num) || num < 0) return 0;
  return Math.round(num * 100) / 100;
}

/**
 * Computes Gross, Extras, Net, and 40% Net for a booking.
 * Gross = basePrice + extras; Net = max(0, Gross - extras) = basePrice; 40% Net = Net * 0.4.
 */
export function computeBookingAmounts(input: BookingAmountInput): BookingAmounts {
  const basePrice = parseFiniteNonNegative(input.basePrice);
  const extras = parseFiniteNonNegative(input.extras);
  const gross = Math.round((basePrice + extras) * 100) / 100;
  const net = Math.max(0, Math.round((gross - extras) * 100) / 100);
  const fortyPercentNet = Math.round(net * 0.4 * 100) / 100;
  return { basePrice, extras, gross, net, fortyPercentNet };
}

export function summarizeBookingTotals(
  items: BookingAmountInput[],
): BookingTotalsSummary {
  let gross = 0;
  let extras = 0;
  let net = 0;
  let fortyPercentNet = 0;

  for (const item of items) {
    const amounts = computeBookingAmounts(item);
    gross += amounts.gross;
    extras += amounts.extras;
    net += amounts.net;
    fortyPercentNet += amounts.fortyPercentNet;
  }

  return {
    count: items.length,
    gross: Math.round(gross * 100) / 100,
    extras: Math.round(extras * 100) / 100,
    net: Math.round(net * 100) / 100,
    fortyPercentNet: Math.round(fortyPercentNet * 100) / 100,
  };
}

export function formatAudAmount(amount: number): string {
  const safe = Number.isFinite(amount) ? amount : 0;
  const prefix = safe < 0 ? "-$" : "$";
  return `${prefix}${Math.abs(safe).toFixed(2)}`;
}
