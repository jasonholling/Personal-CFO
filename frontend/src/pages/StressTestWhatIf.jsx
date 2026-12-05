import { useEffect, useState, useRef } from 'react'
import axios from 'axios'
import { BarChart, Bar, Cell, XAxis, YAxis, Tooltip, ResponsiveContainer, ReferenceLine } from 'recharts'
import { useScenario } from '../hooks/useScenario'
import { usePersonNames } from '../hooks/usePersonNames'
import { SS_ANCHORS_DEFAULTS, ssAnchorsFromPlanningInputs } from '../hooks/useSsAnchors'
import { TWO_AGE_MIN, TWO_AGE_MAX, clampTwoAge, parseTwoAgeInput } from '../utils/scenario'
import { isPrivacyMode, MASK_CURRENCY } from '../utils/privacy'
import WhatIf from './WhatIf'
import { MonteCarloSection, StressTestSection, RET_AGES, SS_OPTS } from './Simulation'
import SecondEarnerNote from '../components/SecondEarnerNote'
import ClaimAgeSlider from '../components/ClaimAgeSlider'
import ActiveScenarioBanner from '../components/ActiveScenarioBanner'

const fmt = (n) => isPrivacyMode() ? MASK_CURRENCY : (n == null ? '—' : new Intl.NumberFormat('en-US', { style:'currency', currency:'USD', maximumFractionDigits:0 }).format(n))
const GREEN = '#34d399'
const RED   = '#f87171'
const ACCENT = '#4f9cf9'

// Combines What-If Builder + Monte Carlo + Historical Stress Tests + a
// Survivor Scenario under one nav entry — these were separate top-level
// tabs, but they're really the same question ("pressure-test my plan")
// from different angles: custom assumption overrides, randomized market
// returns, specific historical crashes, and — the one risk none of the
// others test — what happens if one of you dies early.
// Part of the RETIREMENT nav consolidation alongside Retirement Projection.
const TABS = [
  { id:'whatif',      label:'What-If Builder' },
  { id:'monte_carlo', label:'Monte Carlo' },
  { id:'stress',      label:'Historical Stress' },
  { id:'survivor',    label:'Survivor Scenario' },
  { id:'coastfi',     label:'Coast FI' },
]

// Coast FI / Barista FI (2026-09-15): moved here from Retirement Tools
// at the user's request -- it's really another pressure-test of the
// plan ("does my CURRENT balance alone, with zero more contributions,
// still get me there?"), same family as Monte Carlo/Historical Stress/
// Survivor, not a standalone decision tool like RMD/pension/Roth/QCD/
// HSA. Shares this page's own retAge/ssTiming controls instead of
// hardcoding target_ret_age=60 the way the Retirement Tools version did.
function CoastFiSection({ retAge, ssTiming }) {
  const [coastFi, setCoastFi] = useState(null)
  const [curve, setCurve] = useState(null)
  const genRef = useRef(0)
  const curveGenRef = useRef(0)

  useEffect(() => {
    const version = ++genRef.current
    setCoastFi(null)
    axios.get('/api/retirement-tools/coast-fi', { params: { target_ret_age: retAge, ss_timing: ssTiming } })
      .then(r => { if (version === genRef.current) setCoastFi(r.data) })
      .catch(err => {
        if (version === genRef.current) {
          setCoastFi({ has_data: false, fetch_error: err.response?.data?.detail || err.message || 'Request failed' })
        }
      })
  }, [retAge, ssTiming])

  // Retire-Earlier Explorer (2026-09-15): a positive, growth-framed
  // companion to the single-age Coast FI check above -- doesn't depend
  // on retAge (it sweeps its own range starting the year after your
  // CURRENT age), so only ssTiming needs to be a dependency. Separate
  // genRef from the Coast FI check above -- these are two independent
  // request streams, and sharing one counter would drop a still-current
  // response any time the OTHER effect happened to fire in between.
  useEffect(() => {
    const version = ++curveGenRef.current
    setCurve(null)
    axios.get('/api/retirement-tools/coast-fi-curve', { params: { ss_timing: ssTiming } })
      .then(r => { if (version === curveGenRef.current) setCurve(r.data) })
      .catch(() => { if (version === curveGenRef.current) setCurve({ has_data: false }) })
  }, [ssTiming])

  if (coastFi?.fetch_error) {
    return <div className="card" style={{ marginBottom:24 }}><div style={{ fontSize:13, color:RED }}>Couldn't load Coast FI: {coastFi.fetch_error}</div></div>
  }
  if (!coastFi?.has_data) {
    return <div className="card" style={{ marginBottom:24 }}><div style={{ fontSize:13, color:'var(--text2)' }}>Add your accounts and retirement inputs in Settings to see your Coast FI status.</div></div>
  }

  return (
    <>
      <div className="grid-2" style={{ marginBottom:24, gap:20 }}>
        <MilestoneGauge
          icon="🏖️" eyebrow="COAST FI" title={`Balance alone reaching your goal by ${coastFi.target_ret_age}`}
          percent={coastFi.coast_percent} achieved={coastFi.is_coast_fi}
          achievedLabel="✓ Coast FI reached" pendingLabel={`${fmt(coastFi.coast_gap)} to go`}
        >
          <StatRow label="Current invested balance" value={fmt(coastFi.current_investable_balance)} />
          <StatRow label={`Coast number (today's $)`} value={fmt(coastFi.coast_number_today)} />
          {coastFi.is_coast_fi && <StatRow label="Surplus above coast number" value={fmt(coastFi.coast_surplus)} accent={GREEN} />}
        </MilestoneGauge>

        <MilestoneGauge
          icon="☕" eyebrow="BARISTA FI" title="Fully funded if you stopped working today"
          percent={coastFi.barista_percent_funded ?? 0} achieved={coastFi.is_full_fi_now}
          achievedLabel="✓ Fully funded now" pendingLabel={`${fmt(coastFi.barista_gap)} gap`}
        >
          <StatRow label="Funding gap if retiring now" value={fmt(coastFi.barista_gap)} />
          <StatRow label="Bridge income needed (to 65)"
                   value={coastFi.barista_annual_income_needed ? `${fmt(coastFi.barista_annual_income_needed)}/yr` : '—'}
                   accent={coastFi.barista_annual_income_needed ? '#fbbf24' : null} />
        </MilestoneGauge>
      </div>

      <div className="grid-2" style={{ gap:20 }}>
        <div style={{
          padding:'14px 16px', borderRadius:8, fontSize:13, lineHeight:1.6,
          background: coastFi.is_coast_fi ? 'rgba(52,211,153,0.08)' : 'rgba(251,191,36,0.08)',
          border: `1px solid ${coastFi.is_coast_fi ? 'rgba(52,211,153,0.25)' : 'rgba(251,191,36,0.25)'}`,
        }}>
          {coastFi.coast_recommendation}
        </div>
        <div style={{
          padding:'14px 16px', borderRadius:8, fontSize:13, lineHeight:1.6,
          background: coastFi.is_full_fi_now ? 'rgba(52,211,153,0.08)' : 'rgba(251,191,36,0.08)',
          border: `1px solid ${coastFi.is_full_fi_now ? 'rgba(52,211,153,0.25)' : 'rgba(251,191,36,0.25)'}`,
        }}>
          {coastFi.barista_recommendation}
        </div>
      </div>

      {curve?.has_data && (
        <div className="card" style={{ marginTop:20 }}>
          <div className="label" style={{ marginBottom:4 }}>Retire-Earlier Explorer</div>
          <div style={{ fontSize:12, color:'var(--text2)', marginBottom:16 }}>
            {curve.earliest_coast_age
              ? <>Your current balance alone is projected to reach Coast FI by age <strong style={{ color:GREEN }}>{curve.earliest_coast_age}</strong> — every year after that, compounding alone gets you there without another dollar saved.</>
              : `No age in the next ${curve.points.length} years reaches Coast FI on the current balance alone — saving more or extending the horizon both help.`}
          </div>
          <ResponsiveContainer width="100%" height={200}>
            <BarChart data={curve.points} margin={{ top:8, right:8, left:8, bottom:0 }}>
              <XAxis dataKey="target_ret_age" tick={{ fontSize:11, fill:'var(--text3)' }} tickLine={false} axisLine={{ stroke:'var(--border)' }} />
              <YAxis domain={[0, 100]} tick={{ fontSize:11, fill:'var(--text3)' }} tickLine={false} axisLine={false} width={32} />
              <Tooltip formatter={(value) => `${value}%`} labelFormatter={(age) => `Retiring at ${age}`}
                       contentStyle={{ background:'var(--bg2)', border:'1px solid var(--border)', borderRadius:8, fontSize:12 }} />
              {curve.earliest_coast_age && <ReferenceLine x={curve.earliest_coast_age} stroke={GREEN} strokeDasharray="4 2" />}
              <Bar dataKey="coast_percent" radius={[4, 4, 0, 0]}>
                {curve.points.map(p => (
                  <Cell key={p.target_ret_age} fill={p.is_coast_fi ? GREEN : p.coast_percent >= 75 ? '#fbbf24' : p.coast_percent >= 40 ? '#fb923c' : RED} />
                ))}
              </Bar>
            </BarChart>
          </ResponsiveContainer>
        </div>
      )}
    </>
  )
}

