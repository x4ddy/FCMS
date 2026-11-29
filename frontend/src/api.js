const api = '/api/v1'
let activeAccessToken = null
let accessTokenListener = () => {}
let refreshPromise = null

const REFRESH_TIMEOUT = 15000

export class ApiError extends Error {
  constructor(status, message, detail = null) {
    super(message)
    this.status = status
    this.code = detail?.code
    this.detail = detail
  }
}

function publishAccessToken(token, user) {
  activeAccessToken = token
  accessTokenListener(token, user)
}

export function onAccessTokenChanged(listener) {
  accessTokenListener = listener
  return () => { accessTokenListener = () => {} }
}

export function currentAccessToken() {
  return activeAccessToken
}

export function clearAccessToken() {
  publishAccessToken(null)
}

/** Whose access token this is. Only used to refuse sending one person's changes as another. */
function tokenOwner(token) {
  try { return JSON.parse(atob(token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/'))).sub } catch { return null }
}

/** A refresh token works once, so two tabs must not use the same one. */
function oneTabAtATime(action) {
  return globalThis.navigator?.locks ? navigator.locks.request('familycart:refresh', action) : action()
}

async function requestRefreshedSession() {
  const response = await fetch(`${api}/sessions/refresh`, {
    method: 'POST', credentials: 'include', cache: 'no-store', signal: AbortSignal.timeout(REFRESH_TIMEOUT),
  })
  const data = await response.json().catch(() => null)
  if (!response.ok || !data?.access_token) {
    // Only a definite "no" ends the session. A server problem is not a verdict.
    if (response.status === 401) publishAccessToken(null)
    throw new ApiError(response.status, typeof data?.detail === 'string' ? data.detail : 'Your session ended.')
  }
  publishAccessToken(data.access_token, data.user)
  return data
}

export function restoreSession() {
  if (refreshPromise) return refreshPromise
  refreshPromise = oneTabAtATime(requestRefreshedSession).finally(() => { refreshPromise = null })
  return refreshPromise
}

export async function refreshAccessToken() {
  return (await restoreSession()).access_token
}

async function request(path, { token, method = 'GET', body, retry = true, signal, idempotencyKey, keepalive, owner } = {}) {
  const headers = {}
  const bearer = token ? (activeAccessToken || token) : null
  if (owner && tokenOwner(bearer) !== owner) throw new ApiError(401, 'This change belongs to another account.')
  if (bearer) headers.Authorization = `Bearer ${bearer}`
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  if (idempotencyKey) headers['Idempotency-Key'] = idempotencyKey
  const response = await fetch(path, {
    method, headers, body: JSON.stringify(body), cache: 'no-store', credentials: 'include', signal, keepalive,
  })
  if (response.status === 401 && token && retry) {
    signal?.throwIfAborted()
    const refreshedToken = await refreshAccessToken()
    return request(path, { token: refreshedToken, method, body, retry: false, signal, idempotencyKey, keepalive, owner })
  }
  if (response.status === 204) return

  const data = await response.json().catch(() => null)
  if (!response.ok || data === null) {
    const detail = data?.detail
    const error = new ApiError(response.status, errorMessage(detail, response.status), detail)
    error.retryAfter = retryAfterSeconds(response.headers?.get?.('Retry-After'))
    throw error
  }
  return data
}

export function retryAfterSeconds(value, now = Date.now()) {
  if (!value) return 0
  const seconds = Number(value)
  if (Number.isFinite(seconds)) return Math.max(0, seconds)
  const date = Date.parse(value)
  return Number.isNaN(date) ? 0 : Math.max(0, (date - now) / 1000)
}

export function childCodeRequestUnconfirmed(error) {
  return error instanceof TypeError || error?.name === 'TimeoutError' || [502, 503, 504].includes(error?.status)
}

/** A readable message from an error response: plain text, {message}, or FastAPI's 422 validation list. */
function errorMessage(detail, status) {
  if (typeof detail === 'string') return detail
  if (detail?.message) return detail.message
  if (Array.isArray(detail) && detail.length > 0) {
    const [first] = detail
    const field = Array.isArray(first.loc) ? first.loc.filter((part) => part !== 'body').join('.') : ''
    return field ? `${field}: ${first.msg}` : String(first.msg ?? `Request failed (${status}).`)
  }
  if (status === 422) return 'The server did not accept this request. Try reloading the page.'
  return `Request failed (${status}).`
}

export async function signInWithGoogle(credential, dateOfBirth) {
  const session = await request(`${api}/auth/google`, {
    method: 'POST', body: { credential, date_of_birth: dateOfBirth },
  })
  publishAccessToken(session.access_token)
  return session
}

export async function signInWithChildCode(code, displayName) {
  // A lost response can be retried in this tab, including after a reload.
  const storageKey = 'familycart:child-signin-attempt'
  const key = sessionStorage.getItem(storageKey) || crypto.randomUUID()
  sessionStorage.setItem(storageKey, key)
  const session = await request(`${api}/auth/child`, {
    method: 'POST', idempotencyKey: key, body: { code, display_name: displayName || undefined },
  })
  sessionStorage.removeItem(storageKey)
  publishAccessToken(session.access_token)
  return session
}

export function googleConfiguration() {
  return request(`${api}/auth/google/config`)
}

export async function logoutSession(token) {
  try {
    await request(`${api}/sessions/logout`, { token, method: 'POST', retry: false })
  } catch (error) {
    // 401: the session has already ended. Anything else: it may still be active.
    if (error.status !== 401) {
      throw new ApiError(error.status ?? 0, 'Sign-out could not be completed, so you are still signed in. Try again.')
    }
  }
  publishAccessToken(null)
}

function addressApi(token, path) {
  const addressPath = (id) => `${path}/${encodeURIComponent(id)}`
  return {
    addresses: () => request(path, { token }),
    createAddress: (address) => request(path, { token, method: 'POST', body: address }),
    deleteAddress: (id) => request(addressPath(id), { token, method: 'DELETE' }),
    updateAddressPin: (id, pin) => request(addressPath(id), { token, method: 'PATCH', body: pin }),
    resolveAddress: (id, signal) => request(`${addressPath(id)}/resolve-store`, { token, method: 'POST', signal }),
    ...mapsApi(token),
  }
}

function mapsApi(token) {
  return {
    mapStores: (signal) => request(`${api}/maps/stores`, { token, signal }),
    previewPin: (pin, signal) => request(`${api}/maps/resolve`, { token, method: 'POST', body: pin, signal }),
  }
}

/** Shopping lists. My lists and household lists share one shape under different paths. */
function listApi(token, lists) {
  const listPath = (id) => `${lists}/${encodeURIComponent(id)}`
  return {
    lists: () => request(lists, { token }),
    createList: (name) => request(lists, { token, method: 'POST', body: { name } }),
    list: (id) => request(listPath(id), { token }),
    renameList: (id, name) => request(listPath(id), { token, method: 'PATCH', body: { name } }),
    deleteList: (id) => request(listPath(id), { token, method: 'DELETE' }),
    addListItem: (id, item) => request(`${listPath(id)}/items`, { token, method: 'POST', body: item }),
    addListItems: (id, items) => request(`${listPath(id)}/items/bulk`, { token, method: 'POST', body: { items } }),
    changeList: (id, changes) => request(`${listPath(id)}/changes`, { token, method: 'POST', body: changes }),
    updateListItem: (id, itemId, changes) => request(`${listPath(id)}/items/${encodeURIComponent(itemId)}`, {
      token, method: 'PATCH', body: changes,
    }),
    deleteListItem: (id, itemId) => request(`${listPath(id)}/items/${encodeURIComponent(itemId)}`, {
      token, method: 'DELETE',
    }),
    clearCheckedItems: (id) => request(`${listPath(id)}/items/clear-checked`, { token, method: 'POST' }),
    moveListToCart: (id, target, itemIds, householdId, idempotencyKey) => request(`${listPath(id)}/move-to-cart`, {
      token, method: 'POST', idempotencyKey, body: { target, item_ids: itemIds, ...(householdId ? { household_id: householdId } : {}) },
    }),
  }
}

export function accountApi(token) {
  if (token) activeAccessToken = token
  return {
    ...mapsApi(token),
    households: () => request(`${api}/households`, { token }),
    createHousehold: (name, displayName, address) => request(`${api}/households`, {
      token, method: 'POST', body: { name, display_name: displayName, address },
    }),
    acceptInvitation: (invitationCode, displayName, address) => request(`${api}/household-invitations/accept`, {
      token, method: 'POST', body: { invitation_code: invitationCode, display_name: displayName, address },
    }),
    ...listApi(token, `${api}/my-lists`),
    products: () => request(`${api}/products`, { token }),
    saveUsername: (displayName, owner) => request(`${api}/auth/profile`, {
      token, owner, method: 'PATCH', body: { display_name: displayName },
    }),
    saveAge: (dateOfBirth) => request(`${api}/auth/age`, {
      token, method: 'POST', body: { date_of_birth: dateOfBirth },
    }),
    quote: (body) => request(`${api}/checkout/quotes`, { token, method: 'POST', body }),
    placeOrder: (body, idempotencyKey) => request(`${api}/checkout/orders`, {
      token, method: 'POST', body, idempotencyKey,
    }),
    order: (id, signal) => request(`${api}/orders/${encodeURIComponent(id)}`, { token, signal }),
    orders: (before, signal) => request(
      before ? `${api}/orders?${new URLSearchParams({ before })}` : `${api}/orders`, { token, signal },
    ),
  }
}

export function householdApi(token, householdId) {
  if (token) activeAccessToken = token
  const household = `${api}/households/${encodeURIComponent(householdId)}`
  const carts = `${household}/carts`
  const cartPath = (id) => `${carts}/${encodeURIComponent(id)}`
  const contributionPath = (id, sku) => `${cartPath(id)}/items/${encodeURIComponent(sku)}/contributions`
  return {
    ...addressApi(token, `${household}/addresses`),
    carts: () => request(carts, { token }),
    create: (name, adultsOnly, options) => request(carts, {
      token, method: 'POST', body: { name, adults_only: adultsOnly }, ...options,
    }),
    capabilities: () => request(`${household}/capabilities`, { token }),
    // The pending keys are answered in `applied`, read in the same moment as the contents.
    cart: (id, pending = []) => request(
      pending.length > 0 ? `${cartPath(id)}?${new URLSearchParams({ pending })}` : cartPath(id), { token },
    ),
    cartInventory: (id, signal) => request(`${cartPath(id)}/inventory`, { token, signal }),
    setCartStore: (id, addressId) => request(`${cartPath(id)}/inventory-store`, {
      token, method: 'PUT', body: { kind: 'household', address_id: addressId },
    }),
    startCheckout: async (id, idempotencyKey, owner) => {
      const send = () => request(`${cartPath(id)}/checkout`, {
        token, owner, method: 'POST', idempotencyKey, signal: AbortSignal.timeout(REFRESH_TIMEOUT),
      })
      try {
        return await send()
      } catch (error) {
        if (error.status && ![408, 500, 502, 503, 504].includes(error.status)) throw error
        const delay = Math.max(250 + Math.random() * 350, (error.retryAfter || 0) * 1000)
        await new Promise((resolve) => setTimeout(resolve, delay))
        return send()
      }
    },
    renewCheckout: (id, idempotencyKey, owner) => request(`${cartPath(id)}/checkout?renew=true`, {
      token, owner, method: 'POST', idempotencyKey, signal: AbortSignal.timeout(REFRESH_TIMEOUT),
    }),
    // keepalive lets this finish while the page is closing.
    leaveCheckout: (id, idempotencyKey, owner) => request(`${cartPath(id)}/checkout`, {
      token, owner, method: 'DELETE', idempotencyKey, keepalive: true,
    }),
    leave: () => request(`${household}/leave`, { token, method: 'POST' }),
    deleteHousehold: () => request(household, { token, method: 'DELETE' }),
    memberRequests: () => request(`${household}/member-requests`, { token }),
    requestMember: (name, note) => request(`${household}/member-requests`, { token, method: 'POST', body: { name, note } }),
    decideMemberRequest: (id, approved) => request(`${household}/member-requests/${encodeURIComponent(id)}`, {
      token, method: 'PUT', body: { approved },
    }),
    requestedInvitation: (id) => request(`${household}/member-requests/${encodeURIComponent(id)}/invitation`, { token, method: 'POST' }),
    deleteCart: (id) => request(cartPath(id), { token, method: 'DELETE' }),
    members: () => request(`${household}/members?include_roles=true`, { token }),
    transferHouseholdOwnership: (memberId) => request(
      `${household}/members/${encodeURIComponent(memberId)}/primary`, { token, method: 'PUT' },
    ),
    revokeMember: (id) => request(`${household}/members/${encodeURIComponent(id)}`, { token, method: 'DELETE' }),
    createChildCode: async (memberId, idempotencyKey) => {
      const owner = tokenOwner(token)
      const send = () => request(`${household}/child-codes`, {
        token, owner, method: 'POST', body: { member_id: memberId }, idempotencyKey, signal: AbortSignal.timeout(REFRESH_TIMEOUT),
      })
      try {
        return await send()
      } catch (error) {
        if (!childCodeRequestUnconfirmed(error) || error.retryAfter > 5) throw error
        await new Promise((resolve) => setTimeout(resolve, Math.max(500, (error.retryAfter || 0) * 1000)))
        return send()
      }
    },
    createInvitation: () => request(`${household}/invitations`, { token, method: 'POST' }),
    grants: (id) => request(`${cartPath(id)}/grants?include_creator=true`, { token }),
    changeGrant: (id, member, grant) => request(`${cartPath(id)}/grants/${encodeURIComponent(member)}`, {
      token, method: grant ? 'PUT' : 'DELETE',
    }),
    // What this household allows, which depends on whether the primary approved the caller's age.
    products: () => request(`${api}/products?${new URLSearchParams({ household_id: householdId })}`, { token }),
    decideAge: (memberId, approved) => request(`${household}/members/${encodeURIComponent(memberId)}/age`, {
      token, method: 'PUT', body: { approved },
    }),
    ...listApi(token, `${household}/lists`),
    setQuantity: (id, sku, quantity) => request(`${contributionPath(id, sku)}/me`, {
      token, method: 'PUT', body: { quantity },
    }),
    adjustQuantity: (id, sku, delta) => request(`${contributionPath(id, sku)}/me`, {
      token, method: 'PATCH', body: { delta },
    }),
    adjustSharedQuantity: (id, sku, delta, options) => request(`${cartPath(id)}/items/${encodeURIComponent(sku)}`, {
      token, method: 'PATCH', body: { delta }, ...options,
    }),
    removeSharedItem: (id, sku, options) => request(`${cartPath(id)}/items/${encodeURIComponent(sku)}`, {
      token, method: 'DELETE', ...options,
    }),
    removeContribution: (id, sku, contributor) => request(`${contributionPath(id, sku)}/${encodeURIComponent(contributor)}`, {
      token, method: 'DELETE',
    }),
  }
}

function liveSocketUrl(path) {
  const url = new URL(path, import.meta.env?.VITE_FAMILYCART_API_ORIGIN || window.location.href)
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
  return url
}

export function connectLists(token, householdId) {
  const url = liveSocketUrl(`${api}/households/${encodeURIComponent(householdId)}/lists/live`)
  const socket = new WebSocket(url)
  socket.addEventListener('open', () => socket.send(JSON.stringify({ token: activeAccessToken || token })))
  return socket
}

export function connectCarts(token, householdId, cartId, pending = () => []) {
  const household = `${api}/households/${encodeURIComponent(householdId)}`
  const url = liveSocketUrl(`${household}/live`)
  if (cartId) url.searchParams.set('cart_id', cartId)
  const socket = new WebSocket(url)
  socket.addEventListener('open', () => socket.send(JSON.stringify({ token: activeAccessToken || token, pending: pending() })))
  return socket
}
