import { useCallback, useEffect, useId, useRef, useState } from 'react'
import type { FormEvent, ReactNode } from 'react'
import { createPortal } from 'react-dom'
import Select from 'react-select'
import { Link, NavLink, Navigate, Route, Routes, useNavigate, useParams } from 'react-router-dom'
import { ArrowLeft, ListMusic, Users, Trophy, History, RefreshCw, ChevronDown, Link2, ArrowUpDown, ChevronUp, Plus, X } from 'lucide-react'
import Avatar from '../components/Avatar'
import type { OsuAccountLink } from '../api/osuAccounts'
import { useLazyList, useLoadSentinel } from '../hooks/useLazyList'
import './Osu.css'

type Player = { id: number; username: string; mods?: string[] | null }
type RoomConditions = { mode?: string; [field: string]: string | number | null | undefined }
type Room = { random_conditions: RoomConditions; id: number; name: string; status: string; playlist_id: number | null; players: Player[]; beatmap_id: number | null; synced_at: number | null; random_pending: number; refresh_pending: number; owner_id: string | null; owner_name: string | null; can_manage: boolean }
type MapEntry = {
  beatmap_id: number; title: string; stars: number | null; bpm: number | null; cs: number | null
  ar: number | null; od: number | null; hp: number | null; mode: string | null; total_length: number | null; cover: string | null
}
type MapSortKey = 'title' | 'stars' | 'total_length' | 'bpm' | 'cs' | 'ar' | 'od' | 'hp'
type MapSort = { key: MapSortKey; descending: boolean }
const mapNameCollator = new Intl.Collator('zh-TW', { numeric: true, sensitivity: 'base' })
type MemberOption = { userId: string; username: string | null; displayName: string | null }
type Playlist = {
  id: number; name: string; maps: MapEntry[]; creator_id: string | null; creator: string | null
  min_stars: number | null; max_stars: number | null; editors: MemberOption[]; is_owner: boolean; can_edit: boolean; can_delete: boolean
}
type Score = { record_id: string; play_type: 'solo' | 'multi'; mode: string | null; mods: string[] | null; pp: number | null; room_id: number; game_id: number; user_id: number; username: string; beatmap_id: number; title: string; played_at: string; score: number; accuracy: number | null; max_combo: number | null; statistics: Record<string, number> }
type Beatmap = {
  id: number; title: string | null; artist: string | null; version: string | null; creator: string | null
  cover: string | null; mode: string | null; stars: number | null; bpm: number | null
  cs: number | null; ar: number | null; od: number | null; hp: number | null; total_length?: number | null
}
type PlayerRanking = { global_rank: number | null; country_rank: number | null; pp: number | null }
type RoomData = { room: Room; scores: Score[]; beatmap: Beatmap | null; player_statistics: Record<number, PlayerRanking> }
type IrcAssociation = { username: string; status: 'pending' | 'verified' | 'connected' | 'offline' | 'invalid' | 'key_error'; verified_at: number | null; verified: boolean }
type Overview = { rooms: Room[]; playlists: Playlist[]; players: { user_id: number; username: string; plays: number }[]; account: OsuAccountLink | null; irc: IrcAssociation | null; csrfToken: string; ircConfigured: boolean; apiConfigured: boolean }

type PlaylistPageProps = {
  data: Overview; busy: boolean; remaining: number; error: string
  mutate: (path: string, body: object) => Promise<boolean>; clearError: () => void
}

const REFRESH_INTERVAL = 60_000

const tabs = [
  { path: 'rooms', label: '房間列表', icon: Users },
  { path: 'playlists', label: '歌曲清單', icon: ListMusic },
  { path: 'ranking', label: '排行榜', icon: Trophy },
  { path: 'records', label: '玩家紀錄', icon: History },
  { path: 'account', label: '帳號關聯', icon: Link2 },
]

async function api<T>(path = '', body?: object, token?: string): Promise<T> {
  const response = await fetch('/api/osu' + path, body ? {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': token || '' },
    body: JSON.stringify(body),
  } : undefined)
  const data = await response.json()
  if (!response.ok) throw new Error(data.error || '操作失敗')
  return data as T
}

const number = (value: number) => value.toLocaleString('zh-TW')
const cumulativeScore = (value: number) => value > 100_000_000 ? value.toExponential(2) : number(value)
const mapNumber = (value: number | null | undefined) => value == null ? '—' : Number(value.toFixed(2)).toString()
const mapDuration = (value: number | null | undefined) => value == null ? '—' : `${Math.floor(value / 60)} 分 ${value % 60} 秒`
const modeNames: Record<string, string> = { osu: 'osu!', taiko: 'osu!taiko', fruits: 'osu!catch', mania: 'osu!mania' }
const modeOptions = Object.entries(modeNames).map(([value, label]) => ({ value, label }))
const statusOptions = [
  { value: '', label: '所有狀態' },
  { value: 'completed', label: '完成' },
  { value: 'incomplete', label: '未完成' },
] as const
const total = (scores: Score[]) => scores.reduce((sum, score) => sum + score.score, 0)

const scoreModsText = (mods: string[] | null) => mods == null ? '—' : mods.filter(mod => !['CL', 'NM'].includes(mod.toUpperCase())).join(' ')
const hitColumns = [['count_300', 'great'], ['count_100', 'ok'], ['count_50', 'meh'], ['count_miss', 'miss']]
const accuracyText = (value: number | null | undefined) => value == null ? '—' : `${(value * 100).toFixed(2)}%`
function averageAccuracy(scores: Score[]) {
  const values = scores.map(score => score.accuracy).filter((value): value is number => value != null && Number.isFinite(value))
  return values.length ? values.reduce((sum, value) => sum + value, 0) / values.length : null
}

function ScoreTable({ scores, grouped = false, hasMore = false, onLoadMore }: {
  scores: Score[]; grouped?: boolean; hasMore?: boolean; onLoadMore?: () => void
}) {
  const visible = useLazyList(grouped ? scores : [], String(scores[0]?.game_id ?? ''))
  const loadMore = useCallback(() => onLoadMore?.(), [onLoadMore])
  const marker = useLoadSentinel(!grouped && hasMore, loadMore)
  const columns = grouped ? 10 : 12
  return <div className={`osu-table${grouped ? '' : ' osu-history-table'}`}
    tabIndex={!grouped ? 0 : undefined} aria-label={!grouped ? '玩家歷史成績' : undefined}>
    <table><thead><tr>
      {grouped ? <th>玩家名稱</th> : <><th>遊玩</th><th>歌曲</th></>}
      <th>Mods</th><th>PP</th>
      <th>分數</th><th>準確率</th><th>最大連擊</th><th>300</th><th>100</th><th>50</th><th>Miss</th>{!grouped && <th>時間</th>}
    </tr></thead><tbody>
      {(grouped ? visible.items : scores).map(score => <tr key={score.record_id}>
        {grouped ? <td>{score.username}</td> : <>
          <td>{score.play_type === 'multi' ? 'Multi' : 'Solo'}</td>
          <td><a className="osu-history-song" title={score.title} href={`https://osu.ppy.sh/beatmaps/${score.beatmap_id}`} target="_blank" rel="noreferrer">{score.title}</a></td>
        </>}
        <td>{scoreModsText(score.mods)}</td>
        <td>{mapNumber(score.pp)}</td>
        <td>{number(score.score)}</td><td>{accuracyText(score.accuracy)}</td><td>{score.max_combo == null ? '—' : number(score.max_combo)}</td>
        {hitColumns.map(([legacy, modern]) => <td key={legacy}>{score.statistics[legacy] ?? score.statistics[modern] ?? 0}</td>)}
        {!grouped && <td>{new Date(score.played_at).toLocaleString('zh-TW')}</td>}
      </tr>)}
      {(grouped ? visible.more : hasMore) && <tr className="osu-lazy-marker" ref={grouped ? visible.marker : marker} aria-hidden="true"><td colSpan={columns} /></tr>}
    </tbody></table>{!scores.length && <p>暫無遊玩紀錄</p>}
  </div>
}

function RoomHistory({ scores }: { scores: Score[] }) {
  const games = new Map<number, Score[]>()
  for (const score of scores) {
    const game = games.get(score.game_id)
    if (game) game.push(score)
    else games.set(score.game_id, [score])
  }
  const visible = useLazyList(Array.from(games), String(scores[0]?.room_id ?? ''), 10)
  if (!games.size) return <p>暫無遊玩紀錄</p>
  return <div className="osu-game-history">
    {visible.items.map(([gameId, players]) => {
      const song = players[0]
      return <details className="osu-game" key={gameId}>
        <summary><div><strong>{song.title}</strong><span>{new Date(song.played_at).toLocaleString('zh-TW')} · {players.length} 位玩家</span></div><ChevronDown size={18} aria-hidden="true" /></summary>
        <div className="osu-game-content">
          <a href={`https://osu.ppy.sh/beatmaps/${song.beatmap_id}`} target="_blank" rel="noreferrer">查看圖譜</a>
          <ScoreTable scores={[...players].sort((a, b) => b.score - a.score)} grouped />
        </div>
      </details>
    })}
    {visible.more && <div className="osu-lazy-marker" ref={visible.marker} aria-hidden="true" />}
  </div>
}