function StatRow({ label, value, accent }) {
  return (
    <div style={{ display:'flex', justifyContent:'space-between', alignItems:'center', padding:'7px 0', borderTop:'1px solid var(--border)', fontSize:13 }}>
      <span style={{ color:'var(--text2)' }}>{label}</span>
      <span style={{ fontWeight:650, color: accent || 'var(--text)' }}>{value}</span>
    </div>
  )
}

// A big colored ring + progress bar for a single milestone (Coast FI /
// Barista FI) -- same red/amber/green vocabulary as the rest of the app
// (GoalsFunding's progress-bar-track/fill), just given more visual
// weight since this page is specifically about "how are we doing"
// rather than a data table.
function MilestoneGauge({ icon, eyebrow, title, percent, achieved, achievedLabel, pendingLabel, children }) {
  const pct = Math.max(0, Math.min(100, percent ?? 0))
  const color = achieved ? GREEN : pct >= 75 ? '#fbbf24' : pct >= 40 ? '#fb923c' : RED
  const ringBg = `conic-gradient(${color} ${pct * 3.6}deg, var(--bg3) 0deg)`
  return (
    <div className="card" style={{ borderTop:`3px solid ${color}` }}>
      <div style={{ display:'flex', alignItems:'center', gap:16, marginBottom:14 }}>
        <div style={{
          width:64, height:64, borderRadius:'50%', flexShrink:0,
          background:ringBg, display:'grid', placeItems:'center',
        }}>
          <div style={{
            width:50, height:50, borderRadius:'50%', background:'var(--bg2)',
            display:'grid', placeItems:'center', fontSize:16, fontWeight:800, color,
          }}>
            {pct}%
          </div>
        </div>
        <div style={{ flex:1, minWidth:0 }}>
          <div style={{ display:'flex', alignItems:'center', gap:6 }}>
            <span style={{ fontSize:16 }}>{icon}</span>
            <span className="label" style={{ color }}>{eyebrow}</span>
          </div>
          <div style={{ fontSize:13, color:'var(--text2)', marginTop:2, lineHeight:1.35 }}>{title}</div>
        </div>
      </div>
      <div className="progress-bar-track" style={{ height:8, marginBottom:8 }}>
        <div className="progress-bar-fill" style={{ width:`${pct}%`, background:`linear-gradient(90deg, ${color}99, ${color})` }} />
      </div>
      <div style={{ fontSize:13, fontWeight:700, color, marginBottom:10 }}>
        {achieved ? achievedLabel : pendingLabel}
      </div>
      {children}
    </div>
  )
}

