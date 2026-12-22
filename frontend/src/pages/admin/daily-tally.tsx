import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Calendar as CalendarIcon,
  ChevronLeft,
  ChevronRight,
  ClipboardCheck,
  RefreshCw,
} from "lucide-react";
import { toast } from "sonner";
import { fetchAllPaginated } from "@/lib/api";
import {
  computeBookingAmounts,
  formatAudAmount,
  summarizeBookingTotals,
} from "@/lib/booking-totals";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent } from "@/components/ui/card";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { MobilePageShell } from "@/components/ui/mobile-page-shell";

interface DailyTallyBooking {
  id: number;
  start_time: string;
  end_time: string;
  status: string;
  arrived?: boolean;
  arrived_at?: string | null;
  admin_status?: string;
  chargeable_travel_fee?: number | string | null;
  client_name?: string | null;
  client?: { id: number; name?: string | null } | null;
  service?: { id: number; name?: string | null; price?: number | string | null } | null;
  provider?: { id: number; name?: string | null } | null;
}

function toLocalDateInputValue(date: Date): string {
  const y = date.getFullYear();
  const m = String(date.getMonth() + 1).padStart(2, "0");
  const d = String(date.getDate()).padStart(2, "0");
  return `${y}-${m}-${d}`;
}

function shiftDateString(dateStr: string, deltaDays: number): string {
  const [y, m, d] = dateStr.split("-").map(Number);
  const dt = new Date(y, (m || 1) - 1, (d || 1) + deltaDays);
  return toLocalDateInputValue(dt);
}

function formatTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

