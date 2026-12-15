import { useState, useEffect, useCallback, useRef } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { 
  ChevronLeft,
  ChevronRight,
  MessagesSquare,
  DoorOpen,
  Smartphone,
  Bot,
  Settings, 
  UserSquare2, 
  Activity, 
  BellRing,
  CalendarClock,
  Megaphone,
  Sparkles,
} from "lucide-react";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Button } from "@/components/ui/button";
// Component imports
import AssistantMessagesPage from "./sms/assistant-messages-page";
import SmsArrivalsTab from "./sms/arrivals-tab";
import AppointmentWorkflowsTab from "./sms/appointment-workflows-tab";
import CampaignsTab from "./sms/campaigns-tab";
import SmsTriageTab from "./sms/triage-tab";
import AssistantBootcampPage from "./sms/assistant-bootcamp-page";
import SmsAccountsTab from "./sms/accounts";
import SmsSettingsTab from "./sms/settings";
import SmsDiagnosticsTab from "./sms/diagnostics";

const TABS_CONFIG = [
  { id: "messages", label: "Messages", icon: MessagesSquare, color: "text-indigo-500" },
  { id: "arrivals", label: "Arrivals", icon: BellRing, color: "text-amber-500" },
  { id: "workflows", label: "Workflows", icon: CalendarClock, color: "text-amber-500" },
  { id: "campaigns", label: "Campaigns", icon: Megaphone, color: "text-emerald-500" },
  { id: "triage", label: "Draft Triage", icon: Sparkles, color: "text-indigo-500" },
  { id: "accounts", label: "SMS Lines", icon: UserSquare2, color: "text-foreground" },
  { id: "diagnostics", label: "Diagnostics", icon: Activity, color: "text-foreground" },
  { id: "bootcamp", label: "Bootcamp", icon: Bot, color: "text-purple-500" },
  { id: "settings", label: "SMS & Arrival Settings", icon: Settings, color: "text-purple-500" },
];

const VALID_TAB_IDS = new Set(TABS_CONFIG.map((t) => t.id));

function normalizeTabParam(raw: string | null): string {
  if (!raw || raw === "inbox" || raw === "console") return "messages";
  if (raw === "bootcamp-settings") return "bootcamp";
  return VALID_TAB_IDS.has(raw) ? raw : "messages";
}

const BOTTOM_TABS = [
  { id: "messages", label: "Messages", icon: MessagesSquare },
  { id: "arrivals", label: "Arrivals", icon: DoorOpen },
  { id: "triage", label: "Triage", icon: Sparkles },
  { id: "accounts", label: "Lines", icon: Smartphone },
  { id: "bootcamp", label: "Bootcamp", icon: Bot },
  { id: "settings", label: "Settings", icon: Settings },
];

