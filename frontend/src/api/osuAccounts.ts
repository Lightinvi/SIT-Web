export type OsuAccountLink = {
  discord_user_id: string
  osu_user_id: number
  osu_username: string
  avatar_url: string | null
  linked_at: number
}

export type OsuAccountMember = {
  discord_user_id: string
  discord_username: string | null
  discord_name: string | null
  osu_user_id: number | null
  osu_username: string | null
  avatar_url: string | null
  linked_at: number | null
}

export async function adminOsuRequest<T>(path = '', body?: { profile: string | null }, csrf?: string): Promise<T> {
  const response = await fetch('/api/admin/osu/accounts' + path, body ? {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf || '' },
    body: JSON.stringify(body),
    cache: 'no-store',
  } : { cache: 'no-store' })
  const data = await response.json()
  if (!response.ok) throw new Error(data.error || '無法讀取 osu! 帳號關聯')
  return data as T
}
