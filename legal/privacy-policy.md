# Privacy Policy

**Last reviewed: December 30, 2026**

This policy explains what Latexy collects, why it is used, where it may be sent,
and the choices available to you. It describes the service as it operates today;
it does not claim a privacy or security certification.

## 1. Information we process

### Account and billing data

When you create an account, we process your name, email address, profile image,
authentication records, verification status, and account preferences. If you use
social sign-in, the selected identity provider sends us the account information
you authorize. Password authentication is handled by Better Auth; Latexy does
not store a recoverable copy of your password.

Dodo Payments provides hosted checkout and processes payment credentials,
billing details, tax calculations, and transactions as merchant of record. Latexy
stores provider identifiers, subscription state, plan, payment/refund records,
and related billing metadata. Payment-card credentials remain with Dodo Payments.

### Documents and feature data

We process the information you submit or create, including LaTeX source, résumés,
job descriptions, cover letters, application-tracker entries, comments, version
history, optimization requests and results, bibliographic data, and generated
PDFs or exports.

Résumé and job-description text is sensitive personal content. Do not include
information you do not want processed for the feature you select.

For the optional application-outcome features, we process outcomes and
rejection reasons you choose to report, private notes you add (up to 500
characters), a self-reported priority flag, and timestamps. For connected
employer/ATS integrations we process allowlisted employer events (such as
viewed, downloaded, responded, rejected, interview or offer), event identifiers
and timestamps, plus an HMAC-SHA256 hash derived from the applicant email and a
keyed correlation to the matching submission; we do not store the raw applicant
email for this purpose. Integration credentials are stored only as a bounded
prefix and SHA-256 hash. These features are off by default and gated by
admin-only runtime flags.

### Integrations and AI providers

When you deliberately use an AI feature, the prompt and document content needed
for that request is sent to the selected provider. Depending on your
configuration, that may be OpenAI, Anthropic, Google Gemini, or a compatible
endpoint configured by the service operator. With bring-your-own-key (BYOK),
Latexy decrypts and uses your stored key to make the request on your behalf;
the provider's own terms and privacy policy also apply.

If you connect Google or GitHub for sign-in, or enable GitHub, Dropbox, Zotero,
or Mendeley integrations, we process the authorization tokens, account
identifiers, and content needed for the actions you request. Disconnecting an
integration removes its stored Latexy credentials; it may not delete copies
already created at the provider.

Optional tools may send only the necessary query or text to services such as
LanguageTool, Crossref, and ORCID. URL-import features request the URL you
provide, which necessarily reveals a request from Latexy infrastructure to that
site.

### DigiLocker identity verification (optional, India pilot)

When the DigiLocker verification pilot is enabled by the service operator and
you choose “Verify with DigiLocker” in Settings, Latexy redirects you to the
official DigiLocker service to complete consent. DigiLocker then returns an
OAuth authorization code and a signed OpenID Connect ID token to Latexy. We
verify the token’s signature and the standard issuer, audience, expiry, issued-at
and subject claims, exchange the code only to complete that verification, and
discard or best-effort revoke the access and refresh tokens. We do not request
or store your documents, raw DigiLocker subject identifier, ID token, OAuth
tokens, name, date of birth, address or other identity-document contents.

If verification succeeds, Latexy stores only the provider and issuer names, a
one-way keyed HMAC-SHA256 digest of the DigiLocker subject (used to detect
duplicate links without retaining the raw identifier), an assurance-level
label, and verification timestamps, linked to your account. OAuth state and
one-time completion tickets are kept briefly in Redis (10 minutes and 5 minutes
respectively) and are not written to the database. Verification is private to
your Settings in this pilot: it is not shown on public portfolios or share pages
and does not represent a background check and is not a government endorsement. You can
unlink it at any time in Settings, which deletes the stored verification record;
account deletion also removes it. DigiLocker is operated by the Government of
India and receives the authorization request when you use this feature under
its own terms and privacy practices.

### Technical, security, and usage data

