/** Recovery, account security and baseline document access remain available offline.
 * Keep this deliberately small and aligned with the server's immutable registry.
 */
export const BASELINE_FEATURES = new Set([
  'a01', 'a02', 'a03', 'a04', 'a05', 'a06', 'a07', 'a08',
  'c02', 'c03', 'c04', 'c06', 'c08', 'c09', 'c10', 'c11', 'c15', 'c17',
  'c18', 'c19', 'c24', 'c25', 'c26',
  'e13', 'h10', 'h11', 'h12', 'h13', 'i04',
])

export function isFeatureAllowed(features: Record<string, boolean>, featureKey: string): boolean {
  if (BASELINE_FEATURES.has(featureKey)) return true
  return Object.prototype.hasOwnProperty.call(features, featureKey) && features[featureKey] === true
}

export function parseEffectiveFeatures(value: unknown): Record<string, boolean> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error('Feature availability response is invalid')
  }
  const features: Record<string, boolean> = Object.create(null)
  for (const [key, enabled] of Object.entries(value)) {
    if (typeof enabled !== 'boolean') throw new Error('Feature availability response is invalid')
    features[key] = enabled
  }
  return features
}