function CurrentBeatmap({ beatmap, id }: { beatmap: Beatmap | null; id: number | null }) {
  if (!id) return <p>尚無歌曲資料</p>
  const url = `https://osu.ppy.sh/beatmaps/${id}`
  if (!beatmap) return <p><a href={url} target="_blank" rel="noreferrer">圖譜 #{id}</a></p>
  const stats = [['BPM', beatmap.bpm], ['CS', beatmap.cs], ['AR', beatmap.ar], ['OD', beatmap.od], ['HP', beatmap.hp]] as const
  const duration = beatmap.total_length
  return <article className="osu-beatmap-card">
    {beatmap.cover && <a className="osu-beatmap-cover" href={url} target="_blank" rel="noreferrer"><img src={beatmap.cover} alt={beatmap.title || '圖譜封面'} /></a>}
    <div className="osu-beatmap-content">
      <div className="osu-beatmap-header"><a className="osu-beatmap-title" href={url} target="_blank" rel="noreferrer">{beatmap.title || `圖譜 #${id}`}</a>{duration != null && <time className="osu-beatmap-length" dateTime={`PT${duration}S`}>{mapDuration(duration)}</time>}</div>
      <p>{beatmap.artist}{beatmap.creator && <> · 譜師 {beatmap.creator}</>}</p>
      <div className="osu-beatmap-difficulty"><span>{beatmap.version || '—'}</span>{beatmap.mode && <span>{modeNames[beatmap.mode] || beatmap.mode}</span>}<strong>★ {mapNumber(beatmap.stars)}</strong></div>
      <dl className="osu-beatmap-stats">{stats.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{mapNumber(value)}</dd></div>)}</dl>
    </div>
  </article>
}

function OsuDialog({ title, busy, onClose, children }: { title: string; busy: boolean; onClose: () => void; children: ReactNode }) {
  const dialog = useRef<HTMLDialogElement>(null)
  const titleId = useId()
  useEffect(() => {
    const element = dialog.current!
    element.showModal()
    return () => element.close()
  }, [])
  return <dialog ref={dialog} className="osu-dialog" aria-labelledby={titleId}
    onCancel={event => { event.preventDefault(); if (!busy) onClose() }}>
    <h2 id={titleId}>{title}</h2>
    {children}
  </dialog>
}

const rangeOptions = [
  { value: 'stars', label: '星數' }, { value: 'bpm', label: 'BPM' },
  { value: 'cs', label: 'CS' }, { value: 'ar', label: 'AR' },
  { value: 'od', label: 'OD' }, { value: 'hp', label: 'HP' },
]
type RangeFilter = { value: string; label: string; min: string; max: string }

function RandomMapFilters({ formId, mode, conditions, readOnly, disabled, onSave, onSearch }: {
  formId: string; mode: string | null | undefined; conditions: RoomConditions; readOnly: boolean; disabled: boolean
  onSave: (conditions: RoomConditions) => Promise<boolean>; onSearch: () => void
}) {
  const selectedMode = conditions.mode ?? mode ?? 'osu'
  const filters = rangeOptions.map(option => ({
    ...option, min: String(conditions['min_' + option.value] ?? ''), max: String(conditions['max_' + option.value] ?? ''),
  })).filter(filter => filter.min || filter.max)
  const [editing, setEditing] = useState<RangeFilter | null>(null)
  const [error, setError] = useState('')
  const available = rangeOptions.filter(option => !filters.some(filter => filter.value === option.value))
  const existing = filters.find(filter => filter.value === editing?.value)

  function openFilter(filter: RangeFilter) {
    setError('')
    setEditing(filter)
  }

  async function saveFilter(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!editing) return
    const values = new FormData(event.currentTarget)
    const min = String(values.get('min'))
    const max = String(values.get('max'))
    if (!min && !max) {
      setError('請至少填寫一個範圍界限')
      return
    }
    if (min && max && Number(min) > Number(max)) {
      setError('下限不可大於上限')
      return
    }
    const saved = await onSave({ ...conditions, mode: selectedMode, ['min_' + editing.value]: min, ['max_' + editing.value]: max })
    if (saved) setEditing(null)
    else setError('無法儲存條件，請再試一次')
  }

  return <>
    <form id={formId} aria-labelledby={formId + '-title'} className="osu-random-filters" onSubmit={event => {
      event.preventDefault()
      if (!readOnly && !disabled && !editing) onSearch()
    }}>
      <h3 id={formId + '-title'}>隨機選歌設定</h3>
      <div className="osu-random-controls">
        <div className="osu-random-mode">
          <label htmlFor={formId + '-mode'}>模式</label>
          <Select inputId={formId + '-mode'} instanceId={formId + '-mode'} name="mode"
            className="osu-member-select" classNamePrefix="osu-member" options={modeOptions}
            value={modeOptions.find(option => option.value === selectedMode) ?? modeOptions[0]}
            onChange={option => { if (option) void onSave({ ...conditions, mode: option.value }) }}
            isDisabled={readOnly || disabled} isSearchable={false} />
        </div>
        {!readOnly && <button type="button" disabled={disabled || !available.length} aria-haspopup="dialog"
          onClick={() => openFilter({ ...available[0], min: '', max: '' })}><Plus size={16} />添加條件</button>}
      </div>
      <div className="osu-filter-tags">
        {filters.map(filter => {
          const range = filter.min && filter.max ? `${filter.min} ~ ${filter.max}` : filter.min ? '≥ ' + filter.min : '≤ ' + filter.max
          const text = filter.label + ' ' + range
          return <div className="osu-filter-tag" key={filter.value}>
            {readOnly ? <span>{text}</span> : <>
              <button type="button" disabled={disabled} aria-haspopup="dialog" onClick={() => openFilter(filter)}>{text}</button>
              <button type="button" disabled={disabled} aria-label={'移除' + filter.label + '範圍'}
                onClick={() => void onSave({ ...conditions, mode: selectedMode, ['min_' + filter.value]: null, ['max_' + filter.value]: null })}><X size={15} /></button>
            </>}
          </div>
        })}
      </div>
    </form>
    {editing && <OsuDialog title={existing ? '編輯條件' : '添加條件'} busy={disabled} onClose={() => setEditing(null)}>
      <form className="osu-dialog-form" onSubmit={saveFilter}>
        {!existing && <Select aria-label="條件類型" className="osu-member-select" classNamePrefix="osu-member"
          options={available} value={available.find(option => option.value === editing.value)}
          menuPlacement="bottom" menuShouldScrollIntoView={false} minMenuHeight={0} maxMenuHeight={136}
          getOptionLabel={option => option.label + '範圍'}
          onChange={option => { if (option) openFilter({ ...option, min: '', max: '' }) }} isSearchable={false} />}
        <fieldset className="osu-random-range">
          <legend>{editing.label}範圍</legend>
          <input type="number" min="0" step="any" name="min" defaultValue={editing.min} placeholder="下限" aria-label="下限" />
          <span aria-hidden="true">~</span>
          <input type="number" min="0" step="any" name="max" defaultValue={editing.max} placeholder="上限" aria-label="上限" />
        </fieldset>
        {error && <p role="alert" className="osu-error">{error}</p>}
        <div className="osu-dialog-actions">
          <button type="button" className="osu-secondary-button" onClick={() => setEditing(null)}>取消</button>
          <button type="submit" disabled={disabled}>{existing ? '儲存' : '添加'}</button>
        </div>
      </form>
    </OsuDialog>}
  </>
}

