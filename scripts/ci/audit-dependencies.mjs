import { spawnSync } from 'node:child_process'
import { writeFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const root = resolve(dirname(fileURLToPath(import.meta.url)), '../..')
// Exact, independently tested mitigations. Each entry names one advisory on
// one package at one locked version whose installed copy carries a committed
// pnpm patch plus a regression test executed below. Never a package or
// severity class; any other advisory, package, severity or version stays
// unresolved.
const mitigations = [
  { ghsa: 'GHSA-vfj7-8cjw-p6xm', package: 'braces', severity: 'high', version: '3.0.3' },
  { ghsa: 'GHSA-gcqx-w48m-w2h4', package: 'deepmerge', severity: 'low', version: '4.3.1' },
  // GHSA-c6wh-w8c3-cv3g (glob absolute-ignore bypass when root/cwd contains
  // braces, moderate) affects the Ignore class that composes root/cwd into an
  // absolute ignore glob. glob 7.2.3 predates that API: ignore patterns are
  // matched against the reported path and never composed with root/cwd, so the
  // trigger cannot be constructed. The regression test proves the vulnerable
  // API is absent and that braces in cwd cannot drop a relative ignore rule.
  { ghsa: 'GHSA-c6wh-w8c3-cv3g', package: 'glob', severity: 'moderate', version: '7.2.3' },
  // GHSA-g3hv-75wg-m249 (minimatch quadratic preprocessing, moderate) is
  // recognized per locked version with different evidence each:
  // - 10.2.6 carries a committed pnpm patch backporting upstream 77a0f5c
  //   (cap **/.. splits at the brace max, skip O(n^2) dedupe past 1000).
  // - 3.1.5 and 5.1.9 predate the vulnerable optimizer passes entirely; the
  //   regression test proves the adversarial pattern stays a single set,
  //   which is structurally impossible if the splitting transform existed.
  { ghsa: 'GHSA-g3hv-75wg-m249', package: 'minimatch', severity: 'moderate', version: '10.2.6' },
  { ghsa: 'GHSA-g3hv-75wg-m249', package: 'minimatch', severity: 'moderate', version: '3.1.5' },
  { ghsa: 'GHSA-g3hv-75wg-m249', package: 'minimatch', severity: 'moderate', version: '5.1.9' },
  // GHSA-fc5q-39xc-vjpf (picomatch ReDoS through repeated extglobs, high)
  // has no released fixed version. Both locked majors carry a committed pnpm
  // patch and the regression test below; any other version remains unresolved.
  { ghsa: 'GHSA-fc5q-39xc-vjpf', package: 'picomatch', severity: 'high', version: '2.3.2' },
  { ghsa: 'GHSA-fc5q-39xc-vjpf', package: 'picomatch', severity: 'high', version: '4.0.7' },
]
const severities = ['info', 'low', 'moderate', 'high', 'critical']
const MAX_ADVISORIES = 1000
const MAX_FINDINGS_PER_ADVISORY = 100
const MAX_PATHS_PER_FINDING = 10000
const MAX_FIELD_LENGTH = 160
const versionPattern = /^[0-9A-Za-z][0-9A-Za-z.+_-]{0,127}$/
const packagePattern = /^(?:@[A-Za-z0-9._-]+\/)?[A-Za-z0-9._-]+$/
const ghsaPattern = /^GHSA-[A-Za-z0-9-]{1,120}$/

function boundedString(value, label, pattern) {
  if (typeof value !== 'string' || value.length === 0 || value.length > MAX_FIELD_LENGTH ||
      !pattern.test(value)) {
    throw new Error(`Invalid dependency audit ${label}`)
  }
  return value
}

function auditCounts(report) {
  const counts = report.metadata.vulnerabilities
  if (!counts || typeof counts !== 'object' || Array.isArray(counts) ||
      severities.some(level => !Number.isSafeInteger(counts[level]) || counts[level] < 0)) {
    throw new Error('Incomplete dependency audit response')
  }
  return Object.fromEntries(severities.map(level => [level, counts[level]]))
}

function normalizedAdvisory(advisory) {
  if (!advisory || typeof advisory !== 'object' || Array.isArray(advisory) ||
      !Array.isArray(advisory.findings) || advisory.findings.length === 0 ||
      advisory.findings.length > MAX_FINDINGS_PER_ADVISORY) {
    throw new Error('Invalid dependency audit advisory')
  }
  const packageName = boundedString(advisory.module_name, 'package', packagePattern)
  const ghsa = boundedString(advisory.github_advisory_id, 'GHSA', ghsaPattern)
  if (!severities.includes(advisory.severity)) throw new Error('Invalid dependency audit severity')
  const lockedVersions = advisory.findings.map((finding) => {
    if (!finding || typeof finding !== 'object' || Array.isArray(finding)) {
      throw new Error('Invalid dependency audit finding')
    }
    if (!Array.isArray(finding.paths) || finding.paths.length === 0 ||
        finding.paths.length > MAX_PATHS_PER_FINDING ||
        finding.paths.some(path => typeof path !== 'string' || path.length === 0 || path.length > 10000)) {
      throw new Error('Invalid dependency audit finding paths')
    }
    return boundedString(finding.version, 'locked version', versionPattern)
  })
  // Every locked version must be covered by its own exact entry. One advisory
  // can span several pinned versions (each verified separately); an
  // unlisted version anywhere in the tree fails the whole advisory closed.
  const mitigated = lockedVersions.length > 0 && lockedVersions.every(version =>
    mitigations.some(mitigation =>
      ghsa === mitigation.ghsa && packageName === mitigation.package &&
      advisory.severity === mitigation.severity && version === mitigation.version))
  return {
    package: packageName,
    ghsa,
    severity: advisory.severity,
    lockedVersions: [...new Set(lockedVersions)].sort(),
    mitigated,
    affectedPathCount: advisory.findings.reduce((sum, finding) => sum + finding.paths.length, 0),
  }
}

export function summarizeAudit(report) {
  if (!report || typeof report.advisories !== 'object' || report.advisories === null ||
      Array.isArray(report.advisories) || !report.metadata ||
      typeof report.metadata !== 'object') {
    throw new Error('Unrecognized dependency audit response')
  }
  const advisories = Object.values(report.advisories)
  if (advisories.length > MAX_ADVISORIES) throw new Error('Dependency audit response exceeds supported bounds')
  const counts = auditCounts(report)
  const findings = advisories.map(normalizedAdvisory)
  // pnpm 10 forwards the npm v1 audit response. Its severity totals count
  // affected dependency paths, not distinct advisory IDs or locked versions.
  // Reconcile every path, but never emit provider-controlled path strings.
  const actualCounts = Object.fromEntries(severities.map(level => [
    level, findings.filter(finding => finding.severity === level)
      .reduce((sum, finding) => sum + finding.affectedPathCount, 0),
  ]))
  if (severities.some(level => counts[level] !== actualCounts[level])) {
    throw new Error('Contradictory dependency audit severity counts')
  }
  const mitigated = findings.filter(finding => finding.mitigated).length
  return {
    counts,
    advisoryCount: findings.length,
    mitigatedCount: mitigated,
    unresolvedCount: findings.length - mitigated,
    findings,
  }
}

// The registry reports the original braces version even after pnpm applies our
// depth-limiting patch. Recognize only this exact finding, after independently
// testing the installed dependency. Never suppress a package or severity class.
export function classifyAudit(report) {
  const result = summarizeAudit(report)
  return { mitigated: result.mitigatedCount, unresolved: result.unresolvedCount }
}

function errorSummary(code) {
  return { schemaVersion: 1, status: 'error', error: { code } }
}

function writeSummary(reportPath, summary) {
  if (!reportPath) return
  writeFileSync(reportPath, `${JSON.stringify(summary, null, 2)}\n`, { encoding: 'utf8', mode: 0o600 })
}

function logFinding(finding, logger) {
  logger(`Dependency audit finding: ${JSON.stringify({
    package: finding.package,
    ghsa: finding.ghsa,
    severity: finding.severity,
    lockedVersions: finding.lockedVersions,
    mitigated: finding.mitigated,
  })}`)
}

export function runAudit({
  spawn = spawnSync,
  cwd = root,
  reportPath = process.env.DEPENDENCY_AUDIT_REPORT_PATH,
  logger = message => console.log(message),
} = {}) {
  const fail = (code) => {
    const summary = errorSummary(code)
    writeSummary(reportPath, summary)
    throw new Error(code)
  }

  const regression = spawn(process.execPath, ['--test', 'scripts/ci/braces-depth.test.cjs'], {
    cwd, stdio: 'inherit', timeout: 30_000,
  })
  if (regression.error || regression.status !== 0) fail('Installed braces mitigation regression failed')
  const protoRegression = spawn(process.execPath, ['--test', 'scripts/ci/deepmerge-proto.test.cjs'], {
    cwd, stdio: 'inherit', timeout: 30_000,
  })
  if (protoRegression.error || protoRegression.status !== 0) fail('Installed deepmerge mitigation regression failed')
  const globRegression = spawn(process.execPath, ['--test', 'scripts/ci/glob-brace-ignore.test.cjs'], {
    cwd, stdio: 'inherit', timeout: 30_000,
  })
  if (globRegression.error || globRegression.status !== 0) fail('Installed glob ignore mitigation regression failed')
  const minimatchRegression = spawn(process.execPath, ['--test', 'scripts/ci/minimatch-dos.test.cjs'], {
    cwd, stdio: 'inherit', timeout: 120_000,
  })
  if (minimatchRegression.error || minimatchRegression.status !== 0) fail('Installed minimatch mitigation regression failed')
  const picomatchRegression = spawn(process.execPath, ['--test', 'scripts/ci/picomatch-redos.test.cjs'], {
    cwd, stdio: 'inherit', timeout: 30_000,
  })
  if (picomatchRegression.error || picomatchRegression.status !== 0) fail('Installed picomatch mitigation regression failed')
  // Windows exposes pnpm as a PowerShell/.cmd shim; spawnSync needs a shell to
  // resolve it. CI is Linux, where the plain binary is correct.
  const audit = spawn('pnpm', ['audit', '--json'], {
    cwd,
    encoding: 'utf8',
    timeout: 120_000,
    maxBuffer: 10 * 1024 * 1024,
    shell: process.platform === 'win32',
  })
  if (audit.error || ![0, 1].includes(audit.status)) fail('Dependency registry audit could not complete')
  let result
  try {
    result = summarizeAudit(JSON.parse(audit.stdout))
  } catch {
    fail('Invalid dependency registry audit response')
  }
  const summary = {
    schemaVersion: 1,
    status: result.unresolvedCount === 0 ? 'pass' : 'unresolved',
    counts: result.counts,
    advisoryCount: result.advisoryCount,
    mitigatedCount: result.mitigatedCount,
    unresolvedCount: result.unresolvedCount,
    findings: result.findings,
  }
  writeSummary(reportPath, summary)
  for (const finding of result.findings) logFinding(finding, logger)
  logger(`Dependency audit summary: ${JSON.stringify({
    status: summary.status,
    advisoryCount: summary.advisoryCount,
    mitigatedCount: summary.mitigatedCount,
    unresolvedCount: summary.unresolvedCount,
  })}`)
  return summary
}

export function main(options) {
  const summary = runAudit(options)
  if (summary.unresolvedCount > 0) process.exitCode = 1
  return summary
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  try { main() } catch (error) {
    console.error(error.message)
    process.exitCode = 1
  }
}
