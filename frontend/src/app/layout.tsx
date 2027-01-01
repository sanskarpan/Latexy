import './globals.css'
import type { Metadata, Viewport } from 'next'
import { fontVariables } from './fonts'
import { NotificationProvider } from '@/components/NotificationProvider'
import { WebSocketProvider } from '@/components/WebSocketProvider'
import { AuthSync } from '@/components/AuthSync'
import GlobalHeader from '@/components/GlobalHeader'
import EmailVerifyBanner from '@/components/EmailVerifyBanner'
import MarketingFooter from '@/components/marketing/MarketingFooter'
import TenantThemeSync from '@/components/TenantThemeSync'
import WebVitalsReporter from '@/components/WebVitalsReporter'
import { ThemeProvider } from '@/components/theme/ThemeProvider'
import AestheticController from '@/components/theme/AestheticController'
import { Toaster } from 'sonner'
import { FeatureFlagsProvider } from '@/contexts/FeatureFlagsContext'
import { EntitlementsProvider } from '@/contexts/EntitlementsContext'
import { AccountRoleProvider } from '@/contexts/AccountRoleContext'
import CapabilityRouteBoundary from '@/components/CapabilityRouteBoundary'
import AccountContentBoundary from '@/components/AccountContentBoundary'
import CapabilityStatusNotice from '@/components/CapabilityStatusNotice'
import { headers } from 'next/headers'
import { I18nProvider } from '@/components/I18nProvider'
import { normalizeUiLocale } from '@/lib/i18n'
import ReferralCapture from '@/components/ReferralCapture'
import AnalyticsProvider from '@/components/analytics/AnalyticsProvider'
import LandingPageviewTracker from '@/components/analytics/LandingPageviewTracker'
import PostHogSurveyPrompt from '@/components/analytics/SurveyPrompt'
import PWARegistration from '@/components/PWARegistration'
import SurveyPrompt from '@/components/SurveyPrompt'
import FeedbackWidget from '@/components/FeedbackWidget'
import { siteUrl } from '@/lib/site-url'

export const metadata: Metadata = {
  metadataBase: new URL(siteUrl()),
  title: 'Latexy | Build a résumé for your next opportunity',
  description: 'Build and improve your résumé with visual editing, thoughtful AI assistance, job matching feedback, and polished PDF layouts.',
  openGraph: { type: 'website', siteName: 'Latexy', title: 'Latexy | Build a résumé for your next opportunity', description: 'Visual résumé editing, AI writing assistance, and polished PDF layouts.' },
  twitter: { card: 'summary_large_image', title: 'Latexy | Build a résumé for your next opportunity', description: 'Visual résumé editing, AI writing assistance, and polished PDF layouts.' },
  manifest: '/manifest.json',
  icons: {
    icon: [
      { url: '/favicon.ico?v=imprint-20261006', sizes: 'any' },
      { url: '/icon.svg?v=imprint-20261006', type: 'image/svg+xml' },
    ],
    shortcut: '/favicon.ico?v=imprint-20261006',
    apple: '/icons/apple-touch-icon.png?v=imprint-20261006',
  },
  appleWebApp: {
    capable: true,
    statusBarStyle: 'black-translucent',
    title: 'Latexy',
  },
}

export const viewport: Viewport = {
  // Mode-aware browser chrome (Typeset grounds — the default marketing surface).
  themeColor: [
    { media: '(prefers-color-scheme: light)', color: '#FBFAF6' },
    { media: '(prefers-color-scheme: dark)', color: '#101820' },
  ],
}

// Runs before first paint so the theme is set with no flash. Reads the dedicated
// theme cookie (distinct from the auth cookie), else the OS preference. Aesthetic
// defaults to 'typeset'; route-group layouts override it per surface.
const THEME_BOOTSTRAP = `(function(){try{
var r=document.documentElement;
var m=document.cookie.match(/(?:^|; )latexy-theme=(light|dark)/);
var mode=m?m[1]:(window.matchMedia&&window.matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light');
r.setAttribute('data-mode',mode);
var c=document.cookie.match(/(?:^|; )latexy-contrast=(normal|high)/);
var contrast=c?c[1]:(window.matchMedia&&window.matchMedia('(prefers-contrast: more)').matches?'high':'normal');
r.setAttribute('data-contrast',contrast);
var p=location.pathname;
var TS=['/','/platform','/pricing','/templates','/resources','/faq','/updates','/developer','/login','/signup','/forgot-password','/reset-password','/verify-email'];
var aes=(TS.indexOf(p)>=0||p.indexOf('/u/')===0||p.indexOf('/r/')===0)?'typeset':'compiler';
r.setAttribute('data-aesthetic',aes);
}catch(e){}})();`

export default async function RootLayout({
  children,
}: {
  children: React.ReactNode
}) {
  const requestHeaders = await headers()
  const initialLocale = normalizeUiLocale(requestHeaders.get('x-latexy-ui-locale'))
  return (
    <html lang={initialLocale} data-aesthetic="typeset" className={fontVariables} suppressHydrationWarning>
      <body className="font-sans antialiased">
        <noscript>
          <style>{'[data-marketing-motion] { opacity: 1 !important; transform: none !important; }'}</style>
        </noscript>
        <a
          href="#main-content"
          className="sr-only focus:not-sr-only focus:fixed focus:left-4 focus:top-4 focus:z-[var(--z-toast)] focus:rounded-[var(--radius-md)] focus:bg-accent focus:px-4 focus:py-2 focus:font-ui focus:text-sm focus:font-semibold focus:text-accent-fg focus:shadow-[var(--shadow-2)] focus:outline-none focus:ring-2 focus:ring-accent focus:ring-offset-2 focus:ring-offset-bg"
        >
          Skip to content
        </a>
        <script dangerouslySetInnerHTML={{ __html: THEME_BOOTSTRAP }} />
        <PWARegistration />
        <I18nProvider initialLocale={initialLocale}>
        <ThemeProvider>
        <AestheticController />
        <FeatureFlagsProvider>
        <EntitlementsProvider>
        <NotificationProvider>
          <WebSocketProvider>
            <AuthSync />
            <ReferralCapture />
            <LandingPageviewTracker />
            <TenantThemeSync />
            <WebVitalsReporter />
            <AccountRoleProvider>
            <div className="min-h-screen flex flex-col">
              <EmailVerifyBanner />
              <GlobalHeader />
              {/*
                The consent prompt is rendered in normal document flow between the
                header and the page. A fixed bottom sheet covered sign-in, pricing
                and admin controls on first visit; reserving flow space keeps every
                interactive control reachable and the buttons dismissible without
                scrolling.
              */}
              <AnalyticsProvider />
              <PostHogSurveyPrompt />
              <SurveyPrompt />
              <FeedbackWidget />
              <CapabilityStatusNotice />
              <main id="main-content" tabIndex={-1} className="flex-1 focus:outline-none">
                <AccountContentBoundary><CapabilityRouteBoundary>{children}</CapabilityRouteBoundary></AccountContentBoundary>
              </main>
              <MarketingFooter />
            </div>
            </AccountRoleProvider>
            <Toaster
              richColors
              closeButton
              position="bottom-right"
              /* 6s is comfortable reading time (was 1.5s); every toast also has a
                 close button so errors can be kept up / dismissed on demand. */
              duration={6000}
              toastOptions={{
                className: 'border border-line bg-surface text-fg',
              }}
            />
          </WebSocketProvider>
        </NotificationProvider>
        </EntitlementsProvider>
        </FeatureFlagsProvider>
        </ThemeProvider>
        </I18nProvider>
      </body>
    </html>
  )
}