We process IP addresses, user-agent/browser information, request identifiers,
authentication and security events, feature usage, job/compilation status,
errors, and performance measurements. Anonymous trial controls use bounded
device and network signals to enforce limits and prevent abuse.

The web application sends first-party Web Vitals and a small allow-listed set of
business events to the Latexy backend. Those events are recorded in service
metrics and structured logs.

Latexy uses PostHog for two distinct purposes. First, limited server-side
service analytics (feature usage, compilation and job outcomes, and billing
lifecycle events) are processed to operate, secure, and improve the service.
These events contain opaque identifiers, enums, counts, durations, and amounts,
not résumé content, prompts, names, emails, or payment credentials. Second,
optional browser analytics and session replay are loaded only after you choose
“Allow analytics.” Session replay is configured to mask all text, form inputs,
and element attributes; résumé editors, public share pages, and portfolio pages
are explicitly excluded from recording. Latexy does not use advertising pixels,
cross-context behavioral advertising, or keystroke-capture SDKs on
document-editing surfaces. The PostHog project is configured to discard client
IP addresses. You can withdraw browser analytics consent at any time through
“Privacy choices” in the footer; withdrawing consent stops future browser
capture and replay. When you are signed in, that withdrawal also records an
analytics opt-out signal in PostHog; if your account is deleted, Latexy requests
deletion of your PostHog person data, events and recordings as part of the
deletion workflow.

To honour and evidence that choice, Latexy records the consent decision
(granted, denied, or withdrawn), the surface where you made it, a server
timestamp, and a random browser/session identifier in our first-party database.
These consent records contain no name, email, résumé or document text, IP
address, user-agent string, or replay payload, and they are used only in
aggregate privacy-compliance reporting. We process them to demonstrate
compliance with your choice and to operate our consent controls; the legal basis
is the applicable legal obligation to evidence consent or, where no obligation
applies, our legitimate interest in auditing those controls. They are never used
for advertising or profiling.

## 2. How we use information

We use information to:

- provide authentication, document editing, compilation, sharing, AI,
  collaboration, integrations, billing, and support;
- enforce plan and trial limits, prevent fraud and abuse, and secure the service;
- diagnose errors, measure reliability and performance, and improve features;
- send transactional messages and notifications you enable;
- meet legal obligations and respond to valid legal requests.

Latexy does not currently sell personal information or use it for
cross-context behavioral advertising.

## 3. Public sharing

Public share links and enabled portfolio pages can expose the résumé title and
content you choose to publish. Anonymous sharing attempts to redact detected
personal identifiers and does not release the original PDF while redaction is
pending, but automated redaction may not identify every sensitive detail. Review
content before sharing and revoke links or disable portfolio visibility when they
are no longer needed.

An opt-in application-signal link exposes only a "Priority candidate" label and
a disclosure that the signal is self-reported and not verified or endorsed by
Latexy or an employer. It does not show the company, role, application outcomes,
notes, email, contact details, event analytics, or the link token in page
content, and the page is excluded from analytics capture. Turning sharing off
permanently clears that token; sharing again creates a new link.

## 4. Service providers and disclosures

Latexy uses service providers to operate the product. Current infrastructure
includes Vercel (web hosting), Modal (API and worker compute), Neon
(PostgreSQL), Upstash (Redis), Cloudflare R2 (object storage), and PostHog
(consent-based product analytics and masked session replay, hosted in the United
States). Dodo Payments handles hosted checkout and billing, and Resend or a
configured SMTP provider may deliver email.
The AI and optional integration providers described above receive data only when
their corresponding feature is used. If you choose DigiLocker identity
verification, the official DigiLocker service (Government of India) receives
the authorization request and returns only the verification response described
in section 1.

These providers process data under their own contracts and may operate in
different countries. We may also disclose information when required by law, to
protect users or the service, or as part of a merger, acquisition, financing, or
sale, subject to applicable safeguards and notice requirements.

## 5. Cookies and local browser storage

Latexy uses authentication and security cookies needed to sign you in and
protect requests. It also stores preferences such as light/dark and
high-contrast mode. Browser storage is used for items such as onboarding state,
offline drafts, pending offline work, and short-lived trace identifiers.

