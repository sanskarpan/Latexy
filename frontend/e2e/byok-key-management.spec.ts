import { expect, test, type Page, type Route } from '@playwright/test'
import { installMockWorkboxRegistration } from './helpers/mock-workbox-registration'

const SESSION = {
  session: {
    id: 'byok-session',
    userId: 'byok-owner',
    token: 'byok-session-token',
  },
  user: {
    id: 'byok-owner',
    email: 'owner@example.invalid',
    name: 'BYOK Owner',
  },
} as const

const PROVIDERS = [
  {
    name: 'openai',
    display_name: 'Openai',
    capabilities: {
      max_context_length: 128000,
      supports_streaming: true,
      supports_function_calling: true,
      supports_vision: true,
      cost_per_1k_input_tokens: 0.005,
      cost_per_1k_output_tokens: 0.015,
    },
    available_models: ['gpt-4.1', 'gpt-4o-mini', 'o3-mini'],
    key_format: {
      prefix: 'sk-',
      length: '51 characters',
      example: 'sk-1234567890abcdef...',
      description: "OpenAI API keys start with 'sk-' and are 51 characters long",
    },
  },
  {
    name: 'anthropic',
    display_name: 'Anthropic',
    capabilities: {
      max_context_length: 200000,
      supports_streaming: true,
      supports_function_calling: true,
      supports_vision: true,
      cost_per_1k_input_tokens: 0.003,
      cost_per_1k_output_tokens: 0.015,
    },
    available_models: ['claude-sonnet-4', 'claude-opus-4'],
    key_format: {
      prefix: 'sk-ant-',
      length: 'variable',
      example: 'sk-ant-api03-1234567890abcdef...',
      description: "Anthropic API keys start with 'sk-ant-'",
    },
  },
]

type KeyRecord = {
  id: string
  provider: string
  key_name: string
  is_active: boolean
  last_validated: string | null
  created_at: string
  masked_key: string
}

type MockResponse = { status?: number; body: unknown }

type FixtureOptions = {
  keys?: KeyRecord[]
  features?: Record<string, boolean>
  providersAvailable?: boolean
  keysAvailable?: boolean
  validateResponses?: MockResponse[]
  addResponses?: MockResponse[]
  deleteResponses?: MockResponse[]
}

function existingKey(overrides: Partial<KeyRecord> = {}): KeyRecord {
  return {
    id: 'key-openai-existing',
    provider: 'openai',
    key_name: 'Production OpenAI',
    is_active: true,
    last_validated: '2026-11-20T10:00:00Z',
    created_at: '2026-11-19T10:00:00Z',
    masked_key: 'sk-...****',
    ...overrides,
  }
}

async function fulfillJson(route: Route, body: unknown, status = 200) {
  await route.fulfill({
    status,
    contentType: 'application/json',
    body: JSON.stringify(body),
  })
}