function SurvivorScenarioSection({ retAge, jasonSsClaimAge, justinSsClaimAge, setJasonSsClaimAge, setJustinSsClaimAge, ssAnchors, onNavigate }) {
  const { person1Name, person2Name } = usePersonNames()
  const [deceased, setDeceased] = useState('jason')
  const [ages, setAges] = useState(null)
  const [deathAge, setDeathAge] = useState(retAge + 10)
  const [deathAgeTouched, setDeathAgeTouched] = useState(false)
  const [needFactor, setNeedFactor] = useState(75)
  const [result, setResult] = useState(null)
  const [loading, setLoading] = useState(false)
  // Milestone 3 (stale-result audit, 2026-09-09): this section had
  // neither of the two patterns MonteCarloSection/StressTestSection
  // already use (see their own comments) -- a slow response could
  // overwrite a newer selection's result (genRef), and changing an
  // input after a completed run gave no indication the result on
  // screen no longer matches (lastRunSnapshotRef/clearReason). Same
  // fix, adapted to this section's own fields (deceased/deathAge/
  // needFactor instead of retAge/ssTiming/overrides).
  const genRef = useRef(0)
  const lastRunSnapshotRef = useRef(null)
  const [clearReason, setClearReason] = useState(null)

  useEffect(() => {
    axios.get('/api/planning-inputs').then(r => {
      const d = r.data || {}
      setAges({ jasonAge: d.jason_age, justinAge: d.justin_age })
    }).catch(() => {})
  }, [])

  useEffect(() => {
    const snapshot = { retAge, deceased, deathAge, needFactor, jasonSsClaimAge, justinSsClaimAge }
    const prev = lastRunSnapshotRef.current
    if (prev) {
      if (prev.deceased !== snapshot.deceased) setClearReason(`changed who died from ${prev.deceased === 'jason' ? person1Name : person2Name} to ${snapshot.deceased === 'jason' ? person1Name : person2Name}`)
      else if (prev.retAge !== snapshot.retAge) setClearReason(`retirement age changed from ${prev.retAge} to ${snapshot.retAge}`)
      else if (prev.deathAge !== snapshot.deathAge) setClearReason(`death age changed from ${prev.deathAge} to ${snapshot.deathAge}`)
      else if (prev.needFactor !== snapshot.needFactor) setClearReason(`survivor need changed from ${prev.needFactor}% to ${snapshot.needFactor}%`)
      else if (prev.jasonSsClaimAge !== snapshot.jasonSsClaimAge) setClearReason(`${person1Name}'s SS claim age changed from ${prev.jasonSsClaimAge ?? 'off'} to ${snapshot.jasonSsClaimAge ?? 'off'}`)
      else if (prev.justinSsClaimAge !== snapshot.justinSsClaimAge) setClearReason(`${person2Name}'s SS claim age changed from ${prev.justinSsClaimAge ?? 'off'} to ${snapshot.justinSsClaimAge ?? 'off'}`)
      else setClearReason(null)
    }
    genRef.current++
    setResult(null)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [retAge, deceased, deathAge, needFactor, jasonSsClaimAge, justinSsClaimAge])

  // "10 years into retirement" default, computed the same way the
  // backend's own default does (timeline_engine.build_timeline +
  // run_survivor_scenario's death_age default) — independent review,
  // 2026-09-07, fourth follow-up: this field used to default to
  // `retAge + 10` regardless of the household's actual current age or
  // which spouse was selected, and was ALWAYS sent explicitly to the
  // API, so the backend's own (now-corrected) default was never
  // actually reachable through this form. effective_start_age anchors
  // to whichever is later, the selected retirement age or Jason's real
  // current age; "10 years into retirement" is then computed in the
  // SELECTED (deceased) spouse's own age terms, converting to Justin's
  // age via the couple's age gap when Justin is the one selected.
  // Recomputes only until the user deliberately edits the field —
  // afterward their typed value is preserved regardless of later
  // deceased/retirement-age changes.
  useEffect(() => {
    if (deathAgeTouched || !ages || ages.jasonAge == null || ages.justinAge == null) return
    const effectiveStartAge = Math.max(retAge, ages.jasonAge)
    const ageGap = ages.jasonAge - ages.justinAge  // positive: Jason older
    const deceasedEffectiveStartAge = deceased === 'jason' ? effectiveStartAge : effectiveStartAge - ageGap
    setDeathAge(deceasedEffectiveStartAge + 10)
  }, [ages, retAge, deceased, deathAgeTouched])

  const run = () => {
    const gen = ++genRef.current
    setLoading(true)
    axios.get('/api/simulation/survivor-scenario', {
      params: {
        ret_age: retAge, deceased, death_age: deathAge, survivor_need_factor: needFactor / 100,
        // External audit follow-up, 2026-09-09 (CALCULATION_CONTRACT.md
        // section 54): explicit per-request claim age, same as Monte
        // Carlo/Historical Stress above -- omitted entirely when unset
        // so the backend's own fallback to saved Settings still applies.
        ...(jasonSsClaimAge  != null ? { jason_ss_claim_age: jasonSsClaimAge } : {}),
        ...(justinSsClaimAge != null ? { justin_ss_claim_age: justinSsClaimAge } : {}),
      },
    }).then(r => {
      if (gen !== genRef.current) return // stale — selection changed while this request was in flight
      lastRunSnapshotRef.current = { retAge, deceased, deathAge, needFactor, jasonSsClaimAge, justinSsClaimAge }
      setResult(r.data)
      setLoading(false)
    }).catch(() => {
      if (gen !== genRef.current) return
      setLoading(false)
    })
  }

  return (
    <div>
      <div style={{ padding:'14px 16px', background:'rgba(79,156,249,0.06)', border:'1px solid rgba(79,156,249,0.2)', borderRadius:8, marginBottom:24, fontSize:13, color:'var(--text2)', lineHeight:1.7 }}>
        Life insurance is sized as a point-in-time need elsewhere (Insurance page) — this re-runs the actual
        retirement plan assuming one of you dies during retirement: the payout gets added to the portfolio,
        Social Security switches to the higher of the two benefits (not both), and living costs scale down.
        It doesn't model the tax-bracket jump from filing jointly to filing single — a real added drag not
        captured here.
      </div>

      {/* Primary scenario inputs first, Custom SS Claim Age (secondary,
          usually-collapsed) below -- same ordering as Monte Carlo/
          Historical Stress's controls (main choice first, refinement
          after), swapped 2026-09-14 at the user's request. Kept
          full-width/stacked rather than side by side like those two tabs
          -- the "Who Dies First" card's own grid-3 needs more width than
          a half-width column gives it, and this page already fit on one
          screen without the scroll problem those two tabs had. */}
      <div className="card" style={{ marginBottom:24 }}>
        <div className="grid-3" style={{ marginBottom:12 }}>
          <div>
            <div className="label" style={{ marginBottom:8 }}>Who Dies First?</div>
            <div style={{ display:'flex', gap:6 }}>
              <button className={deceased==='jason' ? 'btn-primary' : 'btn-secondary'} onClick={() => setDeceased('jason')}>{person1Name}</button>
              <button className={deceased==='justin' ? 'btn-primary' : 'btn-secondary'} onClick={() => setDeceased('justin')}>{person2Name}</button>
            </div>
          </div>
          <div>
            <div className="label" style={{ marginBottom:8 }}>At Age</div>
            <input type="number" value={deathAge} onChange={e => { setDeathAgeTouched(true); setDeathAge(parseInt(e.target.value) || 0) }} />
          </div>
          <div>
            <div className="label" style={{ marginBottom:8 }}>Survivor's Living Cost (% of couple's target)</div>
            <input type="number" value={needFactor} onChange={e => setNeedFactor(parseInt(e.target.value) || 0)} />
          </div>
        </div>
        <button className="btn-primary" onClick={run} disabled={loading}>{loading ? 'Calculating…' : 'Run Scenario'}</button>
        {!result && clearReason && (
          <div style={{ fontSize:12, color:'var(--text3)', marginTop:12 }}>
            Cleared the previous result — {clearReason}. Run again to see the updated numbers.
          </div>
        )}
      </div>

      {/* Milestone 3 (progressive disclosure, 2026-09-09): collapsed by
          default -- see Retirement.jsx's identical comment. */}
      <details className="card" style={{ marginBottom:24 }} open={jasonSsClaimAge != null || justinSsClaimAge != null}>
        <summary style={{ cursor:'pointer', fontSize:13, fontWeight:600, padding:'4px 0', marginBottom:4 }}>Custom Social Security Claim Age (62-70)</summary>
        <div className="grid-2" style={{ gap:24, marginTop:8, marginBottom:16 }}>
          <ClaimAgeSlider
            label={`${person1Name}'s claim age`}
            claimAge={jasonSsClaimAge}
            onChange={setJasonSsClaimAge}
            benefit62={ssAnchors.jason.b62}
            benefit67={ssAnchors.jason.b67}
            benefit70={ssAnchors.jason.b70}
            benefitType="worker"
            offHint="off = falls back to your saved Settings claim age if you have one, otherwise the Early/Delayed toggle"
            compact
          />
          <ClaimAgeSlider
            label={`${person2Name}'s claim age`}
            claimAge={justinSsClaimAge}
            onChange={setJustinSsClaimAge}
            benefit62={ssAnchors.justin.b62}
            benefit67={ssAnchors.justin.b67}
            benefit70={ssAnchors.justin.b70}
            benefitType={ssAnchors.justinBenefitType}
            checkEarlyAnchor={ssAnchors.justinBenefitType !== 'worker'}
            offHint="off = falls back to your saved Settings claim age if you have one, otherwise the Early/Delayed toggle"
            compact
          />
        </div>
      </details>

      {result?.has_data && (
        <>
          <div className="card" style={{ marginBottom:24, borderTop:`3px solid ${result.survives ? GREEN : RED}` }}>
            <div className="label" style={{ marginBottom:16 }}>Verdict</div>
            <div style={{
              padding:'12px 16px', borderRadius:8, fontSize:13, lineHeight:1.6, marginBottom:16,
              background: result.survives ? 'rgba(52,211,153,0.08)' : 'rgba(248,113,113,0.08)',
            }}>
              <strong style={{ color: result.survives ? GREEN : RED }}>{result.survives ? '✓ Plan holds up' : '⚠ Plan runs out'}</strong> — {result.recommendation}
            </div>
            {deceased !== 'justin' && (
              <SecondEarnerNote amount={result.schedule?.[0]?.justin_gap_income}
                                 years={result.justin_gap_income_years_remaining}
                                 factor={result.second_earner_net_of_tax_factor} personLabel={person2Name} />
            )}
            <div className="grid-3">
              <div>
                <div className="label">Life Insurance Payout</div>
                <div style={{ fontSize:16, fontWeight:600, marginTop:4 }}>{fmt(result.life_insurance_payout)}</div>
              </div>
              <div>
                <div className="label">Portfolio at Death</div>
                <div style={{ fontSize:16, fontWeight:600, marginTop:4 }}>{fmt(result.portfolio_at_death)}</div>
              </div>
              <div>
                <div className="label">{result.survives ? 'Cushion' : 'Additional Insurance Needed'}</div>
                <div style={{ fontSize:16, fontWeight:600, marginTop:4, color: result.survives ? GREEN : RED }}>
                  {result.survives ? fmt(result.starting_balance_after_payout) : fmt(result.additional_insurance_needed)}
                </div>
              </div>
            </div>
            {!result.survives && (
              <div style={{ marginTop:16, paddingTop:16, borderTop:'1px solid var(--border)' }}>
                <button className="btn-secondary" onClick={() => onNavigate?.('insurance')}>Review life insurance coverage →</button>
              </div>
            )}
          </div>

          <div className="card" style={{ marginBottom:24 }}>
            <div className="label" style={{ marginBottom:16 }}>Survivor's Guaranteed Income</div>
            <div className="grid-2">
              <div>
                <div className="label">Social Security (higher of the two)</div>
                <div style={{ fontSize:14, marginTop:4 }}>{fmt(result.survivor_ss_annual)}/yr</div>
              </div>
              <div>
                <div className="label">Pension (100% Joint &amp; Survivor)</div>
                <div style={{ fontSize:14, marginTop:4 }}>{fmt(result.pension_annual)}/yr</div>
              </div>
            </div>
          </div>

          {result.schedule?.length > 0 && (
            <div className="card">
              <div className="label" style={{ marginBottom:12 }}>Portfolio Trajectory After Death</div>
              <div style={{ overflowX:'auto' }}>
                <table style={{ width:'100%', borderCollapse:'collapse' }}>
                  <thead>
                    <tr style={{ borderBottom:'1px solid var(--border)' }}>
                      {['Age','Starting Balance','Annual Draw','Ending Balance'].map(h => (
                        <th key={h} style={{ padding:'8px 12px', textAlign:'left', fontSize:11, fontWeight:600, letterSpacing:'0.05em', textTransform:'uppercase', color:'var(--text3)' }}>{h}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {result.schedule.map(s => (
                      <tr key={s.age} style={{ borderBottom:'1px solid var(--border)' }}>
                        <td style={{ padding:'8px 12px', fontSize:13 }}>{s.age}</td>
                        <td style={{ padding:'8px 12px', fontSize:13 }}>{fmt(s.starting_balance)}</td>
                        <td style={{ padding:'8px 12px', fontSize:13 }}>{fmt(s.draw)}</td>
                        <td style={{ padding:'8px 12px', fontSize:13, color: s.ending_balance <= 0 ? RED : 'var(--text)' }}>{fmt(s.ending_balance)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </>
      )}
    </div>
  )
}

export default function StressTestWhatIf({ onNavigate }) {
  const { person1Name, person2Name } = usePersonNames()
  const {
    retAge, ssTiming, setRetAge, setSsTiming,
    jasonSsClaimAge, justinSsClaimAge, setJasonSsClaimAge, setJustinSsClaimAge,
  } = useScenario()
  const [ssAnchors, setSsAnchors] = useState(SS_ANCHORS_DEFAULTS)
  const [tab, setTab] = useState('whatif')
  // The What-If Builder reports its current slider state up here as it
  // changes, so switching to Monte Carlo/Historical Stress can pass the
  // same modified assumptions into those runs instead of silently
  // discarding them in favor of saved Settings (external audit
  // 2026-09-06). null until the What-If tab has computed at least once.
  const [whatIfAssumptions, setWhatIfAssumptions] = useState(null)

  // Two-age mode (backend/docs/CALCULATION_CONTRACT.md section 22):
  // explicit, independent retirement ages for both spouses, shared by
  // Monte Carlo and Historical Stress since both read the same toggle
  // here rather than tracking it twice. jasonRetAge/justinRetAge are
  // only ever passed down to MonteCarloSection/StressTestSection when
  // twoAgeMode is on -- off (the default) keeps both sections on their
  // existing single-age ret_age/ssTiming behavior, completely unaffected.
  const [twoAgeMode, setTwoAgeMode] = useState(false)
  const [jasonRetAge, setJasonRetAge] = useState(65)
  const [justinRetAge, setJustinRetAge] = useState(65)

  // External audit review of commit 0c1a569, finding 5 (P2): once a
  // spouse has a claim age saved in Settings, resolve_ss_claim_ages'
  // 3-tier resolution (CALCULATION_CONTRACT.md section 49) makes that
  // saved value win over the Early/Delayed buttons below on every page
  // that reads it -- Monte Carlo and Historical Stress included (both
  // single-axis and two-age mode -- CALCULATION_CONTRACT.md section
  // 48). The buttons still render as active/clickable and the response
  // still labels itself "early"/"delayed", so clicking them silently
  // does nothing with no indication why. Surface it explicitly instead
  // of leaving an apparently-live control that's actually inert.
  // Sourced from WhatIf.jsx's own onSettingsLoaded callback (below)
  // rather than a second /api/planning-inputs fetch here -- WhatIf
  // stays mounted on every tab already, so its one fetch is the single
  // source.
  //
  // External audit review of commit aaa3cf5, finding 3 (P2): each
  // spouse's claim age resolves INDEPENDENTLY (resolve_ss_claim_ages,
  // section 49 finding 1) -- with only one spouse's age saved, these
  // buttons keep controlling the OTHER spouse's SS normally. A single
  // "these buttons have no effect" banner was simply false in that
  // case (reproduced: only Justin's claim age saved, toggling Early/
  // Delayed still moved the final balance from $1,423,000 to
  // $1,540,000 via Jason's own SS). Now tracks each spouse's saved age
  // separately and only claims override for the spouse(s) actually
  // overridden; also now shown in two-age mode, which the original
  // banner skipped even though saved claim ages apply there too.
  //
  // External audit review of commit ecc862b, finding 1: these buttons
  // (ssTiming) only ever drive JASON's benefit -- resolve_ss_benefits'
  // own non-claim-age branch never reads ss_timing for Justin at all,
  // with or without a claim age saved (Justin's benefit has always
  // been a flat figure here). The jasonOverridden-only message said
  // "Justin's SS still responds normally," implying these buttons
  // ever controlled Justin's SS to begin with -- they never did, so
  // once Jason is overridden the buttons have no effect on ANYONE, not
  // "no effect on Jason but Justin still responds." Rewritten below to
  // state that fact directly instead of implying a Justin dependency
  // that was never true. Distinguishes the justin-only case (these
  // buttons are still fully live for Jason as always -- Justin's own
  // saved age is unrelated to what this toggle does) with a plain
  // info note rather than an "overridden" warning, since nothing about
  // these buttons' behavior actually changed in that case.
  const [savedClaimAges, setSavedClaimAges] = useState({ jason: null, justin: null })
  // External audit follow-up, 2026-09-09 (CALCULATION_CONTRACT.md
  // section 54): this page now also has its OWN claim-age sliders
  // (jasonSsClaimAge/justinSsClaimAge, shared scenario state) -- an
  // "effective" claim age is whichever one actually reaches the
  // backend: this page's own slider if set, else whatever's saved in
  // Settings.
  //
  // 2026-09-09 follow-up: once Jason's claim age is active, the
  // Early/Delayed buttons below are hidden entirely (not shown
  // disabled next to a "these buttons have no effect" banner --
  // "this ux is confusing... i just want the slider and not the
  // override thing with buttons still below"), so overrideNote only
  // ever needs to cover the justin-only case now: the buttons stay
  // visible and fully live for Jason's own SS there, with just a
  // plain note that Justin's is fixed separately.
  const effectiveJason  = jasonSsClaimAge  ?? savedClaimAges.jason
  const effectiveJustin = justinSsClaimAge ?? savedClaimAges.justin
  const jasonOverridden  = effectiveJason  != null
  const justinOverridden = effectiveJustin != null
  const justinSource = justinSsClaimAge != null ? 'set on this page' : 'saved in Settings'
  const overrideNote = `${person2Name}'s Social Security claim age (${effectiveJustin}, ${justinSource}) fixes ${person2Name}'s benefit at that age. These buttons still work normally for ${person1Name}'s SS as usual — they were never connected to ${person2Name}'s.`

  return (
    <div>
      <div style={{ marginBottom:28 }}>
        <h1 className="section-title">Stress Test & What-If</h1>
        <p className="section-sub">Pressure-test your plan against custom assumptions, randomized markets, and historical crashes</p>
      </div>

      <ActiveScenarioBanner savedJasonClaimAge={savedClaimAges.jason} savedJustinClaimAge={savedClaimAges.justin} />

      {/* Tab switcher */}
      <div style={{ display:'flex', gap:4, marginBottom:24, borderBottom:'1px solid var(--border)', paddingBottom:0 }}>
        {TABS.map(t => (
          <button key={t.id}
            onClick={() => setTab(t.id)}
            style={{
              background:'none', border:'none', padding:'10px 20px', cursor:'pointer',
              fontSize:13, fontWeight:600,
              color: tab===t.id ? 'var(--accent)' : 'var(--text2)',
              borderBottom: tab===t.id ? '2px solid var(--accent)' : '2px solid transparent',
              marginBottom:-1, transition:'all 0.15s',
            }}
          >{t.label}</button>
        ))}
      </div>

      {(tab === 'monte_carlo' || tab === 'stress') && whatIfAssumptions && (
        <div style={{ padding:'10px 14px', background:'rgba(79,156,249,0.08)', border:'1px solid rgba(79,156,249,0.2)', borderRadius:8, marginBottom:20, fontSize:12, color:'var(--text2)' }}>
          Reflecting the assumptions currently set in the What-If Builder tab (returns, inflation, healthcare, income target, bridge income, pension/SS multipliers) — not just saved Settings.
        </div>
      )}

      {/* What-If Builder has its own full 55-67 retirement-age slider, and
          Survivor Scenario has its own controls, so the coarse retAge/
          ssTiming selector below is only shown for Monte Carlo/Historical
          Stress, which need it directly. */}
      {(tab === 'monte_carlo' || tab === 'stress') && (
        <div style={{ marginBottom:16 }}>
          <button
            className={twoAgeMode ? 'btn-primary' : 'btn-secondary'}
            onClick={() => setTwoAgeMode(m => !m)}
            style={{ fontSize:12 }}
          >{twoAgeMode ? '✓ Two-Age Mode' : 'Use Two Independent Retirement Ages'}</button>
        </div>
      )}

      {/* Retirement age/SS timing (left) and Custom SS Claim Age (right)
          side by side instead of stacked full-width (2026-09-14, at the
          user's request -- "custom SS on one line and then the
          retirement age on another" was pushing the Run button off
          screen without scrolling). Purely a layout change: every
          conditional below is unchanged, just wrapped in a 2-column grid. */}
      {(tab === 'monte_carlo' || tab === 'stress') && (
      <div className="grid-2" style={{ gap:24, alignItems:'start', marginBottom:20 }}>
      <div>
      {/* What-If Builder has its own full 55-67 retirement-age slider, and
          Survivor Scenario has its own controls, so the coarse retAge/
          ssTiming selector below is only shown for Monte Carlo/Historical
          Stress, which need it directly. Two-age mode replaces it with
          two explicit age inputs instead (backend/docs/
          CALCULATION_CONTRACT.md section 22) -- What-If overrides and SS
          claiming-age timing don't apply in two-age mode v1 (out of
          scope), so that selector is hidden while it's on. */}
      {tab !== 'whatif' && tab !== 'survivor' && !twoAgeMode && (
        <div style={{ display:'flex', gap:24, marginBottom:!jasonOverridden && justinOverridden ? 8 : 28, flexWrap:'wrap', alignItems:'flex-end' }}>
          <div>
            <div className="label" style={{ marginBottom:8 }}>Retirement Age</div>
            <div style={{ display:'flex', flexWrap:'wrap', gap:6, maxWidth:420 }}>
              {RET_AGES.map(age => (
                <button key={age}
                  className={retAge===age ? 'btn-primary' : 'btn-secondary'}
                  onClick={() => setRetAge(age)}
                >{age}</button>
              ))}
            </div>
          </div>
          {/* External audit follow-up, 2026-09-09: with Jason's claim
              age active (slider above or saved in Settings), these
              buttons are dead -- showing them anyway, disabled, next
              to a large "these buttons have no effect" banner reads as
              confusing broken UI rather than a clear control ("this ux
              is confusing... i just want the slider and not the
              'override' thing with buttons still below"). Hidden
              entirely in that case instead of shown-but-inert. */}
          {!jasonOverridden && (
            <div>
              <div className="label" style={{ marginBottom:8 }}>
                Social Security{justinOverridden ? ' (Justin overridden below)' : ''}
              </div>
              <div style={{ display:'flex', gap:6 }}>
                {SS_OPTS.map(o => (
                  <button key={o.value}
                    className={ssTiming===o.value ? 'btn-primary' : 'btn-secondary'}
                    onClick={() => setSsTiming(o.value)}
                  >{o.label}</button>
                ))}
              </div>
            </div>
          )}
        </div>
      )}
      {tab !== 'whatif' && tab !== 'survivor' && !twoAgeMode && !jasonOverridden && justinOverridden && (
        <div style={{ padding:'8px 14px', background:'var(--bg3)', borderRadius:8, marginBottom:20, fontSize:12, color:'var(--text2)' }}>
          ℹ {overrideNote}
        </div>
      )}
      {tab !== 'whatif' && tab !== 'survivor' && twoAgeMode && (
        <div style={{ display:'flex', gap:24, marginBottom:!jasonOverridden && justinOverridden ? 8 : 28, flexWrap:'wrap', alignItems:'flex-end' }}>
          {/* External audit review, 2026-09-09: see parseTwoAgeInput's
              own comment in utils/scenario.js -- lenient while typing,
              clamped only on blur, so a value like 65 can actually be
              typed digit by digit without the first keystroke alone
              (e.g. "6") snapping straight to the 50 floor. */}
          <div>
            <div className="label" style={{ marginBottom:8 }}>{person1Name}'s Retirement Age</div>
            <input type="number" min={TWO_AGE_MIN} max={TWO_AGE_MAX} step={1} value={jasonRetAge}
                   onChange={e => setJasonRetAge(parseTwoAgeInput(e.target.value))}
                   onBlur={e => setJasonRetAge(clampTwoAge(e.target.value))} />
            <div style={{ fontSize:11, color:'var(--text3)', marginTop:4 }}>Ages {TWO_AGE_MIN}-{TWO_AGE_MAX}</div>
          </div>
          <div>
            <div className="label" style={{ marginBottom:8 }}>{person2Name}'s Retirement Age</div>
            <input type="number" min={TWO_AGE_MIN} max={TWO_AGE_MAX} step={1} value={justinRetAge}
                   onChange={e => setJustinRetAge(parseTwoAgeInput(e.target.value))}
                   onBlur={e => setJustinRetAge(clampTwoAge(e.target.value))} />
            <div style={{ fontSize:11, color:'var(--text3)', marginTop:4 }}>Ages {TWO_AGE_MIN}-{TWO_AGE_MAX}</div>
          </div>
          {/* Independent review, 2026-09-08 (P1): two-age mode used to
              hide this entirely, so there was no way to change SS timing
              while it was on -- the request silently kept whatever
              ssTiming happened to already be set (always 'early' on
              first load), not necessarily what the user actually wants
              for a two-age scenario. Kept visible here so the selection
              persists AND stays user-editable across the mode switch.
              (2026-09-09: hidden entirely once Jason's claim age is
              active instead, same as single-axis above -- see comment
              there.) */}
          {!jasonOverridden && (
            <div>
              <div className="label" style={{ marginBottom:8 }}>
                Social Security{justinOverridden ? ' (Justin overridden below)' : ''}
              </div>
              <div style={{ display:'flex', gap:6 }}>
                {SS_OPTS.map(o => (
                  <button key={o.value}
                    className={ssTiming===o.value ? 'btn-primary' : 'btn-secondary'}
                    onClick={() => setSsTiming(o.value)}
                  >{o.label}</button>
                ))}
              </div>
            </div>
          )}
        </div>
      )}
      {/* External audit review of commit aaa3cf5, finding 3 (P2): this
          note used to be skipped entirely in two-age mode, even though
          saved claim ages apply there too (CALCULATION_CONTRACT.md
          section 48 -- every two-age dispatcher resolves them the same
          way as single-axis). */}
      {tab !== 'whatif' && tab !== 'survivor' && twoAgeMode && !jasonOverridden && justinOverridden && (
        <div style={{ padding:'8px 14px', background:'var(--bg3)', borderRadius:8, marginBottom:20, fontSize:12, color:'var(--text2)' }}>
          ℹ {overrideNote}
        </div>
      )}
      </div>

      <div>
      {/* Custom claim age (2026-09-09, CALCULATION_CONTRACT.md section
          54): shared jasonSsClaimAge/justinSsClaimAge scenario state,
          same in single-axis and two-age mode -- resolve_ss_claim_ages
          applies identically either way (section 48). Carries over to
          Retirement.jsx and RothConversion.jsx too, since all three
          read the same shared state.
          External audit review, 2026-09-09 (control hierarchy finding):
          moved below the retirement-age controls -- Mode, then
          Retirement Ages, then SS Claim Ages, then What-If (optional),
          then Run, matching the order the reviewer laid out rather than
          claim age appearing before the ages it's claimed alongside. */}
      {/* Milestone 3 (progressive disclosure, 2026-09-09): collapsed by
          default -- see Retirement.jsx's identical comment. Also stays
          open when the What-If Builder's SS multiplier is active, same
          reasoning: an in-effect override shouldn't be hidden. */}
      {(tab === 'monte_carlo' || tab === 'stress') && (
        <details className="card" style={{ marginBottom:20, padding:'16px 20px' }}
          open={jasonSsClaimAge != null || justinSsClaimAge != null || (whatIfAssumptions?.ss_mult != null && whatIfAssumptions.ss_mult !== 1)}>
          <summary style={{ cursor:'pointer', fontSize:13, fontWeight:600, padding:'4px 0', marginBottom:4 }}>
            Custom Social Security Claim Age (62-70)
            {whatIfAssumptions?.ss_mult != null && whatIfAssumptions.ss_mult !== 1 && (
              <span style={{ fontWeight:400, color:'var(--text3)' }}>
                {' '}— previews below reflect the What-If Builder's {Math.round(whatIfAssumptions.ss_mult * 100)}% SS multiplier
              </span>
            )}
          </summary>
          <div className="grid-2" style={{ gap:24, marginTop:8 }}>
            {/* External audit review, 2026-09-09: this preview used to
                read raw Settings anchors even though the simulation
                these sliders feed applies the What-If Builder's own SS
                multiplier (ss_mult) to the actual result -- with the
                multiplier at 50%, the run would be on half the benefit
                while the preview kept showing the full figure.
                ssMultiplier makes the preview match what the
                simulation actually uses. */}
            <ClaimAgeSlider
              label={`${person1Name}'s claim age`}
              claimAge={jasonSsClaimAge}
              onChange={setJasonSsClaimAge}
              benefit62={ssAnchors.jason.b62}
              benefit67={ssAnchors.jason.b67}
              benefit70={ssAnchors.jason.b70}
              benefitType="worker"
              offHint="off = falls back to your saved Settings claim age if you have one, otherwise the Early/Delayed toggle"
              savedAge={savedClaimAges.jason}
              ssMultiplier={whatIfAssumptions?.ss_mult}
              compact
            />
            <ClaimAgeSlider
              label={`${person2Name}'s claim age`}
              claimAge={justinSsClaimAge}
              onChange={setJustinSsClaimAge}
              benefit62={ssAnchors.justin.b62}
              benefit67={ssAnchors.justin.b67}
              benefit70={ssAnchors.justin.b70}
              benefitType={ssAnchors.justinBenefitType}
              checkEarlyAnchor={ssAnchors.justinBenefitType !== 'worker'}
              offHint="off = falls back to your saved Settings claim age if you have one, otherwise the Early/Delayed toggle"
              savedAge={savedClaimAges.justin}
              ssMultiplier={whatIfAssumptions?.ss_mult}
              compact
            />
          </div>
        </details>
      )}
      </div>
      </div>
      )}

      <div hidden={tab !== 'whatif'}>
        <WhatIf onNavigate={onNavigate} onAssumptionsChange={setWhatIfAssumptions}
                onSettingsLoaded={d => {
                  setSavedClaimAges({ jason: d?.jason_ss_claim_age ?? null, justin: d?.justin_ss_claim_age ?? null })
                  setSsAnchors(ssAnchorsFromPlanningInputs(d))
                }} />
      </div>
      {/* External audit follow-up, 2026-09-09: Monte Carlo and Historical
          Stress used to be conditionally rendered ({tab === X && <Section
          />}), which UNMOUNTS a section entirely when you switch away from
          its tab -- switching back remounted it from scratch, discarding a
          completed run for no reason ("I ran Monte Carlo, switched to
          Historical Stress, and immediately returned... Monte Carlo was
          back at Ready to simulate"). Kept these two mounted-but-hidden
          instead, same pattern the What-If Builder above already uses --
          neither fetches anything on mount (only on their own Run button),
          so staying mounted costs nothing extra. Survivor Scenario is
          NOT included here: it fetches /api/planning-inputs on mount
          (for the household's current ages, to default the "years into
          retirement" field), so mounting it eagerly would fire that
          request before its tab is ever opened and double up with What-
          If Builder's own settings fetch. It stays conditionally
          rendered; losing its run on tab-switch wasn't part of what was
          reported. */}
      <div hidden={tab !== 'monte_carlo'}>
        <MonteCarloSection retAge={retAge} ssTiming={ssTiming} overrides={whatIfAssumptions}
                           jasonRetAge={twoAgeMode ? jasonRetAge : null}
                           justinRetAge={twoAgeMode ? justinRetAge : null}
                           jasonSsClaimAge={jasonSsClaimAge} justinSsClaimAge={justinSsClaimAge}
                           savedJasonClaimAge={savedClaimAges.jason} savedJustinClaimAge={savedClaimAges.justin}
                           onNavigate={onNavigate} />
      </div>
      <div hidden={tab !== 'stress'}>
        <StressTestSection retAge={retAge} ssTiming={ssTiming} overrides={whatIfAssumptions}
                           jasonRetAge={twoAgeMode ? jasonRetAge : null}
                           justinRetAge={twoAgeMode ? justinRetAge : null}
                           jasonSsClaimAge={jasonSsClaimAge} justinSsClaimAge={justinSsClaimAge}
                           savedJasonClaimAge={savedClaimAges.jason} savedJustinClaimAge={savedClaimAges.justin}
                           onNavigate={onNavigate} />
      </div>
      {tab === 'survivor' && (
        <SurvivorScenarioSection retAge={retAge}
                           jasonSsClaimAge={jasonSsClaimAge} justinSsClaimAge={justinSsClaimAge}
                           setJasonSsClaimAge={setJasonSsClaimAge} setJustinSsClaimAge={setJustinSsClaimAge}
                           ssAnchors={ssAnchors} onNavigate={onNavigate} />
      )}
      {tab === 'coastfi' && <CoastFiSection retAge={retAge} ssTiming={ssTiming} />}
    </div>
  )
}