If you allow analytics, PostHog may set first-party analytics cookies or local
storage to distinguish a browser session, measure feature use, and associate a
recording with the same consented session. These analytics identifiers are not
used for advertising. Your consent choice is stored locally so the banner does
not reappear on every page. Declining analytics leaves only essential storage in
place; blocking essential storage can prevent authentication, offline recovery,
or preferences from working.

## 6. Retention and deletion

Account records and saved documents are generally kept while your account is
active or until you delete the relevant item or request account deletion.
Short-lived job state and event replay data normally expires after about 24
hours. Temporary compilation files are cleaned automatically; generated
artifacts associated with saved work may remain until the owning record is
deleted and cleanup completes.

Product analytics and consent-choice records are kept for up to one year, and
consented session replay recordings for up to 30 days, unless a shorter retention period is
configured. Withdrawing consent stops future capture and replay; it does not
retroactively delete recordings already retained under the applicable period.

Security, billing, audit, and backup records may be retained longer when needed
for fraud prevention, financial recordkeeping, dispute resolution, recovery, or
legal obligations. Deletion from active systems may not immediately remove data
from limited-access backups or another provider you connected. A DigiLocker
verification record is kept while linked to your account (or until you unlink
it in Settings) and is removed with account deletion.

We may preserve account records, documents, and related metadata when reasonably
necessary for legal claims, investigations, dispute resolution, or legal
obligations. While a legal hold is active, account deletion, retention cleanup,
and some self-service deletions may be paused or limited for the affected
records, and held scopes may be exported to authorized legal staff under
audit and confidentiality controls. Held records are retained until the hold is
released or the legal matter concludes, after which normal retention and
deletion rules apply. The legal-hold freeze scope and export contents are under
counsel review and may be updated as that review completes.

There is not currently a self-service account-deletion control. To request
account deletion or ask about a specific retention period, email
privacy@latexy.xyz from the address associated with your account.

## 7. Security

Latexy uses HTTPS in production, access controls, secret management, encrypted
storage for BYOK and supported integration credentials, bounded request and
upload controls, and automated dependency/security checks. No system is
completely secure, and these measures are not a guarantee against every
incident. Report a suspected security or privacy issue to privacy@latexy.xyz.

## 8. Your choices and rights

<<<<<<< HEAD
You can edit or delete individual résumés and other supported records, revoke
public share links, disable portfolio visibility, disconnect integrations,
unlink any DigiLocker identity verification in Settings, remove BYOK
credentials, control available notification preferences, and change
your analytics choice through “Privacy choices” in the footer. Withdrawing
browser analytics consent disables future browser analytics and session replay
for that browser; limited server-side service and billing analytics described in
section 1 may continue as part of operating the service.
=======
You can edit or delete individual records, revoke public share links, disable
portfolio visibility, disconnect integrations, remove self-reported application
outcomes, turn off or revoke your priority signal link, remove BYOK credentials,
control available notification preferences, and change your analytics choice
through "Privacy choices" in the footer. Withdrawing browser analytics consent
disables future browser analytics and session replay for that browser; limited
server-side service and billing analytics described in section 1 may continue as
part of operating the service.
>>>>>>> t3/application-outcome-signals

Depending on where you live, applicable law may give you rights to access,
correct, delete, restrict, object to, or receive a portable copy of personal
information. To make a request, email privacy@latexy.xyz with the subject
“Privacy Rights Request”. We may need to verify your identity before acting.
You may also complain to the privacy or data-protection authority in your
jurisdiction.

## 9. Children

Latexy is not directed to children under 13 and does not knowingly collect their
personal information. If you believe a child has provided personal information,
contact privacy@latexy.xyz so the account and data can be reviewed.

## 10. Changes and contact

We may update this policy as the product, providers, or legal requirements
change. Material changes will be communicated through an appropriate in-product
or email notice, and the review date above will be updated.

Questions and privacy requests:

- Email: privacy@latexy.xyz
- Website: https://latexy.xyz

