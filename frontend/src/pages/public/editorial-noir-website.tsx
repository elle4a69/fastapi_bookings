import { useEffect, useMemo, useRef, useState } from "react";
import { Lock } from "lucide-react";
import { WebsiteChatWidget, type PublicWebsiteViewProps } from "./website-page";

export interface EditorialGalleryItem {
  type: "image" | "video";
  url: string;
  alt?: string;
}

/**
 * Validates user-configured URLs to prevent XSS/injection schemes.
 * Allows only http:, https:, root-relative paths (/...), or in-page anchors (#...).
 */
export function sanitizePublicUrl(rawUrl?: string | null): string | null {
  if (!rawUrl || typeof rawUrl !== "string") {
    return null;
  }
  const trimmed = rawUrl.trim();
  if (!trimmed) {
    return null;
  }
  if (trimmed.startsWith("#")) {
    return trimmed;
  }
  if (trimmed.startsWith("/") && !trimmed.startsWith("//")) {
    return trimmed;
  }
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol === "http:" || parsed.protocol === "https:") {
      return parsed.toString();
    }
  } catch {
    return null;
  }
  return null;
}

export function buildSafeCalcomEmbedUrl(
  calcomLink?: string | null,
  layout: string = "month_view",
  theme: "dark" | "light" = "dark"
): string | null {
  if (!calcomLink || typeof calcomLink !== "string") {
    return null;
  }
  const trimmed = calcomLink.trim();
  if (!trimmed) {
    return null;
  }

  let slug = trimmed;
  if (/^https?:\/\//i.test(trimmed)) {
    const safeUrl = sanitizePublicUrl(trimmed);
    if (!safeUrl) {
      return null;
    }
    try {
      const parsed = new URL(safeUrl);
      if (parsed.hostname !== "cal.com" && !parsed.hostname.endsWith(".cal.com")) {
        return null;
      }
      slug = parsed.pathname.replace(/^\/+/, "");
    } catch {
      return null;
    }
  } else {
    slug = trimmed.replace(/^\/+/, "");
  }

  if (!slug || /[\s<>'"`]/.test(slug)) {
    return null;
  }

  const safeLayout = ["month_view", "week_view", "column_view"].includes(layout)
    ? layout
    : "month_view";

  return `https://cal.com/${slug}?embed=true&layout=${encodeURIComponent(safeLayout)}&theme=${theme}`;
}

export function buildBookingEmbedUrl(
  slug: string,
  tenantSubdomain?: string,
  serviceId?: number | string | null
): string {
  const params = new URLSearchParams();
  params.set("embed", "true");
  params.set("layout", "editorial_steps");
  if (tenantSubdomain) {
    params.set("tenant", tenantSubdomain);
  }
  if (serviceId !== undefined && serviceId !== null && String(serviceId).trim() !== "") {
    params.set("service_id", String(serviceId));
  }
  const encodedSlug = slug
    .split("/")
    .map((segment) => encodeURIComponent(segment))
    .join("/");
  return `/book/${encodedSlug}?${params.toString()}`;
}

function EditorialGalleryVideo({
  url,
  alt,
  reducedMotion,
}: {
  url: string;
  alt: string;
  reducedMotion: boolean;
}) {
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const figureRef = useRef<HTMLElement | null>(null);

  useEffect(() => {
    const videoEl = videoRef.current;
    if (!videoEl || reducedMotion || typeof IntersectionObserver === "undefined") {
      return;
    }

    let playedOnce = false;
    const observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          if (entry.isIntersecting && !playedOnce) {
            playedOnce = true;
            void videoEl.play().catch(() => {
              // Autoplay may be blocked by browser policy
            });
            observer.disconnect();
          }
        }
      },
      { threshold: 0.4 }
    );

    observer.observe(videoEl);
    return () => observer.disconnect();
  }, [reducedMotion]);

  return (
    <figure
      ref={figureRef}
      className="en-portrait en-portrait--video"
      onMouseEnter={() => {
        void videoRef.current?.play().catch(() => {});
      }}
      onMouseLeave={() => {
        videoRef.current?.pause();
      }}
    >
      <video
        ref={videoRef}
        src={url}
        aria-label={alt}
        muted
        loop
        playsInline
        preload="metadata"
      />
    </figure>
  );
}