async function installByokFixture(page: Page, options: FixtureOptions = {}) {
  const keys = (options.keys ?? []).map(key => ({ ...key }))
  const features = options.features ?? { d25: true }
  const validateResponses = [...(options.validateResponses ?? [])]
  const addResponses = [...(options.addResponses ?? [])]
  const deleteResponses = [...(options.deleteResponses ?? [])]
  let providersAvailable = options.providersAvailable ?? true
  let keysAvailable = options.keysAvailable ?? true
  const pageErrors: string[] = []
  const requests = {
    session: 0,
    keys: [] as string[],
    providers: [] as string[],
    validate: [] as Array<{ provider: string; api_key: string }>,
    add: [] as Array<{ provider: string; api_key: string; key_name?: string }>,
    delete: [] as string[],
  }

  page.on('pageerror', error => pageErrors.push(error.message))
  await installMockWorkboxRegistration(page)
  await page.addInitScript(() => {
    localStorage.setItem('latexy_onboarding_completed', 'true')
  })

  // New browser contexts may load only the local app shell and the explicitly
  // mocked API routes below. Unexpected network calls fail closed.
  await page.route('**/*', route => {
    const url = new URL(route.request().url())
    const baseOrigin = new URL(test.info().project.use.baseURL!).origin
    if (
      route.request().method() === 'GET'
      && url.origin === baseOrigin
      && !url.pathname.startsWith('/api/')
    ) {
      return route.continue()
    }
    return route.abort()
  })

  await page.route((url) => url.pathname === '/api/auth/get-session', route => {
    requests.session += 1
    return fulfillJson(route, SESSION)
  })
  await page.route((url) => url.pathname === '/api/auth/passkey/list-user-passkeys', route =>
    fulfillJson(route, []),
  )
  await page.route((url) => url.pathname === '/api/referral', route =>
    fulfillJson(route, {
      available: false,
      scope: 'test',
      message: 'Unavailable in synthetic BYOK fixture',
      share_code: null,
      your_attribution: null,
      referral_summary: { total: 0, captured: 0, qualified: 0, reversed: 0 },
      reward_summary: { issued: 0, pending: 0, reversed: 0, issued_extension_days: 0 },
      policy_configured: false,
    }),
  )
  await page.route((url) => url.pathname === '/me' || url.pathname === '/me/preferences', route =>
    fulfillJson(route, {
      id: SESSION.user.id,
      email: SESSION.user.email,
      role: 'user',
      plan: features.d25 ? 'byok' : 'free',
      preferences: { has_onboarded: true, spell_dictionary: [] },
    }),
  )
  await page.route((url) => url.pathname === '/config/entitlements', route =>
    fulfillJson(route, {
      features,
      plan_family: features.d25 ? 'byok' : 'free',
    }),
  )
  await page.route((url) => url.pathname === '/config/feature-flags', route =>
    fulfillJson(route, {}),
  )
  await page.route((url) => url.pathname === '/tenants/resolve-host', route =>
    fulfillJson(route, { tenant: null }),
  )

  await page.route((url) => url.pathname === '/api/byok/providers', route => {
    requests.providers.push(route.request().method())
    if (!providersAvailable) {
      return fulfillJson(route, { detail: 'Provider catalog unavailable' }, 503)
    }
    return fulfillJson(route, {
      success: true,
      providers: PROVIDERS,
      total_count: PROVIDERS.length,
    })
  })

  await page.route((url) => url.pathname === '/api/byok/validate', route => {
    const body = route.request().postDataJSON() as { provider: string; api_key: string }
    requests.validate.push(body)
    const queued = validateResponses.shift()
    if (queued) return fulfillJson(route, queued.body, queued.status ?? 200)
    return fulfillJson(route, {
      valid: true,
      provider: body.provider,
      available_models:
        PROVIDERS.find(provider => provider.name === body.provider)?.available_models ?? [],
      validated_at: '2026-12-01T12:00:00Z',
    })
  })

  await page.route((url) => url.pathname.startsWith('/api/byok/api-keys/'), route => {
    if (route.request().method() !== 'DELETE') {
      return fulfillJson(route, { detail: 'Unsupported method' }, 405)
    }
    const keyId = decodeURIComponent(
      new URL(route.request().url()).pathname.slice('/api/byok/api-keys/'.length),
    )
    requests.delete.push(keyId)
    const queued = deleteResponses.shift()
    if (queued && (queued.status ?? 200) >= 400) {
      return fulfillJson(route, queued.body, queued.status ?? 200)
    }
    const index = keys.findIndex(key => key.id === keyId)
    if (index < 0) return fulfillJson(route, { detail: 'API key not found' }, 404)
    const [removed] = keys.splice(index, 1)
    return fulfillJson(
      route,
      queued?.body ?? {
        success: true,
        message: 'API key deleted successfully',
        provider: removed.provider,
      },
    )
  })

  await page.route((url) => url.pathname === '/api/byok/api-keys', route => {
    const method = route.request().method()
    requests.keys.push(method)
    if (method === 'GET') {
      if (!keysAvailable) return fulfillJson(route, { detail: 'Key list unavailable' }, 503)
      return fulfillJson(route, { success: true, api_keys: keys, total_count: keys.length })
    }
    if (method === 'POST') {
      const body = route.request().postDataJSON() as {
        provider: string
        api_key: string
        key_name?: string
      }
      requests.add.push(body)
      const queued = addResponses.shift()
      if (queued && (queued.status ?? 200) >= 400) {
        return fulfillJson(route, queued.body, queued.status ?? 200)
      }
      const created: KeyRecord = {
        id: `key-added-${keys.length + 1}`,
        provider: body.provider,
        key_name: body.key_name || `${body.provider} key`,
        is_active: true,
        last_validated: '2026-12-01T12:00:00Z',
        created_at: '2026-12-01T12:00:00Z',
        masked_key:
          body.api_key.length > 8
            ? `${body.api_key.slice(0, 3)}...${body.api_key.slice(-4)}`
            : '••••',
      }
      keys.push(created)
      return fulfillJson(
        route,
        queued?.body ?? {
          success: true,
          message: 'API key added',
          key_id: created.id,
          provider: created.provider,
          validated: true,
        },
      )
    }
    return fulfillJson(route, { detail: 'Unsupported method' }, 405)
  })

  await page.routeWebSocket('**/ws/**', socket => socket.close())

  return {
    requests,
    pageErrors,
    keys,
    setProvidersAvailable: (value: boolean) => { providersAvailable = value },
    setKeysAvailable: (value: boolean) => { keysAvailable = value },
  }
}

