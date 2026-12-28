import { useState, useEffect , useCallback } from "react";
import { useParams, useSearchParams } from "react-router-dom";
import { 
  Calendar as CalendarIcon, 
  Clock, 
  CheckCircle2, 
  Sparkles, 
  ArrowRight, 
  ArrowLeft,
  CalendarCheck,
  Building,
  Check,
  PlusCircle,
  ShoppingBag,
  Car,
  MapPin,
  Navigation,
  AlertTriangle,
  Loader2
} from "lucide-react";
import { toast } from "sonner";
import { apiClient, getActiveTenantFromHost, getAdminAccessToken } from "@/lib/api";
import EditorialStepsBooking from "./editorial-steps-booking";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { Badge } from "@/components/ui/badge";
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription } from "@/components/ui/dialog";
import { Avatar, AvatarFallback } from "@/components/ui/avatar";

interface ServiceItem {
  id: number | string;
  name: string;
  description?: string;
  duration: number;
  price?: number;
  provider_ids?: (number | string)[];
  category_ids?: (number | string)[];
  addon_ids?: (number | string)[];
  allow_in_call?: boolean;
  allow_out_call?: boolean;
  outcall_price?: number;
}

interface ProviderItem {
  id: number | string;
  name: string;
  email?: string;
  service_ids?: (number | string)[];
  allow_in_call?: boolean;
  allow_out_call?: boolean;
}

interface LocationItem {
  id: number | string;
  name: string;
  address?: string;
  provider_ids?: (number | string)[];
  service_ids?: (number | string)[];
}

interface AddonItem {
  id: number | string;
  name: string;
  description?: string;
  price?: number;
  duration?: number;
}

interface ProductItem {
  id: number | string;
  name: string;
  description?: string;
  price?: number;
}

interface AvailableSlot {
  start: string;
  end: string;
  provider_id?: number | null;
  provider_name?: string | null;
  location_id?: number | null;
}

const formatSlotTime = (iso: string): string => {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
};

// Helper to normalize IDs for robust comparison (e.g. "prov-1" -> "1", 1 -> "1")
const normId = (id: any): string => {
  if (id === null || id === undefined) return "";
  return String(id).trim().replace(/^(prov|loc|svc|cat|client)-/i, "");
};

// Helper to get local date string in YYYY-MM-DD format (timezone-safe)
const getLocalDateString = (d: Date = new Date()): string => {
  const year = d.getFullYear();
  const month = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
};

// Check if a service is provided by a provider
const isServiceProvidedByProvider = (svc: ServiceItem, prov: ProviderItem): boolean => {
  const provIdNorm = normId(prov.id);
  const svcIdNorm = normId(svc.id);

  const provSvcIds = (prov.service_ids || []).map(normId);
  const svcProvIds = (svc.provider_ids || []).map(normId);

  if (provSvcIds.length > 0 && !provSvcIds.includes(svcIdNorm)) {
    return false;
  }
  if (svcProvIds.length > 0 && !svcProvIds.includes(provIdNorm)) {
    return false;
  }
  return true;
};

// Check if a provider is associated with a location
const isProviderAtLocation = (prov: ProviderItem, loc: LocationItem | null): boolean => {
  if (!loc) return true;
  const locProvIds = (loc.provider_ids || []).map(normId);
  const provLocIds = ((prov as any).location_ids || []).map(normId);

  if (locProvIds.length > 0 && !locProvIds.includes(normId(prov.id))) {
    return false;
  }
  if (provLocIds.length > 0 && !provLocIds.includes(normId(loc.id))) {
    return false;
  }
  return true;
};

// Check if a location supports a service (when no specific provider is selected)
const isServiceAtLocation = (svc: ServiceItem, loc: LocationItem | null): boolean => {
  if (!loc) return true;
  const locSvcIds = (loc.service_ids || []).map(normId);
  const svcLocIds = ((svc as any).location_ids || []).map(normId);

  if (locSvcIds.length > 0 && !locSvcIds.includes(normId(svc.id))) {
    return false;
  }
  if (svcLocIds.length > 0 && !svcLocIds.includes(normId(loc.id))) {
    return false;
  }
  return true;
};

// Check if an add-on is compatible with a selected service
const isAddonCompatibleWithService = (addon: AddonItem, svc: ServiceItem | null): boolean => {
  if (!svc) return true;
  if (Array.isArray(svc.addon_ids) && svc.addon_ids.length === 0) {
    return false;
  }
  const svcAddonIds = (svc.addon_ids || []).map(normId);

  if (svcAddonIds.length > 0) {
    return svcAddonIds.includes(normId(addon.id));
  }

  const addonSvcIds = ((addon as any).service_ids || []).map(normId);
  if (addonSvcIds.length > 0) {
    return addonSvcIds.includes(normId(svc.id));
  }

  return true;
};

