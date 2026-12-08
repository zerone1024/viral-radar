import type {
  CreatorDetailResponse,
  CreatorItem,
  DashboardResponse,
  SettingsViewResponse,
  SopItem,
  WorkDetailResponse,
  WorkItem,
} from './types'

export class ApiClientError extends Error {
  status: number
  detail: any

  constructor(status: number, detail: any) {
    super(typeof detail === 'string' ? detail : JSON.stringify(detail))
    this.status = status
    this.detail = detail
  }
}

let _apiBaseUrl = ''

/** Allow cross-stack contract tests to bind a live seed backend URL while browser uses same-origin '' */
export function setApiBaseUrl(baseUrl: string): void {
  _apiBaseUrl = baseUrl.replace(/\/+$/, '')
}

export function getApiBaseUrl(): string {
  return _apiBaseUrl
}

function buildQuery(params: Record<string, any>): string {
  const sp = new URLSearchParams()
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null && v !== '') {
      sp.set(k, String(v))
    }
  }
  const qs = sp.toString()
  return qs ? `?${qs}` : ''
}

async function requestJson<T>(path: string, init?: RequestInit): Promise<T> {
  const headers: Record<string, string> = {
    Accept: 'application/json',
    ...((init?.headers as Record<string, string>) || {}),
  }
  if (init?.body && !headers['Content-Type']) {
    headers['Content-Type'] = 'application/json'
  }
  const resp = await fetch(`${_apiBaseUrl}${path}`, {
    ...init,
    headers,
  })
  const text = await resp.text()
  let data: any = null
  if (text) {
    try {
      data = JSON.parse(text)
    } catch {
      data = { detail: text }
    }
  }
  if (!resp.ok) {
    throw new ApiClientError(resp.status, data?.detail ?? data ?? resp.statusText)
  }
  return data as T
}

