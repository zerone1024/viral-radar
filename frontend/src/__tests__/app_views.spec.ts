import { describe, expect, it, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { routes } from '../router'
import GradeBadge from '../components/GradeBadge.vue'
import CoverImage from '../components/CoverImage.vue'
import ApiDocsView from '../views/ApiDocsView.vue'
import DashboardView from '../views/DashboardView.vue'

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
})