function providerPanel(page: Page, displayName: string) {
  return page.getByRole('button').filter({
    has: page.getByRole('heading', { name: displayName, exact: true }),
  })
}

function toast(page: Page, text: string) {
  return page.locator('[data-sonner-toast]').filter({ hasText: text })
}

test.use({ serviceWorkers: 'block' })

test.describe('BYOK API key management', () => {
  test('loads existing keys without revealing secrets and shows provider key panels', async ({ page }) => {
    const fixture = await installByokFixture(page, { keys: [existingKey()] })
    await page.goto('/byok')

    await expect(page.getByRole('heading', { level: 1, name: 'API Key Management' })).toBeVisible()
    const card = page.locator('article').filter({ hasText: 'Production OpenAI' })
    await expect(card).toBeVisible()
    await expect(card).toContainText('Provider: openai')
    await expect(card).toContainText('Status: active')
    await expect(card).toContainText('Models: 3')
    await expect(card).toContainText('stored securely')
    await expect(card).toContainText('••••')
    await expect(card).toContainText('Last validated')
    await expect(page.getByRole('heading', { name: 'No API Keys Yet' })).toHaveCount(0)

    const openai = providerPanel(page, 'Openai')
    const anthropic = providerPanel(page, 'Anthropic')
    await expect(openai).toContainText('Your Key')
    await expect(openai).toContainText('3 models')
    await expect(openai).toContainText('128K ctx')
    await expect(anthropic).toContainText('Default')
    await expect(anthropic).toContainText('2 models')
    await expect(anthropic).toContainText('200K ctx')

    await anthropic.click()
    await expect(anthropic).toContainText('Input cost')
    await expect(anthropic).toContainText('$0.0030')
    await expect(anthropic).toContainText('Output cost')
    await expect(anthropic).toContainText('$0.0150')
    await expect(anthropic).toContainText('Available Models')
    await expect(anthropic).toContainText('claude-sonnet-4')
    await expect(anthropic).toContainText("Anthropic API keys start with 'sk-ant-'")
    await expect(anthropic).toContainText('sk-ant-api03-1234567890abcdef...')
    await expect(anthropic).toContainText('Using Default API Key')
    await expect(anthropic).toContainText('Add your own Anthropic key')

    await openai.click()
    await expect(openai).toContainText('Input cost')
    await expect(openai).toContainText('$0.0050')
    await expect(openai).toContainText('gpt-4.1')
    await expect(openai).toContainText("OpenAI API keys start with 'sk-'")
    await expect(openai).not.toContainText('Using Default API Key')

    expect(fixture.requests.keys).toContain('GET')
    expect(fixture.requests.providers.length).toBeGreaterThanOrEqual(2)
    expect(fixture.pageErrors).toEqual([])
  })

  test('validates before saving, keeps the modal on errors, and masks the provider secret', async ({ page }) => {
    const fixture = await installByokFixture(page, {
      validateResponses: [
        { status: 503, body: { detail: 'Provider validation timed out' } },
        { status: 200, body: { valid: false, provider: 'openai', error: 'Incorrect API key provided' } },
        { status: 200, body: { valid: true, provider: 'openai', available_models: ['gpt-4.1'] } },
        { status: 200, body: { valid: true, provider: 'openai', available_models: ['gpt-4.1'] } },
      ],
      addResponses: [{ status: 500, body: { detail: 'Storage unavailable' } }],
    })
    await page.goto('/byok')

    await expect(page.getByRole('heading', { name: 'No API Keys Yet' })).toBeVisible()
    const addKey = page.getByRole('button', { name: 'Add Key', exact: true })
    await expect(addKey).toBeEnabled()
    await addKey.click()

    const dialog = page.getByRole('dialog', { name: 'Add Provider Key' })
    await expect(dialog).toBeVisible()
    await dialog.getByRole('button', { name: 'Validate and Save' }).click()
    await expect(toast(page, 'Provider and API key are required')).toBeVisible()
    expect(fixture.requests.validate).toHaveLength(0)

    await dialog.getByRole('combobox').selectOption('openai')
    await dialog.getByPlaceholder('Friendly key name (optional)').fill('Staging OpenAI')
    const secretInput = dialog.getByPlaceholder('Paste API key')
    const rejectedSecret = 'sk-test-rejected-secret-0001'
    await secretInput.fill(rejectedSecret)
    await expect(secretInput).toHaveAttribute('type', 'password')
    expect(await secretInput.inputValue()).toBe(rejectedSecret)
    expect(await page.locator('body').innerText()).not.toContain(rejectedSecret)

    await dialog.getByRole('button', { name: 'Validate and Save' }).click()
    await expect(toast(page, 'Key validation failed: Provider validation timed out')).toBeVisible()
    expect(fixture.requests.validate).toHaveLength(1)
    expect(fixture.requests.add).toHaveLength(0)
    await expect(dialog).toBeVisible()
    await expect(secretInput).toHaveValue(rejectedSecret)
    await expect(dialog.getByRole('button', { name: 'Validate and Save' })).toBeEnabled()

    await dialog.getByRole('button', { name: 'Validate and Save' }).click()
    await expect(toast(page, 'Key validation failed: Incorrect API key provided')).toBeVisible()
    expect(fixture.requests.validate).toHaveLength(2)
    expect(fixture.requests.add).toHaveLength(0)
    await expect(dialog).toBeVisible()

    const acceptedSecret = 'sk-test-accepted-secret-0002'
    await secretInput.fill(acceptedSecret)
    await dialog.getByRole('button', { name: 'Validate and Save' }).click()
    await expect(toast(page, 'Failed to add API key')).toBeVisible()
    expect(fixture.requests.validate).toHaveLength(3)
    expect(fixture.requests.add).toHaveLength(1)
    await expect(dialog).toBeVisible()
    await expect(secretInput).toHaveValue(acceptedSecret)
    await expect(dialog.getByRole('button', { name: 'Validate and Save' })).toBeEnabled()

    await dialog.getByRole('button', { name: 'Validate and Save' }).click()
    await expect(toast(page, 'API key added')).toBeVisible()
    await expect(dialog).toHaveCount(0)
    expect(fixture.requests.validate).toHaveLength(4)
    expect(fixture.requests.add).toHaveLength(2)
    expect(fixture.requests.validate.map(request => request.api_key)).toEqual([
      rejectedSecret,
      rejectedSecret,
      acceptedSecret,
      acceptedSecret,
    ])
    expect(fixture.requests.add[0]).toEqual({
      provider: 'openai',
      api_key: acceptedSecret,
      key_name: 'Staging OpenAI',
    })

    const addedCard = page.locator('article').filter({ hasText: 'Staging OpenAI' })
    await expect(addedCard).toBeVisible()
    await expect(addedCard).toContainText('Provider: openai')
    await expect(addedCard).toContainText('Status: active')
    await expect(addedCard).toContainText('Models: 3')
    await expect(addedCard).toContainText('stored securely')
    await expect(providerPanel(page, 'Openai')).toContainText('Your Key')
    expect(fixture.requests.keys.filter(method => method === 'GET').length).toBeGreaterThanOrEqual(2)
    expect(await page.locator('body').innerText()).not.toContain(rejectedSecret)
    expect(await page.locator('body').innerText()).not.toContain(acceptedSecret)
    expect(fixture.pageErrors).toEqual([])
  })

  test('removes a key only after confirmation, recovers from failure, and restores the default provider badge', async ({ page }) => {
    const fixture = await installByokFixture(page, {
      keys: [existingKey()],
      deleteResponses: [{ status: 500, body: { detail: 'Delete failed' } }],
    })
    await page.goto('/byok')

    const card = page.locator('article').filter({ hasText: 'Production OpenAI' })
    await expect(card).toBeVisible()
    await expect(providerPanel(page, 'Openai')).toContainText('Your Key')

    let cancelMessage = ''
    page.once('dialog', async dialog => {
      cancelMessage = dialog.message()
      await dialog.dismiss()
    })
    await card.getByRole('button', { name: 'Delete', exact: true }).click()
    expect(cancelMessage).toBe('Delete this API key?')
    await expect(card).toBeVisible()
    expect(fixture.requests.delete).toHaveLength(0)

    let failedMessage = ''
    page.once('dialog', async dialog => {
      failedMessage = dialog.message()
      await dialog.accept()
    })
    await card.getByRole('button', { name: 'Delete', exact: true }).click()
    expect(failedMessage).toBe('Delete this API key?')
    await expect(toast(page, 'Failed to delete API key')).toBeVisible()
    await expect(card).toBeVisible()
    expect(fixture.requests.delete).toEqual(['key-openai-existing'])

    page.once('dialog', async dialog => {
      await dialog.accept()
    })
    await card.getByRole('button', { name: 'Delete', exact: true }).click()
    await expect(toast(page, 'API key deleted')).toBeVisible()
    await expect(page.getByRole('heading', { name: 'No API Keys Yet' })).toBeVisible()
    await expect(card).toHaveCount(0)
    expect(fixture.requests.delete).toEqual(['key-openai-existing', 'key-openai-existing'])

    const openai = providerPanel(page, 'Openai')
    await expect(openai).toContainText('Default')
    await openai.click()
    await expect(openai).toContainText('Using Default API Key')
    expect(fixture.pageErrors).toEqual([])
  })

  test('reports key and provider load failures with explicit retry actions', async ({ page }) => {
    const fixture = await installByokFixture(page, {
      keys: [existingKey()],
      keysAvailable: false,
      providersAvailable: false,
    })
    await page.goto('/byok')

    const keysAlert = page.getByRole('alert').filter({ hasText: 'Failed to fetch API keys' })
    const providersAlert = page.getByRole('alert').filter({ hasText: 'Failed to fetch providers' })
    await expect(keysAlert).toBeVisible()
    await expect(providersAlert).toBeVisible()
    await expect(page.getByRole('heading', { name: 'No API Keys Yet' })).toHaveCount(0)
    const addKey = page.getByRole('button', { name: 'Add Key', exact: true })
    await expect(addKey).toBeDisabled()

    fixture.setKeysAvailable(true)
    await keysAlert.getByRole('button', { name: 'Retry keys' }).click()
    await expect(page.locator('article').filter({ hasText: 'Production OpenAI' })).toBeVisible()
    await expect(keysAlert).toHaveCount(0)

    fixture.setProvidersAvailable(true)
    await providersAlert.getByRole('button', { name: 'Retry providers' }).click()
    await expect(providersAlert).toHaveCount(0)
    await expect(addKey).toBeEnabled()
    expect(fixture.pageErrors).toEqual([])
  })

  test('keeps existing key revocation reachable when adding is unavailable', async ({ page }) => {
    const fixture = await installByokFixture(page, {
      keys: [existingKey()],
      features: {},
    })
    await page.goto('/byok')

    const card = page.locator('article').filter({ hasText: 'Production OpenAI' })
    await expect(card).toBeVisible()
    await expect(page.getByRole('button', { name: 'Add Key', exact: true })).toHaveCount(0)
    const deleteButton = card.getByRole('button', { name: 'Delete', exact: true })
    await expect(deleteButton).toBeEnabled()

    page.once('dialog', async dialog => {
      await dialog.accept()
    })
    await deleteButton.click()
    await expect(toast(page, 'API key deleted')).toBeVisible()
    await expect(page.getByRole('heading', { name: 'No API Keys Yet' })).toBeVisible()
    expect(fixture.requests.delete).toEqual(['key-openai-existing'])
    expect(fixture.pageErrors).toEqual([])
  })
})
