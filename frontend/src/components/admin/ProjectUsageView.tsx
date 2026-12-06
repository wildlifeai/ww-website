// Copyright (c) 2026
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Admin > Usage, Projects (#585): a UTC month's hosting bill shared out by each project's and
// user's usage. The amounts are typed here (cost_months); the split is lib/projectUsage.ts.
// Organisation subtotal rows, then a row per project that opens to its users.
import { Fragment, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { ChevronDown, ChevronRight, Download } from 'lucide-react'
import { supabase } from '../../config/supabase'
import { downloadBlob } from '../../lib/liveViewFiles'
import {
  COST_LINES, LINE_LABEL, LINE_MEASURE, SPLIT_LINES, currentMonth, fetchAdminProjectUsage, fetchCostMonths, gb,
  gpuMinutes, groupUsage, saveCostMonths, share, splitCosts, totalNzd, unsplit, usageCsv, userLabel,
  type CostLine, type Costs, type Sums,
} from '../../lib/projectUsage'

const MUTED: React.CSSProperties = { color: 'var(--text-muted)' }
const CELL: React.CSSProperties = { padding: '0.4rem 0.5rem', borderBottom: '1px solid var(--border)', textAlign: 'right', whiteSpace: 'nowrap' }
const NAME: React.CSSProperties = { ...CELL, textAlign: 'left', whiteSpace: 'normal' }
const INPUT: React.CSSProperties = {
  width: 110, padding: '0.35rem 0.5rem', fontSize: '0.85rem', border: '1px solid var(--border)',
  borderRadius: 'var(--radius)', background: 'var(--surface)', color: 'var(--text-color)',
}

const money = (n: number) => n.toLocaleString('en-NZ', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
const pct = (n: number) => `${Math.round(n * 100)}%`
const fixed = (n: number, places: number) => n.toLocaleString('en-NZ', { maximumFractionDigits: places })

/** The month's four amounts; blank removes a line. */
function CostForm({ month, stored }: { month: string; stored: Costs }) {
  const queryClient = useQueryClient()
  const [text, setText] = useState<Record<CostLine, string>>(() =>
    Object.fromEntries(COST_LINES.map(l => [l, stored[l] == null ? '' : String(stored[l])])) as Record<CostLine, string>)
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null)

  const submit = async (e: React.FormEvent) => {
    e.preventDefault()
    const costs: Costs = {}
    for (const l of COST_LINES) {
      const t = text[l].trim()
      if (t === '') continue
      const n = Number(t)
      if (!Number.isFinite(n) || n < 0) { setMsg({ ok: false, text: `${LINE_LABEL[l]}: type an amount of 0 or more.` }); return }
      costs[l] = Math.round(n * 100) / 100
    }
    setBusy(true); setMsg(null)
    try {
      await saveCostMonths(supabase, month, costs)
      await queryClient.invalidateQueries({ queryKey: ['cost-months', month] })
      setMsg({ ok: true, text: 'Saved' })
    } catch (err) {
      setMsg({ ok: false, text: err instanceof Error ? err.message : 'Not saved.' })
    } finally {
      setBusy(false)
    }
  }

  return (
    <form onSubmit={submit} style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'flex-end', gap: '0.75rem', marginBottom: '1rem' }}>
      {COST_LINES.map(l => (
        <label key={l} style={{ display: 'flex', flexDirection: 'column', gap: '0.2rem', fontSize: '0.8rem' }}>
          <span>{LINE_LABEL[l]} <span style={MUTED}>(NZ$)</span></span>
          <input
            type="number" min={0} step="0.01" inputMode="decimal" value={text[l]} placeholder="0.00" style={INPUT}
            onChange={e => setText(t => ({ ...t, [l]: e.target.value }))}
          />
        </label>
      ))}
      <button className="btn" type="submit" disabled={busy}>{busy ? 'Saving…' : 'Save amounts'}</button>
      {msg && <span role={msg.ok ? 'status' : 'alert'} style={{ fontSize: '0.8rem', color: msg.ok ? 'var(--success)' : 'var(--error)' }}>{msg.text}</span>}
    </form>
  )
}

/** The measure and NZ$ cells of a row, an organisation or a project. */
function Cells({ sums, all }: { sums: Sums; all: Sums }) {
  return (
    <>
      <td style={CELL}>{sums.photos_uploaded.toLocaleString()}</td>
      <td style={CELL}>{fixed(gb(sums.bytes_held), 2)}</td>
      <td style={CELL}>{fixed(gpuMinutes(sums.gpu_seconds), 1)}</td>
      {SPLIT_LINES.map(l => (
        <td key={l} style={CELL}>
          {money(sums.nzd[l])} <span style={{ ...MUTED, fontSize: '0.72rem' }}>{pct(share(sums, all, l))}</span>
        </td>
      ))}
      <td style={{ ...CELL, fontWeight: 600 }}>{money(totalNzd(sums))}</td>
    </>
  )
}

