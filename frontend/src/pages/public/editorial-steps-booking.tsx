import { useState, useEffect, useRef, useMemo, useCallback } from "react";
import { ChevronLeft, ChevronRight, CheckCircle2, ShieldCheck, AlertCircle } from "lucide-react";
import { apiClient } from "@/lib/api";

// ─── Types ────────────────────────────────────────────────────────────────────

export interface EditorialServiceItem {
  id: number | string;
  name: string;
  description?: string | null;
  duration: number;
  price?: number | null;
  provider_ids?: (number | string)[];
  addon_ids?: (number | string)[];
  active?: boolean;
  is_visible?: boolean;
}

export interface EditorialProviderItem {
  id: number | string;
  name: string;
  service_ids?: (number | string)[];
  location_ids?: (number | string)[];
  active?: boolean;
  is_visible?: boolean;
}

export interface EditorialLocationItem {
  id: number | string;
  name: string;
  address?: string | null;
  provider_ids?: (number | string)[];
  service_ids?: (number | string)[];
  active?: boolean;
  is_visible?: boolean;
}

export interface EditorialAddonItem {
  id: number | string;
  name: string;
  description?: string | null;
  price?: number | null;
  duration?: number | null;
  extra_duration_minutes?: number | null;
  is_visible?: boolean;
  active?: boolean;
  service_ids?: (number | string)[];
}

interface AvailabilitySlot {
  start_time: string;
  end_time: string;
  provider?: { id: number; name: string } | null;
  provider_id?: number | null;
}

interface CompletedBookingInfo {
  id: number | string;
  status?: string | null;
  serviceName: string;
  providerName: string;
  startTime: string;
  endTime: string;
  totalAmount: number;
  addonNames: string[];
  clientName: string;
}

export interface EditorialStepsBookingProps {
  formData: any;
  formSlug: string;
  services: EditorialServiceItem[];
  providers: EditorialProviderItem[];
  locations: EditorialLocationItem[];
  addons: EditorialAddonItem[];
  tenantName: string;
  tenantTimezone: string;
  tenantLogoUrl?: string | null;
  resolvedTenant?: string | null;
  isIframe?: boolean;
  initialServiceId?: string | null;
  initialProviderId?: string | null;
  initialLocationId?: string | null;
  tenantModules?: Record<string, boolean>;
}

type Step = 1 | "addons" | 2 | 3 | 4;

interface CalendarCell {
  year: number;
  month: number;
  day: number;
  isCurrentMonth: boolean;
  dateStr: string;
}

// ─── Helpers ──────────────────────────────────────────────────────────────────

const MONTH_NAMES = [
  "January", "February", "March", "April", "May", "June",
  "July", "August", "September", "October", "November", "December",
];

const POTENTIAL_TIMES: string[] = (() => {
  const times: string[] = [];
  for (let h = 0; h < 24; h++) {
    for (let m = 0; m < 60; m += 15) {
      times.push(`${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}`);
    }
  }
  return times;
})();

const normId = (id: unknown): string => {
  if (id === null || id === undefined) return "";
  return String(id).trim().replace(/^(prov|loc|svc|cat|client|addon)-/i, "");
};

const safeTimezone = (tz?: string | null): string => {
  if (!tz) return "UTC";
  try {
    new Intl.DateTimeFormat("en-US", { timeZone: tz }).format(new Date());
    return tz;
  } catch {
    return "UTC";
  }
};

