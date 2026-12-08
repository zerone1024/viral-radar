import type { Grade, Platform } from '../api/types'

export function formatCompactCount(val: number | null | undefined): string {
  if (val === null || val === undefined) return '—'
  const n = Number(val)
  if (Number.isNaN(n)) return '—'
  if (n >= 10000) {
    return `${(n / 10000).toFixed(1)}w`
  }
  if (n >= 1000) {
    return `${(n / 1000).toFixed(1)}k`
  }
  return String(Math.round(n))
}

export function formatRelativeTime(input: string | number | null | undefined): string {
  if (input === null || input === undefined || input === '') return '从未'
  let tsMs: number
  if (typeof input === 'number') {
    tsMs = input > 10_000_000_000 ? input : input * 1000
  } else {
    const parsed = Date.parse(input)
    if (Number.isNaN(parsed)) return String(input)
    tsMs = parsed
  }
  const diffSec = Math.max(0, Math.floor((Date.now() - tsMs) / 1000))
  if (diffSec < 60) return '刚刚'
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)}分钟前`
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}小时前`
  const days = Math.floor(diffSec / 86400)
  if (days < 60) return `${days}天前`
  return new Date(tsMs).toLocaleDateString('zh-CN')
}

export function formatDateTime(input: string | number | null | undefined): string {
  if (input === null || input === undefined || input === '') return '—'
  const tsMs = typeof input === 'number' ? (input > 10_000_000_000 ? input : input * 1000) : Date.parse(input)
  if (Number.isNaN(tsMs)) return String(input)
  return new Date(tsMs).toLocaleString('zh-CN', { hour12: false })
}

export function platformLabel(platform: Platform | string): string {
  if (platform === 'douyin') return '抖音'
  if (platform === 'xhs') return '小红书'
  if (platform === 'youtube') return 'YouTube'
  return platform
}

export function gradeLabel(grade: Grade | string): string {
  switch (grade) {
    case 'T3':
      return '现象级'
    case 'T2':
      return '爆款'
    case 'T1':
      return '小爆'
    case 'low_quality':
      return '低质爆款'
    default:
      return '普通'
  }
}

export function tierLabel(tier: string | null | undefined): string {
  switch (tier) {
    case 'S':
      return 'S 头部'
    case 'A':
      return 'A 中部'
    case 'B':
      return 'B 腰部'
    case 'C':
      return 'C 素人'
    default:
      return '未定层'
  }
}

const PLATFORM_ALLOWED_DOMAINS: Record<Platform, readonly string[]> = {
  douyin: ['douyin.com', 'iesdouyin.com'],
  xhs: ['xiaohongshu.com', 'xhscdn.com', 'xhslink.com'],
  youtube: ['youtube.com', 'youtu.be'],
}

function isBareIpLiteral(host: string): boolean {
  const clean = host.replace(/^\[|\]$/g, '')
  if (/^\d{1,3}(?:\.\d{1,3}){3}$/.test(clean)) return true
  if (clean.includes(':')) return true
  return false
}

/**
 * [P1-06] Validate that a work URL uses http/https without embedded credentials
 * and belongs strictly to the platform's public domain whitelist before rendering an `<a href>`.
 */
export function isSafePlatformWorkUrl(
  platform: Platform | string,
  rawUrl: string | null | undefined
): boolean {
  if (!rawUrl || typeof rawUrl !== 'string') return false
  const trimmed = rawUrl.trim()
  if (!trimmed) return false
  let parsed: URL
  try {
    parsed = new URL(trimmed)
  } catch {
    return false
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return false
  if (parsed.username || parsed.password) return false
  const host = parsed.hostname.toLowerCase().replace(/\.$/, '')
  if (!host || host === 'localhost' || isBareIpLiteral(host)) return false
  const allowed = PLATFORM_ALLOWED_DOMAINS[platform as Platform]
  if (!allowed) return false
  return allowed.some((dom) => host === dom || host.endsWith(`.${dom}`))
}