export default function SmsAssistantPage() {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const tabFromUrl = searchParams.get("tab");
  const [activeTab, setActiveTab] = useState(() => normalizeTabParam(tabFromUrl));
  const tabsScrollRef = useRef<HTMLDivElement>(null);
  const [canScrollLeft, setCanScrollLeft] = useState(false);
  const [canScrollRight, setCanScrollRight] = useState(false);

  const checkScroll = useCallback(() => {
    const el = tabsScrollRef.current;
    if (!el) return;
    const { scrollLeft, scrollWidth, clientWidth } = el;
    setCanScrollLeft(scrollLeft > 2);
    setCanScrollRight(scrollLeft + clientWidth < scrollWidth - 2);
  }, []);

  const scrollTabs = useCallback((direction: "left" | "right") => {
    if (tabsScrollRef.current) {
      const offset = direction === "left" ? -200 : 200;
      tabsScrollRef.current.scrollBy({ left: offset, behavior: "smooth" });
    }
  }, []);

  const handleTabChange = useCallback((tabId: string) => {
    if (tabId === "simulator") {
      navigate("/admin/assistant-studio/simulator", { replace: true });
      return;
    }
    const normalized = normalizeTabParam(tabId);
    setActiveTab(normalized);
    setSearchParams((prev) => {
      const p = new URLSearchParams(prev);
      p.set("tab", normalized);
      return p;
    }, { replace: true });
  }, [navigate, setSearchParams]);

  useEffect(() => {
    if (tabFromUrl === "simulator") {
      navigate("/admin/assistant-studio/simulator", { replace: true });
      return;
    }
    if (tabFromUrl) {
      const normalized = normalizeTabParam(tabFromUrl);
      if (normalized !== activeTab) {
        setActiveTab(normalized);
      }
      if (normalized !== tabFromUrl) {
        setSearchParams((prev) => {
          const p = new URLSearchParams(prev);
          p.set("tab", normalized);
          return p;
        }, { replace: true });
      }
    }
  }, [tabFromUrl, activeTab, navigate, setSearchParams]);

  useEffect(() => {
    const handleNav = (e: any) => {
      if (e.detail && typeof e.detail === "string") {
        handleTabChange(e.detail);
      }
    };
    window.addEventListener("sms-navigate-tab", handleNav);
    return () => window.removeEventListener("sms-navigate-tab", handleNav);
  }, [handleTabChange]);

  useEffect(() => {
    checkScroll();
    const el = tabsScrollRef.current;
    if (!el) return;

    const resizeObserver = new ResizeObserver(() => {
      checkScroll();
    });
    resizeObserver.observe(el);

    window.addEventListener("resize", checkScroll);
    return () => {
      resizeObserver.disconnect();
      window.removeEventListener("resize", checkScroll);
    };
  }, [checkScroll]);

  // Smoothly center the active tab in view if it changes
  useEffect(() => {
    if (!tabsScrollRef.current) return;
    const activeEl = tabsScrollRef.current.querySelector<HTMLElement>(`[data-tab-id="${activeTab}"]`);
    if (activeEl) {
      activeEl.scrollIntoView({ behavior: "smooth", block: "nearest", inline: "center" });
    }
  }, [activeTab]);

  return (
    <section className="flex min-h-0 w-full flex-1 flex-col gap-0 p-0 text-xs bg-background">
      <div className="flex-1 flex flex-col min-h-0">
        <Tabs value={activeTab} onValueChange={handleTabChange} className="flex-1 flex flex-col min-h-0 space-y-0">
          {/* Horizontal Slider Tabs bar with Left/Right Controls and Fade Masks */}
          <div className="border-b border-border/80 bg-card/60 backdrop-blur-xs shrink-0">
            <div className="relative flex items-center p-1 max-w-full">
              {/* Left Scroll Button */}
              <Button
                type="button"
                variant="ghost"
                size="icon"
                onClick={() => scrollTabs("left")}
                disabled={!canScrollLeft}
                aria-label="Scroll tabs left"
                className={`h-7 w-7 shrink-0 rounded-md p-0 transition-opacity z-20 ${
                  canScrollLeft 
                    ? "opacity-100 hover:bg-muted text-foreground cursor-pointer" 
                    : "opacity-20 cursor-not-allowed pointer-events-none"
                }`}
              >
                <ChevronLeft className="h-4 w-4" />
              </Button>

              {/* Left Fade Mask */}
              {canScrollLeft && (
                <div 
                  aria-hidden="true" 
                  className="pointer-events-none absolute left-8 top-1 bottom-1 w-6 bg-gradient-to-r from-card to-transparent z-10" 
                />
              )}

              {/* Scrollable Tabs List Container */}
              <div
                ref={tabsScrollRef}
                onScroll={checkScroll}
                className="flex-1 overflow-x-auto no-scrollbar scroll-smooth flex-nowrap shrink-0"
              >
                <TabsList className="bg-transparent border-0 p-0 flex flex-nowrap gap-1 h-8 w-max">
                  {TABS_CONFIG.map((tab) => {
                    const Icon = tab.icon;
                    return (
                      <TabsTrigger
                        key={tab.id}
                        value={tab.id}
                        data-tab-id={tab.id}
                        className="text-xs px-3 h-7 gap-1.5 whitespace-nowrap shrink-0 flex-nowrap"
                      >
                        <Icon className={`w-3.5 h-3.5 ${tab.color}`} /> {tab.label}
                      </TabsTrigger>
                    );
                  })}
                </TabsList>
              </div>

              {/* Right Fade Mask */}
              {canScrollRight && (
                <div 
                  aria-hidden="true" 
                  className="pointer-events-none absolute right-8 top-1 bottom-1 w-6 bg-gradient-to-l from-card to-transparent z-10" 
                />
              )}

              {/* Right Scroll Button */}
              <Button
                type="button"
                variant="ghost"
                size="icon"
                onClick={() => scrollTabs("right")}
                disabled={!canScrollRight}
                aria-label="Scroll tabs right"
                className={`h-7 w-7 shrink-0 rounded-md p-0 transition-opacity z-20 ${
                  canScrollRight 
                    ? "opacity-100 hover:bg-muted text-foreground cursor-pointer" 
                    : "opacity-20 cursor-not-allowed pointer-events-none"
                }`}
              >
                <ChevronRight className="h-4 w-4" />
              </Button>
            </div>
          </div>

          <TabsContent value="messages" className="mt-0 flex-1 min-h-0 overflow-hidden flex flex-col">
            <AssistantMessagesPage onNavigate={handleTabChange} />
          </TabsContent>
          <TabsContent value="arrivals" className="mt-0 flex-1 min-h-0 overflow-hidden flex flex-col">
            <div tabIndex={0} role="region" aria-label="Arrivals panel" className="flex-1 min-h-0 overflow-y-auto p-3 sm:p-4 focus:outline-none">
              <SmsArrivalsTab />
            </div>
          </TabsContent>
          <TabsContent value="workflows" className="mt-0 flex-1 min-h-0 overflow-hidden flex flex-col">
            <div tabIndex={0} role="region" aria-label="Appointment workflows panel" className="flex-1 min-h-0 overflow-y-auto p-3 sm:p-4 focus:outline-none">
              <AppointmentWorkflowsTab />
            </div>
          </TabsContent>
          <TabsContent value="campaigns" className="mt-0 flex-1 min-h-0 overflow-hidden flex flex-col">
            <div tabIndex={0} role="region" aria-label="Bulk SMS campaigns panel" className="flex-1 min-h-0 overflow-y-auto p-3 sm:p-4 focus:outline-none">
              <CampaignsTab />
            </div>
          </TabsContent>
          <TabsContent value="triage" className="mt-0 flex-1 min-h-0 overflow-hidden flex flex-col">
            <div tabIndex={0} role="region" aria-label="Triage panel" className="flex-1 min-h-0 overflow-y-auto p-3 sm:p-4 focus:outline-none">
              <SmsTriageTab />
            </div>
          </TabsContent>
          <TabsContent value="bootcamp" className="mt-0 flex-1 min-h-0 overflow-hidden flex flex-col">
            <AssistantBootcampPage onNavigate={handleTabChange} />
          </TabsContent>
          <TabsContent value="accounts" className="mt-0 flex-1 min-h-0 overflow-hidden flex flex-col">
            <div tabIndex={0} role="region" aria-label="Accounts panel" className="flex-1 min-h-0 overflow-y-auto p-3 sm:p-4 focus:outline-none">
              <SmsAccountsTab />
            </div>
          </TabsContent>
          <TabsContent value="settings" className="mt-0 flex-1 min-h-0 overflow-hidden flex flex-col">
            <div tabIndex={0} role="region" aria-label="SMS settings panel" className="flex-1 min-h-0 overflow-y-auto p-3 sm:p-4 focus:outline-none">
              <SmsSettingsTab />
            </div>
          </TabsContent>
          <TabsContent value="diagnostics" className="mt-0 flex-1 min-h-0 overflow-hidden flex flex-col">
            <div tabIndex={0} role="region" aria-label="Diagnostics panel" className="flex-1 min-h-0 overflow-y-auto p-3 sm:p-4 focus:outline-none">
              <SmsDiagnosticsTab />
            </div>
          </TabsContent>
        </Tabs>
      </div>

      {/* Mobile Bottom Navigation Menu */}
      <nav data-testid="mobile-bottom-nav" className="flex h-16 w-full shrink-0 border-t border-slate-800 bg-slate-900 text-white shadow-lg sm:hidden z-40 select-none">
        <div className="flex w-full items-center justify-around px-1 overflow-x-auto no-scrollbar">
          {BOTTOM_TABS.map((tab) => {
            const active = activeTab === tab.id;
            return (
              <button
                key={tab.id}
                onClick={() => handleTabChange(tab.id)}
                className={`flex flex-col items-center justify-center flex-1 min-w-[54px] py-1 transition-colors cursor-pointer bg-transparent border-none ${
                  active ? 'text-indigo-400 font-bold' : 'text-slate-400'
                }`}
              >
                <tab.icon className="w-4.5 h-4.5 mb-0.5" />
                <span className="text-[9.5px] tracking-tight">{tab.label}</span>
              </button>
            );
          })}
        </div>
      </nav>
    </section>
  );
}
