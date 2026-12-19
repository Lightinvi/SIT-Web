import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { ArrowLeft, Link2, RefreshCw, Search } from 'lucide-react'
import { Link } from 'react-router-dom'
import { adminOsuRequest } from '../api/osuAccounts'
import type { OsuAccountLink, OsuAccountMember } from '../api/osuAccounts'
import './AdminViewer.css'

function AccountSettings({ member, busy, error, onSave, onClose }: {
  member: OsuAccountMember
  busy: boolean
  error: string
  onSave: (profile: string | null) => Promise<void>
  onClose: () => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [profile, setProfile] = useState(member.osu_user_id?.toString() ?? '')
  const [confirmRemove, setConfirmRemove] = useState(false)
  useEffect(() => {
    const element = dialog.current!
    element.showModal()
    return () => element.close()
  }, [])
  async function submit(event: FormEvent) {
    event.preventDefault()
    if (profile.trim()) await onSave(profile.trim())
  }
  return <dialog ref={dialog} className="admin-grant-dialog admin-osu-dialog" aria-labelledby="admin-osu-dialog-title"
    onCancel={event => { event.preventDefault(); if (!busy) onClose() }}>
    <h2 id="admin-osu-dialog-title">帳號關聯設定</h2>
    <p>{member.discord_name || member.discord_username || member.discord_user_id}</p>
    <p className="admin-count">Discord ID {member.discord_user_id}</p>
    {confirmRemove ? <>
      <p>確定解除與 {member.osu_username} 的關聯嗎？</p>
      {error && <p className="profile-notice" role="alert">{error}</p>}
      <div className="admin-osu-actions">
        <button className="account-button" disabled={busy} onClick={() => setConfirmRemove(false)}>取消</button>
        <button className="admin-sync-button" disabled={busy} onClick={() => void onSave(null)}>確認解除</button>
      </div>
    </> : <form className="admin-osu-form" onSubmit={submit}>
      <label htmlFor="admin-osu-profile">osu! 個人頁面網址或玩家 ID</label>
      <input id="admin-osu-profile" value={profile} onChange={event => setProfile(event.target.value)} required disabled={busy} placeholder="https://osu.ppy.sh/users/123456" autoFocus />
      {error && <p className="profile-notice" role="alert">{error}</p>}
      <div className="admin-osu-actions">
        <button type="button" className="account-button" disabled={busy} onClick={onClose}>取消</button>
        {member.osu_user_id != null && <button type="button" className="account-button" disabled={busy} onClick={() => setConfirmRemove(true)}>解除關聯</button>}
        <button type="submit" className="admin-sync-button" disabled={busy || !profile.trim()}>儲存關聯</button>
      </div>
    </form>}
  </dialog>
}

export default function AdminOsuAccounts() {
  const [members, setMembers] = useState<OsuAccountMember[] | null>(null)
  const [csrf, setCsrf] = useState('')
  const [query, setQuery] = useState('')
  const [selected, setSelected] = useState<OsuAccountMember | null>(null)
  const [error, setError] = useState('')
  const [editError, setEditError] = useState('')
  const [busy, setBusy] = useState(false)
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    let active = true
    setBusy(true)
    setError('')
    adminOsuRequest<{ members: OsuAccountMember[]; csrfToken: string }>()
      .then(data => {
        if (active) { setMembers(data.members); setCsrf(data.csrfToken) }
      }).catch(cause => {
        if (active) { setMembers(null); setError(String(cause)) }
      }).finally(() => { if (active) setBusy(false) })
    return () => { active = false }
  }, [attempt])

  async function save(profile: string | null) {
    if (!selected || busy) return
    setBusy(true)
    setEditError('')
    try {
      const result = await adminOsuRequest<{ account: OsuAccountLink | null }>(
        '/' + encodeURIComponent(selected.discord_user_id), { profile }, csrf)
      setMembers(previous => previous?.map(member => member.discord_user_id === selected.discord_user_id
        ? { ...member, osu_user_id: result.account?.osu_user_id ?? null, osu_username: result.account?.osu_username ?? null,
            avatar_url: result.account?.avatar_url ?? null, linked_at: result.account?.linked_at ?? null }
        : member) ?? null)
      setSelected(null)
    } catch (cause) {
      setEditError(cause instanceof Error ? cause.message : String(cause))
    } finally { setBusy(false) }
  }

  const keyword = query.trim().toLocaleLowerCase()
  const visible = members?.filter(member => [member.discord_user_id, member.discord_name, member.discord_username,
    member.osu_user_id, member.osu_username].some(value => String(value ?? '').toLocaleLowerCase().includes(keyword))) ?? []
  return <section className="admin-viewer" aria-labelledby="admin-osu-title">
    <Link to="/admin" className="profile-back"><ArrowLeft size={16} />返回管理工具</Link>
    <div className="admin-heading"><h1 id="admin-osu-title">osu! 帳號關聯</h1><button className="admin-sync-button" disabled={busy} onClick={() => setAttempt(value => value + 1)}><RefreshCw size={17} />刷新</button></div>
    {error && <p className="profile-notice" role="alert">{error}</p>}
    {!members && busy && <p role="status">載入中…</p>}
    {members && <>
      <label className="admin-search admin-content-search"><Search size={18} /><input value={query} onChange={event => setQuery(event.target.value)} placeholder="搜尋 Discord 或 osu! 名稱、ID" aria-label="搜尋帳號關聯" /></label>
      <div className="admin-table-scroll"><table className="admin-table"><thead><tr><th>網站成員</th><th>Discord ID</th><th>osu! 帳號</th><th>osu! ID</th><th>設定</th></tr></thead><tbody>
        {visible.map(member => <tr key={member.discord_user_id}>
          <td>{member.discord_name || member.discord_username || member.discord_user_id}</td><td>{member.discord_user_id}</td>
          <td>{member.osu_user_id != null ? <a href={`https://osu.ppy.sh/users/${member.osu_user_id}`} target="_blank" rel="noreferrer">{member.osu_username}</a> : '尚未關聯'}</td>
          <td>{member.osu_user_id ?? '—'}</td>
          <td><button className="account-button" disabled={busy} aria-haspopup="dialog" onClick={() => { setEditError(''); setSelected(member) }}><Link2 size={16} />設定</button></td>
        </tr>)}
      </tbody></table></div>
      {!visible.length && <p>沒有符合的成員</p>}
    </>}
    {selected && <AccountSettings member={selected} busy={busy} error={editError} onSave={save} onClose={() => setSelected(null)} />}
  </section>
}