function RoomDetail({ data, mutate, busy, revision, remaining, operationError, clearError }: { data: Overview; mutate: (path: string, body: object) => Promise<boolean>; busy: boolean; revision: number; remaining: number; operationError: string; clearError: () => void }) {
  const { id } = useParams()
  const navigate = useNavigate()
  const [detail, setDetail] = useState<RoomData | null>(null)
  const searchFormId = useId()
  const playlistInputId = useId()
  const [stopOpen, setStopOpen] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => {
    let active = true
    async function refresh() {
      try { const value = await api<RoomData>('/rooms/' + id); if (active) { setDetail(value); setError('') } }
      catch (e) { if (active) setError(String(e)) }
    }
    void refresh()
    return () => { active = false }
  }, [id, revision])
  const visiblePlayers = useLazyList(detail?.room.players ?? [], String(id), 10)
  if (!detail || detail.room.id !== Number(id)) return <p>{error || '載入房間中…'}</p>
  const { room, scores } = detail
  const listedRoom = data.rooms.find(item => item.id === room.id)
  const playlist = data.playlists.find(item => item.id === (listedRoom ? listedRoom.playlist_id : room.playlist_id))
  const playlistOptions = [
    { value: null, label: '不指定' },
    ...data.playlists.map(item => ({ value: item.id, label: `${item.name}（${item.maps.length} 首）` })),
  ]
  const canManage = Boolean(listedRoom?.can_manage)
  return <>
    <div className="osu-heading"><div><h2>{room.name}</h2><p>#{room.id} · {room.status}{room.owner_name && ` · 監聽者 ${room.owner_name}`}</p></div><div className="osu-actions">
      {canManage && (playlist
        ? <button disabled={busy || !playlist.maps.length} onClick={() => void mutate(`/rooms/${id}/random`, {})}>隨機選歌</button>
        : <button type="submit" form={searchFormId} disabled={busy || !data.apiConfigured}>隨機選歌</button>)}
      {canManage && <button disabled={busy} aria-haspopup="dialog" onClick={() => { clearError(); setStopOpen(true) }}>停止監聽</button>}
      <button disabled={busy} onClick={() => void mutate(`/rooms/${id}/refresh`, {})}><RefreshCw size={16} />刷新({remaining})</button>
    </div></div>
    {stopOpen && canManage && <OsuDialog title="停止監聽" busy={busy} onClose={() => setStopOpen(false)}>
      <p>確定要停止監聽「{room.name}」（#{room.id}）嗎？</p>
      {operationError && <p className="osu-error" role="alert">{operationError}</p>}
      <div className="osu-dialog-actions">
        <button type="button" className="osu-secondary-button" disabled={busy} autoFocus onClick={() => setStopOpen(false)}>取消</button>
        <button type="button" className="osu-danger-button" disabled={busy} onClick={async () => {
          if (await mutate(`/rooms/${id}/stop`, {})) { setStopOpen(false); navigate('/osu/rooms') }
        }}>確認停止</button>
      </div>
    </OsuDialog>}
    <h3>目前歌曲</h3><CurrentBeatmap beatmap={detail.beatmap} id={room.beatmap_id} />
    <div className="osu-form">
      <div className="osu-room-playlist-picker">
        <label htmlFor={playlistInputId}>房間歌曲清單</label>
        <Select inputId={playlistInputId} instanceId={playlistInputId} className="osu-member-select" classNamePrefix="osu-member"
          options={playlistOptions} value={playlistOptions.find(option => option.value === (playlist?.id ?? null))}
          getOptionValue={option => String(option.value)} isDisabled={busy || !canManage}
          noOptionsMessage={() => '沒有符合的歌曲清單'}
          onChange={option => { if (option && option.value !== (playlist?.id ?? null)) {
            void mutate(`/rooms/${id}/playlist`, { playlist_id: option.value })
          } }} />
      </div>
      {playlist && <Link className="osu-room-playlist-link" to={`/osu/playlists/${playlist.id}`}>查看歌曲清單</Link>}
    </div>
    {!playlist && <RandomMapFilters key={id} formId={searchFormId} mode={detail.beatmap?.mode}
      conditions={listedRoom?.random_conditions ?? room.random_conditions ?? {}}
      readOnly={!canManage} disabled={busy || Boolean(listedRoom?.random_pending)}
      onSave={conditions => mutate(`/rooms/${id}/conditions`, conditions)}
      onSearch={() => { if (data.apiConfigured) void mutate(`/rooms/${id}/random`, {}) }} />}
    {error && <p role="alert">{error}</p>}
    <h3>目前玩家（{room.players.length}）</h3>
    <div className="osu-table"><table><thead><tr><th>玩家</th><th>Mods</th><th>累積分數</th><th>平均準確度</th></tr></thead><tbody>
      {visiblePlayers.items.map(player => {
        const own = scores.filter(score => score.user_id === player.id)
        return <tr key={player.id}><td><RankedPlayerLink player={player} ranking={detail.player_statistics?.[player.id]} /></td><td>{player.mods?.length ? <div className="osu-mods">{player.mods.filter(mod => !['NM', 'CL'].includes(mod.toUpperCase())).map(mod => <span key={mod}>{mod}</span>)}</div> : null}</td><td>{cumulativeScore(total(own))}</td><td>{accuracyText(averageAccuracy(own))}</td></tr>
      })}
      {visiblePlayers.more && <tr className="osu-lazy-marker" ref={visiblePlayers.marker} aria-hidden="true"><td colSpan={4} /></tr>}
    </tbody></table>{!room.players.length && <p>目前沒有玩家資料</p>}</div>
    <h3>房間遊玩紀錄</h3><RoomHistory scores={scores} />
  </>
}

function RankedPlayerLink({ player, ranking }: { player: Pick<Player, 'id' | 'username'>; ranking?: PlayerRanking }) {
  const tooltipId = useId()
  const [position, setPosition] = useState<{ left: number; top?: number; bottom?: number } | null>(null)

  function show(link: HTMLAnchorElement) {
    const bounds = link.getBoundingClientRect()
    const width = Math.min(280, window.innerWidth - 24)
    const left = Math.max(12, Math.min(bounds.left, window.innerWidth - width - 12))
    setPosition(window.innerHeight - bounds.bottom >= 190
      ? { left, top: bounds.bottom + 8 }
      : { left, bottom: window.innerHeight - bounds.top + 8 })
  }

  useEffect(() => {
    if (!position) return
    const close = () => setPosition(null)
    window.addEventListener('scroll', close, true)
    window.addEventListener('resize', close)
    return () => {
      window.removeEventListener('scroll', close, true)
      window.removeEventListener('resize', close)
    }
  }, [position])

  return <>
    <Link to={`/osu/records/${player.id}`} aria-describedby={position ? tooltipId : undefined}
      onMouseEnter={event => show(event.currentTarget)} onMouseLeave={() => setPosition(null)}
      onFocus={event => show(event.currentTarget)} onBlur={() => setPosition(null)}
      onKeyDown={event => { if (event.key === 'Escape') setPosition(null) }}>
      {player.username}
    </Link>
    {position && createPortal(<div className="osu-player-ranking-tooltip" id={tooltipId} role="tooltip" style={position}>
      <div className="osu-player-ranking-identity">
        <Avatar src={`https://a.ppy.sh/${player.id}`} name={player.username} className="osu-player-ranking-avatar" />
        <strong>{player.username}</strong>
      </div>
      <dl>
        <div><dt>全球排名</dt><dd>{ranking?.global_rank == null ? '—' : '#' + number(ranking.global_rank)}</dd></div>
        <div><dt>國內排名</dt><dd>{ranking?.country_rank == null ? '—' : '#' + number(ranking.country_rank)}</dd></div>
        <div><dt>PP</dt><dd>{mapNumber(ranking?.pp)}</dd></div>
      </dl>
    </div>, document.body)}
  </>
}

function starRangeText(playlist: Playlist) {
  const { min_stars: min, max_stars: max } = playlist
  if (min == null && max == null) return '未設定'
  if (min == null) return `≤ ${max}★`
  if (max == null) return `≥ ${min}★`
  return `${min}★ ~ ${max}★`
}

function memberLabel(member: MemberOption) {
  const name = member.displayName || member.username || member.userId
  return member.username && member.username !== name ? `${name} · ${member.username}` : name
}

function PlaylistDialog({ playlist, busy, error, mutate, onClose }: {
  playlist?: Playlist; busy: boolean; error: string; mutate: PlaylistPageProps['mutate']; onClose: () => void
}) {
  const [name, setName] = useState(playlist?.name ?? '')
  const [min, setMin] = useState(playlist?.min_stars?.toString() ?? '')
  const [max, setMax] = useState(playlist?.max_stars?.toString() ?? '')
  const [editors, setEditors] = useState<MemberOption[]>(playlist?.editors ?? [])
  const [query, setQuery] = useState('')
  const [options, setOptions] = useState<MemberOption[]>([])
  const [loading, setLoading] = useState(false)
  const [memberError, setMemberError] = useState('')
  const editorInputId = useId()
  const canManageEditors = !playlist || playlist.is_owner
  const invalidRange = min !== '' && max !== '' && Number(min) > Number(max)

  useEffect(() => {
    if (!canManageEditors) return
    let active = true
    const timer = window.setTimeout(async () => {
      setLoading(true)
      setMemberError('')
      try {
        const result = await api<{ members: MemberOption[] }>(`/members?q=${encodeURIComponent(query)}`)
        if (active) setOptions(result.members)
      } catch {
        if (active) setMemberError('無法載入成員')
      } finally {
        if (active) setLoading(false)
      }
    }, 200)
    return () => { active = false; clearTimeout(timer) }
  }, [query, canManageEditors])

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (invalidRange) return
    const body = {
      name, min_stars: min === '' ? null : Number(min), max_stars: max === '' ? null : Number(max),
      ...(canManageEditors ? { editor_ids: editors.map(member => member.userId) } : {}),
    }
    if (await mutate(playlist ? `/playlists/${playlist.id}` : '/playlists', body)) onClose()
  }

  return <OsuDialog title={playlist ? '編輯清單' : '新增清單'} busy={busy} onClose={onClose}>
    <form className="osu-dialog-form" onSubmit={submit}>
      <label>清單名稱<input required autoFocus disabled={busy} maxLength={100} value={name} onChange={event => setName(event.target.value)} /></label>
      <div className="osu-star-range">
        <label>最低星數（選填）<input type="number" min="0" step="any" disabled={busy} value={min} onChange={event => setMin(event.target.value)} /></label>
        <label>最高星數（選填）<input type="number" min="0" step="any" disabled={busy} value={max} onChange={event => setMax(event.target.value)} /></label>
      </div>
      {invalidRange && <p role="alert">最低星數不可大於最高星數</p>}
      {canManageEditors && <div>
        <label htmlFor={editorInputId}>可編輯者（選填）</label>
        <Select<MemberOption, true> inputId={editorInputId} instanceId={editorInputId}
          className="osu-member-select" classNamePrefix="osu-member"
          isMulti isSearchable isClearable isDisabled={busy} isLoading={loading}
          options={options} value={editors} getOptionValue={member => member.userId} getOptionLabel={memberLabel}
          inputValue={query} onInputChange={value => setQuery(value)} onChange={value => setEditors([...value])}
          filterOption={null} placeholder="搜尋並選擇成員" noOptionsMessage={() => memberError || '沒有符合的成員'}
          loadingMessage={() => '載入成員中…'} menuPlacement="auto" maxMenuHeight={180}
          closeMenuOnSelect={false} />
        {memberError && <p role="alert">{memberError}</p>}
      </div>}
      {error && <p className="osu-error" role="alert">{error}</p>}
      <div className="osu-dialog-actions">
        <button type="button" className="osu-secondary-button" disabled={busy} onClick={onClose}>取消</button>
        <button type="submit" disabled={busy || invalidRange}>{playlist ? '儲存' : '新增清單'}</button>
      </div>
    </form>
  </OsuDialog>
}