export default function DailyTallyPage() {
  const [selectedDate, setSelectedDate] = useState<string>(() =>
    toLocalDateInputValue(new Date()),
  );
  const [bookings, setBookings] = useState<DailyTallyBooking[]>([]);
  const [providerFilter, setProviderFilter] = useState<string>("all");
  const [loading, setLoading] = useState(true);

  const loadDayBookings = useCallback(async (dateStr: string) => {
    setLoading(true);
    try {
      const [y, m, d] = dateStr.split("-").map(Number);
      const dayStart = new Date(y, (m || 1) - 1, d || 1, 0, 0, 0, 0);
      const dayEnd = new Date(y, (m || 1) - 1, d || 1, 23, 59, 59, 999);
      const params = new URLSearchParams({
        date_from: dayStart.toISOString(),
        date_to: dayEnd.toISOString(),
      });
      const raw = await fetchAllPaginated<DailyTallyBooking>(
        `/api/bookings?${params.toString()}`,
        100,
      );
      setBookings(Array.isArray(raw) ? raw : []);
    } catch (err: any) {
      toast.error(err?.message || "Failed to load daily tally.");
      setBookings([]);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadDayBookings(selectedDate);
  }, [selectedDate, loadDayBookings]);

  const arrivedBookings = useMemo(() => {
    return bookings
      .filter((b) => b.arrived === true)
      .filter((b) => {
        if (providerFilter === "all") return true;
        const name = b.provider?.name || "Unassigned";
        return name === providerFilter;
      })
      .sort((a, b) => {
        const tA = new Date(a.arrived_at || a.start_time).getTime();
        const tB = new Date(b.arrived_at || b.start_time).getTime();
        return tA - tB;
      });
  }, [bookings, providerFilter]);

  const providerOptions = useMemo(() => {
    const names = new Set<string>();
    for (const b of bookings) {
      if (b.arrived === true) {
        names.add(b.provider?.name || "Unassigned");
      }
    }
    return Array.from(names).sort();
  }, [bookings]);

  const totals = useMemo(
    () =>
      summarizeBookingTotals(
        arrivedBookings.map((b) => ({
          basePrice: b.service?.price ?? 0,
          extras: b.chargeable_travel_fee ?? 0,
        })),
      ),
    [arrivedBookings],
  );

  const isToday = selectedDate === toLocalDateInputValue(new Date());

  return (
    <MobilePageShell
      title="Daily Tally"
      description="Arrived bookings breakdown with Net, Extras, Gross, and 40% Net totals"
      density="compact"
      actions={
        <div className="flex items-center gap-1.5">
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => void loadDayBookings(selectedDate)}
            className="h-8 gap-1.5 text-xs"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
            Refresh
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => (window.location.href = "/admin/calendar")}
            className="h-8 gap-1.5 text-xs"
          >
            <CalendarIcon className="h-3.5 w-3.5 text-primary" />
            Calendar
          </Button>
        </div>
      }
    >
      <div className="space-y-4 pb-24">
        {/* Date Picker & Provider Filter Bar */}
        <Card>
          <CardContent className="p-3 flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-1.5">
              <Button
                type="button"
                variant="outline"
                size="icon"
                className="h-8 w-8"
                aria-label="Previous day"
                onClick={() => setSelectedDate((prev) => shiftDateString(prev, -1))}
              >
                <ChevronLeft className="h-4 w-4" />
              </Button>
              <input
                type="date"
                aria-label="Select tally date"
                value={selectedDate}
                onChange={(e) => {
                  if (e.target.value) setSelectedDate(e.target.value);
                }}
                className="h-8 rounded-md border border-input bg-background px-2.5 text-xs font-medium"
              />
              <Button
                type="button"
                variant="outline"
                size="icon"
                className="h-8 w-8"
                aria-label="Next day"
                onClick={() => setSelectedDate((prev) => shiftDateString(prev, 1))}
              >
                <ChevronRight className="h-4 w-4" />
              </Button>
              <Button
                type="button"
                variant={isToday ? "secondary" : "outline"}
                size="sm"
                className="h-8 px-2.5 text-xs ml-1"
                onClick={() => setSelectedDate(toLocalDateInputValue(new Date()))}
              >
                Today
              </Button>
            </div>

            <div className="flex items-center gap-2">
              <Badge variant="outline" className="text-xs font-semibold">
                {arrivedBookings.length} Arrived
              </Badge>
              {providerOptions.length > 1 && (
                <Select value={providerFilter} onValueChange={setProviderFilter}>
                  <SelectTrigger className="h-8 w-[160px] text-xs" aria-label="Filter provider">
                    <SelectValue placeholder="All Providers" />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="all">All Providers</SelectItem>
                    {providerOptions.map((name) => (
                      <SelectItem key={name} value={name}>
                        {name}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              )}
            </div>
          </CardContent>
        </Card>

        {/* Arrived Bookings Tally Table */}
        <Card>
          <CardContent className="p-0">
            {loading ? (
              <div className="py-12 text-center text-xs text-muted-foreground">
                Loading daily tally...
              </div>
            ) : arrivedBookings.length === 0 ? (
              <div className="py-12 px-4 text-center space-y-2">
                <ClipboardCheck className="h-8 w-8 text-muted-foreground/50 mx-auto" />
                <p className="text-sm font-semibold text-foreground">
                  No arrived bookings for {selectedDate}
                </p>
                <p className="text-xs text-muted-foreground max-w-sm mx-auto">
                  Bookings appear here automatically once the client confirms arrival or staff mark
                  the booking as Arrived.
                </p>
              </div>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-left text-xs">
                  <thead>
                    <tr className="border-b border-border bg-muted/40 text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">
                      <th className="py-2.5 px-3">Client / Service</th>
                      <th className="py-2.5 px-3">Arrived</th>
                      <th className="py-2.5 px-3 text-right">Net</th>
                      <th className="py-2.5 px-3 text-right">Extras</th>
                      <th className="py-2.5 px-3 text-right">Gross</th>
                      <th className="py-2.5 px-3 text-right">40% Net</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-border">
                    {arrivedBookings.map((b) => {
                      const amounts = computeBookingAmounts({
                        basePrice: b.service?.price ?? 0,
                        extras: b.chargeable_travel_fee ?? 0,
                      });
                      const providerName = b.provider?.name || "Unassigned";
                      return (
                        <tr key={b.id} className="hover:bg-muted/30 transition-colors">
                          <td className="py-2.5 px-3">
                            <div className="font-semibold text-foreground">
                              {b.client_name || "Name not recorded"}
                            </div>
                            <div className="text-[11px] text-muted-foreground">
                              {b.service?.name || "Service"} · {providerName}
                            </div>
                          </td>
                          <td className="py-2.5 px-3 font-mono whitespace-nowrap text-emerald-700 dark:text-emerald-400 font-semibold">
                            {formatTime(b.arrived_at || b.start_time)}
                          </td>
                          <td className="py-2.5 px-3 text-right font-mono">
                            {formatAudAmount(amounts.net)}
                          </td>
                          <td className="py-2.5 px-3 text-right font-mono text-muted-foreground">
                            {formatAudAmount(amounts.extras)}
                          </td>
                          <td className="py-2.5 px-3 text-right font-mono font-semibold">
                            {formatAudAmount(amounts.gross)}
                          </td>
                          <td className="py-2.5 px-3 text-right font-mono font-bold text-primary">
                            {formatAudAmount(amounts.fortyPercentNet)}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </CardContent>
        </Card>
      </div>

      {/* Fixed Bottom Totals Footer */}
      <div className="fixed bottom-0 left-0 right-0 z-30 border-t border-border bg-card/95 backdrop-blur-sm shadow-lg">
        <div className="mx-auto max-w-6xl px-4 py-2.5 flex flex-wrap items-center justify-between gap-3 text-xs">
          <div className="flex items-center gap-2 font-semibold text-foreground">
            <ClipboardCheck className="h-4 w-4 text-primary" />
            <span>
              {selectedDate} · {totals.count} Arrived
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-4 sm:gap-6">
            <div>
              <span className="text-[10px] uppercase tracking-wider text-muted-foreground block">
                Net
              </span>
              <span className="font-mono font-bold text-sm">{formatAudAmount(totals.net)}</span>
            </div>
            <div>
              <span className="text-[10px] uppercase tracking-wider text-muted-foreground block">
                Extras
              </span>
              <span className="font-mono font-semibold text-sm text-muted-foreground">
                {formatAudAmount(totals.extras)}
              </span>
            </div>
            <div>
              <span className="text-[10px] uppercase tracking-wider text-muted-foreground block">
                Gross
              </span>
              <span className="font-mono font-bold text-sm">{formatAudAmount(totals.gross)}</span>
            </div>
            <div>
              <span className="text-[10px] uppercase tracking-wider text-muted-foreground block">
                40% Net
              </span>
              <span className="font-mono font-extrabold text-sm text-primary">
                {formatAudAmount(totals.fortyPercentNet)}
              </span>
            </div>
          </div>
        </div>
      </div>
    </MobilePageShell>
  );
}