export default function PublicBookingPage() {
  const { slug } = useParams<{ slug?: string }>();
  const [searchParams] = useSearchParams();

  // Extract path slug safely from HashRouter, BrowserRouter, or searchParams
  const getExtractedSlug = () => {
    if (slug && slug !== "*") return slug;
    const hashMatch = window.location.hash.match(/#?\/(?:book|booking)\/([^?#]+)/);
    if (hashMatch && hashMatch[1]) return hashMatch[1];
    const pathMatch = window.location.pathname.match(/\/(?:book|booking)\/([^?#]+)/);
    if (pathMatch && pathMatch[1]) return pathMatch[1];
    return searchParams.get("form") || searchParams.get("slug") || "standard";
  };
  const formSlug = getExtractedSlug();

  const [loading, setLoading] = useState(true);
  const [formLoadError, setFormLoadError] = useState<string | null>(null);
  const [formData, setFormData] = useState<any>(null);
  const [tenantName, setTenantName] = useState<string>("");
  const [tenantTimezone, setTenantTimezone] = useState<string>("UTC");
  const [tenantLogoUrl, setTenantLogoUrl] = useState<string | null>(null);
  const [allServices, setAllServices] = useState<ServiceItem[]>([]);
  const [allProviders, setAllProviders] = useState<ProviderItem[]>([]);
  const [allLocations, setAllLocations] = useState<LocationItem[]>([]);
  const [allAddons, setAllAddons] = useState<AddonItem[]>([]);
  const [allProducts, setAllProducts] = useState<ProductItem[]>([]);

  const resolvedTenant = getActiveTenantFromHost() || searchParams.get("tenant");
  const publicTenantOptions = resolvedTenant ? { headers: { "X-Tenant": resolvedTenant } } : undefined;

  // Current Active Tab Index in wizard
  const [activeTabIndex, setActiveTabIndex] = useState(0);
  const [modalOpen, setModalOpen] = useState(false);

  // Active selections
  const [selectedLocation, setSelectedLocation] = useState<LocationItem | null>(null);
  const [selectedService, setSelectedService] = useState<ServiceItem | null>(null);
  const [selectedProvider, setSelectedProvider] = useState<ProviderItem | null>(null);
  const [selectedAddonIds, setSelectedAddonIds] = useState<string[]>([]);
  const [selectedProductIds, setSelectedProductIds] = useState<string[]>([]);

  // Module status
  const [tenantModules, setTenantModules] = useState<Record<string, boolean>>({});

  const isModuleEnabled = useCallback((key: string): boolean => {
    if (!tenantModules || Object.keys(tenantModules).length === 0) return true;
    if (key === 'multiple_providers' || key === 'providers') {
      return tenantModules['multiple_providers'] ?? tenantModules['providers'] ?? true;
    }
    if (key === 'addons' || key === 'packages') {
      return tenantModules['addons'] ?? tenantModules['packages'] ?? true;
    }
    return tenantModules[key] ?? true;
  }, [tenantModules]);

  const multipleProvidersEnabled = isModuleEnabled('multiple_providers');
  const locationsEnabled = isModuleEnabled('locations');
  const productsEnabled = isModuleEnabled('products');
  const addonsEnabled = isModuleEnabled('addons');

  // Lock status (from form predefined_values or URL params)
  const [isLocationLocked, setIsLocationLocked] = useState(false);
  const [isProviderLocked, setIsProviderLocked] = useState(false);
  const [isServiceLocked, setIsServiceLocked] = useState(false);

  const [selectedDate, setSelectedDate] = useState<string>(getLocalDateString());
  const [availableSlots, setAvailableSlots] = useState<AvailableSlot[]>([]);
  const [loadingSlots, setLoadingSlots] = useState<boolean>(false);
  const [slotsError, setSlotsError] = useState<string | null>(null);
  const [selectedSlot, setSelectedSlot] = useState<AvailableSlot | null>(null);
  const selectedTime = selectedSlot ? formatSlotTime(selectedSlot.start) : "";

  // Client info
  const [clientName, setClientName] = useState("");
  const [clientEmail, setClientEmail] = useState("");
  const [clientPhone, setClientPhone] = useState("");
  const [challenge, setChallenge] = useState<{ id: string; phone: string; provider: number; service: number } | null>(null);
  const [verificationCode, setVerificationCode] = useState("");
  const [verifiedBooking, setVerifiedBooking] = useState<{ token: string; clientId: number; phone: string; provider: number; service: number } | null>(null);
  const [verifyingPhone, setVerifyingPhone] = useState(false);
  const [bookingNotes, setBookingNotes] = useState("");

  const [submitting, setSubmitting] = useState(false);
  const [completedBooking, setCompletedBooking] = useState<any>(null);

  // Service delivery mode & travel estimation state
  const [serviceMode, setServiceMode] = useState<"in_call" | "out_call">("in_call");
  const [suburbQuery, setSuburbQuery] = useState("");
  const [suburbResults, setSuburbResults] = useState<Array<{ suburb: string; state: string; postcode: string }>>([]);
  const [isSearchingSuburbs, setIsSearchingSuburbs] = useState(false);
  const [selectedSuburb, setSelectedSuburb] = useState<string>("");
  const [selectedPostcode, setSelectedPostcode] = useState<string>("");
  const [travelEstimate, setTravelEstimate] = useState<any | null>(null);
  const [estimatingTravel, setEstimatingTravel] = useState(false);
  const [serviceAddress, setServiceAddress] = useState<string>("");
  const [travelQuote, setTravelQuote] = useState<any | null>(null);
  const [quotingTravel, setQuotingTravel] = useState(false);

  // ── Iframe postMessage Handshake for widget.js ──────────────────────
  useEffect(() => {
    if (typeof window !== "undefined" && window.parent && window.parent !== window) {
      window.parent.postMessage({ event: "appReady" }, "*");
    }

    const resizeObserver = new ResizeObserver((entries) => {
      for (const entry of entries) {
        const height = Math.ceil(entry.contentRect.height || document.body.scrollHeight);
        if (typeof window !== "undefined" && window.parent && window.parent !== window) {
          window.parent.postMessage({ event: "updateWidgetSize", height }, "*");
        }
      }
    });

    if (typeof document !== "undefined" && document.body) {
      resizeObserver.observe(document.body);
    }

    const handleMessage = (event: MessageEvent) => {
      if (event.data && (event.data.action === "closeWidget" || event.data.event === "closeWidget")) {
        if (typeof window !== "undefined" && window.parent && window.parent !== window) {
          window.parent.postMessage({ event: "closeWidget" }, "*");
        }
      }
    };

    window.addEventListener("message", handleMessage);

    return () => {
      resizeObserver.disconnect();
      window.removeEventListener("message", handleMessage);
    };
  }, []);

  const loadData = useCallback(async () => {
    setLoading(true);
    setFormLoadError(null);
    try {
      const tenantOpts = resolvedTenant ? { headers: { "X-Tenant": resolvedTenant } } : undefined;
      const hasAdminToken = Boolean(getAdminAccessToken());

      let publicFormStatus: number | null = null;
      const [bootRes, formPublicRes] = await Promise.all([
        apiClient.get<any>("/api/public/bootstrap", tenantOpts).catch(() => null),
        apiClient.get<any>(`/api/public/booking-forms/${encodeURIComponent(formSlug)}`, tenantOpts).catch((err: any) => {
          publicFormStatus = err?.status ?? 500;
          return null;
        }),
      ]);

      let sRes: any = [];
      let pRes: any = [];
      let lRes: any = [];
      let formsRes: any = [];
      let addRes: any = [];
      let prodRes: any = [];

      if (hasAdminToken) {
        [sRes, pRes, lRes, formsRes, addRes, prodRes] = await Promise.all([
          apiClient.get<any>("/api/admin/services").catch(() => []),
          apiClient.get<any>("/api/admin/providers").catch(() => []),
          apiClient.get<any>("/api/admin/locations").catch(() => []),
          apiClient.get<any>("/api/admin/booking-forms").catch(() => []),
          apiClient.get<any>("/api/admin/add-ons").catch(() => []),
          apiClient.get<any>("/api/admin/products").catch(() => []),
        ]);
      }

      const bootData = bootRes?.data ?? bootRes;
      const publicFormData = formPublicRes?.data?.form ?? formPublicRes?.form ?? null;

      setTenantName(bootData?.tenant?.name || bootData?.company || "");
      setTenantTimezone(bootData?.tenant?.timezone || bootData?.timezone || "UTC");
      setTenantLogoUrl(bootData?.tenant?.logo_url ?? null);

      let servicesArr = Array.isArray(sRes) ? sRes : (sRes?.data ?? []);
      let providersArr = Array.isArray(pRes) ? pRes : (pRes?.data ?? []);
      let locationsArr = Array.isArray(lRes) ? lRes : (lRes?.data ?? []);
      const formsArr = Array.isArray(formsRes) ? formsRes : (formsRes?.data ?? []);
      let addonsArr = Array.isArray(addRes) ? addRes : (addRes?.data ?? []);
      const productsArr = Array.isArray(prodRes) ? prodRes : (prodRes?.data ?? []);

      if (servicesArr.length === 0 && bootData?.services) {
        servicesArr = bootData.services;
      }
      if (providersArr.length === 0 && bootData?.providers) {
        providersArr = bootData.providers;
      }
      if (locationsArr.length === 0 && bootData?.locations) {
        locationsArr = bootData.locations;
      }
      if (addonsArr.length === 0 && bootData?.addons) {
        addonsArr = bootData.addons;
      }

      setAllServices(servicesArr);
      setAllProviders(providersArr);
      setAllLocations(locationsArr);
      setAllAddons(addonsArr);
      setAllProducts(productsArr);

      const normalizeSlug = (str: string) => str.toLowerCase().replace(/[^a-z0-9]/g, "");
      const matchingForms = formsArr.filter((f: any) =>
        f.slug === formSlug ||
        normalizeSlug(f.slug) === normalizeSlug(formSlug)
      );

      const matched = publicFormData || (matchingForms.length > 0
        ? matchingForms[matchingForms.length - 1]
        : null);

      if (!matched) {
        setFormData(null);
        setFormLoadError(
          publicFormStatus === 404
            ? `Booking form "${formSlug}" was not found or is currently inactive.`
            : "Unable to load this booking form. Please verify the link and try again."
        );
        return;
      }

      setFormData(matched);

      // Extract tenant enabled modules from public bootstrap
      const bootTenantModules = bootData?.tenant?.enabled_modules || {};
      setTenantModules(bootTenantModules);
      const isProvDisabled = bootTenantModules['multiple_providers'] === false || bootTenantModules['providers'] === false;
      const isLocDisabled = bootTenantModules['locations'] === false;

      // Extract predefined values from backend setup or URL parameters
      const pv = matched.predefined_values || {};
      const paramLocId = searchParams.get("location_id") ?? (pv.location_id != null ? String(pv.location_id) : null);
      const paramProvId = searchParams.get("provider_id") ?? (pv.provider_id != null ? String(pv.provider_id) : null);
      const paramSvcId = searchParams.get("service_id") ?? (pv.service_id != null ? String(pv.service_id) : null);

      let activeLoc: LocationItem | null = null;
      let activeProv: ProviderItem | null = null;
      let activeSvc: ServiceItem | null = null;

      if (paramLocId && paramLocId !== "none" && paramLocId !== "null") {
        const found = locationsArr.find((l: LocationItem) => normId(l.id) === normId(paramLocId));
        if (found) {
          activeLoc = found;
          setIsLocationLocked(true);
        }
      }
      if (!activeLoc && isLocDisabled && locationsArr.length > 0) {
        activeLoc = locationsArr[0];
      }

      if (paramProvId && paramProvId !== "none" && paramProvId !== "null") {
        const found = providersArr.find((p: ProviderItem) => normId(p.id) === normId(paramProvId));
        if (found) {
          activeProv = found;
          setIsProviderLocked(true);
        }
      }
      if (!activeProv && isProvDisabled && providersArr.length > 0) {
        activeProv = providersArr[0];
      }

      // Filter eligible services for active provider ON LOAD
      let eligibleServices = servicesArr;
      if (activeProv) {
        eligibleServices = servicesArr.filter((svc: ServiceItem) => isServiceProvidedByProvider(svc, activeProv!));
      }

      if (paramSvcId && paramSvcId !== "none" && paramSvcId !== "null") {
        const found = eligibleServices.find((s: ServiceItem) => normId(s.id) === normId(paramSvcId));
        if (found) {
          activeSvc = found;
          setIsServiceLocked(true);
        }
      }

      setSelectedLocation(activeLoc);
      setSelectedProvider(activeProv);
      setSelectedService(activeSvc);

      if (matched.widget_type === 'modal') {
        setModalOpen(true);
      }
    } catch {
      toast.error("Failed to initialize booking form.");
    } finally {
      setLoading(false);
    }
  }, [formSlug, resolvedTenant, searchParams]);

  useEffect(() => {
    loadData();
  }, [formSlug, loadData]);

  useEffect(() => {
    if (!multipleProvidersEnabled && !selectedProvider && allProviders.length > 0) {
      setSelectedProvider(allProviders[0]);
    }
  }, [multipleProvidersEnabled, selectedProvider, allProviders]);

  useEffect(() => {
    if (!locationsEnabled && !selectedLocation && allLocations.length > 0) {
      setSelectedLocation(allLocations[0]);
    }
  }, [locationsEnabled, selectedLocation, allLocations]);

  // ── Live Availability Fetch (GET /api/public/availability) ───────────
  useEffect(() => {
    if (!selectedService || !selectedDate) {
      setAvailableSlots([]);
      setSelectedSlot(null);
      setSlotsError(null);
      return;
    }

    let cancelled = false;
    const fetchSlots = async () => {
      setLoadingSlots(true);
      setSlotsError(null);
      try {
        const params = new URLSearchParams();
        params.set("service_id", String(normId(selectedService.id)));
        params.set("date", selectedDate);
        params.set("service_mode", serviceMode);
        if (selectedProvider?.id != null) {
          params.set("provider_id", String(normId(selectedProvider.id)));
        }
        if (selectedLocation?.id != null) {
          params.set("location_id", String(normId(selectedLocation.id)));
        }
        if (serviceMode === "out_call") {
          if (selectedSuburb) params.set("client_suburb", selectedSuburb);
          if (serviceAddress.trim()) params.set("service_address", serviceAddress.trim());
          if (selectedPostcode) params.set("client_postcode", selectedPostcode);
        }

        const res = await apiClient.get<any>(`/api/public/availability?${params.toString()}`, publicTenantOptions);
        if (cancelled) return;
        const slots: AvailableSlot[] = Array.isArray(res) ? res : (res?.data ?? []);
        setAvailableSlots(slots);
        setSelectedSlot((prev) => {
          if (prev && slots.some((s) => s.start === prev.start && s.provider_id === prev.provider_id)) {
            return prev;
          }
          return slots.length > 0 ? slots[0] : null;
        });
      } catch {
        if (cancelled) return;
        setAvailableSlots([]);
        setSelectedSlot(null);
        setSlotsError("Unable to load available times. Please try another date or refresh.");
      } finally {
        if (!cancelled) {
          setLoadingSlots(false);
        }
      }
    };

    fetchSlots();
    return () => {
      cancelled = true;
    };
  }, [
    selectedService,
    selectedProvider,
    selectedLocation,
    selectedDate,
    serviceMode,
    selectedSuburb,
    serviceAddress,
    selectedPostcode,
  ]);

  

  // ── Reactive URL Parameter Synchronization ──────────────────────────
  // Dynamically syncs selectedLocation, selectedProvider, selectedService to URL search params
  useEffect(() => {
    if (loading) return;

    const params = new URLSearchParams(window.location.search);
    let changed = false;

    if (selectedLocation) {
      const locIdStr = String(normId(selectedLocation.id));
      if (params.get("location_id") !== locIdStr) {
        params.set("location_id", locIdStr);
        changed = true;
      }
    } else if (params.has("location_id") && !isLocationLocked) {
      params.delete("location_id");
      changed = true;
    }

    if (selectedProvider) {
      const provIdStr = String(normId(selectedProvider.id));
      if (params.get("provider_id") !== provIdStr) {
        params.set("provider_id", provIdStr);
        changed = true;
      }
    } else if (params.has("provider_id") && !isProviderLocked) {
      params.delete("provider_id");
      changed = true;
    }

    if (selectedService) {
      const svcIdStr = String(normId(selectedService.id));
      if (params.get("service_id") !== svcIdStr) {
        params.set("service_id", svcIdStr);
        changed = true;
      }
    } else if (params.has("service_id") && !isServiceLocked) {
      params.delete("service_id");
      changed = true;
    }

    if (changed) {
      const newSearch = params.toString() ? `?${params.toString()}` : "";
      const newUrl = window.location.pathname + newSearch + window.location.hash;
      window.history.replaceState(null, "", newUrl);
    }
  }, [selectedLocation, selectedProvider, selectedService, loading, isLocationLocked, isProviderLocked, isServiceLocked]);

  // ── Relational Calculation Filters ──────────────────────────────────

  const availableLocations = (() => {
    const activeList = allLocations.filter(loc => (loc as any).active !== false && (loc as any).is_visible !== false);
    return activeList.filter(loc => {
      if (selectedProvider && !isProviderAtLocation(selectedProvider, loc)) {
        return false;
      }
      if (selectedService && !isServiceAtLocation(selectedService, loc)) {
        return false;
      }
      return true;
    });
  })();

  const availableServices = (() => {
    const activeList = allServices.filter(svc => (svc as any).active !== false && (svc as any).is_visible !== false);
    return activeList.filter(svc => {
      if (selectedProvider) {
        if (!isServiceProvidedByProvider(svc, selectedProvider)) {
          return false;
        }
      }
      if (selectedLocation) {
        if (!isServiceAtLocation(svc, selectedLocation)) {
          return false;
        }
      }
      return true;
    });
  })();

  const availableProviders = (() => {
    const activeList = allProviders.filter(prov => (prov as any).active !== false && (prov as any).is_visible !== false);
    return activeList.filter(prov => {
      if (selectedLocation && !isProviderAtLocation(prov, selectedLocation)) {
        return false;
      }
      if (selectedService && !isServiceProvidedByProvider(selectedService, prov)) {
        return false;
      }
      return true;
    });
  })();

  const availableAddons = allAddons.filter(addon => {
    if ((addon as any).active === false || (addon as any).is_visible === false) return false;
    return isAddonCompatibleWithService(addon, selectedService);
  });

  // ── Construct Dynamic Active Tabs Pipeline ──────────────────────────
  // Rule: A tab ONLY appears if the module is enabled AND not pre-selected AND items exist!

  const getActiveWizardTabs = () => {
    const tabs: { id: string; label: string }[] = [];

    let rawOrder = formData?.module_order;
    if (typeof rawOrder === "string") {
      try {
        rawOrder = JSON.parse(rawOrder);
      } catch {
        rawOrder = null;
      }
    }

    // Canonical database module_order (no cross-tenant localStorage override)
    const moduleOrder: string[] = Array.isArray(rawOrder) && rawOrder.length > 0
      ? rawOrder
      : ["location", "provider", "service", "addons", "products", "datetime", "intake", "client", "checkout", "outcome"];

    let rawEnabled = formData?.enabled_modules;
    if (typeof rawEnabled === "string") {
      try {
        rawEnabled = JSON.parse(rawEnabled);
      } catch {
        rawEnabled = {};
      }
    }
    const enabledModules: Record<string, boolean> = rawEnabled || {};

    const pv = formData?.predefined_values || {};
    // Verify that predefined entities actually exist in resolved allLocations/allProviders/allServices (resolves Phantom Step Lock)
    const locPredefined = pv.location_id != null && pv.location_id !== 0 && String(pv.location_id) !== "none" && String(pv.location_id) !== "null" && allLocations.some(l => normId(l.id) === normId(pv.location_id));
    const provPredefined = pv.provider_id != null && pv.provider_id !== 0 && String(pv.provider_id) !== "none" && String(pv.provider_id) !== "null" && allProviders.some(p => normId(p.id) === normId(pv.provider_id));
    const svcPredefined = pv.service_id != null && pv.service_id !== 0 && String(pv.service_id) !== "none" && String(pv.service_id) !== "null" && allServices.some(s => normId(s.id) === normId(pv.service_id));

    const locLocked = isLocationLocked || locPredefined || (Boolean(searchParams.get("location_id")) && searchParams.get("location_id") !== "none");
    const provLocked = isProviderLocked || provPredefined || (Boolean(searchParams.get("provider_id")) && searchParams.get("provider_id") !== "none");
    const svcLocked = isServiceLocked || svcPredefined || (Boolean(searchParams.get("service_id")) && searchParams.get("service_id") !== "none");

    const compAddons = availableAddons;

    moduleOrder.forEach((modId: string) => {
      if (enabledModules[modId] === false) return;

      if (modId === "location") {
        if (locationsEnabled && !locLocked && availableLocations.length > 0) {
          tabs.push({ id: "location", label: "Select Location" });
        }
      } else if (modId === "service") {
        if (!svcLocked && availableServices.length > 0) {
          tabs.push({ id: "service", label: "Select Service" });
        }
      } else if (modId === "provider") {
        if (multipleProvidersEnabled && !provLocked && availableProviders.length > 0) {
          tabs.push({ id: "provider", label: "Select Provider" });
        }
      } else if (modId === "addons") {
        if (addonsEnabled && compAddons.length > 0) {
          tabs.push({ id: "addons", label: "Add-ons" });
        }
      } else if (modId === "products") {
        if (productsEnabled && allProducts.length > 0) {
          tabs.push({ id: "products", label: "Products" });
        }
      } else if (modId === "datetime") {
        tabs.push({ id: "datetime", label: "Date & Time" });
      } else if (modId === "intake") {
        tabs.push({ id: "intake", label: "Intake Notes" });
      } else if (modId === "client") {
        tabs.push({ id: "client", label: "Client Details" });
      } else if (modId === "checkout") {
        tabs.push({ id: "checkout", label: "Checkout & Summary" });
      } else if (modId === "outcome") {
        if (enabledModules["outcome"] !== false) {
          tabs.push({ id: "outcome", label: "Confirmation" });
        }
      }
    });

    // Booking requires an appointment and a verified mobile, even when an
    // older form configuration omitted or disabled these formerly optional steps.
    if (!tabs.some(t => t.id === "datetime")) {
      tabs.push({ id: "datetime", label: "Date & Time" });
    }
    if (!tabs.some(t => t.id === "client")) {
      tabs.push({ id: "client", label: "Client Details" });
    }
    const dateIndex = tabs.findIndex(t => t.id === "datetime");
    const clientIndex = tabs.findIndex(t => t.id === "client");
    if (clientIndex < dateIndex) {
      const [clientTab] = tabs.splice(clientIndex, 1);
      tabs.splice(tabs.findIndex(t => t.id === "datetime") + 1, 0, clientTab);
    }
    for (const finalTab of ["checkout", "outcome"]) {
      const index = tabs.findIndex(t => t.id === finalTab);
      const required = tabs.findIndex(t => t.id === "client");
      if (index !== -1 && index < required) {
        const [tab] = tabs.splice(index, 1);
        tabs.splice(tabs.findIndex(t => t.id === "client") + 1, 0, tab);
      }
    }

    return tabs;
  };

  const wizardTabs = getActiveWizardTabs();

  // Clamp activeTabIndex when wizardTabs shrinks dynamically
  useEffect(() => {
    if (wizardTabs.length > 0 && !completedBooking && activeTabIndex >= wizardTabs.length) {
      setActiveTabIndex(Math.min(activeTabIndex, wizardTabs.length - 1));
    }
  }, [wizardTabs.length, activeTabIndex, completedBooking]);
  const supportsInCall = (!selectedService || selectedService.allow_in_call !== false) &&
    (!selectedProvider || (selectedProvider as any).allow_in_call !== false);

  const supportsOutCall = (!selectedService || selectedService.allow_out_call !== false) &&
    (!selectedProvider || (selectedProvider as any).allow_out_call !== false);

  const canChooseMode = supportsInCall && supportsOutCall;

  useEffect(() => {
    if (supportsInCall && supportsOutCall) {
      if (!serviceMode) setServiceMode("in_call");
    } else if (supportsOutCall && !supportsInCall) {
      setServiceMode("out_call");
    } else if (supportsInCall && !supportsOutCall) {
      setServiceMode("in_call");
    }
  }, [supportsInCall, supportsOutCall, selectedService, selectedProvider]);

  const getServiceActivePrice = (svc: ServiceItem | null, mode: "in_call" | "out_call"): number => {
    if (!svc) return 0;
    if (mode === "out_call" && svc.outcall_price != null && !isNaN(Number(svc.outcall_price))) {
      return Number(svc.outcall_price);
    }
    return Number(svc.price) || 0;
  };

  useEffect(() => {
    if (!suburbQuery || suburbQuery.trim().length < 2) {
      setSuburbResults([]);
      return;
    }

    const timer = setTimeout(async () => {
      setIsSearchingSuburbs(true);
      try {
        const res: any = await apiClient.get(`/api/public/travel/suburbs?q=${encodeURIComponent(suburbQuery.trim())}`, publicTenantOptions);
        const items = Array.isArray(res) ? res : res?.data || [];
        setSuburbResults(items);
      } catch (err) {
        console.warn("Error looking up suburbs:", err);
      } finally {
        setIsSearchingSuburbs(false);
      }
    }, 250);

    return () => clearTimeout(timer);
  }, [suburbQuery]);

  const handleSelectSuburb = async (suburbName: string, postcode?: string) => {
    setSelectedSuburb(suburbName);
    if (postcode) setSelectedPostcode(postcode);
    setSuburbResults([]);
    setSuburbQuery(`${suburbName}${postcode ? ` (${postcode})` : ""}`);

    const provId = selectedProvider ? Number(normId(selectedProvider.id)) : (availableProviders.length > 0 ? Number(normId(availableProviders[0].id)) : null);
    if (!provId) return;

    setEstimatingTravel(true);
    try {
      const res: any = await apiClient.post("/api/public/travel/estimate", {
        provider_id: provId,
        suburb: suburbName,
        postcode: postcode || null,
      }, publicTenantOptions);
      const data = res?.data || res;
      setTravelEstimate(data);
    } catch (err: any) {
      toast.error(err.message || "Failed to estimate travel fee");
    } finally {
      setEstimatingTravel(false);
    }
  };

  const handleFetchExactQuote = async (addressOverride?: string) => {
    const addr = (addressOverride || serviceAddress || "").trim();
    if (!addr || addr.length < 5) return;

    const provId = selectedProvider ? Number(normId(selectedProvider.id)) : (availableProviders.length > 0 ? Number(normId(availableProviders[0].id)) : null);
    if (!provId) return;

    setQuotingTravel(true);
    try {
      const res: any = await apiClient.post("/api/public/travel/quote", {
        provider_id: provId,
        service_address: addr,
      }, publicTenantOptions);
      const data = res?.data || res;
      setTravelQuote(data);
    } catch (err: any) {
      toast.error(err.message || "Failed to calculate exact travel quote");
    } finally {
      setQuotingTravel(false);
    }
  };

  const currentTab = wizardTabs[activeTabIndex] || wizardTabs[0];

  const handleSelectService = (svc: ServiceItem) => {
    setSelectedService(svc);
    setTravelEstimate(null);
    setTravelQuote(null);

    if (!isProviderLocked) {
      const validProviders = allProviders.filter(prov =>
        isServiceProvidedByProvider(svc, prov) && isProviderAtLocation(prov, selectedLocation)
      );

      if (selectedProvider && !validProviders.some(p => normId(p.id) === normId(selectedProvider.id))) {
        setSelectedProvider(validProviders.length > 0 ? validProviders[0] : null);
      }
    }
  };

  const handleSelectProvider = (prov: ProviderItem) => {
    setSelectedProvider(prov);

    if (!isServiceLocked) {
      const validServices = allServices.filter(svc => isServiceProvidedByProvider(svc, prov));

      if (selectedService && !validServices.some(s => normId(s.id) === normId(selectedService.id))) {
        setSelectedService(validServices.length > 0 ? validServices[0] : null);
      }
    }
  };


  const toggleAddon = (addonId: string) => {
    if (selectedAddonIds.includes(addonId)) {
      setSelectedAddonIds(selectedAddonIds.filter(id => id !== addonId));
    } else {
      setSelectedAddonIds([...selectedAddonIds, addonId]);
    }
  };

  const toggleProduct = (productId: string) => {
    if (selectedProductIds.includes(productId)) {
      setSelectedProductIds(selectedProductIds.filter(id => id !== productId));
    } else {
      setSelectedProductIds([...selectedProductIds, productId]);
    }
  };

  const settings = formData?.settings || {};
  const primaryIdentifier = settings.primary_identifier || "email";
  const showEmail = settings.show_email_field !== false;

  const selectedAddonsList = allAddons.filter((a) => selectedAddonIds.includes(String(a.id)));
  const selectedProductsList = allProducts.filter((p) => selectedProductIds.includes(String(p.id)));

  const addonsDuration = selectedAddonsList.reduce((sum, addon) => sum + Number(addon.duration || 0), 0);
  const totalDuration = (Number(selectedService?.duration) || 60) + addonsDuration;

  const selectedVerificationProvider = selectedSlot?.provider_id ??
    (selectedProvider ? Number(normId(selectedProvider.id)) : (allProviders[0] ? Number(normId(allProviders[0].id)) : null));

  const sendVerificationCode = async () => {
    if (!clientPhone || !selectedService || !selectedSlot || !selectedVerificationProvider) {
      toast.error("Select an appointment and enter your mobile number first.");
      return;
    }
    const context = { phone: clientPhone, provider_id: selectedVerificationProvider, service_id: Number(normId(selectedService.id)) };
    setVerifyingPhone(true);
    setChallenge(null);
    setVerifiedBooking(null);
    try {
      const response: any = await apiClient.post("/api/public/phone-verification/challenge", context, publicTenantOptions);
      setChallenge({ id: response.data.challenge_id, phone: context.phone, provider: context.provider_id, service: context.service_id });
      setVerificationCode("");
      if (response.data.delivery_status === "unknown") toast.message("We could not confirm delivery. If a code arrives, enter it below.");
      else toast.success("Verification code requested. Check your messages.");
    } catch (err: any) { toast.error(err.message || "Could not send a verification code."); }
    finally { setVerifyingPhone(false); }
  };

  const verifyPhone = async () => {
    if (!challenge || challenge.phone !== clientPhone || challenge.provider !== selectedVerificationProvider ||
        challenge.service !== Number(normId(selectedService?.id))) {
      toast.error("Please request a new code for this appointment.");
      return;
    }
    setVerifyingPhone(true);
    try {
      const response: any = await apiClient.post("/api/public/phone-verification/verify", {
        phone: challenge.phone, provider_id: challenge.provider, service_id: challenge.service,
        challenge_id: challenge.id, code: verificationCode,
      }, publicTenantOptions);
      setVerifiedBooking({ token: response.data.booking_token, clientId: response.data.client_id,
        phone: challenge.phone, provider: challenge.provider, service: challenge.service });
      setChallenge(null);
      setVerificationCode("");
      toast.success("Mobile number verified.");
    } catch (err: any) { toast.error(err.message || "Could not verify the code."); }
    finally { setVerifyingPhone(false); }
  };

  const handleCreateBookingSubmit = async () => {
    const isProviderRequired = wizardTabs.some((t) => t.id === "provider");
    if (!selectedService || (isProviderRequired && !selectedProvider) || !clientName) {
      toast.error(
        isProviderRequired
          ? "Please fill in your name, service, and provider."
          : "Please fill in your name and service."
      );
      return;
    }

    if ((primaryIdentifier === "email" || primaryIdentifier === "both") && !clientEmail) {
      toast.error("Email address is required.");
      return;
    }

    if ((primaryIdentifier === "phone" || primaryIdentifier === "both") && !clientPhone) {
      toast.error("Phone number is required.");
      return;
    }

    if (!verifiedBooking || verifiedBooking.phone !== clientPhone || verifiedBooking.provider !== selectedVerificationProvider ||
        verifiedBooking.service !== Number(normId(selectedService.id))) {
      toast.error("Please verify your mobile number for this appointment.");
      return;
    }

    if (serviceMode === "out_call") {
      if (!serviceAddress || serviceAddress.trim().length < 5) {
        toast.error("Please provide your street address for this out-call appointment.");
        return;
      }
      if (travelQuote && !travelQuote.within_radius) {
        toast.error(travelQuote.reason || "The destination address exceeds the provider's maximum travel radius.");
        return;
      }
    }

    if (!selectedSlot) {
      toast.error("Please select an available appointment time.");
      return;
    }

    setSubmitting(true);
    try {
      const addonsDur = selectedAddonsList.reduce((sum, addon) => sum + Number(addon.duration || 0), 0);
      const startIso = selectedSlot.start;
      const endIso =
        addonsDur > 0
          ? new Date(
              new Date(selectedSlot.start).getTime() +
                ((Number(selectedService.duration) || 60) + addonsDur) * 60000
            ).toISOString()
          : selectedSlot.end;

      const resolvedProviderId =
        selectedSlot.provider_id ??
        (selectedProvider ? Number(normId(selectedProvider.id)) : (allProviders[0] ? Number(normId(allProviders[0].id)) : null));
      const resolvedLocationId =
        selectedSlot.location_id ??
        (selectedLocation?.id ? Number(normId(selectedLocation.id)) : (allLocations[0]?.id ? Number(normId(allLocations[0].id)) : null));

      const payload = {
        client_id: verifiedBooking.clientId,
        client_name: clientName,
        client_email: clientEmail || null,
        client_phone: clientPhone || null,
        service_id: Number(normId(selectedService.id)),
        provider_id: resolvedProviderId,
        location_id: resolvedLocationId,
        start_time: startIso,
        end_time: endIso,
        notes: bookingNotes || null,
        addon_ids: selectedAddonIds.map((id) => Number(normId(id))),
        product_ids: selectedProductIds.map((id) => Number(normId(id))),
        service_mode: serviceMode,
        client_suburb: selectedSuburb || null,
        client_postcode: selectedPostcode || null,
        service_address: serviceMode === "out_call" ? serviceAddress.trim() : null,
        chargeable_travel_distance_km: serviceMode === "out_call" ? (travelQuote?.distance_km ?? travelEstimate?.distance_km ?? null) : null,
        chargeable_travel_fee: serviceMode === "out_call" ? (travelQuote ? Number(travelQuote.travel_fee) : (travelEstimate ? Number(travelEstimate.travel_fee) : null)) : null,
      };

      const bookingRes: any = await apiClient.post("/api/public/bookings", payload, {
        headers: {
          "X-Booking-Verification": verifiedBooking.token,
          ...(resolvedTenant ? { "X-Tenant": resolvedTenant } : {}),
        },
      });

      setCompletedBooking({
        id: bookingRes?.data?.id || bookingRes?.id,
        service: selectedService.name,
        provider: selectedSlot.provider_name || selectedProvider?.name || "Any Available Provider",
        location: selectedLocation?.name || "Main Branch",
        date: selectedDate,
        time: formatSlotTime(selectedSlot.start),
        clientName,
        clientEmail,
        serviceMode,
        serviceAddress: serviceMode === "out_call" ? serviceAddress.trim() : null,
        travelFee: serviceMode === "out_call" ? (travelQuote ? Number(travelQuote.travel_fee) : (travelEstimate ? Number(travelEstimate.travel_fee) : 0)) : 0,
      });

      const outcomeIndex = wizardTabs.findIndex(t => t.id === "outcome");
      if (outcomeIndex !== -1) {
        setActiveTabIndex(outcomeIndex);
      } else {
        setActiveTabIndex(wizardTabs.length);
      }
      toast.success("Booking submitted!");
    } catch (err: any) {
      toast.error(err.message || "Failed to submit booking.");
    } finally {
      setSubmitting(false);
    }
  };

  const isIframe =
    typeof window !== "undefined" &&
    (window.parent !== window ||
      searchParams.get("embed") === "true" ||
      searchParams.get("inline") === "true");
  const requestedLayout = searchParams.get("layout");

  if (loading) {
    return (
      <div
        className={`${
          isIframe ? "bg-transparent py-12" : "min-h-screen bg-slate-50 dark:bg-slate-950"
        } flex items-center justify-center p-4`}
      >
        <div className="text-center space-y-3">
          <div className="animate-spin rounded-full h-10 w-10 border-b-2 border-primary mx-auto"></div>
          <p className="text-sm text-muted-foreground font-medium">Loading form...</p>
        </div>
      </div>
    );
  }

  if (formLoadError || !formData) {
    return (
      <div className="min-h-screen bg-slate-950 text-slate-100 flex items-center justify-center p-4">
        <div className="max-w-md w-full rounded-xl border border-rose-500/40 bg-slate-900/90 p-6 text-center space-y-3">
          <AlertTriangle className="w-8 h-8 text-rose-400 mx-auto" />
          <h1 className="text-base font-bold text-white">Booking Form Unavailable</h1>
          <p className="text-xs text-slate-300 leading-relaxed">
            {formLoadError || "This booking form could not be found or is inactive."}
          </p>
        </div>
      </div>
    );
  }

  if (
    requestedLayout === "editorial_steps" ||
    formData?.settings?.layout_mode === "editorial_steps" ||
    formData?.settings?.layout === "editorial_steps"
  ) {
    return (
      <EditorialStepsBooking
        formData={formData}
        formSlug={formSlug}
        services={allServices}
        providers={allProviders}
        locations={allLocations}
        addons={allAddons}
        tenantName={tenantName}
        tenantTimezone={tenantTimezone}
        tenantLogoUrl={tenantLogoUrl}
        resolvedTenant={resolvedTenant}
        isIframe={isIframe}
        initialServiceId={searchParams.get("service_id")}
        initialProviderId={searchParams.get("provider_id")}
        initialLocationId={searchParams.get("location_id")}
        tenantModules={tenantModules}
      />
    );
  }

  const isModalWidget = formData?.widget_type === 'modal';
  const isInlineRender = !isModalWidget || isIframe;

  const renderBookingWizardContent = () => (
    <div className="space-y-6">

      {/* Dynamic Tab Stepper Header (Only active tabs are shown!) */}
      {activeTabIndex < wizardTabs.length && (
        <div className="flex items-center justify-between border-b pb-4 overflow-x-auto gap-2">
          {wizardTabs.map((tab, idx) => {
            const isActive = idx === activeTabIndex;
            const isCompleted = idx < activeTabIndex;

            return (
              <div key={tab.id} className="flex items-center gap-2 shrink-0">
                <div
                  className={`flex items-center gap-2 text-xs font-bold transition-all ${
                    isActive ? "text-primary" : isCompleted ? "text-foreground" : "text-muted-foreground opacity-60"
                  }`}
                >
                  <span
                    className={`w-6 h-6 rounded-full flex items-center justify-center text-[11px] transition-all ${
                      isActive
                        ? "bg-primary text-primary-foreground shadow-xs font-bold"
                        : isCompleted
                        ? "bg-emerald-500 text-white font-bold"
                        : "bg-muted text-muted-foreground"
                    }`}
                  >
                    {isCompleted ? <Check className="w-3.5 h-3.5" /> : idx + 1}
                  </span>
                  <span>{tab.label}</span>
                </div>
                {idx < wizardTabs.length - 1 && (
                  <div className="h-0.5 w-6 bg-muted shrink-0 hidden sm:block" />
                )}
              </div>
            );
          })}
        </div>
      )}

      {/* Tab: Location Selection */}
      {currentTab?.id === "location" && activeTabIndex < wizardTabs.length && (
        <div className="space-y-5">
          <div>
            <h3 className="text-sm font-bold text-foreground">Choose Branch / Location</h3>
            <p className="text-xs text-muted-foreground mt-0.5">Select your preferred branch for this appointment.</p>
          </div>

          <div className="grid gap-3 max-h-[300px] overflow-y-auto pr-1">
            {availableLocations.map((loc) => {
              const isSelected = selectedLocation && String(selectedLocation.id) === String(loc.id);
              return (
                <div
                  key={loc.id}
                  onClick={() => setSelectedLocation(loc)}
                  className={`p-4 rounded-xl border cursor-pointer transition-all flex items-center justify-between ${
                    isSelected
                      ? "border-primary bg-primary/5 ring-1 ring-primary/30"
                      : "hover:border-primary/50 bg-card"
                  }`}
                >
                  <div className="flex items-center gap-3">
                    <div className="w-9 h-9 rounded-lg bg-primary/10 text-primary flex items-center justify-center font-bold text-sm shrink-0">
                      <Building className="w-5 h-5" />
                    </div>
                    <div>
                      <div className="font-bold text-foreground text-sm">{loc.name}</div>
                      {loc.address && <div className="text-xs text-muted-foreground">{loc.address}</div>}
                    </div>
                  </div>
                  <div className={`w-5 h-5 rounded-full border flex items-center justify-center ${isSelected ? "bg-primary text-white border-primary" : ""}`}>
                    {isSelected && <CheckCircle2 className="w-4 h-4" />}
                  </div>
                </div>
              );
            })}
          </div>

          <div className="pt-3">
            <Button
              className="w-full h-11 text-sm font-bold gap-2"
              disabled={!selectedLocation}
              onClick={() => setActiveTabIndex(activeTabIndex + 1)}
            >
              Continue to {wizardTabs[activeTabIndex + 1]?.label || "Next"} <ArrowRight className="w-4 h-4" />
            </Button>
          </div>
        </div>
      )}

      {/* Tab: Service Selection */}
      {currentTab?.id === "service" && activeTabIndex < wizardTabs.length && (
        <div className="space-y-5">
          <div className="flex items-center justify-between">
            <div>
              <h3 className="text-sm font-bold text-foreground">Select Service</h3>
              <p className="text-xs text-muted-foreground mt-0.5">
                {isProviderLocked ? `Services offered by ${selectedProvider?.name}` : "Choose the service you wish to book"}
              </p>
            </div>
            <Badge variant="outline" className="text-xs font-semibold">{availableServices.length} Options</Badge>
          </div>

          {/* Delivery Mode: In-Call vs Out-Call Selector */}
          {canChooseMode && (
            <div className="flex p-1 bg-muted/80 rounded-xl gap-1">
              <button
                type="button"
                onClick={() => setServiceMode("in_call")}
                className={`flex-1 py-2 px-3 rounded-lg text-xs font-bold transition-all flex items-center justify-center gap-2 ${
                  serviceMode === "in_call"
                    ? "bg-background text-foreground shadow-xs"
                    : "text-muted-foreground hover:text-foreground"
                }`}
              >
                <Building className="w-4 h-4 text-primary" /> In-Call (At Clinic)
              </button>
              <button
                type="button"
                onClick={() => setServiceMode("out_call")}
                className={`flex-1 py-2 px-3 rounded-lg text-xs font-bold transition-all flex items-center justify-center gap-2 ${
                  serviceMode === "out_call"
                    ? "bg-background text-foreground shadow-xs"
                    : "text-muted-foreground hover:text-foreground"
                }`}
              >
                <Car className="w-4 h-4 text-primary" /> Out-Call (We Travel to You)
              </button>
            </div>
          )}
          {!canChooseMode && supportsOutCall && !supportsInCall && (
            <div className="flex items-center gap-2 px-3 py-2 rounded-lg bg-primary/5 border border-primary/20 text-xs text-foreground font-medium">
              <Car className="w-4 h-4 text-primary" />
              <span>Delivery Mode: <strong>Out-Call Only</strong> (Mobile provider travels to your address)</span>
            </div>
          )}
          {!canChooseMode && supportsInCall && !supportsOutCall && (
            <div className="flex items-center gap-2 px-3 py-2 rounded-lg bg-muted text-xs text-muted-foreground font-medium">
              <Building className="w-4 h-4 text-primary" />
              <span>Delivery Mode: <strong>In-Call Only</strong> (At provider location)</span>
            </div>
          )}

          {/* Suburb / Postcode Travel Estimator for Out-Call */}
          {serviceMode === "out_call" && (
            <div className="space-y-2 p-3.5 rounded-xl border bg-muted/30">
              <Label className="text-xs font-bold flex items-center gap-1.5 text-foreground">
                <Navigation className="w-3.5 h-3.5 text-primary" /> Suburb / Travel Fee Estimator
              </Label>
              <p className="text-[11px] text-muted-foreground">
                Enter your suburb or postcode to estimate out-call travel fees before checkout.
              </p>
              <div className="relative">
                <Input
                  placeholder="Type suburb name (e.g. Bondi, Parramatta) or postcode..."
                  value={suburbQuery}
                  onChange={(e) => {
                    setSuburbQuery(e.target.value);
                    if (selectedSuburb && e.target.value !== selectedSuburb) {
                      setSelectedSuburb("");
                      setTravelEstimate(null);
                    }
                  }}
                  className="h-9 text-xs pr-8 bg-background"
                />
                {isSearchingSuburbs && (
                  <div className="absolute right-2.5 top-2.5 text-muted-foreground">
                    <Loader2 className="w-4 h-4 animate-spin" />
                  </div>
                )}
              </div>

              {suburbResults.length > 0 && (
                <div className="border rounded-lg bg-popover shadow-md overflow-hidden max-h-40 overflow-y-auto divide-y z-20">
                  {suburbResults.map((sub, idx) => (
                    <div
                      key={`${sub.suburb}-${sub.postcode}-${idx}`}
                      onClick={() => handleSelectSuburb(sub.suburb, sub.postcode)}
                      className="p-2 text-xs hover:bg-muted cursor-pointer flex justify-between items-center"
                    >
                      <span className="font-semibold text-foreground">{sub.suburb}, {sub.state}</span>
                      <Badge variant="outline" className="text-[10px]">{sub.postcode}</Badge>
                    </div>
                  ))}
                </div>
              )}

              {estimatingTravel && (
                <div className="text-xs text-muted-foreground flex items-center gap-2 py-1">
                  <Loader2 className="w-3.5 h-3.5 animate-spin text-primary" /> Calculating travel estimate...
                </div>
              )}

              {travelEstimate && (
                <div className="mt-2 text-xs p-3 rounded-xl border bg-card shadow-sm space-y-2">
                  <div className="flex justify-between items-center font-bold text-foreground">
                    <div className="flex items-center gap-2">
                      <span>Travel Estimate</span>
                      {travelEstimate.fee_mode === 'uber_pass_through' && (
                        <div className="bg-black text-white text-[10px] font-bold px-1.5 py-0.5 rounded flex items-center gap-1">
                          Uber
                        </div>
                      )}
                    </div>
                    <span className="text-primary font-mono text-sm">${Number(travelEstimate.travel_fee).toFixed(2)}</span>
                  </div>
                  
                  <div className="flex items-center gap-4 text-muted-foreground text-[11px]">
                    <div className="flex items-center gap-1">
                      <svg className="w-3.5 h-3.5" fill="none" viewBox="0 0 24 24" stroke="currentColor">
                        <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M13 7h8m0 0v8m0-8l-8 8-4-4-6 6" />
                      </svg>
                      {travelEstimate.distance_km} km
                    </div>
                    {travelEstimate.duration_minutes && (
                      <div className="flex items-center gap-1">
                        <svg className="w-3.5 h-3.5" fill="none" viewBox="0 0 24 24" stroke="currentColor">
                          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 8v4l3 3m6-3a9 9 0 11-18 0 9 9 0 0118 0z" />
                        </svg>
                        {Math.round(travelEstimate.duration_minutes)} min transit
                      </div>
                    )}
                  </div>

                  {travelEstimate.fee_mode !== 'uber_pass_through' && travelEstimate.fee_mode !== 'fixed' && (
                    <div className="text-[11px] text-muted-foreground flex justify-between pt-1 border-t border-border/50">
                      <span>Base: ${Number(travelEstimate.base_surcharge).toFixed(2)}</span>
                      <span>Distance: ${Number(travelEstimate.distance_fee).toFixed(2)}</span>
                    </div>
                  )}
                  
                  {!travelEstimate.within_radius && (
                    <div className="p-2 rounded bg-destructive/10 text-destructive text-[11px] font-semibold flex items-center gap-1.5">
                      <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
                      {travelEstimate.reason || "Destination exceeds provider's maximum radius."}
                    </div>
                  )}
                  {travelEstimate.disclaimer && (
                    <div className="text-[10px] text-muted-foreground/80 italic pt-1 border-t border-border/50">
                      {travelEstimate.disclaimer}
                    </div>
                  )}
                </div>
              )}
            </div>
          )}

          <div className="grid gap-3 max-h-[300px] overflow-y-auto pr-1">
            {availableServices.map((svc) => {
              const isSelected = selectedService && String(selectedService.id) === String(svc.id);
              const activePrice = getServiceActivePrice(svc, serviceMode);
              return (
                <div
                  key={svc.id}
                  onClick={() => handleSelectService(svc)}
                  className={`p-3.5 rounded-xl border cursor-pointer transition-all flex items-center justify-between ${
                    isSelected
                      ? "border-primary bg-primary/5 ring-1 ring-primary/30"
                      : "hover:border-primary/50 bg-card"
                  }`}
                >
                  <div>
                    <div className="font-bold text-foreground text-sm">{svc.name}</div>
                    <div className="text-xs text-muted-foreground mt-0.5 flex items-center gap-3">
                      <span className="flex items-center gap-1"><Clock className="w-3.5 h-3.5" /> {svc.duration} mins</span>
                      <span className="font-semibold text-emerald-600">
                        ${activePrice.toFixed(2)}
                        {serviceMode === "out_call" && svc.outcall_price != null && (
                          <span className="text-[10px] text-muted-foreground ml-1 font-normal">(out-call)</span>
                        )}
                      </span>
                    </div>
                  </div>
                  <div className={`w-5 h-5 rounded-full border flex items-center justify-center ${isSelected ? "bg-primary text-white border-primary" : ""}`}>
                    {isSelected && <CheckCircle2 className="w-4 h-4" />}
                  </div>
                </div>
              );
            })}
          </div>

          <div className="flex gap-3 pt-3">
            {activeTabIndex > 0 && (
              <Button variant="outline" className="flex-1 h-11 font-semibold" onClick={() => setActiveTabIndex(activeTabIndex - 1)}>
                <ArrowLeft className="w-4 h-4 mr-1" /> Back
              </Button>
            )}
            <Button
              className="flex-1 h-11 text-sm font-bold gap-2"
              disabled={!selectedService}
              onClick={() => setActiveTabIndex(activeTabIndex + 1)}
            >
              Continue to {wizardTabs[activeTabIndex + 1]?.label || "Next"} <ArrowRight className="w-4 h-4" />
            </Button>
          </div>
        </div>
      )}

      {/* Tab: Provider Selection */}
      {currentTab?.id === "provider" && activeTabIndex < wizardTabs.length && (
        <div className="space-y-5">
          <div>
            <h3 className="text-sm font-bold text-foreground">Choose Provider</h3>
            <p className="text-xs text-muted-foreground mt-0.5">
              Select the team member for your appointment ({availableProviders.length} available).
            </p>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 max-h-[300px] overflow-y-auto pr-1">
            {availableProviders.map((p) => {
              const isSelected = selectedProvider && String(selectedProvider.id) === String(p.id);
              return (
                <div
                  key={p.id}
                  onClick={() => handleSelectProvider(p)}
                  className={`p-3.5 rounded-xl border cursor-pointer transition-all flex items-center justify-between ${
                    isSelected
                      ? "border-primary bg-primary/5 ring-1 ring-primary/30"
                      : "hover:border-primary/50 bg-card"
                  }`}
                >
                  <div className="flex items-center gap-3">
                    <Avatar className="w-9 h-9 rounded-full bg-primary/10 text-primary">
                      <AvatarFallback className="text-xs font-bold bg-primary/10 text-primary">
                        {p.name.charAt(0)}
                      </AvatarFallback>
                    </Avatar>
                    <div className="font-semibold text-sm">{p.name}</div>
                  </div>
                  <div className={`w-5 h-5 rounded-full border flex items-center justify-center ${isSelected ? "bg-primary text-white border-primary" : ""}`}>
                    {isSelected && <CheckCircle2 className="w-4 h-4" />}
                  </div>
                </div>
              );
            })}
          </div>

          <div className="flex gap-3 pt-3">
            {activeTabIndex > 0 && (
              <Button variant="outline" className="flex-1 h-11 font-semibold" onClick={() => setActiveTabIndex(activeTabIndex - 1)}>
                <ArrowLeft className="w-4 h-4 mr-1" /> Back
              </Button>
            )}
            <Button
              className="flex-1 h-11 text-sm font-bold gap-2"
              disabled={!selectedProvider}
              onClick={() => setActiveTabIndex(activeTabIndex + 1)}
            >
              Continue to {wizardTabs[activeTabIndex + 1]?.label || "Next"} <ArrowRight className="w-4 h-4" />
            </Button>
          </div>
        </div>
      )}

      {/* Tab: Service Add-ons (ONLY rendered if items exist!) */}
      {currentTab?.id === "addons" && activeTabIndex < wizardTabs.length && (
        <div className="space-y-5">
          <div>
            <h3 className="text-sm font-bold text-foreground">Enhance Your Session (Optional Add-ons)</h3>
            <p className="text-xs text-muted-foreground mt-0.5">Select optional extras to add to your service.</p>
          </div>

          <div className="grid gap-3 max-h-[300px] overflow-y-auto pr-1">
            {availableAddons.map((addon) => {
              const isSelected = selectedAddonIds.includes(String(addon.id));
              return (
                <div
                  key={addon.id}
                  onClick={() => toggleAddon(String(addon.id))}
                  className={`p-3.5 rounded-xl border cursor-pointer transition-all flex items-center justify-between ${
                    isSelected
                      ? "border-primary bg-primary/5 ring-1 ring-primary/30"
                      : "hover:border-primary/50 bg-card"
                  }`}
                >
                  <div className="flex items-center gap-3">
                    <div className="w-8 h-8 rounded-lg bg-primary/10 text-primary flex items-center justify-center font-bold text-xs shrink-0">
                      <PlusCircle className="w-4 h-4" />
                    </div>
                    <div>
                      <div className="font-bold text-foreground text-sm">{addon.name}</div>
                      {addon.description && <div className="text-xs text-muted-foreground">{addon.description}</div>}
                      {addon.price && <div className="text-xs font-semibold text-emerald-600 mt-0.5">+${Number(addon.price).toFixed(2)}</div>}
                    </div>
                  </div>
                  <div className={`w-5 h-5 rounded-full border flex items-center justify-center ${isSelected ? "bg-primary text-white border-primary" : ""}`}>
                    {isSelected && <CheckCircle2 className="w-4 h-4" />}
                  </div>
                </div>
              );
            })}
          </div>

          <div className="flex gap-3 pt-3">
            {activeTabIndex > 0 && (
              <Button variant="outline" className="flex-1 h-11 font-semibold" onClick={() => setActiveTabIndex(activeTabIndex - 1)}>
                <ArrowLeft className="w-4 h-4 mr-1" /> Back
              </Button>
            )}
            <Button className="flex-1 h-11 font-bold gap-2" onClick={() => setActiveTabIndex(activeTabIndex + 1)}>
              Continue to {wizardTabs[activeTabIndex + 1]?.label || "Next"} <ArrowRight className="w-4 h-4" />
            </Button>
          </div>
        </div>
      )}

      {/* Tab: Products & Packages (ONLY rendered if items exist!) */}
      {currentTab?.id === "products" && activeTabIndex < wizardTabs.length && (
        <div className="space-y-5">
          <div>
            <h3 className="text-sm font-bold text-foreground">Featured Products & Bundles</h3>
            <p className="text-xs text-muted-foreground mt-0.5">Add products to your booking invoice.</p>
          </div>

          <div className="grid gap-3 max-h-[300px] overflow-y-auto pr-1">
            {allProducts.map((prod) => {
              const isSelected = selectedProductIds.includes(String(prod.id));
              return (
                <div
                  key={prod.id}
                  onClick={() => toggleProduct(String(prod.id))}
                  className={`p-3.5 rounded-xl border cursor-pointer transition-all flex items-center justify-between ${
                    isSelected
                      ? "border-primary bg-primary/5 ring-1 ring-primary/30"
                      : "hover:border-primary/50 bg-card"
                  }`}
                >
                  <div className="flex items-center gap-3">
                    <div className="w-8 h-8 rounded-lg bg-primary/10 text-primary flex items-center justify-center font-bold text-xs shrink-0">
                      <ShoppingBag className="w-4 h-4" />
                    </div>
                    <div>
                      <div className="font-bold text-foreground text-sm">{prod.name}</div>
                      {prod.description && <div className="text-xs text-muted-foreground">{prod.description}</div>}
                      {prod.price && <div className="text-xs font-semibold text-emerald-600 mt-0.5">${Number(prod.price).toFixed(2)}</div>}
                    </div>
                  </div>
                  <div className={`w-5 h-5 rounded-full border flex items-center justify-center ${isSelected ? "bg-primary text-white border-primary" : ""}`}>
                    {isSelected && <CheckCircle2 className="w-4 h-4" />}
                  </div>
                </div>
              );
            })}
          </div>

          <div className="flex gap-3 pt-3">
            {activeTabIndex > 0 && (
              <Button variant="outline" className="flex-1 h-11 font-semibold" onClick={() => setActiveTabIndex(activeTabIndex - 1)}>
                <ArrowLeft className="w-4 h-4 mr-1" /> Back
              </Button>
            )}
            <Button className="flex-1 h-11 font-bold gap-2" onClick={() => setActiveTabIndex(activeTabIndex + 1)}>
              Continue to {wizardTabs[activeTabIndex + 1]?.label || "Next"} <ArrowRight className="w-4 h-4" />
            </Button>
          </div>
        </div>
      )}

      {/* Tab: Date & Time Slots */}
      {currentTab?.id === "datetime" && activeTabIndex < wizardTabs.length && (
        <div className="space-y-5">
          <div>
            <Label className="text-sm font-bold mb-2 block">Appointment Date</Label>
            <Input
              type="date"
              min={getLocalDateString()}
              value={selectedDate}
              onChange={(e) => setSelectedDate(e.target.value)}
              className="h-10"
            />
          </div>

          <div>
            <Label className="text-sm font-bold mb-2 block">Available Start Time</Label>
            {loadingSlots ? (
              <div className="flex items-center gap-2 text-xs text-muted-foreground py-4">
                <Loader2 className="w-4 h-4 animate-spin" /> Loading available times...
              </div>
            ) : slotsError ? (
              <div className="p-3 rounded-lg border border-destructive/30 bg-destructive/5 text-xs text-destructive flex items-center gap-2">
                <AlertTriangle className="w-4 h-4 shrink-0" /> {slotsError}
              </div>
            ) : availableSlots.length === 0 ? (
              <div className="p-3 rounded-lg border bg-muted/30 text-xs text-muted-foreground">
                No available times on this date. Please select another date.
              </div>
            ) : (
              <div className="grid grid-cols-3 gap-2">
                {availableSlots.map((slot) => {
                  const isSelected =
                    selectedSlot?.start === slot.start &&
                    selectedSlot?.provider_id === slot.provider_id;
                  return (
                    <Button
                      key={`${slot.start}-${slot.provider_id ?? "any"}`}
                      type="button"
                      variant={isSelected ? "default" : "outline"}
                      className="h-10 text-sm font-semibold"
                      onClick={() => setSelectedSlot(slot)}
                    >
                      {formatSlotTime(slot.start)}
                    </Button>
                  );
                })}
              </div>
            )}
          </div>

          <div className="p-4 rounded-xl bg-muted/40 border text-xs space-y-1.5">
            <div className="font-bold flex items-center gap-2 text-foreground">
              <CalendarCheck className="w-4 h-4 text-primary" /> Reservation Details
            </div>
            <div className="text-muted-foreground">{selectedService?.name} with {selectedSlot?.provider_name || selectedProvider?.name || "Any Available Provider"}</div>
            <div className="text-foreground font-semibold pt-1">
              {selectedSlot ? `${selectedDate} at ${selectedTime} (${totalDuration} mins)` : `${selectedDate} — select an available time`}
            </div>
          </div>

          <div className="flex gap-3 pt-2">
            {activeTabIndex > 0 && (
              <Button variant="outline" className="flex-1 h-11 font-semibold" onClick={() => setActiveTabIndex(activeTabIndex - 1)}>
                <ArrowLeft className="w-4 h-4 mr-1" /> Back
              </Button>
            )}
            <Button
              className="flex-1 h-11 font-bold"
              disabled={!selectedSlot || loadingSlots}
              onClick={() => setActiveTabIndex(activeTabIndex + 1)}
            >
              Continue to {wizardTabs[activeTabIndex + 1]?.label || "Next"} <ArrowRight className="w-4 h-4 ml-1" />
            </Button>
          </div>
        </div>
      )}

      {/* Tab: Intake Notes & Questions */}
      {currentTab?.id === "intake" && activeTabIndex < wizardTabs.length && (
        <div className="space-y-4">
          <div>
            <h3 className="text-sm font-bold text-foreground">Intake Notes & Special Requests</h3>
            <p className="text-xs text-muted-foreground mt-0.5">Provide any details or requests for your service provider.</p>
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="intake_notes" className="text-xs font-semibold">Special Requests / Notes</Label>
            <Textarea
              id="intake_notes"
              placeholder="Notes or requirements for your provider..."
              value={bookingNotes}
              onChange={(e) => setBookingNotes(e.target.value)}
              rows={4}
            />
          </div>

          <div className="flex gap-3 pt-3">
            {activeTabIndex > 0 && (
              <Button variant="outline" className="flex-1 h-11 font-semibold" onClick={() => setActiveTabIndex(activeTabIndex - 1)}>
                <ArrowLeft className="w-4 h-4 mr-1" /> Back
              </Button>
            )}
            <Button className="flex-1 h-11 font-bold gap-2" onClick={() => setActiveTabIndex(activeTabIndex + 1)}>
              Continue to {wizardTabs[activeTabIndex + 1]?.label || "Next"} <ArrowRight className="w-4 h-4" />
            </Button>
          </div>
        </div>
      )}

      {/* Tab: Client Details */}
      {currentTab?.id === "client" && activeTabIndex < wizardTabs.length && (
        <div className="space-y-4">
          <div className="space-y-1.5">
            <Label htmlFor="pub_name" className="text-xs font-semibold">Full Name *</Label>
            <Input id="pub_name" placeholder="John Doe" value={clientName} onChange={(e) => setClientName(e.target.value)} className="h-10" />
          </div>

          {showEmail && (
            <div className="space-y-1.5">
              <Label htmlFor="pub_email" className="text-xs font-semibold">
                Email Address {(primaryIdentifier === "email" || primaryIdentifier === "both") ? "*" : ""}
              </Label>
              <Input id="pub_email" type="email" placeholder="john@example.com" value={clientEmail} onChange={(e) => setClientEmail(e.target.value)} className="h-10" />
            </div>
          )}

          {true && (
            <div className="space-y-1.5">
              <Label htmlFor="pub_phone" className="text-xs font-semibold">
                Mobile Number *
              </Label>
              <Input id="pub_phone" placeholder="04xx xxx xxx" value={clientPhone} onChange={(e) => setClientPhone(e.target.value)} className="h-10" />
            </div>
          )}

          <div className="space-y-2">
            <Button type="button" variant="outline" disabled={verifyingPhone} onClick={sendVerificationCode}>Send verification code</Button>
            {challenge && <div className="flex gap-2">
              <Input aria-label="Verification code" inputMode="numeric" autoComplete="one-time-code" maxLength={6}
                value={verificationCode} onChange={(event) => setVerificationCode(event.target.value)} />
              <Button type="button" disabled={verifyingPhone || verificationCode.length !== 6} onClick={verifyPhone}>Verify</Button>
            </div>}
            {verifiedBooking && verifiedBooking.phone === clientPhone && verifiedBooking.provider === selectedVerificationProvider &&
              verifiedBooking.service === Number(normId(selectedService?.id)) && <p>Mobile number verified.</p>}
          </div>

          {serviceMode === "out_call" && (
            <div className="space-y-1.5 p-3 rounded-xl bg-primary/5 border border-primary/20">
              <Label htmlFor="pub_service_address" className="text-xs font-bold flex items-center gap-1.5 text-primary">
                <MapPin className="w-3.5 h-3.5" /> Out-Call Appointment Street Address *
              </Label>
              <Input
                id="pub_service_address"
                placeholder="e.g. 123 Main Street, Suite 4, Bondi NSW 2026"
                value={serviceAddress}
                onChange={(e) => setServiceAddress(e.target.value)}
                onBlur={() => handleFetchExactQuote()}
                className="h-10 bg-background"
              />
              <p className="text-[11px] text-muted-foreground">
                Please enter the exact street address where your provider will arrive.
              </p>
            </div>
          )}

          {!wizardTabs.some(t => t.id === "intake") && (
            <div className="space-y-1.5">
              <Label htmlFor="pub_notes" className="text-xs font-semibold">Special Requests / Notes</Label>
              <Textarea id="pub_notes" placeholder="Notes for your provider..." value={bookingNotes} onChange={(e) => setBookingNotes(e.target.value)} rows={3} />
            </div>
          )}

          <div className="flex gap-3 pt-4">
            {activeTabIndex > 0 && (
              <Button variant="outline" className="flex-1 h-11 font-semibold" onClick={() => setActiveTabIndex(activeTabIndex - 1)}>
                <ArrowLeft className="w-4 h-4 mr-1" /> Back
              </Button>
            )}
            {wizardTabs.some(t => t.id === "checkout") && wizardTabs.findIndex(t => t.id === "checkout") > activeTabIndex ? (
              <Button
                className="flex-1 h-11 font-bold gap-2"
                onClick={() => setActiveTabIndex(activeTabIndex + 1)}
              >
                Continue to {wizardTabs[activeTabIndex + 1]?.label || "Checkout"} <ArrowRight className="w-4 h-4" />
              </Button>
            ) : (
              <Button className="flex-1 h-11 font-bold bg-primary text-primary-foreground" disabled={submitting} onClick={handleCreateBookingSubmit}>
                {submitting ? "Booking..." : "Confirm & Book Now"}
              </Button>
            )}
          </div>
        </div>
      )}

      {/* Tab: Checkout & Summary */}
      {currentTab?.id === "checkout" && activeTabIndex < wizardTabs.length && (
        <div className="space-y-5">
          <div>
            <h3 className="text-sm font-bold text-foreground">Review & Confirm Your Booking</h3>
            <p className="text-xs text-muted-foreground mt-0.5">Please review your appointment summary before submitting.</p>
          </div>

          <div className="p-4 rounded-xl border bg-card space-y-3 text-xs">
            <div className="flex justify-between items-center border-b pb-2">
              <span className="font-bold text-foreground text-sm">{selectedService?.name || "Selected Service"}</span>
              <span className="font-bold text-emerald-600 text-sm">
                ${(
                  getServiceActivePrice(selectedService, serviceMode) +
                  selectedAddonsList.reduce((acc, a) => acc + (Number(a.price) || 0), 0) +
                  selectedProductsList.reduce((acc, p) => acc + (Number(p.price) || 0), 0) +
                  (serviceMode === "out_call" ? (travelQuote ? Number(travelQuote.travel_fee) : (travelEstimate ? Number(travelEstimate.travel_fee) : 0)) : 0)
                ).toFixed(2)}
              </span>
            </div>

            <div className="grid grid-cols-2 gap-2 text-muted-foreground">
              <div><span className="font-semibold text-foreground">Provider:</span> {selectedProvider?.name || "Any"}</div>
              <div><span className="font-semibold text-foreground">Location:</span> {selectedLocation?.name || "Main Branch"}</div>
              <div><span className="font-semibold text-foreground">Date:</span> {selectedDate}</div>
              <div><span className="font-semibold text-foreground">Time:</span> {selectedTime} ({totalDuration} mins)</div>
            </div>

            {serviceMode === "out_call" && (
              <div className="p-3 rounded-lg border bg-muted/20 space-y-2">
                <div className="flex justify-between items-center">
                  <span className="font-semibold text-foreground flex items-center gap-1.5">
                    <Car className="w-4 h-4 text-primary" /> Delivery Mode
                  </span>
                  <Badge className="bg-primary/10 text-primary border-primary/20">Out-Call (Mobile)</Badge>
                </div>
                <div className="space-y-1">
                  <div className="flex items-center justify-between">
                    <Label htmlFor="checkout_service_address" className="text-[11px] font-semibold text-muted-foreground">
                      Service Address:
                    </Label>
                    <button
                      type="button"
                      onClick={() => handleFetchExactQuote()}
                      className="text-[10px] text-primary hover:underline font-medium"
                    >
                      {quotingTravel ? "Calculating..." : "Recalculate Travel"}
                    </button>
                  </div>
                  <Input
                    id="checkout_service_address"
                    value={serviceAddress}
                    onChange={(e) => setServiceAddress(e.target.value)}
                    onBlur={() => handleFetchExactQuote()}
                    placeholder="Enter street address for out-call..."
                    className="h-8 text-xs bg-background"
                  />
                </div>

                {travelQuote && (
                  <div className="space-y-1 text-[11px] pt-1 border-t">
                    <div className="flex justify-between text-muted-foreground">
                      <span>Travel Distance:</span>
                      <span className="font-medium text-foreground">{travelQuote.distance_km} km</span>
                    </div>
                    <div className="flex justify-between text-muted-foreground">
                      <span>Travel Fee:</span>
                      <span className="font-semibold text-primary">${Number(travelQuote.travel_fee).toFixed(2)}</span>
                    </div>
                    {!travelQuote.within_radius && (
                      <div className="p-1.5 rounded bg-destructive/10 text-destructive text-[10px] font-semibold flex items-center gap-1 mt-1">
                        <AlertTriangle className="w-3 h-3 shrink-0" />
                        {travelQuote.reason || "Address exceeds provider's maximum radius"}
                      </div>
                    )}
                    {travelQuote.disclaimer && (
                      <p className="text-[10px] text-muted-foreground/80 italic mt-0.5">{travelQuote.disclaimer}</p>
                    )}
                  </div>
                )}
                {!travelQuote && travelEstimate && (
                  <div className="space-y-1 text-[11px] pt-1 border-t">
                    <div className="flex justify-between text-muted-foreground">
                      <span>Estimated Travel ({travelEstimate.distance_km} km):</span>
                      <span className="font-semibold text-primary">${Number(travelEstimate.travel_fee).toFixed(2)}</span>
                    </div>
                    {travelEstimate.disclaimer && (
                      <p className="text-[10px] text-muted-foreground/80 italic mt-0.5">{travelEstimate.disclaimer}</p>
                    )}
                  </div>
                )}
              </div>
            )}

            {selectedAddonsList.length > 0 && (
              <div className="border-t pt-2">
                <span className="font-semibold text-foreground block mb-1">Add-ons:</span>
                {selectedAddonsList.map(a => (
                  <div key={a.id} className="flex justify-between text-muted-foreground">
                    <span>+ {a.name}</span>
                    {a.price && <span>+${Number(a.price).toFixed(2)}</span>}
                  </div>
                ))}
              </div>
            )}

            {selectedProductsList.length > 0 && (
              <div className="border-t pt-2">
                <span className="font-semibold text-foreground block mb-1">Products:</span>
                {selectedProductsList.map(p => (
                  <div key={p.id} className="flex justify-between text-muted-foreground">
                    <span>+ {p.name}</span>
                    {p.price && <span>+${Number(p.price).toFixed(2)}</span>}
                  </div>
                ))}
              </div>
            )}

            <div className="border-t pt-2">
              <span className="font-semibold text-foreground block mb-1">Client Details:</span>
              <div className="text-muted-foreground space-y-0.5">
                <div>Name: {clientName}</div>
                {clientEmail && <div>Email: {clientEmail}</div>}
                {clientPhone && <div>Phone: {clientPhone}</div>}
                {bookingNotes && <div>Notes: {bookingNotes}</div>}
              </div>
            </div>
          </div>

          <div className="flex gap-3 pt-3">
            {activeTabIndex > 0 && (
              <Button variant="outline" className="flex-1 h-11 font-semibold" onClick={() => setActiveTabIndex(activeTabIndex - 1)}>
                <ArrowLeft className="w-4 h-4 mr-1" /> Back
              </Button>
            )}
            <Button className="flex-1 h-11 font-bold bg-primary text-primary-foreground" disabled={submitting} onClick={handleCreateBookingSubmit}>
              {submitting ? "Booking..." : "Confirm & Book Now"}
            </Button>
          </div>
        </div>
      )}

      {/* Confirmation / Outcome Screen */}
      {(currentTab?.id === "outcome" || activeTabIndex >= wizardTabs.length) && completedBooking && (
        <div className="text-center space-y-5 py-4">
          <div className="w-16 h-16 rounded-full bg-emerald-100 dark:bg-emerald-900/30 text-emerald-600 flex items-center justify-center mx-auto">
            <CheckCircle2 className="w-10 h-10" />
          </div>
          <div>
            <h2 className="text-2xl font-bold text-foreground">Booking Confirmed!</h2>
            <p className="text-xs text-muted-foreground mt-1">Thank you {completedBooking.clientName}. Your appointment has been registered.</p>
          </div>

          <div className="p-4 rounded-xl border bg-card text-left text-xs space-y-2 max-w-sm mx-auto shadow-xs">
            <div className="flex justify-between text-muted-foreground border-b pb-2">
              <span>Booking Ref</span>
              <span className="font-mono font-bold text-foreground">#{completedBooking.id}</span>
            </div>
            <div>
              <span className="text-muted-foreground block">Service</span>
              <span className="font-semibold text-foreground">{completedBooking.service}</span>
            </div>
            <div>
              <span className="text-muted-foreground block">Provider</span>
              <span className="font-semibold text-foreground">{completedBooking.provider}</span>
            </div>
            <div>
              <span className="text-muted-foreground block">Date & Time</span>
              <span className="font-semibold text-primary">{completedBooking.date} at {completedBooking.time}</span>
            </div>
            {completedBooking.serviceMode === "out_call" && (
              <div className="pt-1 border-t">
                <span className="text-muted-foreground block">Delivery Mode</span>
                <span className="font-semibold text-foreground">Out-Call to {completedBooking.serviceAddress || "Client Address"}</span>
                {completedBooking.travelFee > 0 && (
                  <div className="text-[11px] text-muted-foreground mt-0.5">
                    Includes travel fee: ${Number(completedBooking.travelFee).toFixed(2)}
                  </div>
                )}
              </div>
            )}
          </div>

          <Button
            className="w-full max-w-sm h-11 font-semibold"
            onClick={() => {
              setActiveTabIndex(0);
              setCompletedBooking(null);
              setModalOpen(false);
              if (typeof window !== "undefined" && window.parent && window.parent !== window) {
                window.parent.postMessage({ event: "closeWidget" }, "*");
              }
            }}
          >
            Book Another Session
          </Button>
        </div>
      )}
    </div>
  );

  return (
    <div className="min-h-screen bg-slate-50 dark:bg-slate-950 font-sans text-foreground">
      {/* Top Banner Header */}
      <header className="bg-card border-b py-4 px-6 shadow-xs sticky top-0 z-30">
        <div className="max-w-4xl mx-auto flex items-center justify-between">
          <div className="flex items-center gap-3">
            <div className="w-9 h-9 rounded-xl bg-primary text-primary-foreground flex items-center justify-center font-bold text-lg shadow-xs">
              <Sparkles className="w-5 h-5" />
            </div>
            <div>
              <h1 className="font-bold text-lg leading-tight">{formData?.name || "Book an Appointment"}</h1>
              <p className="text-xs text-muted-foreground">Pre-configured Booking Intake Engine</p>
            </div>
          </div>
          {isModalWidget && (
            <Button onClick={() => setModalOpen(true)} className="gap-2 font-bold shadow-xs">
              <CalendarCheck className="w-4 h-4" /> Book Appointment
            </Button>
          )}
        </div>
      </header>

      {/* Main Content Area */}
      <main className="max-w-4xl mx-auto p-4 md:p-8">
        {isInlineRender ? (
          /* Standard Full Page or Iframe Embedded Form */
          <Card className="border shadow-lg rounded-2xl overflow-hidden bg-card">
            <CardHeader className="bg-muted/30 border-b p-6">
              <CardTitle className="text-xl font-bold flex items-center gap-2">
                <CalendarIcon className="w-5 h-5 text-primary" /> {formData?.name || "Standard Booking Intake"}
              </CardTitle>
              <CardDescription>Select your desired service and appointment time.</CardDescription>
            </CardHeader>
            <CardContent className="p-6 md:p-8">
              {renderBookingWizardContent()}
            </CardContent>
          </Card>
        ) : (
          /* Modal Form Landing Preview */
          <div className="text-center py-16 space-y-6">
            <div className="w-20 h-20 rounded-3xl bg-primary/10 text-primary flex items-center justify-center mx-auto shadow-sm">
              <CalendarCheck className="w-10 h-10" />
            </div>
            <div className="max-w-xl mx-auto space-y-3">
              <Badge variant="outline" className="px-3 py-1 text-xs font-semibold uppercase tracking-wider text-primary bg-primary/5">
                Modal Widget Form
              </Badge>
              <h2 className="text-3xl font-extrabold tracking-tight sm:text-4xl">
                {formData?.name || "Quick Consult Booking"}
              </h2>
              <p className="text-muted-foreground text-base">
                Click below to launch the modal booking window and reserve your time slot instantly.
              </p>
            </div>

            <Button size="lg" className="h-12 px-8 text-base font-bold gap-2 shadow-md hover:shadow-lg transition-all" onClick={() => setModalOpen(true)}>
              Launch Booking Modal <ArrowRight className="w-5 h-5" />
            </Button>
          </div>
        )}
      </main>

      {/* Modal Widget Container */}
      <Dialog open={modalOpen} onOpenChange={setModalOpen}>
        <DialogContent className="sm:max-w-[550px] p-6 rounded-2xl">
          <DialogHeader className="pb-3 border-b mb-4">
            <DialogTitle className="text-xl font-bold flex items-center gap-2">
              <CalendarIcon className="w-5 h-5 text-primary" /> {formData?.name || "Quick Booking"}
            </DialogTitle>
            <DialogDescription>Complete your appointment reservation below.</DialogDescription>
          </DialogHeader>

          {renderBookingWizardContent()}
        </DialogContent>
      </Dialog>
    </div>
  );
}