function PlaylistFilters({ query, min, max, placeholder, setQuery, setMin, setMax }: {
  query: string; min: string; max: string; placeholder: string
  setQuery: (value: string) => void; setMin: (value: string) => void; setMax: (value: string) => void
}) {
  return <div className="osu-form osu-playlist-filters">
    <label>搜尋<input value={query} onChange={event => setQuery(event.target.value)} placeholder={placeholder} /></label>
    <div className="osu-star-range">
      <label>最低星數<input type="number" min="0" step="any" value={min} onChange={event => setMin(event.target.value)} placeholder="不限" /></label>
      <label>最高星數<input type="number" min="0" step="any" value={max} onChange={event => setMax(event.target.value)} placeholder="不限" /></label>
    </div>
  </div>
}

function PlaylistList({ data, busy, remaining, error, mutate, clearError }: PlaylistPageProps) {
  const [dialogOpen, setDialogOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [min, setMin] = useState('')
  const [max, setMax] = useState('')
  const keyword = query.trim().toLocaleLowerCase()
  const lower = min === '' ? 0 : Number(min)
  const upper = max === '' ? Infinity : Number(max)
  const filtered = data.playlists.filter(playlist => {
    if (lower > upper || lower < 0 || upper < 0) return false
    const nameMatches = !keyword || playlist.name.toLocaleLowerCase().includes(keyword)
    const matchingMaps = playlist.maps.filter(map => !keyword || map.title.toLocaleLowerCase().includes(keyword))
    if (min === '' && max === '') return nameMatches || matchingMaps.length > 0
    const rangeMatches = (playlist.min_stars != null || playlist.max_stars != null)
      && (playlist.min_stars ?? 0) <= upper && (playlist.max_stars ?? Infinity) >= lower
    const mapMatches = (map: MapEntry) => map.stars != null && map.stars >= lower && map.stars <= upper
    return nameMatches ? rangeMatches || playlist.maps.some(mapMatches) : matchingMaps.some(mapMatches)
  })
  const visible = useLazyList(filtered, `${query}|${min}|${max}`, 10)
  return <>
    <div className="osu-heading"><h2>歌曲清單</h2><div className="osu-actions">
      <button disabled={busy} aria-haspopup="dialog" onClick={() => { clearError(); setDialogOpen(true) }}>新增清單</button>
      <button disabled={busy} onClick={() => void mutate('/playlists/refresh', {})}><RefreshCw size={16} />刷新({remaining})</button>
    </div></div>
    <PlaylistFilters query={query} min={min} max={max} placeholder="清單名稱或圖譜名稱" setQuery={setQuery} setMin={setMin} setMax={setMax} />
    {lower > upper && <p role="alert">最低星數不可大於最高星數</p>}
    <div className="osu-list">
      {visible.items.map(playlist => <Link className="osu-list-card osu-playlist-card" key={playlist.id} to={`/osu/playlists/${playlist.id}`}>
        <div className="osu-playlist-card-title"><strong>{playlist.name}</strong><span>創建者 {playlist.creator || '未記錄'}</span></div>
        <div className="osu-playlist-card-range"><span>星數範圍</span><strong>{starRangeText(playlist)}</strong></div>
      </Link>)}
      {visible.more && <div className="osu-lazy-marker" ref={visible.marker} aria-hidden="true" />}
    </div>
    {!filtered.length && <p>{data.playlists.length ? '沒有符合的歌曲清單' : '目前沒有歌曲清單'}</p>}
    {dialogOpen && <PlaylistDialog busy={busy} error={error} mutate={mutate} onClose={() => setDialogOpen(false)} />}
  </>
}

function PlaylistDetail({ data, busy, remaining, error, mutate, clearError }: PlaylistPageProps) {
  const { id } = useParams()
  const navigate = useNavigate()
  const [dialogOpen, setDialogOpen] = useState(false)
  const [deleteOpen, setDeleteOpen] = useState(false)
  const [addMapOpen, setAddMapOpen] = useState(false)
  const [removeMap, setRemoveMap] = useState<MapEntry | null>(null)
  const [beatmap, setBeatmap] = useState('')
  const [query, setQuery] = useState('')
  const [min, setMin] = useState('')
  const [max, setMax] = useState('')
  const [sort, setSort] = useState<MapSort>({ key: 'title', descending: false })
  const playlist = data.playlists.find(item => item.id === Number(id))
  const keyword = query.trim().toLocaleLowerCase()
  const lower = min === '' ? 0 : Number(min)
  const upper = max === '' ? Infinity : Number(max)
  const filteringStars = min !== '' || max !== ''
  const filtered = (playlist?.maps ?? []).filter(map => {
    if (lower > upper || lower < 0 || upper < 0) return false
    return map.title.toLocaleLowerCase().includes(keyword)
      && (!filteringStars || (map.stars != null && map.stars >= lower && map.stars <= upper))
  }).sort((a, b) => {
    const left = a[sort.key]
    const right = b[sort.key]
    if (left == null && right != null) return 1
    if (right == null && left != null) return -1
    const comparison = typeof left === 'number' && typeof right === 'number'
      ? left - right : mapNameCollator.compare(String(left ?? ''), String(right ?? ''))
    return comparison * (sort.descending ? -1 : 1)
      || mapNameCollator.compare(a.title, b.title) || a.beatmap_id - b.beatmap_id
  })
  const visible = useLazyList(filtered, `${id}|${query}|${min}|${max}|${sort.key}|${sort.descending}`)
  if (!playlist) return <h2>找不到歌曲清單</h2>
  function sortableHeader(key: MapSortKey, label: string) {
    const active = sort.key === key
    const Icon = active ? (sort.descending ? ChevronDown : ChevronUp) : ArrowUpDown
    return <th key={key} aria-sort={active ? (sort.descending ? 'descending' : 'ascending') : 'none'}>
      <button type="button" onClick={() => setSort(previous => ({ key, descending: previous.key === key ? !previous.descending : false }))}>
        {label}<Icon size={15} aria-hidden="true" />
      </button>
    </th>
  }
  return <>
    <div className="osu-heading"><h2>{playlist.name}</h2><div className="osu-actions">
      {playlist.can_edit && <button disabled={busy} aria-haspopup="dialog" onClick={() => { clearError(); setBeatmap(''); setAddMapOpen(true) }}>新增歌曲</button>}
      {playlist.can_edit && <button disabled={busy} aria-haspopup="dialog" onClick={() => { clearError(); setDialogOpen(true) }}>編輯清單</button>}
      {playlist.can_delete && <button className="osu-danger-button" disabled={busy} aria-haspopup="dialog" onClick={() => { clearError(); setDeleteOpen(true) }}>刪除清單</button>}
      <button disabled={busy} onClick={() => void mutate('/playlists/refresh', {})}><RefreshCw size={16} />刷新({remaining})</button>
    </div></div>
    <dl className="osu-playlist-info">
      <div><dt>星數範圍</dt><dd>{starRangeText(playlist)}</dd></div>
      <div><dt>創建者</dt><dd>{playlist.creator || '未記錄'}</dd></div>
      <div><dt>可編輯者</dt><dd>{playlist.editors.length ? playlist.editors.map(memberLabel).join('、') : '無'}</dd></div>
    </dl>
    <h3>歌曲（{filtered.length === playlist.maps.length ? playlist.maps.length : `${filtered.length} / ${playlist.maps.length}`} 首）</h3>
    <PlaylistFilters query={query} min={min} max={max} placeholder="搜尋圖譜名稱" setQuery={setQuery} setMin={setMin} setMax={setMax} />
    {lower > upper && <p role="alert">最低星數不可大於最高星數</p>}
    <div className="osu-table osu-playlist-map-table" tabIndex={filtered.length > 10 ? 0 : undefined} aria-label="歌曲清單"><table><thead><tr>
      {sortableHeader('title', '圖譜名稱')}<th>模式</th>{sortableHeader('stars', '星數')}{sortableHeader('total_length', '長度')}
      {sortableHeader('bpm', 'BPM')}{sortableHeader('cs', 'CS')}{sortableHeader('ar', 'AR')}{sortableHeader('od', 'OD')}{sortableHeader('hp', 'HP')}
      {playlist.can_edit && <th>操作</th>}</tr></thead><tbody>
      {visible.items.map(map => <tr key={map.beatmap_id}>
        <td><a className="osu-playlist-map" href={`https://osu.ppy.sh/beatmaps/${map.beatmap_id}`} target="_blank" rel="noreferrer">
          {map.cover && <img src={map.cover} alt="" loading="lazy" />}{map.title}
        </a></td>
        <td>{map.mode ? modeNames[map.mode] || map.mode : '—'}</td>
        <td>{map.stars == null ? '—' : `${mapNumber(map.stars)}★`}</td>
        <td>{mapDuration(map.total_length)}</td>
        {[map.bpm, map.cs, map.ar, map.od, map.hp].map((value, index) => <td key={index}>{mapNumber(value)}</td>)}
        {playlist.can_edit && <td><button type="button" className="osu-secondary-button" disabled={busy} aria-haspopup="dialog" onClick={() => { clearError(); setRemoveMap(map) }}>移除</button></td>}
      </tr>)}
      {visible.more && <tr className="osu-lazy-marker" ref={visible.marker} aria-hidden="true"><td colSpan={playlist.can_edit ? 10 : 9} /></tr>}
    </tbody></table>{!filtered.length && <p>{playlist.maps.length ? '沒有符合的圖譜' : '清單目前沒有歌曲'}</p>}</div>
    {dialogOpen && playlist.can_edit && <PlaylistDialog playlist={playlist} busy={busy} error={error} mutate={mutate} onClose={() => setDialogOpen(false)} />}
    {addMapOpen && playlist.can_edit && <OsuDialog title="新增歌曲" busy={busy} onClose={() => setAddMapOpen(false)}>
      <form className="osu-dialog-form" onSubmit={async event => {
        event.preventDefault()
        if (await mutate(`/playlists/${playlist.id}/maps`, { beatmap: beatmap.trim() })) {
          setBeatmap('')
          setAddMapOpen(false)
        }
      }}>
        <label>圖譜連結或難度 ID<input required autoFocus disabled={busy} value={beatmap} onChange={event => setBeatmap(event.target.value)} placeholder="https://osu.ppy.sh/beatmaps/123" /></label>
        {error && <p className="osu-error" role="alert">{error}</p>}
        <div className="osu-dialog-actions">
          <button type="button" className="osu-secondary-button" disabled={busy} onClick={() => setAddMapOpen(false)}>取消</button>
          <button type="submit" disabled={busy || !beatmap.trim()}>新增歌曲</button>
        </div>
      </form>
    </OsuDialog>}
    {removeMap && playlist.can_edit && <OsuDialog title="移除歌曲" busy={busy} onClose={() => setRemoveMap(null)}>
      <p>確定從「{playlist.name}」移除「{removeMap.title}」嗎？</p>
      {error && <p className="osu-error" role="alert">{error}</p>}
      <div className="osu-dialog-actions">
        <button type="button" className="osu-secondary-button" disabled={busy} autoFocus onClick={() => setRemoveMap(null)}>取消</button>
        <button type="button" className="osu-danger-button" disabled={busy} onClick={async () => {
          if (await mutate(`/playlists/${playlist.id}/maps/${removeMap.beatmap_id}/remove`, {})) setRemoveMap(null)
        }}>確認移除</button>
      </div>
    </OsuDialog>}
    {deleteOpen && playlist.can_delete && <OsuDialog title="刪除清單" busy={busy} onClose={() => setDeleteOpen(false)}>
      <p>確定刪除「{playlist.name}」及其中 {playlist.maps.length} 首歌曲嗎？</p>
      <p>使用此清單的房間將取消指定歌曲清單。</p>
      {error && <p className="osu-error" role="alert">{error}</p>}
      <div className="osu-dialog-actions">
        <button type="button" className="osu-secondary-button" disabled={busy} autoFocus onClick={() => setDeleteOpen(false)}>取消</button>
        <button type="button" className="osu-danger-button" disabled={busy} onClick={async () => {
          if (await mutate(`/playlists/${playlist.id}/delete`, {})) {
            setDeleteOpen(false)
            navigate('/osu/playlists')
          }
        }}>確認刪除</button>
      </div>
    </OsuDialog>}
  </>
}

function AccountLink({ data, busy, mutate, error }: { data: Overview; busy: boolean; mutate: PlaylistPageProps['mutate']; error: string }) {
  const [profile, setProfile] = useState('')
  const account = data.account
  const [confirmUnlink, setConfirmUnlink] = useState(false)
  const [ircPassword, setIrcPassword] = useState('')
  const [confirmIrcUnlink, setConfirmIrcUnlink] = useState(false)
  const irc = data.irc
  const ircLabels: Record<IrcAssociation['status'], string> = {
    pending: '等待驗證', verified: '已關聯', connected: '已關聯 · 連線中',
    offline: irc?.verified ? '已關聯 · 等待重連' : '等待重連驗證',
    invalid: 'IRC 密碼驗證失敗', key_error: '憑證無法解密，請重新關聯',
  }
  return <>
    <h2>帳號關聯</h2>
    <div className="osu-panel osu-account-panel">
      {account ? <div className="osu-account-profile">
        {account.avatar_url && <img src={account.avatar_url} alt="" />}
        <div><a href={`https://osu.ppy.sh/users/${account.osu_user_id}`} target="_blank" rel="noreferrer"><strong>{account.osu_username}</strong></a>
          <p>osu! ID {account.osu_user_id}</p>
          <Link to={`/osu/records/${account.osu_user_id}`}>查看玩家紀錄</Link>
        </div>
      </div> : <p>尚未關聯 osu! 帳號</p>}
      <form className="osu-form" onSubmit={async event => {
        event.preventDefault()
        if (await mutate('/account', { profile: profile.trim() })) setProfile('')
      }}>
        <label>osu! 個人頁面網址或玩家 ID<input required disabled={busy} value={profile} onChange={event => setProfile(event.target.value)} placeholder="https://osu.ppy.sh/users/123456" /></label>
        <button disabled={busy || !profile.trim()}>{account ? '更新關聯' : '建立關聯'}</button>
        {account && <button type="button" className="osu-secondary-button" disabled={busy} onClick={() => setConfirmUnlink(true)}>解除關聯</button>}
      </form>
    </div>
    {account && <div className="osu-panel osu-account-panel">
      <h3>IRC 帳號關聯</h3>
      <dl className="osu-playlist-info">
        <div><dt>IRC 使用者名稱</dt><dd>{irc?.username || account.osu_username.replaceAll(' ', '_')}</dd></div>
        <div><dt>關聯狀態</dt><dd>{irc ? ircLabels[irc.status] : '尚未關聯'}</dd></div>
      </dl>
      <p>請從 <a href="https://osu.ppy.sh/home/account/edit" target="_blank" rel="noreferrer">osu! 帳號設定</a> 取得 IRC 密碼。</p>
      <form className="osu-form" onSubmit={async event => {
        event.preventDefault()
        if (await mutate('/account/irc', { password: ircPassword })) setIrcPassword('')
      }}>
        <label>IRC 密碼<input type="password" autoComplete="new-password" required disabled={busy}
          value={ircPassword} onChange={event => setIrcPassword(event.target.value)} placeholder="輸入 IRC 密碼" /></label>
        <button disabled={busy || !ircPassword}>{irc ? '更新 IRC 關聯' : '關聯 IRC'}</button>
        {irc && <button type="button" className="osu-secondary-button" disabled={busy} onClick={() => setConfirmIrcUnlink(true)}>解除 IRC 關聯</button>}
      </form>
    </div>}
    {confirmIrcUnlink && irc && <OsuDialog title="解除 IRC 關聯" busy={busy} onClose={() => setConfirmIrcUnlink(false)}>
      <p>確定解除 IRC 關聯？此帳號建立的房間將停止監聽。</p>
      {error && <p className="osu-error" role="alert">{error}</p>}
      <div className="osu-dialog-actions">
        <button className="osu-secondary-button" type="button" disabled={busy} onClick={() => setConfirmIrcUnlink(false)}>取消</button>
        <button className="osu-danger-button" type="button" disabled={busy} onClick={async () => {
          if (await mutate('/account/irc', { password: null })) setConfirmIrcUnlink(false)
        }}>確認解除</button>
      </div>
    </OsuDialog>}
    {confirmUnlink && account && <OsuDialog title="解除帳號關聯" busy={busy} onClose={() => setConfirmUnlink(false)}>
      <p>確定解除與 {account.osu_username} 的關聯嗎？IRC 關聯及此帳號建立的房間監聽也會解除。</p>
      {error && <p className="osu-error" role="alert">{error}</p>}
      <div className="osu-dialog-actions">
        <button className="osu-secondary-button" type="button" disabled={busy} onClick={() => setConfirmUnlink(false)}>取消</button>
        <button className="osu-danger-button" type="button" disabled={busy} onClick={async () => {
          if (await mutate('/account', { profile: null })) setConfirmUnlink(false)
        }}>確認解除</button>
      </div>
    </OsuDialog>}
  </>
}

type RankedPlayer = {
  user_id: number; username: string; total_score: number; average_accuracy: number | null; plays: number; accuracy_plays: number
  pp: number | null; global_rank: number | null; country_rank: number | null
}
type RankedMap = { beatmap_id: number; title: string; stars: number | null }
type RankedPlay = Pick<Score, 'user_id' | 'username' | 'score' | 'accuracy' | 'mods' | 'pp' | 'max_combo' | 'statistics'> & { player_ranking: PlayerRanking }
type RankingData = { players: RankedPlayer[]; maps: RankedMap[] }
type MapRankingData = { scores: RankedPlay[]; accuracies: RankedPlay[] }
type RankingRow = { user_id: number; username: string; value: number; detail: string; extraDetail?: string; ranking: PlayerRanking }

function RankingTable({ title, valueLabel, detailLabel, extraDetailLabel, fullWidth = false, loading = false, rows, format }: {
  title: string; valueLabel: string; detailLabel: string; extraDetailLabel?: string; fullWidth?: boolean; loading?: boolean; rows: RankingRow[]; format: (value: number) => string
}) {
  const visible = useLazyList(rows, title, 10)
  let rank = 0
  return <section className={`osu-ranking-panel${fullWidth ? " osu-ranking-full-width" : ""}`}>
    <h3>{title}</h3>
    <div className="osu-table osu-ranking-table" tabIndex={rows.length > 5 ? 0 : undefined} aria-label={title} aria-busy={loading}><table><thead><tr><th>排名</th><th>玩家</th><th>{valueLabel}</th><th>{detailLabel}</th>{extraDetailLabel && <th>{extraDetailLabel}</th>}</tr></thead><tbody>
      {visible.items.map((row, index) => {
        if (index === 0 || row.value !== rows[index - 1].value) rank = index + 1
        return <tr key={row.user_id}><td>{rank}</td><td><RankedPlayerLink player={{ id: row.user_id, username: row.username }} ranking={row.ranking} /></td><td><strong>{format(row.value)}</strong></td><td>{row.detail}</td>{extraDetailLabel && <td>{row.extraDetail ?? "—"}</td>}</tr>
      })}
      {visible.more && <tr className="osu-lazy-marker" ref={visible.marker} aria-hidden="true"><td colSpan={extraDetailLabel ? 5 : 4} /></tr>}
    </tbody></table>{!rows.length && <p>{loading ? '載入排行榜中…' : '暫無排行紀錄'}</p>}</div>
  </section>
}

function BeatmapRankingTable({ title, rows, sortBy, loading }: {
  title: string; rows: RankedPlay[]; sortBy: 'score' | 'accuracy'; loading: boolean
}) {
  const visible = useLazyList(rows, title, 10)
  let rank = 0
  return <section className="osu-ranking-panel osu-ranking-full-width">
    <h3>{title}</h3>
    <div className="osu-table osu-ranking-table" tabIndex={rows.length > 5 ? 0 : undefined} aria-label={title} aria-busy={loading}>
      <table><thead><tr><th>排名</th><th>玩家</th><th>Mods</th><th>PP</th><th>分數</th><th>準確度</th>
        <th>最大連擊</th><th>300</th><th>100</th><th>50</th><th>Miss</th></tr></thead><tbody>
        {visible.items.map((row, index) => {
          if (index === 0 || row[sortBy] !== rows[index - 1][sortBy]) rank = index + 1
          return <tr key={row.user_id}>
            <td>{rank}</td><td><RankedPlayerLink player={{ id: row.user_id, username: row.username }} ranking={row.player_ranking} /></td>
            <td>{scoreModsText(row.mods)}</td><td>{mapNumber(row.pp)}</td>
            <td className={sortBy === 'score' ? 'osu-ranking-best' : undefined}>{number(row.score)}</td>
            <td className={sortBy === 'accuracy' ? 'osu-ranking-best' : undefined}>{accuracyText(row.accuracy)}</td>
            <td>{row.max_combo == null ? '—' : number(row.max_combo)}</td>
            {hitColumns.map(([legacy, modern]) => <td key={legacy}>{row.statistics[legacy] ?? row.statistics[modern] ?? 0}</td>)}
          </tr>
        })}
        {visible.more && <tr className="osu-lazy-marker" ref={visible.marker} aria-hidden="true"><td colSpan={11} /></tr>}
      </tbody></table>{!rows.length && <p>{loading ? '載入排行榜中…' : '暫無排行紀錄'}</p>}
    </div>
  </section>
}

function Rankings({ revision, remaining, busy, refresh }: {
  revision: number; remaining: number; busy: boolean; refresh: () => Promise<boolean>
}) {
  const [data, setData] = useState<RankingData | null>(null)
  const [mapId, setMapId] = useState<number | null>(null)
  const [mapSortBy, setMapSortBy] = useState<'score' | 'accuracy'>('score')
  const [mapQuery, setMapQuery] = useState('')
  const [mapOptionLimit, setMapOptionLimit] = useState(40)
  const [mapData, setMapData] = useState<{ id: number; result: MapRankingData } | null>(null)
  const [error, setError] = useState('')
  const [mapError, setMapError] = useState('')
  const mapInputId = useId()
  const sortInputId = useId()
  useEffect(() => {
    let active = true
    api<RankingData>('/rankings').then(result => {
      if (!active) return
      setData(result)
      setError('')
      setMapId(previous => result.maps.some(map => map.beatmap_id === previous) ? previous : result.maps[0]?.beatmap_id ?? null)
    }).catch(cause => { if (active) setError(String(cause)) })
    return () => { active = false }
  }, [revision])
  useEffect(() => {
    let active = true
    setMapError('')
    if (mapId != null) api<MapRankingData>(`/rankings/maps/${mapId}`).then(result => {
      if (active) setMapData({ id: mapId, result })
    }).catch(cause => { if (active) setMapError(String(cause)) })
    return () => { active = false }
  }, [mapId, revision])

  const players = data?.players ?? []
  const maps = data?.maps ?? []
  const filteredMaps = maps.filter(map => {
    const searchable = `${map.title} ${map.beatmap_id}`.toLocaleLowerCase()
    return mapQuery.trim().toLocaleLowerCase().split(/\s+/).every(keyword => searchable.includes(keyword))
  })
  const displayedMap = maps.find(map => map.beatmap_id === mapData?.id)
  const selectedMap = displayedMap ?? maps.find(map => map.beatmap_id === mapId)
  const mapResult = displayedMap ? mapData?.result : null
  const rankingsLoading = !data && !error
  const mapLoading = rankingsLoading || (mapId != null && !mapResult && !mapError)
  const totalRows = players.filter(player => player.plays > 0).map(player => ({ user_id: player.user_id, username: player.username, ranking: player, value: player.total_score, detail: number(player.plays) }))
  const averageRows = players.filter(player => player.average_accuracy != null).map(player => ({
    user_id: player.user_id, username: player.username, ranking: player, value: player.average_accuracy!, detail: number(player.accuracy_plays),
  })).sort((a, b) => b.value - a.value || a.user_id - b.user_id)
  const ppRows = players.filter(player => player.pp != null).map(player => ({
    user_id: player.user_id, username: player.username, ranking: player, value: player.pp!,
    detail: player.global_rank == null ? '—' : '#' + number(player.global_rank),
    extraDetail: player.country_rank == null ? '—' : '#' + number(player.country_rank),
  })).sort((a, b) => b.value - a.value || a.user_id - b.user_id)

  return <>
    <div className="osu-heading"><h2>排行榜</h2><button disabled={busy} onClick={() => void refresh()}><RefreshCw size={16} />刷新({remaining})</button></div>
    {error && <p className="osu-error" role="alert">{error}</p>}
      <h3>玩家排行</h3>
      <div className="osu-ranking-grid">
        <RankingTable title="總分數排行" valueLabel="累積分數" detailLabel="紀錄場次" loading={rankingsLoading} rows={totalRows} format={cumulativeScore} />
        <RankingTable title="平均準確度排行" valueLabel="平均準確度" detailLabel="紀錄場次" loading={rankingsLoading} rows={averageRows} format={accuracyText} />
        <RankingTable title="PP 排行（osu!）" valueLabel="PP" detailLabel="全球排名" extraDetailLabel="國內排名" fullWidth loading={rankingsLoading} rows={ppRows} format={value => number(Number(value.toFixed(2)))} />
      </div>
      <h3>圖譜排行</h3>
      <div className="osu-ranking-map-controls">
      <div className="osu-ranking-map-picker">
        <label htmlFor={mapInputId}>選擇圖譜</label>
        <Select<RankedMap> inputId={mapInputId} instanceId={mapInputId} className="osu-member-select" classNamePrefix="osu-member"
          options={filteredMaps.slice(0, mapOptionLimit)} value={selectedMap ?? null} inputValue={mapQuery}
          onInputChange={(value, meta) => { if (meta.action === 'input-change' || meta.action === 'menu-close') { setMapQuery(value); setMapOptionLimit(40) } }}
          onChange={map => { setMapId(map?.beatmap_id ?? null); setMapQuery(''); setMapOptionLimit(40) }}
          getOptionValue={map => String(map.beatmap_id)} getOptionLabel={map => `${map.title}${map.stars == null ? '' : ` · ${mapNumber(map.stars)}★`}`}
          filterOption={null}
          onMenuScrollToBottom={() => setMapOptionLimit(limit => limit + 40)}
          placeholder="輸入圖譜名稱或 ID" noOptionsMessage={() => '沒有符合的圖譜'} isSearchable openMenuOnFocus openMenuOnClick />
      </div>
      <div className="osu-ranking-sort-picker">
        <label htmlFor={sortInputId}>排行依據</label>
        <Select<{ value: 'score' | 'accuracy'; label: string }> inputId={sortInputId} instanceId={sortInputId} className="osu-member-select" classNamePrefix="osu-member"
          options={[{ value: 'score', label: '分數' }, { value: 'accuracy', label: '準確度' }] as const}
          value={mapSortBy === 'score' ? { value: 'score', label: '分數' } : { value: 'accuracy', label: '準確度' }}
          onChange={option => setMapSortBy(option?.value ?? 'score')} isSearchable={false} />
      </div>
      </div>
      <p className="osu-ranking-map-link">{displayedMap && <a href={`https://osu.ppy.sh/beatmaps/${displayedMap.beatmap_id}`} target="_blank" rel="noreferrer">查看圖譜</a>}</p>
      {mapError && <p className="osu-error" role="alert">{mapError}</p>}
      <div className="osu-ranking-grid">
        <BeatmapRankingTable key={`${displayedMap?.beatmap_id ?? ''}:${mapSortBy}`}
          title={mapSortBy === 'score' ? '最高分數排行' : '最高準確度排行'}
          rows={(mapSortBy === 'score' ? mapResult?.scores : mapResult?.accuracies) ?? []}
          sortBy={mapSortBy} loading={mapLoading} />
      </div>
  </>
}

type PlayerSummary = {
  plays: number; total_score: number; average_accuracy: number | null
  count_300: number; count_100: number; count_50: number; count_miss: number
  global_rank: number | null; country_rank: number | null; pp: number | null
  global_rank_change_1d: number | null; country_rank_change_1d: number | null
  global_rank_baseline_date: string | null; country_rank_baseline_date: string | null; pp_baseline_date: string | null
  pp_change_1d: number | null; average_accuracy_change_1d: number | null
  plays_change_1d: number; total_score_change_1d: number
  count_300_change_1d: number; count_100_change_1d: number; count_50_change_1d: number; count_miss_change_1d: number
}
type PlayerHistoryPage = { scores: Score[]; summary: PlayerSummary | null; nextOffset: number | null }
type PlayerSync = { status: 'running' | 'done' | 'error'; error: string | null }

function Records({ data }: { data: Overview }) {
  const { id } = useParams()
  const navigate = useNavigate()
  const linkedId = data.account?.osu_user_id
  const selectedId = id || (linkedId == null ? '' : String(linkedId))
  const [displayedPlayerId, setDisplayedPlayerId] = useState(selectedId)
  const displayedId = selectedId ? displayedPlayerId || selectedId : ''
  const players = linkedId != null && !data.players.some(player => player.user_id === linkedId)
    ? [{ user_id: linkedId, username: data.account!.osu_username, plays: 0 }, ...data.players] : data.players
  const playerInputId = useId()
  const playerOptions = players.map(player => ({ value: String(player.user_id), label: player.username }))
  if (displayedId && !playerOptions.some(option => option.value === displayedId)) {
    playerOptions.push({ value: displayedId, label: '#' + displayedId })
  }
  if (linkedId == null) playerOptions.unshift({ value: '', label: '請選擇' })
  const selectedPlayer = playerOptions.find(option => option.value === displayedId) ?? null
  const [selectedMode, setSelectedMode] = useState<string | null>('osu')
  const [selectedStatus, setSelectedStatus] = useState<'completed' | 'incomplete' | ''>('completed')
  const [syncRevision, setSyncRevision] = useState(0)
  const [refreshRequest, setRefreshRequest] = useState(0)
  const [syncing, setSyncing] = useState(false)
  const modeQuery = (selectedMode == null ? '' : '&mode=' + encodeURIComponent(selectedMode)) +
    (selectedStatus ? '&status=' + selectedStatus : '')
  const [scores, setScores] = useState<Score[]>([])
  const [summary, setSummary] = useState<PlayerSummary | null>(null)
  const [nextOffset, setNextOffset] = useState<number | null>(null)
  const [loadingMore, setLoadingMore] = useState(false)
  const [pageError, setPageError] = useState(false)
  const [error, setError] = useState('')
  const generation = useRef(0)
  const loadingRef = useRef(false)
  const historyKey = useRef('')
  const loadedCount = useRef(0)

  useEffect(() => {
    let active = true
    const version = ++generation.current
    const key = selectedId + modeQuery
    const sameHistory = historyKey.current === key
    historyKey.current = key
    const targetCount = sameHistory ? Math.max(20, loadedCount.current) : 20
    loadingRef.current = true
    setLoadingMore(true); setPageError(false)
    if (!sameHistory) loadedCount.current = 0
    async function refreshHistory() {
      try {
        const rows: Score[] = []
        let firstSummary: PlayerSummary | null = null
        let offset: number | null = 0
        while (offset != null && rows.length < targetCount) {
          const limit = Math.min(100, targetCount - rows.length)
          const page: PlayerHistoryPage = await api<PlayerHistoryPage>(
            `/players/${selectedId}?limit=${limit}&offset=${offset}${modeQuery}`)
          if (!active || generation.current !== version) return
          if (offset === 0) firstSummary = page.summary
          rows.push(...page.scores)
          offset = page.nextOffset
        }
        loadedCount.current = rows.length
        setScores(rows); setSummary(firstSummary); setNextOffset(offset)
        setDisplayedPlayerId(selectedId)
      } catch (cause) {
        if (!active) return
        if (!sameHistory) {
          setScores([]); setSummary(null); setNextOffset(null)
          setDisplayedPlayerId(selectedId)
        }
        setError(String(cause))
      } finally {
        if (active && generation.current === version) {
          loadingRef.current = false
          setLoadingMore(false)
        }
      }
    }
    if (selectedId) void refreshHistory()
    else {
      setDisplayedPlayerId('')
      setScores([]); setSummary(null); setNextOffset(null)
      loadingRef.current = false; setLoadingMore(false)
    }
    return () => { active = false; generation.current++ }
  }, [selectedId, modeQuery, syncRevision])

  useEffect(() => {
    let active = true
    let timer: number
    setError('')
    setSyncing(Boolean(selectedId))
    if (!selectedId) return
    const path = '/players/' + selectedId
    async function waitForSync() {
      try {
        const result = await api<{ sync: PlayerSync | null }>(path + '/sync')
        if (!active) return
        if (result.sync?.status === 'running') {
          timer = window.setTimeout(waitForSync, 1500)
          return
        }
        setSyncRevision(revision => revision + 1)
        setSyncing(false)
        if (result.sync?.error) setError(result.sync.error)
      } catch (cause) { if (active) { setError(String(cause)); setSyncing(false) } }
    }
    api(path + '/sync', {}, data.csrfToken).then(() => {
      if (active) timer = window.setTimeout(waitForSync, 1000)
    }).catch(cause => { if (active) { setError(String(cause)); setSyncing(false) } })
    return () => { active = false; clearTimeout(timer) }
  }, [selectedId, data.csrfToken, refreshRequest])

  const loadMore = useCallback(async () => {
    if (!selectedId || nextOffset == null || loadingRef.current) return
    const version = generation.current
    loadingRef.current = true
    setLoadingMore(true); setPageError(false)
    try {
      const page = await api<PlayerHistoryPage>(`/players/${selectedId}?limit=20&offset=${nextOffset}${modeQuery}`)
      if (generation.current !== version) return
      setScores(previous => {
        const seen = new Set(previous.map(score => score.record_id))
        return [...previous, ...page.scores.filter(score => !seen.has(score.record_id))]
      })
      loadedCount.current += page.scores.length
      setNextOffset(page.nextOffset)
    } catch (cause) {
      if (generation.current === version) { setError(String(cause)); setPageError(true) }
    } finally {
      if (generation.current === version) { loadingRef.current = false; setLoadingMore(false) }
    }
  }, [selectedId, nextOffset, modeQuery])

  const stats: { label: string; value: string; change?: number | null; baselineDate?: string | null; percent?: boolean }[] = [
    { label: '紀錄次數', value: number(summary?.plays ?? 0), change: summary?.plays_change_1d ?? null },
    { label: '全球排名', value: summary?.global_rank == null ? '—' : '#' + number(summary.global_rank), change: summary?.global_rank_change_1d ?? null, baselineDate: summary?.global_rank_baseline_date },
    { label: '國內排名', value: summary?.country_rank == null ? '—' : '#' + number(summary.country_rank), change: summary?.country_rank_change_1d ?? null, baselineDate: summary?.country_rank_baseline_date },
    { label: 'PP', value: summary?.pp == null ? '—' : number(Number(summary.pp.toFixed(2))), change: summary?.pp_change_1d ?? null, baselineDate: summary?.pp_baseline_date },
    { label: '平均準確度', value: accuracyText(summary?.average_accuracy), change: summary?.average_accuracy_change_1d ?? null, percent: true },
    { label: '累積分數', value: cumulativeScore(summary?.total_score ?? 0), change: summary?.total_score_change_1d ?? null },
    { label: '300', value: number(summary?.count_300 ?? 0), change: summary?.count_300_change_1d ?? null },
    { label: '100', value: number(summary?.count_100 ?? 0), change: summary?.count_100_change_1d ?? null },
    { label: '50', value: number(summary?.count_50 ?? 0), change: summary?.count_50_change_1d ?? null },
    { label: 'MISS', value: number(summary?.count_miss ?? 0), change: summary?.count_miss_change_1d ?? null },
  ]
  function renderStat({ label, value, change, baselineDate, percent }: typeof stats[number]) {
    const delta = change == null ? null : Number((change * (percent ? 100 : 1)).toFixed(2))
    const changeText = delta == null ? '—' : (delta > 0 ? '+' : '') + (percent ? delta.toFixed(2) + '%' : label === '累積分數' ? cumulativeScore(delta) : number(delta))
    return <div key={label}><span>{label}</span><strong className="osu-stat-value">{value}
      {change !== undefined && <small className={`osu-stat-change${delta == null || delta === 0 ? '' : delta > 0 ? ' positive' : ' negative'}`}
        title={delta == null ? '尚無可比較資料' : baselineDate ? `與 ${baselineDate}（台灣時間）的紀錄相比` : '與昨天結束時相比（台灣時間）'}>({changeText})</small>}
    </strong></div>
  }

  return <><h2>玩家紀錄</h2>
    <label htmlFor={playerInputId}>選擇玩家</label>
    <div className="osu-player-picker">
      {displayedId && <Avatar src={`https://a.ppy.sh/${displayedId}`}
        name={selectedPlayer?.label ?? '#' + displayedId} className="osu-player-picker-avatar" />}
      <Select inputId={playerInputId} instanceId={playerInputId} className="osu-member-select" classNamePrefix="osu-member"
      options={playerOptions} value={selectedPlayer}
      placeholder="請選擇玩家" onChange={option => navigate('/osu/records/' + (option?.value ?? ''))} />
      <button disabled={!selectedId || displayedId !== selectedId || syncing} onClick={() => setRefreshRequest(request => request + 1)}><RefreshCw size={16} />刷新</button>
    </div>

    {error && <p role="alert">{error}</p>}
    {selectedId && <><div className="osu-stats osu-player-overview">{stats.slice(0, 5).map(renderStat)}</div>
      <div className="osu-stats osu-player-totals">{stats.slice(5).map(renderStat)}</div>
      <div className="osu-heading"><h3>近期遊玩圖譜與歷史成績</h3>
        <div className="osu-actions osu-history-filters">
        <div className="osu-history-status-filter"><Select className="osu-member-select" classNamePrefix="osu-member"
          aria-label="完成狀態" options={statusOptions}
          value={statusOptions.find(option => option.value === selectedStatus) ?? statusOptions[0]}
          onChange={option => setSelectedStatus(option?.value ?? '')} /></div>
        <div className="osu-history-mode-filter"><Select isClearable className="osu-member-select" classNamePrefix="osu-member"
          aria-label="遊玩模式" placeholder="所有模式" options={modeOptions}
          value={modeOptions.find(option => option.value === selectedMode) ?? null}
          onChange={option => setSelectedMode(option?.value ?? null)} /></div>
        </div>
      </div><ScoreTable scores={scores} hasMore={nextOffset != null && !loadingMore && !pageError} onLoadMore={loadMore} />
      {pageError && <button onClick={() => void loadMore()}>重新載入更多紀錄</button>}</>}
  </>
}

export default function Osu() {
  const [data, setData] = useState<Overview | null>(null)
  const visibleRooms = useLazyList(data?.rooms ?? [], 'rooms', 10)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [revision, setRevision] = useState(0)
  const [nextRefreshAt, setNextRefreshAt] = useState(0)
  const [pendingSync, setPendingSync] = useState<{ roomId: number | null; random: boolean; expires: number } | null>(null)
  const [now, setNow] = useState(Date.now)
  const remaining = nextRefreshAt ? Math.max(0, Math.ceil((nextRefreshAt - now) / 1000)) : 60
  const [roomDialogOpen, setRoomDialogOpen] = useState(false)
  const [roomId, setRoomId] = useState('')
  const [roomName, setRoomName] = useState('')
  const [playlistId, setPlaylistId] = useState('')
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 250)
    return () => clearInterval(timer)
  }, [])
  useEffect(() => {
    if (busy) return
    let active = true
    async function refresh() {
      try {
        const result = await api<Overview>()
        if (active) {
          setData(result)
          setRevision(value => value + 1)
          setError('')
        }
      } catch (e) {
        if (active) setError(String(e))
      } finally {
        if (active) {
          const refreshedAt = Date.now()
          setNow(refreshedAt)
          setNextRefreshAt(refreshedAt + REFRESH_INTERVAL)
        }
      }
    }
    const timer = window.setTimeout(refresh, Math.max(0, nextRefreshAt - Date.now()))
    return () => { active = false; clearTimeout(timer) }
  }, [nextRefreshAt, busy])
  useEffect(() => {
    if (!pendingSync || busy) return
    let active = true
    let timer: number
    async function check() {
      try {
        const overview = await api<Overview>()
        if (!active || !pendingSync) return
        const pending = overview.rooms.some(room =>
          (pendingSync.roomId === null || room.id === pendingSync.roomId) &&
          (room.refresh_pending || (pendingSync.random && room.random_pending)))
        setData(overview)
        if (!pending || Date.now() >= pendingSync.expires) {
          setRevision(value => value + 1)
          const refreshedAt = Date.now()
          setNow(refreshedAt)
          setNextRefreshAt(refreshedAt + REFRESH_INTERVAL)
          setPendingSync(null)
          return
        }
      } catch (e) {
        if (!active || !pendingSync) return
        if (Date.now() >= pendingSync.expires) {
          setError(String(e))
          setPendingSync(null)
          return
        }
      }
      timer = window.setTimeout(check, 1000)
    }
    timer = window.setTimeout(check, 1000)
    return () => { active = false; clearTimeout(timer) }
  }, [pendingSync, busy])
  const verifyingIrc = Boolean(data?.irc && !data.irc.verified && ['pending', 'offline'].includes(data.irc.status))
  useEffect(() => {
    if (!verifyingIrc || busy) return
    let active = true
    let timer: number
    const deadline = Date.now() + 30_000
    async function check() {
      try {
        const result = await api<{ irc: IrcAssociation | null }>('/account/irc')
        if (!active) return
        setData(previous => previous ? { ...previous, irc: result.irc, ircConfigured: Boolean(result.irc?.verified) } : previous)
        if (!result.irc || result.irc.verified || !['pending', 'offline'].includes(result.irc.status)) return
      } catch {
        if (!active) return
      }
      if (Date.now() < deadline) timer = window.setTimeout(check, 1000)
    }
    timer = window.setTimeout(check, 1000)
    return () => { active = false; clearTimeout(timer) }
  }, [verifyingIrc, busy])
  async function mutate(path: string, body?: object) {
    if (!data || busy) return false
    setBusy(true); setError('')
    try {
      if (body !== undefined) await api(path, body, data.csrfToken)
      let overview = await api<Overview>()
      const random = path.endsWith('/random')
      if (random || (path.startsWith('/rooms') && path.endsWith('/refresh'))) {
        const targetRoom = path.match(/^\/rooms\/(\d+)\/(?:random|refresh)$/)?.[1]
        const pending = (value: Overview) => value.rooms.some(room =>
          (!targetRoom || room.id === Number(targetRoom)) && (room.refresh_pending || (random && room.random_pending)))
        // Read the local snapshot until Bancho's settings response is stored.
        // No additional osu! requests are issued while waiting.
        for (let attempt = 0; attempt < 4 && pending(overview); attempt++) {
          await new Promise(resolve => window.setTimeout(resolve, 500))
          overview = await api<Overview>()
        }
        setPendingSync(pending(overview) ? {
          roomId: targetRoom ? Number(targetRoom) : null, random, expires: Date.now() + 30_000,
        } : null)
      }
      setData(overview)
      setRevision(value => value + 1)
      const refreshedAt = Date.now()
      setNow(refreshedAt)
      setNextRefreshAt(refreshedAt + REFRESH_INTERVAL)
      return true
    }
    catch (e) { setError(e instanceof Error ? e.message : String(e)); return false }
    finally { setBusy(false) }
  }
  async function addRoom(event: FormEvent) {
    event.preventDefault()
    if (await mutate('/rooms', { id: roomId, name: roomName, playlist_id: playlistId })) {
      setRoomId(''); setRoomName(''); setPlaylistId(''); setRoomDialogOpen(false)
    }
  }
  return <section className="osu-page">
    <Link to="/" className="osu-back"><ArrowLeft size={17} />返回功能選項</Link>
    <h1>OSU!</h1>
    <nav className="osu-tabs" aria-label="OSU 功能">{tabs.map(({path, label, icon: Icon}) => <NavLink key={path} to={`/osu/${path}`}><Icon size={18} />{label}</NavLink>)}</nav>
    {error && <p className="osu-error" role="alert">{error}</p>}
    {data && !data.apiConfigured && <p className="osu-warning">尚未設定 osu! API 憑證，部分成績功能需等待設定。</p>}
    {!data ? <p>載入中…</p> : <Routes>
      <Route index element={<Navigate to="/osu/rooms" replace />} />
      <Route path="rooms" element={<>
      <div className="osu-heading"><h2>房間列表</h2><div className="osu-actions">
        <button disabled={busy || !data.ircConfigured} aria-haspopup="dialog" onClick={() => { setError(''); setRoomDialogOpen(true) }}>建立監聽</button>
        <button disabled={busy} onClick={() => void mutate('/rooms/refresh', {})}><RefreshCw size={16} />刷新({remaining})</button>
      </div></div>
      {!data.ircConfigured && <p className="osu-warning">建立監聽前請先完成 <Link to="/osu/account">osu! 與 IRC 帳號關聯</Link>。</p>}
      {roomDialogOpen && data.ircConfigured && <OsuDialog title="建立監聽" busy={busy} onClose={() => setRoomDialogOpen(false)}>
        <form className="osu-dialog-form" onSubmit={addRoom}>
          <label>房間 ID 或網址<input required autoFocus disabled={busy} value={roomId} onChange={e => setRoomId(e.target.value)} placeholder="123456 或 https://osu.ppy.sh/mp/123456" /></label>
          <label>房間名稱<input required disabled={busy} maxLength={100} value={roomName} onChange={e => setRoomName(e.target.value)} /></label>
          <label>歌曲清單（選填）<select disabled={busy} value={playlistId} onChange={e => setPlaylistId(e.target.value)}><option value="">不指定</option>{data.playlists.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
          {error && <p className="osu-error" role="alert">{error}</p>}
          <div className="osu-dialog-actions">
            <button type="button" className="osu-secondary-button" disabled={busy} onClick={() => setRoomDialogOpen(false)}>取消</button>
            <button type="submit" disabled={busy}>建立監聽</button>
          </div>
        </form>
      </OsuDialog>}
      <div className="osu-list">{visibleRooms.items.map(room => {
        const playlist = data.playlists.find(item => item.id === room.playlist_id)
        return <article className="osu-list-card" key={room.id}>
          <Link className="osu-room-link" to={`/osu/rooms/${room.id}`}><strong>{room.name}</strong><span>#{room.id} · {room.status} · {room.players.length} 位玩家{room.owner_name && ` · 監聽者 ${room.owner_name}`}</span></Link>
          <div className="osu-room-playlist"><span>歌曲清單 </span>{playlist ? <Link to={`/osu/playlists/${playlist.id}`}>{playlist.name}</Link> : <span>未指定</span>}</div>
        </article>
      })}{visibleRooms.more && <div className="osu-lazy-marker" ref={visibleRooms.marker} aria-hidden="true" />}</div>{!data.rooms.length && <p>目前沒有監聽房間</p>}</>} />
      <Route path="rooms/:id" element={<RoomDetail data={data} mutate={mutate} busy={busy} revision={revision} remaining={remaining} operationError={error} clearError={() => setError('')} />} />
      <Route path="playlists" element={<PlaylistList data={data} mutate={mutate} busy={busy} remaining={remaining} error={error} clearError={() => setError('')} />} />
      <Route path="playlists/:id" element={<PlaylistDetail data={data} mutate={mutate} busy={busy} remaining={remaining} error={error} clearError={() => setError('')} />} />
      <Route path="ranking" element={<Rankings revision={revision} remaining={remaining} busy={busy} refresh={() => mutate('')} />} />
      <Route path="records/:id?" element={<Records data={data} />} />
      <Route path="account" element={<AccountLink data={data} busy={busy} mutate={mutate} error={error} />} />
    </Routes>}
  </section>
}
