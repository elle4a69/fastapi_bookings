import {
  BellRing,
  BookOpen,
  CalendarDays,
  ClipboardCheck,
  Info,
  Moon,
  ShieldCheck,
} from "lucide-react";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";

export interface UserGuideModalProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

export function UserGuideModal({ open, onOpenChange }: UserGuideModalProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-2xl max-h-[85vh] overflow-y-auto bg-card text-card-foreground border-border">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2 text-base font-bold">
            <BookOpen className="h-5 w-5 text-primary" />
            App Guide
          </DialogTitle>
          <DialogDescription className="text-xs text-muted-foreground">
            Quick plain-English reference for daily bookings, arrivals, alerts, and messaging.
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-4 py-2 text-xs leading-relaxed text-foreground">
          {/* Section 1 */}
          <section className="rounded-lg border border-border bg-muted/20 p-3.5 space-y-2">
            <h3 className="flex items-center gap-1.5 text-sm font-semibold">
              <CalendarDays className="h-4 w-4 text-primary" />
              1. Main Screens
            </h3>
            <ul className="list-disc pl-5 space-y-1 text-muted-foreground">
              <li>
                <strong className="text-foreground">Calendar &amp; Bookings:</strong> View and
                update appointment status (<span className="font-medium">Scheduled</span>,{" "}
                <span className="font-medium">Arrived</span>,{" "}
                <span className="font-medium">Not Arrived</span>,{" "}
                <span className="font-medium">No-Show</span>,{" "}
                <span className="font-medium">Cancelled</span>), adjust extras, or jump straight
                into a client&apos;s SMS thread or Arrival chat in one tap.
              </li>
              <li>
                <strong className="text-foreground">Daily Tally:</strong> Automatically totals
                arrived bookings for the selected day with Net, Extras, Gross, and 40% Net figures.
              </li>
              <li>
                <strong className="text-foreground">Arrivals:</strong> Shows guests who tapped
                &ldquo;I&apos;m Here&rdquo;, lets you send 6-slot Quick Replies or photos, and
                supports private in-browser audio calls.
              </li>
              <li>
                <strong className="text-foreground">SMS Assistant:</strong> Manage two-way SMS
                conversations, search message history, edit contact names, and run rate-limited
                Bulk SMS campaigns.
              </li>
            </ul>
          </section>

          {/* Section 2 */}
          <section className="rounded-lg border border-border bg-muted/20 p-3.5 space-y-2">
            <h3 className="flex items-center gap-1.5 text-sm font-semibold">
              <BellRing className="h-4 w-4 text-amber-500" />
              2. Notifications &amp; Sounds
            </h3>
            <p className="text-muted-foreground">
              When a guest checks in on their arrival link, the app raises an audible arrival alert
              and displays a waiting card until staff tap{" "}
              <strong className="text-foreground">Acknowledge</strong>. Sending the Room Details
              quick reply automatically arms the session timer and booking-end warning.
            </p>
          </section>

          {/* Section 3 */}
          <section className="rounded-lg border border-border bg-muted/20 p-3.5 space-y-2">
            <h3 className="flex items-center gap-1.5 text-sm font-semibold">
              <Moon className="h-4 w-4 text-indigo-500" />
              3. Automatic Quiet Hours &amp; In-Booking Mute
            </h3>
            <p className="text-muted-foreground">
              SMS lines respect your configured quiet hours so automated messages do not disturb
              clients overnight. While a booking is actively in progress (after Room Details are
              sent), voice and loud chime alerts are guarded automatically so sessions are not
              interrupted.
            </p>
          </section>

          {/* Section 4 */}
          <section className="rounded-lg border border-border bg-muted/20 p-3.5 space-y-2">
            <h3 className="flex items-center gap-1.5 text-sm font-semibold">
              <ClipboardCheck className="h-4 w-4 text-emerald-600" />
              4. Deferred Second Arrival Flow
            </h3>
            <p className="text-muted-foreground">
              If a second client arrives while another guest is currently in the room, their
              session is marked <strong className="text-foreground">WAITING (IN-ROOM DEFERRED)</strong>{" "}
              so you see their <strong className="text-foreground">ARRIVED</strong> status
              immediately without triggering a disruptive loud alarm mid-session.
            </p>
          </section>

          {/* Section 5 */}
          <section className="rounded-lg border border-border bg-muted/20 p-3.5 space-y-2">
            <h3 className="flex items-center gap-1.5 text-sm font-semibold">
              <ShieldCheck className="h-4 w-4 text-primary" />
              5. Good to Know
            </h3>
            <ul className="list-disc pl-5 space-y-1 text-muted-foreground">
              <li>
                <strong className="text-foreground">Opt-Outs:</strong> Contacts who reply STOP or
                ask not to be texted are tagged <span className="font-medium">Opted-Out</span> and
                automatically skipped by Bulk SMS campaigns.
              </li>
              <li>
                <strong className="text-foreground">Reminder Lead Time:</strong> Scheduled
                pre-booking reminders skip last-minute bookings created within the configured
                minimum lead time (default 120 minutes).
              </li>
              <li className="flex items-start gap-1">
                <Info className="h-3.5 w-3.5 shrink-0 mt-0.5 text-primary" />
                <span>
                  Press <kbd className="rounded border px-1 py-0.5 text-[10px]">Esc</kbd> or click
                  outside this dialog at any time to close the guide.
                </span>
              </li>
            </ul>
          </section>
        </div>

        <DialogFooter>
          <Button type="button" size="sm" onClick={() => onOpenChange(false)}>
            Got It
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
