import { describe, expect, it } from 'vitest'
import { apiClient, setApiBaseUrl } from '../api/client'

const LIVE_URL = (globalThis as any).process?.env?.LIVE_BACKEND_URL || ''

describe.runIf(Boolean(LIVE_URL))('Live Seed Backend Cross-Stack Contract via real client.ts (AC-14 / [P1-8])', () => {
  it('exercises all 7 business page queries, filters, detail views, SOP backlinks, and Page 8 OpenAPI schema against live backend', async () => {
    setApiBaseUrl(LIVE_URL)

    // Seed demo dataset via Page 7 Settings API
    const seedRes = await apiClient.loadDemoData()
    expect(seedRes.status).toBe('loaded')

    // Page 1: Dashboard
    const dash = await apiClient.getDashboard(true)
    expect(dash.platforms.map((p) => p.platform)).toEqual(['douyin', 'xhs', 'youtube'])
    expect(dash.summary.total_creators).toBeGreaterThanOrEqual(3)
    expect(dash.recent_booms.length).toBeGreaterThan(0)
    expect(dash.recent_booms[0].cover_proxy_url).toMatch(/^\/api\/v1\/media\/covers\/\d+$/)

    // Page 2: Boom Feed filtering & sorting
    const t3Feed = await apiClient.listWorks({ grade: 'T3', life: '长青', sort_by: 'r_value', include_demo: true })
    expect(t3Feed.items.length).toBeGreaterThanOrEqual(1)
    const targetWork = t3Feed.items[0]
    expect(targetWork.grade).toBe('T3')

    // Page 3: Work Detail (metric unit, frozen evidence snapshot, L1, L2, transcript)
    const workDetail = await apiClient.getWorkDetail(targetWork.id)
    expect(workDetail.work.id).toBe(targetWork.id)
    expect(workDetail.metric_unit_label.length).toBeGreaterThan(0)
    expect(workDetail.frozen_snapshot.is_frozen).toBe(true)
    expect(workDetail.frozen_snapshot.frozen_baseline).toBeGreaterThan(0)
    expect(workDetail.l1_analysis?.result.life).toBe('长青')
    expect(workDetail.l2_analysis?.result.hook.length).toBeGreaterThan(0)

    // Page 4 & 5: Creators list filter & Creator Detail
    const creators = await apiClient.listCreators({ platform: targetWork.platform, include_demo: true })
    expect(creators.items.length).toBeGreaterThanOrEqual(1)
    const cDetail = await apiClient.getCreatorDetail(creators.items[0].id)
    expect(cDetail.creator.id).toBe(creators.items[0].id)
    expect(cDetail.current_baseline.baseline).toBeGreaterThanOrEqual(1.0)
    expect(cDetail.works.length).toBeGreaterThan(0)

    // Page 6: SOP Library filter & source_works backlink resolution
    const sops = await apiClient.listSops({ life: '长青', include_demo: true })
    expect(sops.items.length).toBeGreaterThanOrEqual(1)
    const firstSop = sops.items[0]
    expect(firstSop.source_works.length).toBeGreaterThanOrEqual(1)
    expect(firstSop.source_works[0].work_available).toBe(true)
    const backlinkedWork = await apiClient.getWorkDetail(firstSop.source_works[0].work_id)
    expect(backlinkedWork.work.id).toBe(firstSop.source_works[0].work_id)

    // Page 7: Settings read (zero secret leak, boolean readiness flags)
    const settings = await apiClient.getSettings()
    expect(settings.config.scan_schedule.douyin).toBe('20:00')
    expect(typeof settings.credentials_ready.worker_token_configured).toBe('boolean')

    // Page 8: API Docs linked `/api/v1/openapi.json` schema verification
    const openapi = await apiClient.getOpenApiSchema()
    expect(openapi.paths).toBeDefined()
    expect(openapi.paths['/api/v1/worker/l2/claim']).toBeDefined()
    expect(openapi.paths['/api/v1/worker/l2/{queue_id}/submit']).toBeDefined()
    expect(openapi.paths['/api/v1/worker/l2/{queue_id}/fail']).toBeDefined()
    expect(openapi.paths['/api/v1/sync/import']).toBeDefined()
    expect(openapi.paths['/api/v1/sync/creators']).toBeDefined()
    expect(openapi.paths['/api/v1/sync/works']).toBeDefined()
    expect(openapi.paths['/api/v1/sync/transcripts']).toBeDefined()
  })
})