const getSlotTzParts = (isoString: string, tz: string) => {
  const fmt = new Intl.DateTimeFormat("en-CA", {
    timeZone: tz,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
  const parts = fmt.formatToParts(new Date(isoString));
  const v = (t: string) => parts.find((p) => p.type === t)?.value ?? "";
  const rawHour = v("hour");
  const hour = rawHour === "24" ? "00" : rawHour;
  return {
    dateStr: `${v("year")}-${v("month")}-${v("day")}`,
    timeStr: `${hour}:${v("minute")}`,
  };
};

const timeToMinutes = (timeStr: string) => {
  const [h, m] = timeStr.split(":").map(Number);
  return h * 60 + m;
};

const getTzWeekday = (year: number, month: number, day: number, tz: string) => {
  const fmt = new Intl.DateTimeFormat("en-US", { timeZone: tz, weekday: "short" });
  const name = fmt.format(new Date(Date.UTC(year, month, day, 12)));
  return ({ Sun: 0, Mon: 1, Tue: 2, Wed: 3, Thu: 4, Fri: 5, Sat: 6 } as Record<string, number>)[name] ?? 0;
};

const getDaysInMonth = (year: number, month: number) => new Date(year, month + 1, 0).getDate();

const getTzYearMonth = (date: Date, tz: string) => {
  const fmt = new Intl.DateTimeFormat("en-CA", { timeZone: tz, year: "numeric", month: "2-digit" });
  const parts = fmt.formatToParts(date);
  return {
    year: Number(parts.find((p) => p.type === "year")?.value ?? date.getFullYear()),
    month: Number(parts.find((p) => p.type === "month")?.value ?? date.getMonth() + 1) - 1,
  };
};

const getCalendarCells = (year: number, month: number, tz: string): CalendarCell[] => {
  const startWd = getTzWeekday(year, month, 1, tz);
  const numDays = getDaysInMonth(year, month);
  const prevMonth = month === 0 ? 11 : month - 1;
  const prevYear = month === 0 ? year - 1 : year;
  const numPrevDays = getDaysInMonth(prevYear, prevMonth);
  const nextMonth = month === 11 ? 0 : month + 1;
  const nextYear = month === 11 ? year + 1 : year;

  const cells: CalendarCell[] = [];
  for (let i = startWd - 1; i >= 0; i--) {
    const d = numPrevDays - i;
    cells.push({
      year: prevYear,
      month: prevMonth,
      day: d,
      isCurrentMonth: false,
      dateStr: `${prevYear}-${String(prevMonth + 1).padStart(2, "0")}-${String(d).padStart(2, "0")}`,
    });
  }
  for (let i = 1; i <= numDays; i++) {
    cells.push({
      year,
      month,
      day: i,
      isCurrentMonth: true,
      dateStr: `${year}-${String(month + 1).padStart(2, "0")}-${String(i).padStart(2, "0")}`,
    });
  }
  for (let i = 1; i <= 42 - cells.length; i++) {
    cells.push({
      year: nextYear,
      month: nextMonth,
      day: i,
      isCurrentMonth: false,
      dateStr: `${nextYear}-${String(nextMonth + 1).padStart(2, "0")}-${String(i).padStart(2, "0")}`,
    });
  }
  return cells;
};

const formatConfirmDate = (isoString: string, tz: string) => {
  const fmt = new Intl.DateTimeFormat("en-AU", {
    timeZone: tz,
    day: "2-digit",
    month: "2-digit",
    year: "numeric",
    hour: "numeric",
    minute: "2-digit",
    hour12: true,
  });
  const parts = fmt.formatToParts(new Date(isoString));
  const v = (t: string) => parts.find((p) => p.type === t)?.value ?? "";
  return `${v("day")}.${v("month")}.${v("year")} ${v("hour")}:${v("minute")} ${v("dayPeriod").toUpperCase()}`;
};

const getFormattedNowBanner = (tz: string) => {
  const timeStr = new Date().toLocaleTimeString("en-US", {
    hour: "numeric",
    minute: "2-digit",
    hour12: true,
    timeZone: tz,
  });
  return `${timeStr} ${tz}`;
};

const getTzTodayDateStr = (tz: string) => {
  const fmt = new Intl.DateTimeFormat("en-CA", {
    timeZone: tz,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  });
  const parts = fmt.formatToParts(new Date());
  const v = (t: string) => parts.find((p) => p.type === t)?.value ?? "";
  return `${v("year")}-${v("month")}-${v("day")}`;
};

const getTzNowTimeStr = (tz: string) => {
  const fmt = new Intl.DateTimeFormat("en-CA", {
    timeZone: tz,
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
  const parts = fmt.formatToParts(new Date());
  const v = (t: string) => parts.find((p) => p.type === t)?.value ?? "";
  const rawHour = v("hour");
  return `${rawHour === "24" ? "00" : rawHour}:${v("minute")}`;
};

const fmt12h = (timeStr: string) => {
  const [h, m] = timeStr.split(":").map(Number);
  const ampm = h >= 12 ? "PM" : "AM";
  return `${h % 12 || 12}:${String(m).padStart(2, "0")} ${ampm}`;
};

const formatDuration = (minutes: number) => {
  if (minutes >= 60 && minutes % 60 === 0) {
    const hrs = minutes / 60;
    return `${hrs} hr.`;
  }
  return `${minutes} min.`;
};

const formatMoney = (amount: number, withDecimals = false) => {
  if (withDecimals) return `$${amount.toFixed(2)}`;
  return Number.isInteger(amount) ? `$${amount}` : `$${amount.toFixed(2)}`;
};

const getAddonDuration = (addon: EditorialAddonItem): number =>
  Number(addon.extra_duration_minutes ?? addon.duration ?? 0) || 0;

function StepPane({ children }: { children: React.ReactNode }) {
  return (
    <div
      style={{ animation: "editorialStepFadeIn 0.22s ease both" }}
      className="flex flex-col gap-4 pb-4"
    >
      {children}
    </div>
  );
}

// ─── Main Component ───────────────────────────────────────────────────────────

export default function EditorialStepsBooking({
  formData,
  formSlug,
  services,
  providers,
  locations,
  addons,
  tenantName,
  tenantTimezone,
  tenantLogoUrl,
  resolvedTenant,
  isIframe = false,
  initialServiceId,
  initialProviderId,
  initialLocationId,
  tenantModules = {},
}: EditorialStepsBookingProps) {
  const tz = useMemo(() => safeTimezone(tenantTimezone), [tenantTimezone]);
  const rootRef = useRef<HTMLDivElement>(null);
  const timeSlotsScrollRef = useRef<HTMLDivElement>(null);
  const nowLineRef = useRef<HTMLDivElement>(null);

  const tenantHeaders = useMemo(
    () => (resolvedTenant ? { headers: { "X-Tenant": resolvedTenant } } : {}),
    [resolvedTenant],
  );

  // Parse form configuration
  const enabledModules: Record<string, boolean> = useMemo(() => {
    const raw = formData?.enabled_modules;
    if (typeof raw === "string") {
      try {
        return JSON.parse(raw);
      } catch {
        return {};
      }
    }
    return raw || {};
  }, [formData]);

  const predefined = formData?.predefined_values || {};
  const settings = formData?.settings || {};
  const primaryIdentifier: string = settings.primary_identifier || "phone";
  const showEmailField: boolean = settings.show_email_field !== false;
  const emailRequired: boolean = primaryIdentifier === "email" || primaryIdentifier === "both";
  const intakeRequired: boolean = Boolean(settings.intake_required);

  const addonsModuleEnabled =
    (tenantModules["addons"] ?? tenantModules["packages"] ?? true) !== false &&
    enabledModules["addons"] !== false;

  const locationsModuleEnabled =
    (tenantModules["locations"] ?? true) !== false &&
    enabledModules["location"] !== false;

  const providersModuleEnabled =
    (tenantModules["multiple_providers"] ?? tenantModules["providers"] ?? true) !== false &&
    enabledModules["provider"] !== false;

  const lockedLocationId =
    initialLocationId && initialLocationId !== "none" && initialLocationId !== "null"
      ? normId(initialLocationId)
      : predefined.location_id != null && predefined.location_id !== 0
      ? normId(predefined.location_id)
      : null;

  const lockedProviderId =
    initialProviderId && initialProviderId !== "none" && initialProviderId !== "null"
      ? normId(initialProviderId)
      : predefined.provider_id != null && predefined.provider_id !== 0
      ? normId(predefined.provider_id)
      : null;

  const lockedServiceId =
    initialServiceId && initialServiceId !== "none" && initialServiceId !== "null"
      ? normId(initialServiceId)
      : predefined.service_id != null && predefined.service_id !== 0
      ? normId(predefined.service_id)
      : null;

  const activeLocations = useMemo(
    () => locations.filter((l) => l.active !== false && l.is_visible !== false),
    [locations],
  );
  const activeProviders = useMemo(
    () => providers.filter((p) => p.active !== false && p.is_visible !== false),
    [providers],
  );
  const activeServices = useMemo(
    () => services.filter((s) => s.active !== false && s.is_visible !== false),
    [services],
  );
  const activeAddons = useMemo(
    () => addons.filter((a) => a.active !== false && a.is_visible !== false),
    [addons],
  );

  // Selections
  const [selectedLocationId, setSelectedLocationId] = useState<string | null>(() => {
    if (lockedLocationId) return lockedLocationId;
    if (!locationsModuleEnabled && activeLocations.length > 0) return normId(activeLocations[0].id);
    return null;
  });

  const [selectedProviderId, setSelectedProviderId] = useState<string | null>(() => {
    if (lockedProviderId) return lockedProviderId;
    if (!providersModuleEnabled && activeProviders.length > 0) return normId(activeProviders[0].id);
    return null;
  });

  const [selectedService, setSelectedService] = useState<EditorialServiceItem | null>(() => {
    if (lockedServiceId) {
      return activeServices.find((s) => normId(s.id) === lockedServiceId) ?? null;
    }
    return null;
  });

  const [selectedAddonIds, setSelectedAddonIds] = useState<string[]>([]);
  const [expandedServiceId, setExpandedServiceId] = useState<string | null>(null);

  // Helper to get addons compatible with a given service
  const getAddonsForService = useCallback(
    (svc: EditorialServiceItem | null): EditorialAddonItem[] => {
      if (!svc || !addonsModuleEnabled) return [];
      const svcIdNorm = normId(svc.id);
      const svcAddonIds = Array.isArray(svc.addon_ids) ? svc.addon_ids.map(normId) : null;
      return activeAddons.filter((addon) => {
        const addonIdNorm = normId(addon.id);
        const addonSvcIds = Array.isArray(addon.service_ids) ? addon.service_ids.map(normId) : [];
        if (addonSvcIds.length > 0) {
          return addonSvcIds.includes(svcIdNorm);
        }
        if (svcAddonIds && svcAddonIds.length > 0) {
          return svcAddonIds.includes(addonIdNorm);
        }
        return false;
      });
    },
    [activeAddons, addonsModuleEnabled],
  );

  const availableAddons = useMemo(
    () => getAddonsForService(selectedService),
    [getAddonsForService, selectedService],
  );

  const selectedAddons = useMemo(
    () => availableAddons.filter((a) => selectedAddonIds.includes(normId(a.id))),
    [availableAddons, selectedAddonIds],
  );

  const showAddonStep = addonsModuleEnabled && availableAddons.length > 0;

  // Step state — if initial service was pre-selected via URL or predefined_values, advance automatically
  const [step, setStep] = useState<Step>(() => {
    if (lockedServiceId) {
      const matched = activeServices.find((s) => normId(s.id) === lockedServiceId);
      if (matched) {
        return getAddonsForService(matched).length > 0 ? "addons" : 2;
      }
    }
    return 1;
  });

  // Availability & Calendar state
  const initYm = useMemo(() => getTzYearMonth(new Date(), tz), [tz]);
  const [viewYear, setViewYear] = useState(initYm.year);
  const [viewMonth, setViewMonth] = useState(initYm.month);
  const [freeSlots, setFreeSlots] = useState<AvailabilitySlot[]>([]);
  const [selectedDateStr, setSelectedDateStr] = useState<string | null>(null);
  const [selectedSlot, setSelectedSlot] = useState<AvailabilitySlot | null>(null);
  const [loadingSlots, setLoadingSlots] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Client Details & Phone Verification state
  const [clientName, setClientName] = useState("");
  const [clientEmail, setClientEmail] = useState("");
  const [clientPhone, setClientPhone] = useState("");
  const [bookingNotes, setBookingNotes] = useState("");
  const [challenge, setChallenge] = useState<{
    id: string;
    phone: string;
    providerId: number;
    serviceId: number;
    deliveryStatus?: string;
  } | null>(null);
  const [verificationCode, setVerificationCode] = useState("");
  const [verifiedBooking, setVerifiedBooking] = useState<{
    token: string;
    clientId: number;
    phone: string;
    providerId: number;
    serviceId: number;
  } | null>(null);
  const [verifyingPhone, setVerifyingPhone] = useState(false);
  const [phoneNotice, setPhoneNotice] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [completedBooking, setCompletedBooking] = useState<CompletedBookingInfo | null>(null);
  const [avatarLoadFailed, setAvatarLoadFailed] = useState(false);

  // Live timezone clock (ticks every 60s)
  const [nowBanner, setNowBanner] = useState(() => getFormattedNowBanner(tz));
  useEffect(() => {
    setNowBanner(getFormattedNowBanner(tz));
    const id = setInterval(() => setNowBanner(getFormattedNowBanner(tz)), 60_000);
    return () => clearInterval(id);
  }, [tz]);

  // Iframe auto-resize ResizeObserver
  useEffect(() => {
    if (!isIframe || typeof window === "undefined" || window.parent === window) return;
    const node = rootRef.current;
    if (!node) return;

    let lastHeight = 0;
    let rafId: number | null = null;
    const postSize = () => {
      if (rafId !== null) cancelAnimationFrame(rafId);
      rafId = requestAnimationFrame(() => {
        rafId = null;
        const rect = node.getBoundingClientRect();
        const height = Math.ceil(Math.max(rect.height, node.scrollHeight));
        if (height > 0 && height !== lastHeight) {
          lastHeight = height;
          window.parent.postMessage({ event: "updateWidgetSize", height }, "*");
        }
      });
    };

    postSize();
    const observer = new ResizeObserver(postSize);
    observer.observe(node);
    return () => {
      observer.disconnect();
      if (rafId !== null) cancelAnimationFrame(rafId);
    };
  }, [isIframe]);

  // Filter services by selected location & provider
  const visibleServices = useMemo(() => {
    return activeServices.filter((svc) => {
      if (selectedProviderId) {
        const prov = activeProviders.find((p) => normId(p.id) === selectedProviderId);
        if (prov) {
          const provSvcs = (prov.service_ids || []).map(normId);
          const svcProvs = (svc.provider_ids || []).map(normId);
          if (provSvcs.length > 0 && !provSvcs.includes(normId(svc.id))) return false;
          if (svcProvs.length > 0 && !svcProvs.includes(selectedProviderId)) return false;
        }
      }
      if (selectedLocationId) {
        const loc = activeLocations.find((l) => normId(l.id) === selectedLocationId);
        if (loc) {
          const locSvcs = (loc.service_ids || []).map(normId);
          if (locSvcs.length > 0 && !locSvcs.includes(normId(svc.id))) return false;
        }
      }
      return true;
    });
  }, [activeServices, activeProviders, activeLocations, selectedProviderId, selectedLocationId]);

  const selectedSlotProviderId = useMemo<number | null>(() => {
    if (!selectedSlot) return null;
    const raw = selectedSlot.provider_id ?? selectedSlot.provider?.id ?? null;
    if (raw != null) return Number(raw);
    if (selectedProviderId) return Number(selectedProviderId);
    if (activeProviders.length > 0) return Number(normId(activeProviders[0].id));
    return null;
  }, [selectedSlot, selectedProviderId, activeProviders]);

  const selectedSlotProviderName = useMemo<string>(() => {
    if (selectedSlot?.provider?.name) return selectedSlot.provider.name;
    if (selectedSlotProviderId != null) {
      const found = activeProviders.find((p) => Number(normId(p.id)) === selectedSlotProviderId);
      if (found) return found.name;
    }
    return tenantName || "Provider";
  }, [selectedSlot, selectedSlotProviderId, activeProviders, tenantName]);

  // Invalidate phone verification whenever service, provider (slot), or phone changes
  useEffect(() => {
    const svcId = selectedService ? Number(normId(selectedService.id)) : null;
    setVerifiedBooking((prev) => {
      if (!prev) return null;
      if (prev.phone !== clientPhone || prev.providerId !== selectedSlotProviderId || prev.serviceId !== svcId) {
        return null;
      }
      return prev;
    });
    setChallenge((prev) => {
      if (!prev) return null;
      if (prev.phone !== clientPhone || prev.providerId !== selectedSlotProviderId || prev.serviceId !== svcId) {
        return null;
      }
      return prev;
    });
  }, [clientPhone, selectedSlotProviderId, selectedService]);

  // Fetch month availability when on Step 2
  useEffect(() => {
    if (step !== 2 || !selectedService) return;
    let cancelled = false;

    const fetchMonthAvailability = async () => {
      setLoadingSlots(true);
      setError(null);
      try {
        // Compute UTC window covering the viewed month with 1-day padding on each side
        // so timezone offsets never clip the first/last day of the month.
        const monthStart = new Date(Date.UTC(viewYear, viewMonth, 1, 0, 0, 0) - 24 * 3600 * 1000);
        const monthEnd = new Date(Date.UTC(viewYear, viewMonth + 1, 1, 0, 0, 0) + 24 * 3600 * 1000);
        const now = new Date();
        const effectiveFrom = monthStart < now ? now : monthStart;

        if (monthEnd <= effectiveFrom) {
          if (!cancelled) {
            setFreeSlots([]);
            setSelectedDateStr(null);
            setSelectedSlot(null);
            setLoadingSlots(false);
          }
          return;
        }

        const selections: Record<string, number> = {
          service_id: Number(normId(selectedService.id)),
        };
        if (selectedProviderId) {
          selections.provider_id = Number(selectedProviderId);
        }
        if (selectedLocationId) {
          selections.location_id = Number(selectedLocationId);
        }

        const res = await apiClient.post<any>(
          `/api/public/booking-forms/${encodeURIComponent(formSlug)}/availability`,
          {
            selections,
            date_from: effectiveFrom.toISOString(),
            date_to: monthEnd.toISOString(),
          },
          tenantHeaders,
        );
        if (cancelled) return;

        const slots: AvailabilitySlot[] = res?.data?.slots ?? res?.slots ?? [];
        setFreeSlots(slots);

        if (slots.length > 0) {
          const monthPrefix = `${viewYear}-${String(viewMonth + 1).padStart(2, "0")}-`;
          const datesInMonth = new Set<string>();
          slots.forEach((s) => {
            const { dateStr } = getSlotTzParts(s.start_time, tz);
            if (dateStr.startsWith(monthPrefix)) datesInMonth.add(dateStr);
          });
          const sortedDates = Array.from(datesInMonth).sort();
          setSelectedDateStr((prev) =>
            prev && datesInMonth.has(prev) ? prev : (sortedDates[0] ?? null),
          );
        } else {
          setSelectedDateStr(null);
          setSelectedSlot(null);
        }
      } catch (err: any) {
        if (!cancelled) {
          setFreeSlots([]);
          setError(err?.message || "Failed to fetch availability. Please try again.");
        }
      } finally {
        if (!cancelled) setLoadingSlots(false);
      }
    };

    fetchMonthAvailability();
    return () => {
      cancelled = true;
    };
  }, [step, selectedService, selectedProviderId, selectedLocationId, viewYear, viewMonth, formSlug, tenantHeaders, tz]);

  // Pre-parse slots for fast lookup
  const preparsedSlots = useMemo(
    () =>
      freeSlots.map((slot) => {
        const { dateStr, timeStr } = getSlotTzParts(slot.start_time, tz);
        return { slot, dateStr, timeStr };
      }),
    [freeSlots, tz],
  );

  const slotsByDate = useMemo(() => {
    const byDate: Record<string, AvailabilitySlot[]> = {};
    preparsedSlots.forEach((ps) => {
      if (!byDate[ps.dateStr]) byDate[ps.dateStr] = [];
      byDate[ps.dateStr].push(ps.slot);
    });
    return byDate;
  }, [preparsedSlots]);

  const getMatchingSlot = useCallback(
    (dateStr: string, timeStr: string) => {
      const ps = preparsedSlots.find((item) => item.dateStr === dateStr && item.timeStr === timeStr);
      return ps ? ps.slot : null;
    },
    [preparsedSlots],
  );

  // Scroll to "Now" divider on today's selection
  useEffect(() => {
    if (step !== 2 || !selectedDateStr) return;
    const timer = setTimeout(() => {
      const today = getTzTodayDateStr(tz);
      if (selectedDateStr === today && timeSlotsScrollRef.current && nowLineRef.current) {
        timeSlotsScrollRef.current.scrollTo({
          top: Math.max(0, nowLineRef.current.offsetTop - 10),
          behavior: "smooth",
        });
      } else if (timeSlotsScrollRef.current) {
        timeSlotsScrollRef.current.scrollTop = 0;
      }
    }, 120);
    return () => clearTimeout(timer);
  }, [selectedDateStr, step, tz]);

  // Totals
  const addonsExtraMinutes = useMemo(
    () => selectedAddons.reduce((sum, a) => sum + getAddonDuration(a), 0),
    [selectedAddons],
  );
  const totalDurationMinutes = (Number(selectedService?.duration) || 30) + addonsExtraMinutes;
  const totalAmount =
    (Number(selectedService?.price) || 0) +
    selectedAddons.reduce((sum, a) => sum + (Number(a.price) || 0), 0);

  // Top step nav items
  const navItems: Array<{ label: string; step: 1 | "addons" | 2 | 3 }> = [
    { label: "Service", step: 1 },
    ...(showAddonStep ? [{ label: "Add-ons", step: "addons" as const }] : []),
    { label: "Time", step: 2 },
    { label: "Client", step: 3 },
  ];
  const navActiveIndex =
    step === 4 ? navItems.length - 1 : Math.max(0, navItems.findIndex((item) => item.step === step));

  // Handlers
  const prevMonth = () => {
    if (viewMonth === 0) {
      setViewMonth(11);
      setViewYear((y) => y - 1);
    } else {
      setViewMonth((m) => m - 1);
    }
  };

  const nextMonth = () => {
    if (viewMonth === 11) {
      setViewMonth(0);
      setViewYear((y) => y + 1);
    } else {
      setViewMonth((m) => m + 1);
    }
  };

  const handleSendCode = async () => {
    if (!clientPhone.trim() || !selectedService || !selectedSlot || !selectedSlotProviderId) {
      setError("Please select an appointment time and enter your mobile number first.");
      return;
    }
    const serviceId = Number(normId(selectedService.id));
    setVerifyingPhone(true);
    setError(null);
    setPhoneNotice(null);
    setChallenge(null);
    setVerifiedBooking(null);
    try {
      const response: any = await apiClient.post(
        "/api/public/phone-verification/challenge",
        {
          phone: clientPhone.trim(),
          provider_id: selectedSlotProviderId,
          service_id: serviceId,
        },
        tenantHeaders,
      );
      const data = response?.data ?? response;
      setChallenge({
        id: data.challenge_id,
        phone: clientPhone.trim(),
        providerId: selectedSlotProviderId,
        serviceId,
        deliveryStatus: data.delivery_status,
      });
      setVerificationCode("");
      if (data.delivery_status === "unknown") {
        setPhoneNotice("We could not confirm delivery. If a code arrives, enter it below.");
      } else {
        setPhoneNotice("Verification code sent. Enter the 6-digit code below.");
      }
    } catch (err: any) {
      setError(err?.message || "Could not send a verification code.");
    } finally {
      setVerifyingPhone(false);
    }
  };

  const handleVerifyCode = async () => {
    const serviceId = selectedService ? Number(normId(selectedService.id)) : null;
    if (
      !challenge ||
      challenge.phone !== clientPhone.trim() ||
      challenge.providerId !== selectedSlotProviderId ||
      challenge.serviceId !== serviceId
    ) {
      setError("Please request a new code for this appointment.");
      return;
    }
    setVerifyingPhone(true);
    setError(null);
    try {
      const response: any = await apiClient.post(
        "/api/public/phone-verification/verify",
        {
          phone: challenge.phone,
          provider_id: challenge.providerId,
          service_id: challenge.serviceId,
          challenge_id: challenge.id,
          code: verificationCode.trim(),
        },
        tenantHeaders,
      );
      const data = response?.data ?? response;
      setVerifiedBooking({
        token: data.booking_token,
        clientId: data.client_id,
        phone: challenge.phone,
        providerId: challenge.providerId,
        serviceId: challenge.serviceId,
      });
      setChallenge(null);
      setVerificationCode("");
      setPhoneNotice("Mobile number verified.");
    } catch (err: any) {
      setError(err?.message || "Could not verify the code.");
    } finally {
      setVerifyingPhone(false);
    }
  };

  const isPhoneVerifiedForSelection = Boolean(
    verifiedBooking &&
      selectedService &&
      verifiedBooking.phone === clientPhone.trim() &&
      verifiedBooking.providerId === selectedSlotProviderId &&
      verifiedBooking.serviceId === Number(normId(selectedService.id)),
  );

  const handleConfirmBooking = async () => {
    setError(null);
    if (!selectedService || !selectedSlot) {
      setError("Please select a service and appointment time.");
      return;
    }
    if (!clientName.trim()) {
      setError("Name is required.");
      return;
    }
    if (showEmailField && emailRequired && !clientEmail.trim()) {
      setError("Email address is required.");
      return;
    }
    if (!clientPhone.trim()) {
      setError("Mobile number is required.");
      return;
    }
    if (intakeRequired && !bookingNotes.trim()) {
      setError("Please provide appointment notes.");
      return;
    }
    if (!isPhoneVerifiedForSelection || !verifiedBooking) {
      setError("Please verify your mobile number before confirming.");
      return;
    }

    setSubmitting(true);
    try {
      const startIso = selectedSlot.start_time;
      const endIso =
        addonsExtraMinutes > 0
          ? new Date(new Date(startIso).getTime() + totalDurationMinutes * 60_000).toISOString()
          : selectedSlot.end_time;

      const resolvedLocationId = selectedLocationId
        ? Number(selectedLocationId)
        : activeLocations[0]?.id != null
        ? Number(normId(activeLocations[0].id))
        : null;

      const payload = {
        client_id: verifiedBooking.clientId,
        client_name: clientName.trim(),
        client_email: clientEmail.trim() || null,
        client_phone: clientPhone.trim(),
        service_id: Number(normId(selectedService.id)),
        provider_id: selectedSlotProviderId,
        location_id: resolvedLocationId,
        start_time: startIso,
        end_time: endIso,
        notes: bookingNotes.trim() || null,
        addon_ids: selectedAddons.map((a) => Number(normId(a.id))),
        product_ids: [],
        service_mode: "in_call",
      };

      const bookingHeaders: Record<string, string> = {
        "X-Booking-Verification": verifiedBooking.token,
        ...(resolvedTenant ? { "X-Tenant": resolvedTenant } : {}),
      };

      const res: any = await apiClient.post("/api/public/bookings", payload, {
        headers: bookingHeaders,
      });
      const created = res?.data ?? res;

      setCompletedBooking({
        id: created?.id ?? "Confirmed",
        status: created?.status ?? "confirmed",
        serviceName: selectedService.name,
        providerName: selectedSlotProviderName,
        startTime: startIso,
        endTime: endIso,
        totalAmount,
        addonNames: selectedAddons.map((a) => a.name),
        clientName: clientName.trim(),
      });
      setStep(4);
    } catch (err: any) {
      setError(err?.message || "Booking failed. Please try again.");
    } finally {
      setSubmitting(false);
    }
  };

  const handleReset = () => {
    setStep(1);
    setSelectedService(null);
    setSelectedAddonIds([]);
    setSelectedSlot(null);
    setSelectedDateStr(null);
    setFreeSlots([]);
    setClientName("");
    setClientEmail("");
    setClientPhone("");
    setBookingNotes("");
    setChallenge(null);
    setVerificationCode("");
    setVerifiedBooking(null);
    setPhoneNotice(null);
    setCompletedBooking(null);
    setError(null);
  };

  const showLocationSelector = locationsModuleEnabled && !lockedLocationId && activeLocations.length > 1;
  const showProviderSelector = providersModuleEnabled && !lockedProviderId && activeProviders.length > 1;
  const avatarInitial = (selectedSlotProviderName || tenantName || "B").trim().charAt(0).toUpperCase();

  return (
    <>
      <style>{`
        @keyframes editorialStepFadeIn {
          from { opacity: 0; transform: translateY(8px); }
          to   { opacity: 1; transform: translateY(0); }
        }
        .editorial-scroll::-webkit-scrollbar { width: 4px; }
        .editorial-scroll::-webkit-scrollbar-track { background: transparent; }
        .editorial-scroll::-webkit-scrollbar-thumb { background: #7a0b2e; border-radius: 99px; }
        .booking-crimson-outline {
          border: 1px solid #d2143a !important;
          outline: none;
        }
      `}</style>

      <div
        ref={rootRef}
        className={`relative w-full min-h-0 flex flex-col font-sans antialiased ${
          isIframe ? "bg-transparent" : "min-h-screen bg-[#08080c] py-6 px-4"
        }`}
      >
        <div className={`w-full mx-auto flex flex-col ${isIframe ? "" : "max-w-2xl"}`}>
          {/* ── Equal-width Step Nav (hidden on Step 4) ─────────────────── */}
          {step !== 4 && (
            <div className="bg-transparent border-b border-slate-300/20 px-0 mb-3 shrink-0 z-10">
              <div className="flex">
                {navItems.map(({ label, step: navStep }, i, arr) => (
                  <div key={String(navStep)} className="flex items-center flex-1">
                    <button
                      type="button"
                      onClick={() => {
                        if (i < navActiveIndex) {
                          setError(null);
                          setStep(navStep);
                        }
                      }}
                      disabled={i > navActiveIndex}
                      className={`flex-1 py-3 text-center text-xs sm:text-sm font-extrabold border-b-2 transition-colors bg-transparent ${
                        i === navActiveIndex
                          ? "border-[#d2143a] text-[#d2143a] cursor-default"
                          : i < navActiveIndex
                          ? "border-transparent text-slate-300 hover:text-white cursor-pointer"
                          : "border-transparent text-slate-500 cursor-default"
                      }`}
                    >
                      {label}
                    </button>
                    {i < arr.length - 1 && <div className="h-3 w-px bg-white/10 shrink-0" />}
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* ── Centered Live Timezone Ticker (hidden on Step 4) ─────────── */}
          {step !== 4 && (
            <div className="text-center py-1.5 text-[10px] sm:text-xs font-bold tracking-wider uppercase text-slate-400 mb-3 shrink-0">
              Our time: {nowBanner}
            </div>
          )}

          {/* ── Global Error Banner ─────────────────────────────────────── */}
          {error && (
            <div className="mb-4 p-3 bg-rose-950/70 border border-rose-500/60 text-rose-200 text-xs rounded-xl font-semibold flex items-start gap-2">
              <AlertCircle className="w-4 h-4 text-rose-400 shrink-0 mt-0.5" />
              <span>{error}</span>
            </div>
          )}

          {/* ── STEP 1: Service Selection ───────────────────────────────── */}
          {step === 1 && (
            <StepPane>
              {/* Optional compact Location / Provider selector pills */}
              {(showLocationSelector || showProviderSelector) && (
                <div className="booking-crimson-outline rounded-xl bg-slate-950/80 p-3.5 flex flex-col gap-3">
                  {showLocationSelector && (
                    <div className="flex flex-col gap-1.5">
                      <span className="text-[10px] font-bold uppercase tracking-wider text-slate-400">
                        Location
                      </span>
                      <div className="flex flex-wrap gap-1.5">
                        <button
                          type="button"
                          onClick={() => setSelectedLocationId(null)}
                          className={`px-3 py-1 rounded-full text-xs font-bold border transition-colors cursor-pointer ${
                            selectedLocationId === null
                              ? "bg-[#7a0b2e] border-[#d2143a] text-white"
                              : "bg-slate-900 border-slate-700 text-slate-300 hover:border-[#d2143a]"
                          }`}
                        >
                          All Locations
                        </button>
                        {activeLocations.map((loc) => {
                          const idStr = normId(loc.id);
                          const active = selectedLocationId === idStr;
                          return (
                            <button
                              key={loc.id}
                              type="button"
                              onClick={() => setSelectedLocationId(idStr)}
                              className={`px-3 py-1 rounded-full text-xs font-bold border transition-colors cursor-pointer ${
                                active
                                  ? "bg-[#7a0b2e] border-[#d2143a] text-white"
                                  : "bg-slate-900 border-slate-700 text-slate-300 hover:border-[#d2143a]"
                              }`}
                            >
                              {loc.name}
                            </button>
                          );
                        })}
                      </div>
                    </div>
                  )}

                  {showProviderSelector && (
                    <div className="flex flex-col gap-1.5">
                      <span className="text-[10px] font-bold uppercase tracking-wider text-slate-400">
                        Provider
                      </span>
                      <div className="flex flex-wrap gap-1.5">
                        <button
                          type="button"
                          onClick={() => setSelectedProviderId(null)}
                          className={`px-3 py-1 rounded-full text-xs font-bold border transition-colors cursor-pointer ${
                            selectedProviderId === null
                              ? "bg-[#7a0b2e] border-[#d2143a] text-white"
                              : "bg-slate-900 border-slate-700 text-slate-300 hover:border-[#d2143a]"
                          }`}
                        >
                          Any Provider
                        </button>
                        {activeProviders.map((prov) => {
                          const idStr = normId(prov.id);
                          const active = selectedProviderId === idStr;
                          return (
                            <button
                              key={prov.id}
                              type="button"
                              onClick={() => setSelectedProviderId(idStr)}
                              className={`px-3 py-1 rounded-full text-xs font-bold border transition-colors cursor-pointer ${
                                active
                                  ? "bg-[#7a0b2e] border-[#d2143a] text-white"
                                  : "bg-slate-900 border-slate-700 text-slate-300 hover:border-[#d2143a]"
                              }`}
                            >
                              {prov.name}
                            </button>
                          );
                        })}
                      </div>
                    </div>
                  )}
                </div>
              )}

              {visibleServices.length === 0 ? (
                <div className="booking-crimson-outline rounded-xl bg-slate-950/80 py-14 text-center text-sm font-bold text-slate-300">
                  No services are currently available for this selection.
                </div>
              ) : (
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                  {visibleServices.map((srv) => {
                    const srvIdStr = normId(srv.id);
                    const isExpanded = expandedServiceId === srvIdStr;
                    const priceVal = Number(srv.price ?? 0);
                    return (
                      <article
                        key={srv.id}
                        className="booking-crimson-outline group relative overflow-hidden rounded-xl bg-slate-950/80 shadow-sm transition-[transform,box-shadow] duration-150 hover:scale-[1.01] hover:shadow-md"
                      >
                        <button
                          type="button"
                          aria-label={`Select ${srv.name}`}
                          onClick={() => {
                            const offeredAddons = getAddonsForService(srv);
                            if (normId(selectedService?.id) !== srvIdStr) {
                              setSelectedAddonIds([]);
                              setSelectedSlot(null);
                              setSelectedDateStr(null);
                            }
                            setSelectedService(srv);
                            setError(null);
                            setStep(offeredAddons.length > 0 ? "addons" : 2);
                          }}
                          className="absolute inset-0 z-0 cursor-pointer rounded-xl bg-transparent focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#d2143a]"
                        />

                        <div className="relative z-10 pointer-events-none flex h-full flex-col gap-3 p-4">
                          <h3 className="text-balance text-sm font-extrabold leading-snug text-[#d2143a] sm:text-base">
                            {srv.name}
                          </h3>
                          <div className="flex min-w-0 flex-1 flex-col gap-1.5">
                            {srv.description && (
                              <p
                                className={`text-pretty text-xs font-medium leading-relaxed text-slate-300 ${
                                  isExpanded ? "" : "line-clamp-4"
                                }`}
                              >
                                {srv.description}
                              </p>
                            )}
                            {srv.description && srv.description.length > 140 && (
                              <button
                                type="button"
                                onClick={(e) => {
                                  e.stopPropagation();
                                  setExpandedServiceId((cur) => (cur === srvIdStr ? null : srvIdStr));
                                }}
                                aria-expanded={isExpanded}
                                className="pointer-events-auto self-start border-none bg-transparent p-0 text-[11px] font-bold text-rose-300 hover:text-white hover:underline cursor-pointer"
                              >
                                {isExpanded ? "Less" : "More"}
                              </button>
                            )}
                          </div>

                          <div className="flex items-center justify-between gap-2 border-t border-white/10 pt-2.5">
                            <span className="text-xs font-bold text-slate-400">
                              {formatDuration(Number(srv.duration) || 30)}
                            </span>
                            <div className="ml-auto flex items-center gap-2.5">
                              {priceVal > 0 && (
                                <span className="tabular-nums text-sm font-extrabold text-white sm:text-base">
                                  {formatMoney(priceVal)}
                                </span>
                              )}
                              <span className="rounded-md border border-rose-300/20 bg-[#7a0b2e] px-3 py-1.5 text-xs font-bold text-white transition-colors group-hover:bg-[#92123b]">
                                Select
                              </span>
                            </div>
                          </div>
                        </div>
                      </article>
                    );
                  })}
                </div>
              )}
            </StepPane>
          )}

          {/* ── STEP: Add-ons (Both Mobile & Desktop) ───────────────────── */}
          {step === "addons" && selectedService && (
            <StepPane>
              <button
                type="button"
                onClick={() => setStep(1)}
                className="flex items-center gap-1 text-[#d2143a] text-xs font-bold hover:underline cursor-pointer bg-transparent border-none p-0 self-start"
              >
                <ChevronLeft className="w-3.5 h-3.5" /> back
              </button>

              <div className="booking-crimson-outline rounded-xl bg-slate-950/80 p-4 text-slate-100 shadow-sm">
                <h2 className="text-base font-extrabold text-white">Add something extra</h2>
                <p className="mt-1 text-xs font-medium text-slate-400">
                  Optional — choose any add-ons for {selectedService.name}, or skip this step.
                </p>

                <div className="mt-4 flex flex-col gap-3">
                  {availableAddons.map((addon) => {
                    const idStr = normId(addon.id);
                    const checked = selectedAddonIds.includes(idStr);
                    const extraDur = getAddonDuration(addon);
                    const addonPrice = Number(addon.price ?? 0);
                    return (
                      <label
                        key={addon.id}
                        className={`flex cursor-pointer items-start gap-3 rounded-xl border p-3 transition-colors ${
                          checked
                            ? "border-[#d2143a] bg-[#7a0b2e]/20"
                            : "border-slate-700 bg-slate-900/70 hover:border-slate-500"
                        }`}
                      >
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={() =>
                            setSelectedAddonIds((current) =>
                              current.includes(idStr)
                                ? current.filter((id) => id !== idStr)
                                : [...current, idStr],
                            )
                          }
                          className="mt-0.5 size-4 accent-[#d2143a]"
                        />
                        <span className="min-w-0 flex-1">
                          <span className="flex items-center justify-between gap-2 text-sm font-bold text-white">
                            <span>{addon.name}</span>
                            <span className="shrink-0 tabular-nums text-[#d2143a]">
                              +{formatMoney(addonPrice)}
                            </span>
                          </span>
                          {addon.description && (
                            <span className="mt-1 block text-xs leading-relaxed text-slate-400">
                              {addon.description}
                            </span>
                          )}
                          {extraDur > 0 && (
                            <span className="mt-1 block text-[11px] font-semibold text-slate-500">
                              +{extraDur} min.
                            </span>
                          )}
                        </span>
                      </label>
                    );
                  })}
                </div>
              </div>

              <button
                type="button"
                onClick={() => setStep(2)}
                className="self-end bg-[#7a0b2e] hover:bg-[#5c0822] active:bg-[#450518] text-white text-sm font-bold px-7 py-3 rounded-full shadow-sm transition-colors cursor-pointer"
              >
                {selectedAddonIds.length > 0 ? "Next →" : "Skip add-ons →"}
              </button>
            </StepPane>
          )}

          {/* ── STEP 2: Date & Time ─────────────────────────────────────── */}
          {step === 2 && (
            <StepPane>
              <button
                type="button"
                onClick={() => setStep(showAddonStep ? "addons" : 1)}
                className="flex items-center gap-1 text-[#d2143a] text-xs font-bold hover:underline cursor-pointer bg-transparent border-none p-0 self-start"
              >
                <ChevronLeft className="w-3.5 h-3.5" /> back
              </button>

              {/* Month Calendar Card */}
              <div className="booking-crimson-outline rounded-xl bg-slate-950/80 p-3.5 text-slate-100 shadow-sm">
                <div className="flex justify-between items-center mb-3 px-0.5">
                  <button
                    type="button"
                    onClick={prevMonth}
                    className="flex items-center gap-0.5 text-xs font-bold text-[#d2143a] hover:underline cursor-pointer bg-transparent border-none p-0"
                  >
                    <ChevronLeft className="w-3.5 h-3.5" /> Prev
                  </button>
                  <span className="text-balance text-sm font-extrabold text-white">
                    {MONTH_NAMES[viewMonth]} {viewYear}
                  </span>
                  <button
                    type="button"
                    onClick={nextMonth}
                    className="flex items-center gap-0.5 text-xs font-bold text-[#d2143a] hover:underline cursor-pointer bg-transparent border-none p-0"
                  >
                    Next <ChevronRight className="w-3.5 h-3.5" />
                  </button>
                </div>

                <div className="grid grid-cols-7 text-center text-[11px] font-bold text-slate-400 uppercase tracking-wider mb-1">
                  {["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"].map((d) => (
                    <span key={d}>{d}</span>
                  ))}
                </div>

                {loadingSlots ? (
                  <div className="py-12 text-center text-xs font-bold text-slate-300">
                    <div className="w-7 h-7 border-2 border-[#7a0b2e]/30 border-t-[#d2143a] rounded-full animate-spin mx-auto mb-3" />
                    Checking availability…
                  </div>
                ) : (
                  <div className="grid grid-cols-7 gap-y-1 justify-items-center">
                    {getCalendarCells(viewYear, viewMonth, tz).map((cell, idx) => {
                      const hasSlots = !!slotsByDate[cell.dateStr];
                      const isSelected = selectedDateStr === cell.dateStr;

                      let cls =
                        "w-9 h-9 flex items-center justify-center text-xs rounded-full transition-all font-semibold ";
                      if (!cell.isCurrentMonth) {
                        cls += "text-slate-200 pointer-events-none opacity-0";
                      } else if (isSelected) {
                        cls += "bg-[#d2143a] text-white font-bold shadow-sm";
                      } else if (hasSlots) {
                        cls +=
                          "bg-[#d2143a]/15 border border-[#d2143a] text-rose-300 font-black hover:bg-[#d2143a]/25 cursor-pointer";
                      } else {
                        cls += "text-slate-600 bg-slate-900/60 pointer-events-none opacity-50";
                      }

                      return (
                        <button
                          key={idx}
                          type="button"
                          onClick={() => {
                            if (hasSlots) {
                              setSelectedDateStr(cell.dateStr);
                              setSelectedSlot(null);
                            }
                          }}
                          disabled={!cell.isCurrentMonth || !hasSlots}
                          className={cls}
                        >
                          {cell.day}
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>

              {/* Available Start Times Card */}
              {!loadingSlots && freeSlots.length === 0 ? (
                <div className="booking-crimson-outline rounded-xl bg-slate-950/80 py-10 text-center text-xs font-bold text-slate-300">
                  No availability in {MONTH_NAMES[viewMonth]} {viewYear}. Try navigating to the next month.
                </div>
              ) : (
                selectedDateStr &&
                (() => {
                  const today = getTzTodayDateStr(tz);
                  const isTodaySelected = selectedDateStr === today;
                  const currentMinutes = timeToMinutes(getTzNowTimeStr(tz));
                  const nowIndex = POTENTIAL_TIMES.findIndex((t) => timeToMinutes(t) >= currentMinutes);
                  const nowLabel = new Date().toLocaleTimeString("en-US", {
                    timeZone: tz,
                    hour: "numeric",
                    minute: "2-digit",
                    hour12: true,
                  });

                  return (
                    <div className="booking-crimson-outline flex flex-col gap-3 rounded-xl bg-slate-950/80 p-4 shadow-sm">
                      <span className="text-[11px] font-bold text-slate-300 uppercase tracking-wide">
                        Available Start Times
                      </span>

                      <div
                        ref={timeSlotsScrollRef}
                        className="editorial-scroll relative max-h-[250px] overflow-y-auto pr-1 select-none scroll-smooth"
                      >
                        <div className="grid grid-cols-3 gap-2 relative">
                          {POTENTIAL_TIMES.map((t, idx) => {
                            const match = getMatchingSlot(selectedDateStr, t);
                            const selectable = !!match;

                            const isSelected =
                              !!selectedSlot &&
                              (() => {
                                const selParts = getSlotTzParts(selectedSlot.start_time, tz);
                                if (selParts.dateStr !== selectedDateStr) return false;
                                const selectedStartMin = timeToMinutes(selParts.timeStr);
                                const selectedEndMin = selectedStartMin + totalDurationMinutes;
                                const currentMin = timeToMinutes(t);
                                return currentMin >= selectedStartMin && currentMin < selectedEndMin;
                              })();

                            let cls =
                              "py-2.5 text-xs font-bold rounded-lg border text-center transition-all ";
                            if (isSelected) {
                              cls +=
                                "bg-white border-white text-slate-950 font-black shadow-md ring-2 ring-[#d2143a]";
                            } else if (selectable) {
                              cls +=
                                "border-[#7a0b2e] text-white bg-[#7a0b2e] hover:bg-[#5c0822] cursor-pointer font-black shadow-xs";
                            } else {
                              cls +=
                                "bg-slate-900 border-slate-800 text-slate-600 pointer-events-none";
                            }

                            return (
                              <div key={t} className="contents">
                                {isTodaySelected && idx === nowIndex && (
                                  <div
                                    ref={nowLineRef}
                                    className="col-span-full flex items-center gap-2 my-2 py-1 select-none"
                                  >
                                    <span className="w-1.5 h-1.5 rounded-full bg-[#d2143a] animate-pulse shrink-0" />
                                    <span className="text-[10px] font-black text-[#d2143a] uppercase tracking-wider whitespace-nowrap">
                                      Now • {nowLabel}
                                    </span>
                                    <div className="flex-1 h-[2px] bg-[#d2143a]/30" />
                                  </div>
                                )}

                                <button
                                  type="button"
                                  disabled={!selectable}
                                  onClick={() => match && setSelectedSlot(match)}
                                  className={cls}
                                >
                                  {fmt12h(t)}
                                </button>
                              </div>
                            );
                          })}
                        </div>
                      </div>
                    </div>
                  );
                })()
              )}

              <button
                type="button"
                disabled={!selectedSlot}
                onClick={() => {
                  setError(null);
                  setStep(3);
                }}
                className="self-end bg-[#7a0b2e] hover:bg-[#5c0822] active:bg-[#450518] disabled:opacity-40 disabled:cursor-not-allowed text-white text-sm font-bold px-7 py-3 rounded-full shadow-sm transition-colors cursor-pointer"
              >
                Next →
              </button>
            </StepPane>
          )}

          {/* ── STEP 3: Client Details & SMS Phone Verification ─────────── */}
          {step === 3 && (
            <StepPane>
              <button
                type="button"
                onClick={() => {
                  setError(null);
                  setStep(2);
                }}
                className="flex items-center gap-1 text-[#d2143a] text-xs font-bold hover:underline cursor-pointer bg-transparent border-none p-0 self-start"
              >
                <ChevronLeft className="w-3.5 h-3.5" /> back
              </button>

              <h2 className="text-balance text-base font-bold text-white">Please, confirm details</h2>

              <div className="booking-crimson-outline overflow-hidden rounded-xl bg-slate-950/80 text-slate-100 shadow-sm">
                {/* Client Form Fields */}
                <div className="flex flex-col gap-3 border-b border-white/10 p-4">
                  <div className="flex flex-col gap-1">
                    <label
                      htmlFor="editorial_client_name"
                      className="text-[11px] font-bold text-slate-300 uppercase tracking-wider"
                    >
                      Name <span className="text-rose-500">*</span>
                    </label>
                    <input
                      id="editorial_client_name"
                      type="text"
                      value={clientName}
                      onChange={(e) => setClientName(e.target.value)}
                      placeholder="Your full name"
                      className="w-full rounded-lg border border-slate-600 bg-slate-900 p-3 text-sm font-semibold text-white placeholder:text-slate-500 focus:outline-none focus:ring-1 focus:ring-[#d2143a] focus:border-[#d2143a]"
                    />
                  </div>

                  {showEmailField && (
                    <div className="flex flex-col gap-1">
                      <label
                        htmlFor="editorial_client_email"
                        className="text-[11px] font-bold text-slate-300 uppercase tracking-wider"
                      >
                        Email {emailRequired && <span className="text-rose-500">*</span>}
                      </label>
                      <input
                        id="editorial_client_email"
                        type="email"
                        value={clientEmail}
                        onChange={(e) => setClientEmail(e.target.value)}
                        placeholder="you@example.com"
                        className="w-full rounded-lg border border-slate-600 bg-slate-900 p-3 text-sm font-semibold text-white placeholder:text-slate-500 focus:outline-none focus:ring-1 focus:ring-[#d2143a] focus:border-[#d2143a]"
                      />
                    </div>
                  )}

                  <div className="flex flex-col gap-1">
                    <label
                      htmlFor="editorial_client_phone"
                      className="text-[11px] font-bold text-slate-300 uppercase tracking-wider"
                    >
                      Phone <span className="text-rose-500">*</span>
                    </label>
                    <div className="flex gap-2">
                      <input
                        id="editorial_client_phone"
                        type="tel"
                        value={clientPhone}
                        onChange={(e) => setClientPhone(e.target.value)}
                        placeholder="+61 400 000 000"
                        className="flex-1 rounded-lg border border-slate-600 bg-slate-900 p-3 text-sm font-semibold text-white placeholder:text-slate-500 focus:outline-none focus:ring-1 focus:ring-[#d2143a] focus:border-[#d2143a]"
                      />
                      <button
                        type="button"
                        disabled={verifyingPhone || !clientPhone.trim()}
                        onClick={handleSendCode}
                        className="shrink-0 rounded-lg border border-[#d2143a] bg-[#7a0b2e] hover:bg-[#5c0822] disabled:opacity-40 px-3.5 py-2 text-xs font-bold text-white transition-colors cursor-pointer"
                      >
                        {verifyingPhone ? "Sending…" : isPhoneVerifiedForSelection ? "Resend" : "Send code"}
                      </button>
                    </div>
                  </div>

                  {/* OTP Verification Input */}
                  {challenge && !isPhoneVerifiedForSelection && (
                    <div className="flex flex-col gap-1.5 rounded-lg border border-[#d2143a]/50 bg-[#7a0b2e]/15 p-3">
                      <label
                        htmlFor="editorial_otp_code"
                        className="text-[11px] font-bold text-rose-200 uppercase tracking-wider"
                      >
                        6-Digit Verification Code
                      </label>
                      <div className="flex gap-2">
                        <input
                          id="editorial_otp_code"
                          aria-label="Verification code"
                          inputMode="numeric"
                          autoComplete="one-time-code"
                          maxLength={6}
                          value={verificationCode}
                          onChange={(e) => setVerificationCode(e.target.value.replace(/\D/g, ""))}
                          placeholder="000000"
                          className="flex-1 rounded-lg border border-slate-600 bg-slate-900 px-3 py-2 text-sm font-mono font-bold tracking-widest text-white placeholder:text-slate-500 focus:outline-none focus:ring-1 focus:ring-[#d2143a]"
                        />
                        <button
                          type="button"
                          disabled={verifyingPhone || verificationCode.length !== 6}
                          onClick={handleVerifyCode}
                          className="shrink-0 rounded-lg bg-[#d2143a] hover:bg-[#b01030] disabled:opacity-40 px-4 py-2 text-xs font-bold text-white transition-colors cursor-pointer"
                        >
                          Verify
                        </button>
                      </div>
                    </div>
                  )}

                  {phoneNotice && (
                    <div
                      className={`flex items-center gap-1.5 text-xs font-semibold ${
                        isPhoneVerifiedForSelection ? "text-emerald-400" : "text-rose-200"
                      }`}
                    >
                      {isPhoneVerifiedForSelection && <ShieldCheck className="w-4 h-4 shrink-0" />}
                      <span>{phoneNotice}</span>
                    </div>
                  )}

                  <div className="flex flex-col gap-1">
                    <label
                      htmlFor="editorial_booking_notes"
                      className="text-[11px] font-bold text-slate-300 uppercase tracking-wider"
                    >
                      Notes {intakeRequired ? <span className="text-rose-500">*</span> : "(Optional)"}
                    </label>
                    <textarea
                      id="editorial_booking_notes"
                      rows={2}
                      value={bookingNotes}
                      onChange={(e) => setBookingNotes(e.target.value)}
                      placeholder="Any special requests or notes…"
                      className="w-full rounded-lg border border-slate-600 bg-slate-900 p-3 text-sm font-medium text-white placeholder:text-slate-500 focus:outline-none focus:ring-1 focus:ring-[#d2143a] focus:border-[#d2143a]"
                    />
                  </div>
                </div>

                {/* Itemized Booking Summary */}
                {selectedService && selectedSlot && (
                  <div className="flex flex-col gap-2 p-4 text-xs font-semibold text-slate-200">
                    <div className="text-balance text-sm font-extrabold text-[#d2143a]">
                      {selectedService.name}
                    </div>

                    <div className="flex justify-between">
                      <span className="text-slate-400">Date:</span>
                      <span className="font-bold text-white">
                        {formatConfirmDate(selectedSlot.start_time, tz)}
                      </span>
                    </div>
                    <div className="flex justify-between">
                      <span className="text-slate-400">Provider:</span>
                      <span className="font-bold text-white">{selectedSlotProviderName}</span>
                    </div>
                    <div className="flex justify-between">
                      <span className="text-slate-400">Duration:</span>
                      <span className="font-bold text-white">{totalDurationMinutes} min.</span>
                    </div>

                    <div className="my-1 border-t border-white/10" />

                    <div className="mb-1 text-[11px] font-bold text-slate-400 uppercase tracking-wider">
                      Items:
                    </div>

                    <div className="flex justify-between">
                      <span className="font-semibold text-slate-200">{selectedService.name}</span>
                      <span className="tabular-nums text-white">
                        {formatMoney(Number(selectedService.price ?? 0), true)}
                      </span>
                    </div>

                    {selectedAddons.map((addon) => (
                      <div key={addon.id} className="flex justify-between">
                        <span className="font-semibold text-slate-200">{addon.name}</span>
                        <span className="tabular-nums text-white">
                          {formatMoney(Number(addon.price ?? 0), true)}
                        </span>
                      </div>
                    ))}

                    <div className="mt-1 flex items-center justify-between border-t border-white/10 pt-2 text-base font-extrabold text-[#d2143a]">
                      <span>Total for booking:</span>
                      <span className="tabular-nums">{formatMoney(totalAmount, true)}</span>
                    </div>
                  </div>
                )}

                {/* Confirm Booking CTA */}
                <div className="px-4 pb-4">
                  <button
                    type="button"
                    disabled={submitting || !isPhoneVerifiedForSelection}
                    onClick={handleConfirmBooking}
                    className="w-full bg-[#7a0b2e] hover:bg-[#5c0822] active:bg-[#450518] disabled:opacity-50 disabled:cursor-not-allowed text-white py-3 rounded-xl text-xs font-bold uppercase tracking-wider transition-colors cursor-pointer flex justify-center items-center gap-2"
                  >
                    {submitting ? (
                      <>
                        <div className="w-3.5 h-3.5 border-2 border-white/30 border-t-white rounded-full animate-spin" />
                        Processing…
                      </>
                    ) : (
                      "Confirm booking"
                    )}
                  </button>
                </div>
              </div>
            </StepPane>
          )}

          {/* ── STEP 4: Confirmed ───────────────────────────────────────── */}
          {step === 4 && completedBooking && (
            <StepPane>
              <div className="booking-crimson-outline flex flex-col items-center gap-5 rounded-xl bg-slate-950/80 px-5 py-6 text-center text-slate-100">
                {/* Tenant/Provider Avatar with Pulsing Ring + Emerald Online Dot */}
                <div className="relative select-none my-1 shrink-0">
                  <div
                    className="absolute inset-0 rounded-full bg-[#7a0b2e]/20 animate-ping"
                    style={{ animationDuration: "3s" }}
                  />
                  <div className="booking-crimson-outline relative size-20 overflow-hidden rounded-full shadow-md">
                    {tenantLogoUrl && !avatarLoadFailed ? (
                      <img
                        src={tenantLogoUrl}
                        alt={tenantName || completedBooking.providerName}
                        onError={() => setAvatarLoadFailed(true)}
                        className="size-full object-cover"
                      />
                    ) : (
                      <div className="flex size-full items-center justify-center bg-[#7a0b2e] text-2xl font-bold text-white">
                        {avatarInitial}
                      </div>
                    )}
                  </div>
                  <span className="absolute bottom-0 right-0 flex size-5 items-center justify-center rounded-full border-2 border-white bg-emerald-500 shadow-xs">
                    <span className="size-1.5 rounded-full bg-white animate-pulse" />
                  </span>
                </div>

                <div>
                  <h2 className="text-balance mb-1 text-lg font-bold text-[#d2143a]">
                    Booking Confirmed!
                  </h2>
                  <p className="text-pretty max-w-[340px] text-[13px] font-semibold leading-relaxed text-slate-300">
                    <span className="font-extrabold text-white">{completedBooking.clientName}</span>,
                    your booking with{" "}
                    <span className="font-extrabold text-white">{completedBooking.providerName}</span>{" "}
                    on{" "}
                    <span className="font-extrabold text-white">
                      {formatConfirmDate(completedBooking.startTime, tz)}
                    </span>{" "}
                    has been recorded.
                  </p>
                </div>

                {/* Real Booking Confirmation Card */}
                <div className="booking-crimson-outline flex w-full max-w-[360px] flex-col gap-2.5 rounded-2xl bg-[#0e0f1a] p-4 shadow-lg text-left">
                  <div className="flex items-center justify-between text-[11px] font-bold text-slate-400 border-b border-slate-800 pb-2">
                    <span className="flex items-center gap-1.5 text-emerald-400">
                      <CheckCircle2 className="w-3.5 h-3.5" />
                      Reference #{completedBooking.id}
                    </span>
                    <span className="uppercase tracking-wider">{completedBooking.status || "confirmed"}</span>
                  </div>

                  <div className="bg-[#1c1e2e] text-slate-200 text-xs sm:text-[13px] p-3 rounded-xl border border-slate-800 leading-relaxed space-y-1.5 font-medium">
                    <div className="flex justify-between gap-2">
                      <span className="text-slate-400">Service:</span>
                      <span className="font-bold text-white text-right">{completedBooking.serviceName}</span>
                    </div>
                    {completedBooking.addonNames.length > 0 && (
                      <div className="flex justify-between gap-2">
                        <span className="text-slate-400">Add-ons:</span>
                        <span className="font-semibold text-slate-200 text-right">
                          {completedBooking.addonNames.join(", ")}
                        </span>
                      </div>
                    )}
                    <div className="flex justify-between gap-2">
                      <span className="text-slate-400">When:</span>
                      <span className="font-bold text-white text-right">
                        {formatConfirmDate(completedBooking.startTime, tz)}
                      </span>
                    </div>
                    <div className="flex justify-between gap-2 pt-1.5 border-t border-slate-700/70">
                      <span className="text-slate-400">Total:</span>
                      <span className="tabular-nums font-extrabold text-[#d2143a]">
                        {formatMoney(completedBooking.totalAmount, true)}
                      </span>
                    </div>
                  </div>
                </div>

                <button
                  type="button"
                  onClick={handleReset}
                  className="bg-[#7a0b2e] hover:bg-[#5c0822] text-white text-xs font-bold px-6 py-2.5 rounded-xl shadow-sm transition-colors cursor-pointer"
                >
                  Book Another Appointment
                </button>
              </div>
            </StepPane>
          )}
        </div>
      </div>
    </>
  );
}