export function EditorialNoirWebsite({
  config,
  tenantName,
  tenantSubdomain,
  tenantPhone,
  tenantLogoUrl,
  defaultBookingFormSlug,
  isInteractivePreview = false,
}: PublicWebsiteViewProps) {
  const sections = config.sections_data || {};
  const rootRef = useRef<HTMLDivElement | null>(null);
  const iframeRef = useRef<HTMLIFrameElement | null>(null);
  const [iframeHeight, setIframeHeight] = useState<number>(680);
  const [reducedMotion, setReducedMotion] = useState<boolean>(false);

  const crimsonColor = config.custom_colors?.primary || "#d2143a";

  // Load Playfair Display + DM Sans non-blockingly if not already present
  useEffect(() => {
    if (typeof document === "undefined") return;
    if (document.getElementById("editorial-noir-fonts")) return;
    const link = document.createElement("link");
    link.id = "editorial-noir-fonts";
    link.rel = "stylesheet";
    link.href =
      "https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600&family=Playfair+Display:ital,wght@0,600;1,600&display=swap";
    document.head.appendChild(link);
  }, []);

  // Detect prefers-reduced-motion and animate .en-reveal sections
  useEffect(() => {
    const prefersReduced =
      typeof window !== "undefined" &&
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    setReducedMotion(prefersReduced);

    const container = rootRef.current;
    if (!container) return;

    const revealItems = Array.from(container.querySelectorAll<HTMLElement>(".en-reveal"));
    if (prefersReduced || isInteractivePreview || typeof IntersectionObserver === "undefined") {
      revealItems.forEach((item) => item.classList.add("is-visible"));
      return;
    }

    const observer = new IntersectionObserver(
      (entries, currentObserver) => {
        entries.forEach((entry) => {
          if (entry.isIntersecting) {
            entry.target.classList.add("is-visible");
            currentObserver.unobserve(entry.target);
          }
        });
      },
      { threshold: 0.12 }
    );

    revealItems.forEach((item) => observer.observe(item));
    return () => observer.disconnect();
  }, [isInteractivePreview, sections.gallery?.items?.length]);

  // Listen for auto-resize postMessage from embedded booking iframe
  useEffect(() => {
    const handleMessage = (event: MessageEvent) => {
      if (event.origin !== window.location.origin) {
        return;
      }
      if (!iframeRef.current || event.source !== iframeRef.current.contentWindow) {
        return;
      }
      if (event.data?.event === "updateWidgetSize") {
        const rawHeight =
          typeof event.data.height === "number"
            ? event.data.height
            : Number(event.data.height);
        if (Number.isFinite(rawHeight)) {
          const clamped = Math.max(320, Math.min(4000, Math.ceil(rawHeight)));
          setIframeHeight(clamped);
        }
      }
    };

    window.addEventListener("message", handleMessage);
    return () => window.removeEventListener("message", handleMessage);
  }, []);

  const heroImageUrl = sanitizePublicUrl(sections.hero?.bg_image_url);
  const showAdminLogin = sections.header?.show_admin_login === true;
  const adminLoginLabel = sections.header?.admin_login_label?.trim() || "Admin Login";

  const sanitizedGalleryItems = useMemo(() => {
    const rawItems = Array.isArray(sections.gallery?.items) ? sections.gallery.items : [];
    const valid: EditorialGalleryItem[] = [];
    for (const item of rawItems) {
      if (!item || (item.type !== "image" && item.type !== "video")) continue;
      const safeUrl = sanitizePublicUrl(item.url);
      if (!safeUrl) continue;
      valid.push({
        type: item.type,
        url: safeUrl,
        alt: typeof item.alt === "string" ? item.alt : undefined,
      });
      if (valid.length >= 8) break;
    }
    return valid;
  }, [sections.gallery?.items]);

  const storyParagraphs = useMemo(() => {
    const story = sections.about?.story?.trim();
    if (!story) return [];
    return story
      .split(/\n{2,}|\r?\n/)
      .map((p) => p.trim())
      .filter(Boolean);
  }, [sections.about?.story]);

  const bookingMode = sections.booking?.booking_mode || "fastapi";
  const safeCalcomUrl =
    bookingMode === "calcom"
      ? buildSafeCalcomEmbedUrl(
          sections.booking?.calcom_link,
          sections.booking?.calcom_layout || "month_view",
          "dark"
        )
      : null;

  const activeSlug =
    sections.booking?.booking_form_slug?.trim() ||
    defaultBookingFormSlug?.trim() ||
    "";

  const bookingEmbedSrc = activeSlug
    ? buildBookingEmbedUrl(activeSlug, tenantSubdomain)
    : null;

  return (
    <div
      ref={rootRef}
      className="editorial-noir-root"
      style={{ ["--en-crimson" as string]: crimsonColor }}
    >
      <style>{`
        .editorial-noir-root {
          --en-black: #050505;
          --en-surface: #0c0c0d;
          --en-surface-soft: #121214;
          --en-text: #f4f0ef;
          --en-muted: #aaa4a3;
          --en-crimson: #d2143a;
          --en-crimson-dark: #840a24;
          --en-line: rgba(255, 255, 255, 0.11);
          --en-content: 1120px;
          position: relative;
          isolation: isolate;
          min-height: 100vh;
          min-width: 320px;
          color: var(--en-text);
          background:
            radial-gradient(circle at 75% 10%, rgba(170, 8, 43, 0.12), transparent 28rem),
            linear-gradient(150deg, #030303 0%, #0a0a0b 45%, #030303 100%);
          font-family: "DM Sans", system-ui, -apple-system, sans-serif;
          line-height: 1.7;
          -webkit-font-smoothing: antialiased;
          color-scheme: dark;
        }

        .editorial-noir-root::before {
          content: "";
          position: ${isInteractivePreview ? "absolute" : "fixed"};
          inset: 0;
          z-index: -1;
          pointer-events: none;
          opacity: 0.18;
          background-image: url("data:image/svg+xml,%3Csvg viewBox='0 0 180 180' xmlns='http://www.w3.org/2000/svg'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='.9' numOctaves='3' stitchTiles='stitch'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23n)' opacity='.16'/%3E%3C/svg%3E");
        }

        .editorial-noir-root * {
          box-sizing: border-box;
        }

        .en-admin-pill {
          position: absolute;
          top: 20px;
          right: 20px;
          z-index: 30;
          display: inline-flex;
          align-items: center;
          gap: 6px;
          padding: 7px 14px;
          border-radius: 9999px;
          border: 1px solid rgba(255, 255, 255, 0.16);
          background: rgba(12, 12, 14, 0.65);
          backdrop-filter: blur(12px);
          -webkit-backdrop-filter: blur(12px);
          color: rgba(244, 240, 239, 0.88);
          font-size: 0.78rem;
          font-weight: 500;
          letter-spacing: 0.02em;
          text-decoration: none;
          transition: background-color 200ms ease, border-color 200ms ease, color 200ms ease;
        }

        .en-admin-pill:hover {
          background: rgba(210, 20, 58, 0.22);
          border-color: rgba(210, 20, 58, 0.55);
          color: #ffffff;
        }

        .en-shell {
          width: min(calc(100% - 32px), var(--en-content));
          margin-inline: auto;
        }

        .en-hero {
          position: relative;
          isolation: isolate;
          width: 100%;
          min-height: 420px;
          aspect-ratio: 16 / 9;
          overflow: hidden;
          display: grid;
          align-items: start;
          background: #121214;
        }

        .en-hero__image {
          position: absolute;
          inset: 0;
          z-index: -2;
          width: 100%;
          height: 100%;
          object-fit: cover;
          object-position: center 35%;
          filter: saturate(0.78) contrast(1.05);
        }

        .en-hero::after {
          content: "";
          position: absolute;
          inset: 0;
          z-index: -1;
          background:
            linear-gradient(90deg, rgba(0, 0, 0, 0.82), rgba(0, 0, 0, 0.15) 75%),
            linear-gradient(180deg, rgba(0, 0, 0, 0.88), transparent 65%);
        }

        .en-hero__content {
          width: min(calc(100% - 32px), var(--en-content));
          margin-inline: auto;
          padding-top: 24px;
          padding-bottom: 48px;
        }

        .en-eyebrow {
          margin: 0 0 10px;
          color: #ff496c;
          font-size: 0.74rem;
          font-weight: 600;
          letter-spacing: 0.2em;
          text-transform: uppercase;
        }

        .editorial-noir-root h1,
        .editorial-noir-root h2 {
          margin: 0;
          font-family: "Playfair Display", Georgia, serif;
          font-weight: 600;
          line-height: 1.08;
        }

        .editorial-noir-root h1 {
          max-width: 820px;
          font-size: clamp(3rem, 11vw, 7.5rem);
          letter-spacing: -0.055em;
          text-wrap: balance;
          color: var(--en-text);
        }

        .en-tagline {
          max-width: 620px;
          margin: 14px 0 0;
          color: rgba(255, 255, 255, 0.78);
          font-size: clamp(1rem, 2.3vw, 1.3rem);
          line-height: 1.5;
        }

        .en-main {
          overflow: hidden;
        }

        .en-section {
          padding-block: clamp(36px, 5vw, 64px);
        }

        .en-section--compact {
          padding-top: 0;
          padding-bottom: 8px;
        }

        .en-section--bookings {
          padding-top: 16px;
        }

        .en-intro {
          display: grid;
          gap: 24px;
        }

        .en-section-heading {
          position: relative;
          max-width: 760px;
          font-size: clamp(2.1rem, 6vw, 4.6rem);
          letter-spacing: -0.04em;
          text-wrap: balance;
          color: var(--en-text);
        }

        .en-section-heading::before {
          content: "";
          display: block;
          width: 42px;
          height: 3px;
          margin-bottom: 22px;
          border-radius: 10px;
          background: linear-gradient(90deg, var(--en-crimson), #ff6683);
          box-shadow: 0 0 24px rgba(210, 20, 58, 0.7);
        }

        .en-copy {
          max-width: 720px;
          margin: 0;
          color: var(--en-muted);
          font-size: clamp(1rem, 2vw, 1.15rem);
        }

        .en-copy + .en-copy {
          margin-top: 18px;
        }

        .en-gallery-header {
          display: flex;
          align-items: flex-end;
          justify-content: space-between;
          gap: 24px;
          margin-bottom: 28px;
        }

        .en-gallery-header .en-section-heading {
          font-size: clamp(2rem, 5vw, 3.5rem);
        }

        .en-gallery-note {
          display: none;
          margin: 0 0 5px;
          color: var(--en-muted);
          font-size: 0.82rem;
          letter-spacing: 0.08em;
          text-transform: uppercase;
        }

        .en-gallery {
          display: grid;
          grid-template-columns: repeat(2, minmax(0, 1fr));
          gap: 12px;
        }

        .en-portrait {
          position: relative;
          overflow: hidden;
          aspect-ratio: 3 / 4;
          margin: 0;
          border: 1px solid var(--en-line);
          border-radius: 12px;
          background: var(--en-surface-soft);
        }

        .en-portrait img {
          display: block;
          width: 100%;
          height: 100%;
          object-fit: cover;
          filter: saturate(0.7);
          transition: transform 700ms cubic-bezier(.2,.7,.2,1), filter 400ms ease;
        }

        .en-portrait::after {
          content: "";
          position: absolute;
          inset: 0;
          pointer-events: none;
          background: linear-gradient(145deg, rgba(255, 255, 255, 0.08), transparent 32%, rgba(0, 0, 0, 0.28));
        }

        .en-portrait:hover img {
          transform: scale(1.035);
          filter: saturate(1);
        }

        .en-portrait--video video {
          display: block;
          width: 100%;
          height: 100%;
          object-fit: cover;
        }

        .en-booking-card {
          position: relative;
          overflow: visible;
          padding: 0;
          background: transparent;
        }

        .en-booking-copy {
          margin-bottom: 36px;
        }

        .en-booking-frame {
          overflow: visible;
          min-height: 0;
          background: transparent;
        }

        .en-booking-iframe {
          display: block;
          width: 100%;
          border: 0;
          background: transparent;
          border-radius: 16px;
        }

        .en-booking-unconfigured {
          padding: 28px 24px;
          border: 1px solid var(--en-line);
          border-radius: 16px;
          background: rgba(18, 18, 20, 0.72);
          color: var(--en-muted);
          font-size: 0.95rem;
          text-align: center;
        }

        .en-footer {
          padding: 16px 0 24px;
          border-top: 1px solid var(--en-line);
          color: #787375;
          font-size: 0.85rem;
          text-align: center;
        }

        .en-reveal {
          opacity: 0;
          transform: translateY(22px);
          transition: opacity 700ms ease, transform 700ms cubic-bezier(.2,.7,.2,1);
        }

        .en-reveal.is-visible {
          opacity: 1;
          transform: none;
        }

        @media (max-width: 719px) {
          .en-section--bookings.en-shell {
            width: 100%;
            max-width: 100%;
            margin-inline: 0;
          }
          .en-section--bookings .en-booking-copy {
            padding-inline: 16px;
          }
          .en-section--bookings .en-booking-frame {
            padding-inline: 16px;
          }
        }

        @media (min-width: 720px) {
          .en-shell {
            width: min(calc(100% - 64px), var(--en-content));
          }
          .en-hero__content {
            width: min(calc(100% - 64px), var(--en-content));
            padding-top: 36px;
            padding-bottom: 72px;
          }
          .en-intro {
            grid-template-columns: minmax(0, .9fr) minmax(0, 1.1fr);
            gap: 72px;
            align-items: start;
          }
          .en-gallery {
            grid-template-columns: repeat(4, minmax(0, 1fr));
            gap: 18px;
          }
          .en-gallery-note {
            display: block;
          }
          .en-portrait {
            border-radius: 16px;
          }
        }

        @media (prefers-reduced-motion: reduce) {
          .editorial-noir-root *,
          .editorial-noir-root *::before,
          .editorial-noir-root *::after {
            transition-duration: 0.01ms !important;
            animation-duration: 0.01ms !important;
          }
          .en-reveal {
            opacity: 1;
            transform: none;
          }
        }
      `}</style>

      {showAdminLogin && (
        <a href="/login" className="en-admin-pill">
          <Lock className="h-3.5 w-3.5 opacity-80" />
          <span>{adminLoginLabel}</span>
        </a>
      )}

      {sections.hero?.enabled !== false && (
        <header className="en-hero">
          {heroImageUrl && (
            <img
              className="en-hero__image"
              src={heroImageUrl}
              alt={`${tenantName} — hero banner`}
            />
          )}
          <div className="en-hero__content">
            {sections.hero?.eyebrow && (
              <p className="en-eyebrow">{sections.hero.eyebrow}</p>
            )}
            <h1>{sections.hero?.headline || tenantName}</h1>
            {sections.hero?.subhead && (
              <p className="en-tagline">{sections.hero.subhead}</p>
            )}
          </div>
        </header>
      )}

      <main className="en-main">
        {sections.about?.enabled !== false && (
          <section className="en-section en-shell en-reveal" aria-labelledby="en-about-title">
            <div className="en-intro">
              <h2 className="en-section-heading" id="en-about-title">
                {sections.about?.headline || "About"}
              </h2>
              <div>
                {storyParagraphs.length > 0 ? (
                  storyParagraphs.map((paragraph, index) => (
                    <p key={index} className="en-copy">
                      {paragraph}
                    </p>
                  ))
                ) : (
                  <p className="en-copy">
                    Welcome to {tenantName}. Explore our services and schedule your visit below.
                  </p>
                )}
              </div>
            </div>
          </section>
        )}

        {sections.gallery?.enabled !== false && sanitizedGalleryItems.length > 0 && (
          <section
            className="en-section en-section--compact en-shell en-reveal"
            aria-labelledby="en-gallery-title"
          >
            <div className="en-gallery-header">
              <h2 className="en-section-heading" id="en-gallery-title">
                {sections.gallery?.headline || "Selected moments."}
              </h2>
              <p className="en-gallery-note">
                {sections.gallery?.note || "Photos & film"}
              </p>
            </div>

            <div className="en-gallery">
              {sanitizedGalleryItems.map((item, idx) =>
                item.type === "video" ? (
                  <EditorialGalleryVideo
                    key={`video-${idx}-${item.url}`}
                    url={item.url}
                    alt={item.alt || `${tenantName} gallery video ${idx + 1}`}
                    reducedMotion={reducedMotion}
                  />
                ) : (
                  <figure key={`img-${idx}-${item.url}`} className="en-portrait">
                    <img
                      loading="lazy"
                      src={item.url}
                      alt={item.alt || `${tenantName} gallery image ${idx + 1}`}
                    />
                  </figure>
                )
              )}
            </div>
          </section>
        )}

        {sections.booking?.enabled !== false && (
          <section
            id="booking-section"
            className="en-section en-section--bookings en-shell en-reveal"
            aria-labelledby="en-booking-title"
          >
            <div className="en-booking-card">
              <div className="en-booking-copy">
                <p className="en-eyebrow">Bookings</p>
                <h2 className="en-section-heading" id="en-booking-title">
                  {sections.booking?.headline || "Ready when you are."}
                </h2>
                {sections.booking?.subhead && (
                  <p className="en-copy" style={{ marginTop: "16px" }}>
                    {sections.booking.subhead}
                  </p>
                )}
              </div>

              <div className="en-booking-frame">
                {bookingMode === "calcom" ? (
                  safeCalcomUrl ? (
                    <iframe
                      src={safeCalcomUrl}
                      title={`${tenantName} Booking Scheduler`}
                      className="en-booking-iframe"
                      style={{ height: "700px" }}
                    />
                  ) : (
                    <div className="en-booking-unconfigured">
                      Online booking scheduler is not configured yet.
                    </div>
                  )
                ) : bookingEmbedSrc ? (
                  <iframe
                    ref={iframeRef}
                    src={bookingEmbedSrc}
                    title={`${tenantName} Online Booking`}
                    className="en-booking-iframe"
                    style={{ height: `${iframeHeight}px` }}
                  />
                ) : (
                  <div className="en-booking-unconfigured">
                    Online booking form is not configured yet.
                  </div>
                )}
              </div>
            </div>
          </section>
        )}
      </main>

      {sections.footer?.enabled !== false && (
        <footer className="en-footer">
          <div className="en-shell">
            {sections.footer?.copyright ||
              `© ${new Date().getFullYear()} ${tenantName}. All rights reserved.`}
          </div>
        </footer>
      )}

      {sections.chat_widget?.enabled === true && (
        <WebsiteChatWidget
          tenantName={tenantName}
          tenantSubdomain={tenantSubdomain}
          tenantPhone={tenantPhone}
          tenantLogoUrl={tenantLogoUrl}
          config={sections.chat_widget}
          primaryColor={crimsonColor}
          isInteractivePreview={isInteractivePreview}
        />
      )}
    </div>
  );
}