export function ProjectUsageView() {
  const [month, setMonth] = useState(currentMonth)
  const [open, setOpen] = useState<ReadonlySet<string>>(new Set())
  const usage = useQuery({ queryKey: ['admin-project-usage', month], queryFn: () => fetchAdminProjectUsage(supabase, month) })
  const costs = useQuery({ queryKey: ['cost-months', month], queryFn: () => fetchCostMonths(supabase, month) })

  const toggle = (projectId: string) => setOpen(s => {
    const next = new Set(s)
    if (!next.delete(projectId)) next.add(projectId)
    return next
  })

  const picker = (
    <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.5rem', fontSize: '0.85rem' }}>
      Month (UTC)
      <input type="month" value={month} max={currentMonth()} onChange={e => e.target.value && setMonth(e.target.value)} style={INPUT} />
    </label>
  )

  if (usage.isPending || costs.isPending) return <div>{picker}<p style={MUTED}>Loading usage…</p></div>
  if (usage.isError || costs.isError) {
    return <div>{picker}<p role="alert" style={{ color: 'var(--error)' }}>{(usage.error ?? costs.error)?.message}</p></div>
  }
  if (usage.data === null || costs.data === null) {
    return <div>{picker}<p style={MUTED}>Usage by project is not available on this database yet.</p></div>
  }

  const amounts = costs.data
  const split = splitCosts(usage.data, amounts)
  const { organisations, all } = groupUsage(split)
  const platform = amounts.platform ?? 0
  const billed = COST_LINES.reduce((a, l) => a + (amounts[l] ?? 0), 0)
  const notSplit = unsplit(usage.data, amounts)
  const csv = () => downloadBlob(new Blob([usageCsv(month, split, amounts)], { type: 'text/csv' }), `usage-${month}.csv`)

  return (
    <div>
      <div style={{ display: 'flex', flexWrap: 'wrap', justifyContent: 'space-between', alignItems: 'center', gap: '0.75rem', marginBottom: '1rem' }}>
        {picker}
        <button className="btn" onClick={csv} disabled={!split.length} style={{ display: 'inline-flex', alignItems: 'center', gap: '0.35rem' }}>
          <Download size={14} aria-hidden /> CSV
        </button>
      </div>

      <CostForm key={month} month={month} stored={amounts} />

      <p style={{ fontSize: '0.85rem', margin: '0 0 0.75rem 0' }}>
        Month total NZ$ {money(billed)}: NZ$ {money(totalNzd(all))} shared out below, platform NZ$ {money(platform)} not split.
      </p>
      {notSplit.length > 0 && (
        <p style={{ fontSize: '0.8rem', color: 'var(--warning)', margin: '0 0 0.75rem 0' }}>
          {notSplit.map(l => `No ${LINE_MEASURE[l]} this month, so ${LINE_LABEL[l]} is not shared out.`).join(' ')}
        </p>
      )}

      {split.length === 0 ? (
        <p style={MUTED}>No usage in this month.</p>
      ) : (
        <div style={{ overflowX: 'auto' }}>
          <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '0.8rem' }}>
            <thead>
              <tr>
                {['Project and user', 'Photos', 'GB held', 'GPU min', ...SPLIT_LINES.map(l => `${LINE_LABEL[l]} NZ$`), 'Total NZ$'].map((h, i) => (
                  <th key={h} style={{ ...(i === 0 ? NAME : CELL), fontWeight: 600 }}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {organisations.map(org => (
                <Fragment key={org.organisation_id}>
                  <tr style={{ background: 'var(--surface)', fontWeight: 600 }}>
                    <td style={NAME}>{org.organisation_name}</td>
                    <Cells sums={org.sums} all={all} />
                  </tr>
                  {org.projects.map(p => {
                    const expanded = open.has(p.project_id)
                    return (
                      <Fragment key={p.project_id}>
                        <tr>
                          <td style={{ ...NAME, paddingLeft: '1rem' }}>
                            <button
                              onClick={() => toggle(p.project_id)} aria-expanded={expanded}
                              style={{ display: 'inline-flex', alignItems: 'center', gap: '0.25rem', border: 'none', background: 'none', padding: 0, cursor: 'pointer', color: 'inherit', font: 'inherit', textAlign: 'left' }}
                            >
                              {expanded ? <ChevronDown size={14} aria-hidden /> : <ChevronRight size={14} aria-hidden />}
                              {p.project_name}
                            </button>
                          </td>
                          <Cells sums={p.sums} all={all} />
                        </tr>
                        {expanded && p.users.map(u => (
                          <tr key={u.user_id ?? 'none'} style={MUTED}>
                            <td style={{ ...NAME, paddingLeft: '2.5rem' }}>{userLabel(u)}</td>
                            <Cells sums={u} all={all} />
                          </tr>
                        ))}
                      </Fragment>
                    )
                  })}
                </Fragment>
              ))}
              <tr style={{ fontWeight: 700 }}>
                <td style={NAME}>Total</td>
                <Cells sums={all} all={all} />
              </tr>
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}
