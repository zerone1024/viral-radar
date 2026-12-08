import { describe, expect, it, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { routes } from '../router'
import GradeBadge from '../components/GradeBadge.vue'
import CoverImage from '../components/CoverImage.vue'
import ApiDocsView from '../views/ApiDocsView.vue'
import DashboardView from '../views/DashboardView.vue'
import SettingsView from '../views/SettingsView.vue'
import WorkDetailView from '../views/WorkDetailView.vue'
import { isSafePlatformWorkUrl } from '../utils/format'
import { createDevProxyRules } from '../utils/devProxyRules'

describe('Frontend 8-Page & Restrained Visual Spec (AC-14)', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
  })

  it('registers all 8 required routes cleanly', () => {
    const paths = routes.map((r) => r.path)
    expect(paths).toEqual([
      '/',
      '/boom',
      '/works/:id',
      '/creators',
      '/creators/:id',
      '/sop',
      '/settings',
      '/api-docs',
    ])
  })

  it('applies saturated accent colors ONLY to T3 (red), T2 (orange), T1 (amber) and neutral zinc to low_quality/ordinary', () => {
    const t3 = mount(GradeBadge, { props: { grade: 'T3' } })
    const t2 = mount(GradeBadge, { props: { grade: 'T2' } })
    const t1 = mount(GradeBadge, { props: { grade: 'T1' } })
    const lq = mount(GradeBadge, { props: { grade: 'low_quality' } })
    const ord = mount(GradeBadge, { props: { grade: 'ordinary' } })

    expect(t3.classes().join(' ')).toContain('text-red-600')
    expect(t2.classes().join(' ')).toContain('text-orange-600')
    expect(t1.classes().join(' ')).toContain('text-amber-700')
    expect(lq.classes().join(' ')).toContain('text-zinc-600')
    expect(ord.classes().join(' ')).toContain('text-zinc-600')
  })

  it('routes all work covers exclusively through /api/v1/media/covers/{work_id}', () => {
    const wrapper = mount(CoverImage, { props: { workId: 42, alt: '测试封面' } })
    const img = wrapper.find('img')
    expect(img.exists()).toBe(true)
    expect(img.attributes('src')).toBe('/api/v1/media/covers/42')
  })

  it('renders ApiDocsView (/api-docs) with Worker API, lease_token, Sync API, opencli_sync.py, and OpenAPI JSON link', () => {
    const wrapper = mount(ApiDocsView)
    const text = wrapper.text()
    expect(text).toContain('/api/v1/worker/l2/claim')
    expect(text).toContain('lease_token')
    expect(text).toContain('Authorization: Bearer')
    expect(text).toContain('/api/v1/sync/works')
    expect(text).toContain('scripts/opencli_sync.py')
    const links = wrapper.findAll('a').map((a) => a.attributes('href'))
    expect(links).toContain('/api/v1/openapi.json')
  })

  it('renders DashboardView with health capsule, 3 platforms, summary bar, and recent booms', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(
        JSON.stringify({
          health: {
            status: 'healthy',
            message: '运行正常',
            latest_scan: null,
            l1_quota_exhausted: false,
            l1_restore_hold: false,
            l1_today_committed_usd: '0.000000000000',
            l1_daily_budget_usd: '0.50',
          },
          platforms: [
            { platform: 'douyin', active_creators: 1, total_creators: 1, total_works: 6, total_booms: 2, last_scanned_at: null },
            { platform: 'xhs', active_creators: 1, total_creators: 1, total_works: 6, total_booms: 1, last_scanned_at: null },
            { platform: 'youtube', active_creators: 1, total_creators: 1, total_works: 5, total_booms: 1, last_scanned_at: null },
          ],
          summary: { total_creators: 3, total_works: 17, total_booms: 4, total_sops: 2, booms_this_week: 4 },
          recent_booms: [
            {
              id: 5,
              is_demo: true,
              is_protected_asset: false,
              creator_id: 1,
              platform: 'douyin',
              platform_work_id: 'dy_d_105_t3',
              author_name_snapshot: '深海AI效率实验室',
              title: '三信号公式黑马选题',
              content_type: '视频',
              create_time: 1733620100,
              cover_proxy_url: '/api/v1/media/covers/5',
              work_url: 'https://www.douyin.com/video/738000105',
              likes: 21500,
              comments: 1240,
              collects: 16800,
              shares: 4300,
              views: null,
              metric_name: 'likes',
              r_value: 62.3,
              m_value: 0.51,
              tier: 'B',
              grade: 'T3',
              life: '长青',
            },
          ],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } }
      )
    )

    const memRouter = createRouter({ history: createMemoryHistory(), routes })
    await memRouter.push('/')
    await memRouter.isReady()

    const wrapper = mount(DashboardView, { global: { plugins: [memRouter] } })
    await flushPromises()

    expect(wrapper.text()).toContain('仪表盘')
    expect(wrapper.text()).toContain('抖音')
    expect(wrapper.text()).toContain('小红书')
    expect(wrapper.text()).toContain('YouTube')
    expect(wrapper.text()).toContain('三信号公式黑马选题')
    expect(wrapper.find('img').attributes('src')).toBe('/api/v1/media/covers/5')
  })

  it('[P0-09] scopes Vite dev proxy strictly by path segment so /api-docs is never forwarded to backend', () => {
    const proxy = createDevProxyRules()
    const proxyRegexes = Object.keys(proxy).map((k) => new RegExp(k))
    expect(proxyRegexes.some((rx) => rx.test('/api/v1/openapi.json'))).toBe(true)
    expect(proxyRegexes.some((rx) => rx.test('/docs'))).toBe(true)
    expect(proxyRegexes.some((rx) => rx.test('/api-docs'))).toBe(false)
    expect(proxyRegexes.some((rx) => rx.test('/api-docs?from=refresh'))).toBe(false)
  })

  it('[P0-01] SettingsView ordinary save never confirms pricing; standalone button calls /settings/l1/confirm-pricing', async () => {
    const mockSettings: any = {
      config: {
        scan_schedule: { douyin: '20:00', xhs: '20:10', youtube: '20:20', enabled: true },
        scoring: {
          youtube_core_metric: 'views',
          baseline_window: 20,
          tiers: { s_min_followers: 1000000, s_m_base: 0.04, a_min_followers: 100000, a_m_base: 0.08, b_min_followers: 10000, b_m_base: 0.15, c_m_base: 0.3 },
          grade_ladder: { t3_r: 10, t3_m_mult: 2.0, t2_r: 5, t2_m_mult: 1.3, t1_r: 3, t1_m_mult: 1.0 },
        },
        l1: {
          daily_budget_usd: '0.50',
          daily_max_count: 100,
          base_url: 'https://new-gw.ai/v1',
          model: 'deepseek-flash',
          pricing_mode: 'fixed',
          price_in_per_1m: '0.28',
          price_out_per_1m: '0.42',
          fixed_call_cost_usd: '0.05',
          max_output_tokens: 512,
          pricing_confirmed_for: null,
        },
        l2: { auto_enqueue_min_grade: 'T2', daily_max_count: 10, lease_minutes: 30 },
      },
      effective_l1_target: {
        base_url: 'https://new-gw.ai/v1',
        model: 'deepseek-flash',
        pricing_mode: 'fixed',
        pricing_confirmed: false,
      },
      l1_today_ledger: {
        date: '2026-12-09',
        daily_budget_usd: '0.50',
        total_committed_usd: '0.000000',
        local_calls_usd: '0.000000',
        reconciled_gap_usd: '0.000000',
        completed_count: 0,
        in_flight_count: 0,
        daily_max_count: 100,
        reconciliation_hold: false,
        ledger_corrupted: false,
        usage_contract_violated: false,
        calls_count: 0,
      },
      channels: {
        collector_mode: 'auto',
        effective_collector_driver: 'mock',
        l1_mode: 'live',
        effective_l1_driver: 'openai',
        transcript_mode: 'auto',
      },
      credentials_ready: { worker_token_configured: true },
      next_scheduled_runs: {},
    }

    const calls: Array<{ url: string; method: string; body: any }> = []
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input: any, init?: RequestInit) => {
      const url = String(input)
      const method = init?.method || 'GET'
      const body = init?.body ? JSON.parse(String(init.body)) : null
      calls.push({ url, method, body })
      if (url.endsWith('/api/v1/settings/l1/confirm-pricing')) {
        return new Response(
          JSON.stringify({
            ...mockSettings,
            effective_l1_target: { ...mockSettings.effective_l1_target, pricing_confirmed: true },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } }
        )
      }
      return new Response(JSON.stringify(mockSettings), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    })

    const wrapper = mount(SettingsView)
    await flushPromises()

    expect(wrapper.text()).toContain('待单独确认')

    // Click general "保存全部设置" button
    const saveAllBtn = wrapper.findAll('button').find((b) => b.text().includes('保存全部设置'))!
    await saveAllBtn.trigger('click')
    await flushPromises()

    const putCall = calls.find((c) => c.method === 'PUT' && c.url.endsWith('/api/v1/settings'))
    expect(putCall).toBeDefined()
    expect(putCall!.body.l1.confirm_active_pricing).toBeUndefined()
    expect(calls.some((c) => c.url.includes('/confirm-pricing'))).toBe(false)

    // Now click standalone confirm pricing button
    const confirmBtn = wrapper.find('[data-testid="confirm-l1-pricing-btn"]')
    expect(confirmBtn.exists()).toBe(true)
    await confirmBtn.trigger('click')
    await flushPromises()

    const confirmCall = calls.find((c) => c.method === 'POST' && c.url.endsWith('/api/v1/settings/l1/confirm-pricing'))
    expect(confirmCall).toBeDefined()
    expect(confirmCall!.body).toMatchObject({
      base_url: 'https://new-gw.ai/v1',
      model: 'deepseek-flash',
      pricing_mode: 'fixed',
      fixed_call_cost_usd: '0.05',
    })
    expect(wrapper.text()).toContain('已确认生效')
  })

  it('[P1-04] & [P1-06] WorkDetailView discards out-of-order stale response, guards save target, and blocks unsafe work_url hrefs', async () => {
    expect(isSafePlatformWorkUrl('douyin', 'https://www.douyin.com/video/738001')).toBe(true)
    expect(isSafePlatformWorkUrl('xhs', 'https://www.xiaohongshu.com/explore/66a001')).toBe(true)
    expect(isSafePlatformWorkUrl('youtube', 'https://youtu.be/abc_123')).toBe(true)
    expect(isSafePlatformWorkUrl('douyin', 'javascript:alert(1)')).toBe(false)
    expect(isSafePlatformWorkUrl('douyin', 'https://evil-domain.org/video/1')).toBe(false)
    expect(isSafePlatformWorkUrl('douyin', 'https://www.youtube.com/watch?v=cross_plat')).toBe(false)

    const makeDetailPayload = (id: number, title: string, transcriptText: string, workUrl: string, workUrlSafe = true) => ({
      work: {
        id,
        is_demo: false,
        is_protected_asset: false,
        creator_id: 1,
        platform: 'douyin',
        platform_work_id: `w_${id}`,
        author_name_snapshot: 'Author',
        title,
        content_type: '视频',
        create_time: 1733600000,
        cover_proxy_url: `/api/v1/media/covers/${id}`,
        work_url: workUrl,
        work_url_safe: workUrlSafe,
        likes: 5000,
        comments: 100,
        collects: 200,
        shares: 50,
        views: null,
        metric_name: 'likes',
        r_value: 8.5,
        m_value: 0.25,
        tier: 'B',
        grade: 'T2',
      },
      metric_unit_label: '点赞',
      frozen_snapshot: {
        is_frozen: true,
        frozen_metric_name: 'likes',
        frozen_metric_label: '点赞',
        frozen_baseline: 500,
        frozen_followers: 20000,
        frozen_tier: 'B',
        frozen_m_base: 0.15,
        scored_at: '2026-12-09T10:00:00+08:00',
        life: '长青',
        sample: null,
      },
      l1_analysis: null,
      l1_state: { code: 'pending', message: '排队中', queue: null },
      l2_analysis: null,
      l2_state: { code: 'none', message: '未入队', queue: null },
      transcript: {
        id,
        status: 'completed',
        source: 'manual',
        content: transcriptText,
        language: 'zh',
        duration_sec: null,
        error_message: null,
        updated_at: '2026-12-09T10:00:00+08:00',
      },
      transcript_state: { code: 'completed', message: '人工录入逐字稿', queue: null },
      snapshots: [],
      linked_sops: [],
    })

    let resolveWork101!: (resp: Response) => void
    let resolveWork202!: (resp: Response) => void
    const savedCalls: Array<{ url: string; body: any }> = []

    vi.spyOn(globalThis, 'fetch').mockImplementation((input: any, init?: RequestInit) => {
      const url = String(input)
      const method = init?.method || 'GET'
      if (method === 'PUT' && url.includes('/transcript')) {
        savedCalls.push({ url, body: JSON.parse(String(init?.body)) })
        return Promise.resolve(new Response(JSON.stringify({ status: 'completed' }), { status: 200 }))
      }
      if (url.endsWith('/api/v1/works/101')) {
        return new Promise<Response>((res) => {
          resolveWork101 = res
        })
      }
      if (url.endsWith('/api/v1/works/202')) {
        return new Promise<Response>((res) => {
          resolveWork202 = res
        })
      }
      if (url.endsWith('/api/v1/works/303')) {
        return Promise.resolve(
          new Response(
            JSON.stringify(makeDetailPayload(303, 'Unsafe URL Work', 'Safe text', 'https://phishing.evil.org/x', true)),
            { status: 200 }
          )
        )
      }
      return Promise.resolve(new Response('{}', { status: 200 }))
    })

    const memRouter = createRouter({ history: createMemoryHistory(), routes })
    await memRouter.push('/works/101')
    await memRouter.isReady()

    const wrapper = mount(WorkDetailView, { global: { plugins: [memRouter] } })
    await flushPromises()

    // Navigate rapidly to /works/202 BEFORE /works/101 finishes!
    await memRouter.push('/works/202')
    await flushPromises()

    // Resolve /works/202 FIRST
    resolveWork202(
      new Response(
        JSON.stringify(makeDetailPayload(202, 'Work 202 Correct Title', 'Work 202 Authentic Transcript', 'https://www.douyin.com/video/202')),
        { status: 200 }
      )
    )
    await flushPromises()

    // Now resolve slow /works/101 SECOND (out-of-order!) -> MUST be discarded!
    resolveWork101(
      new Response(
        JSON.stringify(makeDetailPayload(101, 'STALE WORK 101 TITLE', 'STALE WORK 101 TRANSCRIPT', 'https://www.douyin.com/video/101')),
        { status: 200 }
      )
    )
    await flushPromises()

    expect(wrapper.find('h1').text()).toBe('Work 202 Correct Title')
    const textarea = wrapper.find('textarea')
    expect((textarea.element as HTMLTextAreaElement).value).toBe('Work 202 Authentic Transcript')
    expect(wrapper.find('[data-testid="safe-work-url-link"]').attributes('href')).toBe('https://www.douyin.com/video/202')

    // Edit & save transcript -> MUST save to /api/v1/works/202/transcript with Work 202's updated text!
    await textarea.setValue('Work 202 Updated Manual Note')
    const saveBtn = wrapper.findAll('button').find((b) => b.text().includes('保存人工逐字稿'))!
    await saveBtn.trigger('click')
    // Resolve post-save reload of 202
    resolveWork202(
      new Response(
        JSON.stringify(makeDetailPayload(202, 'Work 202 Correct Title', 'Work 202 Updated Manual Note', 'https://www.douyin.com/video/202')),
        { status: 200 }
      )
    )
    await flushPromises()

    expect(savedCalls).toEqual([
      {
        url: '/api/v1/works/202/transcript',
        body: { content: 'Work 202 Updated Manual Note', language: 'zh' },
      },
    ])

    // Navigate to /works/303 with legacy non-whitelisted URL -> MUST NOT render clickable <a href>
    await memRouter.push('/works/303')
    await flushPromises()
    expect(wrapper.find('[data-testid="safe-work-url-link"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="blocked-work-url-text"]').exists()).toBe(true)
  })
})
