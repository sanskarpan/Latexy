/**
 * Pure helpers for admin chart release markers.
 *
 * Release markers come only from recorded deployment events (never inferred
 * from traffic). All formatting is deterministic UTC so charts and the release
 * list agree across browsers and timezones.
 */

export const RELEASE_TIMEZONE = 'UTC'
export const RELEASE_COMMIT_PATTERN = /^[0-9a-f]{40}$/
export const RELEASE_COMMIT_BASE_URL = 'https://github.com/sanskarpan/Latexy/commit/'

export interface ReleaseMarkerLike {
  id: string
  commit_sha: string
  release_label?: string | null
  deployed_at: string
}

export interface ReleaseWindowBounds {
  start?: string | null
  end?: string | null
}

export interface ChartDateDomain {
  start: Date
  end: Date
}

export function parseReleaseTimestamp(value: string | Date | null | undefined): Date | null {
  if (value == null) return null
  const date = value instanceof Date ? new Date(value.getTime()) : new Date(value)
  return Number.isNaN(date.getTime()) ? null : date
}

function pad2(value: number): string {
  return String(value).padStart(2, '0')
}

/** Format an event timestamp as a deterministic `YYYY-MM-DD HH:mm:ss UTC` label. */
export function formatReleaseUtc(value: string | Date | null | undefined): string {
  const date = parseReleaseTimestamp(value)
  if (!date) return 'Invalid UTC time'
  return (
    `${date.getUTCFullYear()}-${pad2(date.getUTCMonth() + 1)}-${pad2(date.getUTCDate())} ` +
    `${pad2(date.getUTCHours())}:${pad2(date.getUTCMinutes())}:${pad2(date.getUTCSeconds())} UTC`
  )
}

export function shortCommitSha(commitSha: string, length = 7): string {
  const cleaned = typeof commitSha === 'string' ? commitSha.trim() : ''
  return cleaned.length > length ? cleaned.slice(0, length) : cleaned
}

export function isValidCommitSha(commitSha: string): boolean {
  return typeof commitSha === 'string' && RELEASE_COMMIT_PATTERN.test(commitSha.trim())
}

export function releaseCommitUrl(commitSha: string): string | null {
  if (!isValidCommitSha(commitSha)) return null
  return `${RELEASE_COMMIT_BASE_URL}${commitSha.trim()}`
}

export function releaseDisplayLabel(
  release: Pick<ReleaseMarkerLike, 'commit_sha' | 'release_label'>,
): string {
  const label = typeof release.release_label === 'string' ? release.release_label.trim() : ''
  if (label) return label
  const short = shortCommitSha(release.commit_sha)
  return short || 'unknown release'
}

/** Find the most recent release deployed at or before `at`, if any. */
export function nearestPrecedingRelease<T extends { deployed_at: string }>(
  releases: readonly T[],
  at: string | Date,
): T | null {
  const target = parseReleaseTimestamp(at)
  if (!target) return null
  const targetTime = target.getTime()
  let nearest: T | null = null
  let nearestTime = -Infinity
  for (const release of releases) {
    const deployed = parseReleaseTimestamp(release.deployed_at)
    if (!deployed) continue
    const deployedTime = deployed.getTime()
    if (deployedTime <= targetTime && deployedTime > nearestTime) {
      nearest = release
      nearestTime = deployedTime
    }
  }
  return nearest
}

/**
 * Resolve a daily chart bucket (UTC day) to the end of that day so releases
 * deployed later on the same UTC day count as preceding the bucket. The value
 * is capped at the chart window end when provided.
 */
export function releaseDayBucketEnd(
  dayBucket: string | Date | null | undefined,
  windowEnd?: string | Date | null,
): Date | null {
  const parsed = parseReleaseTimestamp(dayBucket)
  if (!parsed) return null
  const end = new Date(
    Date.UTC(
      parsed.getUTCFullYear(),
      parsed.getUTCMonth(),
      parsed.getUTCDate(),
      23,
      59,
      59,
      999,
    ),
  )
  const cap = parseReleaseTimestamp(windowEnd)
  if (cap && cap.getTime() < end.getTime()) return cap
  return end
}

/** Find the nearest release at or before the end of a UTC day bucket. */
export function nearestPrecedingReleaseForDayBucket<
  T extends { deployed_at: string },
>(
  releases: readonly T[],
  dayBucket: string | Date,
  windowEnd?: string | Date | null,
): T | null {
  const bucketEnd = releaseDayBucketEnd(dayBucket, windowEnd)
  if (!bucketEnd) return null
  return nearestPrecedingRelease(releases, bucketEnd)
}

export function formatReleaseCorrelation(
  release: Pick<ReleaseMarkerLike, 'deployed_at'>,
  at: string | Date,
): string {
  const deployed = parseReleaseTimestamp(release.deployed_at)
  const target = parseReleaseTimestamp(at)
  if (!deployed || !target) return 'Time unavailable'
  const hours = Math.max(0, (target.getTime() - deployed.getTime()) / 3_600_000)
  if (hours < 1) {
    return `${Math.round(hours * 60)}m after deploy`
  }
  if (hours < 48) {
    return `${hours.toFixed(hours < 10 ? 1 : 0)}h after deploy`
  }
  const days = hours / 24
  return `${days.toFixed(days < 10 ? 1 : 0)}d after deploy`
}

/**
 * Extend the chart x-domain across the full UTC window and every valid release
 * marker so a deploy later than the last daily bucket is never clipped.
 */
export function computeChartDomain(
  pointDates: ReadonlyArray<Date | string>,
  releases: ReadonlyArray<{ deployed_at: string }> = [],
  window?: ReleaseWindowBounds | null,
): ChartDateDomain | null {
  const milliseconds: number[] = []
  const add = (value: string | Date | null | undefined) => {
    const parsed = parseReleaseTimestamp(value)
    if (parsed) milliseconds.push(parsed.getTime())
  }
  for (const date of pointDates) add(date)
  for (const release of releases) add(release.deployed_at)
  add(window?.start)
  add(window?.end)
  if (milliseconds.length === 0) return null
  const startMs = Math.min(...milliseconds)
  const endMs = Math.max(...milliseconds)
  if (!Number.isFinite(startMs) || !Number.isFinite(endMs)) return null
  return { start: new Date(startMs), end: new Date(endMs) }
}