export const apiClient = {
  getHealth: () => requestJson<{ status: string }>('/api/v1/health'),

  getOpenApiSchema: () => requestJson<Record<string, any>>('/api/v1/openapi.json'),

  getDashboard: (includeDemo = true) =>
    requestJson<DashboardResponse>(`/api/v1/dashboard${buildQuery({ include_demo: includeDemo })}`),

  triggerScan: (scope = 'all') =>
    requestJson<{ scan_id: number; scope: string; status: string; deduplicated: boolean }>(
      '/api/v1/scans/trigger',
      { method: 'POST', body: JSON.stringify({ scope }) }
    ),

  listScans: (limit = 20) =>
    requestJson<{ items: Array<Record<string, any>> }>(`/api/v1/scans${buildQuery({ limit })}`),

  listCreators: (params: {
    platform?: string
    is_active?: boolean
    include_demo?: boolean
    q?: string
    page?: number
    page_size?: number
  } = {}) =>
    requestJson<{ total: number; page: number; page_size: number; items: CreatorItem[] }>(
      `/api/v1/creators${buildQuery(params)}`
    ),

  createCreator: (payload: {
    platform: string
    platform_id: string
    name?: string
    followers?: number
    profile_url?: string
    notes?: string
  }) =>
    requestJson<CreatorItem>('/api/v1/creators', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  importCreators: (items: Array<Record<string, any>>, isDemo = false) =>
    requestJson<{ created: number; updated: number; total: number }>('/api/v1/creators/import', {
      method: 'POST',
      body: JSON.stringify({ items, is_demo: isDemo }),
    }),

  getCreatorDetail: (creatorId: number) =>
    requestJson<CreatorDetailResponse>(`/api/v1/creators/${creatorId}`),

  updateCreator: (creatorId: number, payload: Record<string, any>) =>
    requestJson<CreatorItem>(`/api/v1/creators/${creatorId}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),

  getCreatorDeletePreview: (creatorId: number) =>
    requestJson<{
      creator_id: number
      creator_name: string
      platform: string
      ordinary_works_to_delete: number
      protected_works_to_preserve: number
      sops_deleted: number
    }>(`/api/v1/creators/${creatorId}/delete-preview`),

  deleteCreator: (creatorId: number) =>
    requestJson<{
      deleted_creator_id: number
      deleted_ordinary_works: number
      preserved_protected_works: number
    }>(`/api/v1/creators/${creatorId}?confirm=true`, { method: 'DELETE' }),

  listWorks: (params: {
    platform?: string
    grade?: string
    booms_only?: boolean
    life?: string
    creator_id?: number
    include_demo?: boolean
    q?: string
    sort_by?: string
    sort_order?: string
    page?: number
    page_size?: number
  } = {}) =>
    requestJson<{ total: number; page: number; page_size: number; items: WorkItem[] }>(
      `/api/v1/works${buildQuery(params)}`
    ),

  importWorks: (payload: Record<string, any>) =>
    requestJson<Record<string, any>>('/api/v1/works/import', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  getWorkDetail: (workId: number) =>
    requestJson<WorkDetailResponse>(`/api/v1/works/${workId}`),

  regradeWork: (workId: number) =>
    requestJson<WorkDetailResponse>(`/api/v1/works/${workId}/regrade`, { method: 'POST' }),

  triggerWorkL1: (workId: number) =>
    requestJson<Record<string, any>>(`/api/v1/works/${workId}/analyze/l1`, { method: 'POST' }),

  triggerWorkL2: (workId: number) =>
    requestJson<Record<string, any>>(`/api/v1/works/${workId}/analyze/l2`, { method: 'POST' }),

  saveManualTranscript: (workId: number, content: string, language = 'zh') =>
    requestJson<Record<string, any>>(`/api/v1/works/${workId}/transcript`, {
      method: 'PUT',
      body: JSON.stringify({ content, language }),
    }),

  triggerTranscriptExtract: (workId: number, forceOverwriteManual = false) =>
    requestJson<Record<string, any>>(`/api/v1/works/${workId}/transcript/extract`, {
      method: 'POST',
      body: JSON.stringify({ force_overwrite_manual: forceOverwriteManual }),
    }),

  listSops: (params: {
    life?: string
    platform?: string
    category?: string
    q?: string
    include_demo?: boolean
    evergreen_first?: boolean
  } = {}) =>
    requestJson<{ total: number; items: SopItem[] }>(`/api/v1/sop${buildQuery(params)}`),

  createSop: (payload: Record<string, any>) =>
    requestJson<SopItem>('/api/v1/sop', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  updateSop: (sopId: number, payload: Record<string, any>) =>
    requestJson<SopItem>(`/api/v1/sop/${sopId}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),

  deleteSop: (sopId: number) =>
    requestJson<{ deleted: boolean; sop_id: number }>(`/api/v1/sop/${sopId}`, {
      method: 'DELETE',
    }),

  getSettings: () => requestJson<SettingsViewResponse>('/api/v1/settings'),

  updateSettings: (payload: Record<string, any>) =>
    requestJson<SettingsViewResponse>('/api/v1/settings', {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),

  confirmL1Pricing: (payload: {
    base_url: string
    model: string
    pricing_mode: 'token' | 'fixed'
    price_in_per_1m?: string | null
    price_out_per_1m?: string | null
    fixed_call_cost_usd?: string | null
  }) =>
    requestJson<SettingsViewResponse>('/api/v1/settings/l1/confirm-pricing', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  loadDemoData: () =>
    requestJson<Record<string, any>>('/api/v1/settings/demo/load', { method: 'POST' }),

  getClearDemoPreview: () =>
    requestJson<{
      demo_creators_to_delete: number
      demo_works_to_delete: number
      protected_demo_works_to_preserve: number
      demo_sops_to_delete: number
    }>('/api/v1/settings/demo/clear-preview'),

  clearDemoData: () =>
    requestJson<Record<string, number>>('/api/v1/settings/demo/clear?confirm=true', {
      method: 'POST',
    }),
}
