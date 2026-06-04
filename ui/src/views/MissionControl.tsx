/**
 * @file MissionControl.tsx
 * @description The main operations dashboard for the AI Co-Computational Physicist Factory.
 * Displays real-time factory state, active cycles, recent council/validation verdicts,
 * and comprehensive system telemetry (sparklines, heatmaps, stacked bars).
 *
 * Use Cases:
 * 1. Tracking running cycles and their progress through the 9-gate state machine.
 * 2. Reviewing the latest decision outcomes and expanding rows to inspect council dissent.
 * 3. Auditing system performance and sycophancy risk metrics via custom visualization panels.
 * 4. Controlling the execution flow (Pause / Resume) of the autonomous factory.
 */

import React, { useState, useEffect } from 'react';
import { useNavigate } from 'react-router-dom';
import { THEME, logUIAction } from '../components/theme';
import { apiGet, apiMutate, toErrorMessage } from '../api/client';
import { LabelChip, OutcomePill } from '../components/StatusPill';

// Types aligning with the backend operator FastAPI schema
export interface ActiveCycleInfo {
  cycle_id: string;
  hypothesis_id: string;
  title: string;
  current_gate: string;
  elapsed_seconds: number;
  cost_usd: number;
  gate_states: string[];
}

export interface RecentVerdictInfo {
  timestamp: string;
  hypothesis_id: string;
  gate_name: string;
  outcome: string;
  snippet: string;
  session_id: string;
  cycle_id: string;
}

/** Per-gate pass/fail tally from GET /api/telemetry. */
export interface GateOutcomeCount {
  gate: string;
  passed: number;
  failed: number;
}

/** Total LLM spend for one UTC day from GET /api/telemetry. */
export interface DailyCost {
  date: string;
  cost_usd: number;
}

/** Aggregate telemetry monitors payload (responses.TelemetryResponse). */
export interface TelemetryData {
  stale: boolean;
  served_at: string;
  hypotheses_total: number;
  cycles_total: number;
  total_cost_usd: number;
  gate_outcomes: GateOutcomeCount[];
  cost_by_day: DailyCost[];
  council_deliberations: number;
  council_dissent_rate: number;
}

export interface MissionControlData {
  stale: boolean;
  served_at: string;
  factory_state: 'running' | 'paused' | 'human-gated' | 'idle';
  current_cycle_id: string | null;
  current_hypothesis_id: string | null;
  elapsed_seconds: number | null;
  today_cost_usd: number;
  daily_cap_usd: number;
  remaining_budget_usd: number;
  active_cycles: ActiveCycleInfo[];
  recent_verdicts: RecentVerdictInfo[];
}

/** POST /api/control response (responses.ControlActionResponse). */
interface ControlActionResult {
  action: 'pause' | 'resume';
  factory_state: 'running' | 'paused' | 'human-gated' | 'idle';
  event_id: string;
}

/** POST /api/start response (responses.StartRunResponse). */
interface StartRunResult {
  status: 'launched' | 'already_running';
  seed: string;
  cycles: number;
  cycle_id: string;
  detail: string;
}

/**
 * Renders a loading skeleton that mimics the layout of the Mission Control dashboard.
 * Provides a fluid, pulsing indicator to maintain a premium operations console experience.
 */
const MissionControlSkeleton: React.FC = () => {
  return (
    <div style={{ padding: '20px', backgroundColor: THEME.colors.background, minHeight: '100vh', color: THEME.colors.textPrimary }}>
      {/* Top strip skeleton */}
      <div className="surface-1" style={{ height: '56px', marginBottom: '24px', padding: '12px 16px', display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
        <div style={{ display: 'flex', gap: '24px' }}>
          <div style={{ width: '120px', height: '16px', backgroundColor: '#222226', borderRadius: '2px' }} />
          <div style={{ width: '80px', height: '16px', backgroundColor: '#222226', borderRadius: '2px' }} />
          <div style={{ width: '100px', height: '16px', backgroundColor: '#222226', borderRadius: '2px' }} />
        </div>
        <div style={{ width: '90px', height: '32px', backgroundColor: '#222226', borderRadius: THEME.radius.card }} />
      </div>

      {/* Active Cycles Header */}
      <div style={{ width: '150px', height: '18px', backgroundColor: '#222226', borderRadius: '2px', marginBottom: '12px' }} />
      
      {/* Active cycles cards skeleton */}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(320px, 1fr))', gap: '16px', marginBottom: '24px' }}>
        {[1, 2].map((i) => (
          <div key={i} className="surface-1" style={{ padding: '16px', height: '160px', display: 'flex', flexDirection: 'column', justifyContent: 'space-between' }}>
            <div>
              <div style={{ width: '100px', height: '12px', backgroundColor: '#222226', borderRadius: '2px', marginBottom: '8px' }} />
              <div style={{ width: '80%', height: '14px', backgroundColor: '#222226', borderRadius: '2px', marginBottom: '12px' }} />
            </div>
            <div style={{ display: 'flex', gap: '4px', marginBottom: '12px' }}>
              {Array.from({ length: 9 }).map((_, idx) => (
                <div key={idx} style={{ width: '10px', height: '10px', borderRadius: '2px', backgroundColor: '#222226' }} />
              ))}
            </div>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
              <div style={{ width: '60px', height: '12px', backgroundColor: '#222226', borderRadius: '2px' }} />
              <div style={{ width: '40px', height: '12px', backgroundColor: '#222226', borderRadius: '2px' }} />
            </div>
          </div>
        ))}
      </div>

      {/* Table section skeleton */}
      <div style={{ width: '150px', height: '18px', backgroundColor: '#222226', borderRadius: '2px', marginBottom: '12px' }} />
      <div className="surface-1" style={{ height: '200px', marginBottom: '24px', padding: '16px' }}>
        <div style={{ borderBottom: '1px solid #222226', paddingBottom: '8px', marginBottom: '8px', display: 'flex', justifyContent: 'space-between' }}>
          <div style={{ width: '15%', height: '12px', backgroundColor: '#222226', borderRadius: '2px' }} />
          <div style={{ width: '15%', height: '12px', backgroundColor: '#222226', borderRadius: '2px' }} />
          <div style={{ width: '20%', height: '12px', backgroundColor: '#222226', borderRadius: '2px' }} />
          <div style={{ width: '40%', height: '12px', backgroundColor: '#222226', borderRadius: '2px' }} />
        </div>
        {[1, 2, 3].map((i) => (
          <div key={i} style={{ padding: '12px 0', display: 'flex', justifyContent: 'space-between', borderBottom: '1px solid #161619' }}>
            <div style={{ width: '15%', height: '12px', backgroundColor: '#222226', borderRadius: '2px' }} />
            <div style={{ width: '15%', height: '12px', backgroundColor: '#222226', borderRadius: '2px' }} />
            <div style={{ width: '20%', height: '12px', backgroundColor: '#222226', borderRadius: '2px' }} />
            <div style={{ width: '40%', height: '12px', backgroundColor: '#222226', borderRadius: '2px' }} />
          </div>
        ))}
      </div>
    </div>
  );
};

/**
 * Format elapsed seconds to readable HH:MM:SS format
 * @param seconds number of seconds
 * @returns formatted string
 */
function formatTime(seconds: number | null): string {
  if (seconds === null || isNaN(seconds)) return '00:00:00';
  const hrs = Math.floor(seconds / 3600);
  const mins = Math.floor((seconds % 3600) / 60);
  const secs = Math.floor(seconds % 60);
  return [
    hrs.toString().padStart(2, '0'),
    mins.toString().padStart(2, '0'),
    secs.toString().padStart(2, '0')
  ].join(':');
}

/**
 * MissionControl View component
 * Displays status strip, active running gates, audit tables, and telemetry charts.
 */
export const MissionControl: React.FC = () => {
  const navigate = useNavigate();
  const [data, setData] = useState<MissionControlData | null>(null);
  const [telemetry, setTelemetry] = useState<TelemetryData | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);
  const [expandedVerdict, setExpandedVerdict] = useState<number | null>(null);
  const [isMutating, setIsMutating] = useState<boolean>(false);
  // Surfaced pause/resume failure (e.g. missing/invalid operator token) instead
  // of a silent swallow.
  const [controlError, setControlError] = useState<string | null>(null);

  // Launch-experiment modal state.
  const [showLaunchModal, setShowLaunchModal] = useState<boolean>(false);
  const [seedTopic, setSeedTopic] = useState<string>('');
  const [isLaunching, setIsLaunching] = useState<boolean>(false);
  const [launchMessage, setLaunchMessage] = useState<{ kind: 'info' | 'error'; text: string } | null>(null);

  // Fetch mission-control status and telemetry aggregates on mount, then poll.
  useEffect(() => {
    let active = true;
    logUIAction('MissionControl', 'useEffect[mount]', {});

    async function fetchData() {
      try {
        // Mission control is required; telemetry is best-effort (the dashboard
        // still renders if the aggregates endpoint is unavailable).
        const [mcJson, telJson] = await Promise.all([
          apiGet<MissionControlData>('/api/mission_control'),
          apiGet<TelemetryData>('/api/telemetry').catch(() => null),
        ]);
        if (active) {
          setData(mcJson);
          setTelemetry(telJson);
          setError(null);
          setLoading(false);
        }
      } catch (err) {
        logUIAction('MissionControl', 'fetchError', { error: toErrorMessage(err) });
        if (active) {
          setError(toErrorMessage(err));
          setLoading(false);
        }
      }
    }

    fetchData();

    // Poll every 5 seconds to refresh the active timer and telemetry.
    const interval = setInterval(fetchData, 5000);

    return () => {
      active = false;
      clearInterval(interval);
    };
  }, []);

  /**
   * Triggers a pause or resume of the physical factory daemon.
   * Modifies factory state and logs operator action.
   */
  const handleToggleFactoryState = async () => {
    if (!data) return;
    // Pausing/resuming appends a FactoryControlEvent (POST /api/control) that the
    // state machine consumes; the server returns the resulting factory state.
    const action: 'pause' | 'resume' = data.factory_state === 'paused' ? 'resume' : 'pause';
    logUIAction('MissionControl', 'handleToggleFactoryState', { currentState: data.factory_state, action });
    setIsMutating(true);
    setControlError(null);

    try {
      const result = await apiMutate<ControlActionResult>('/api/control', { action, operator: 'operator' });
      setData((prev) => (prev ? { ...prev, factory_state: result.factory_state } : prev));
    } catch (err) {
      const message = toErrorMessage(err);
      logUIAction('MissionControl', 'controlError', { error: message });
      setControlError(message);
    } finally {
      setIsMutating(false);
    }
  };

  /**
   * Launches a live research cycle by POSTing the seed topic to /api/start,
   * which spawns `factory start --seed <topic>` server-side.
   */
  const handleLaunch = async () => {
    const seed = seedTopic.trim();
    if (!seed) {
      setLaunchMessage({ kind: 'error', text: 'Enter a seed topic to launch a run.' });
      return;
    }
    logUIAction('MissionControl', 'handleLaunch', { seed });
    setIsLaunching(true);
    setLaunchMessage(null);

    try {
      const result = await apiMutate<StartRunResult>('/api/start', { seed, cycles: 1 });
      if (result.status === 'already_running') {
        setLaunchMessage({ kind: 'info', text: result.detail });
      } else {
        setLaunchMessage({ kind: 'info', text: `Launched on "${seed}". Telemetry will appear shortly.` });
        setSeedTopic('');
        setTimeout(() => {
          setShowLaunchModal(false);
          setLaunchMessage(null);
        }, 1600);
      }
    } catch (err) {
      const message = toErrorMessage(err);
      logUIAction('MissionControl', 'launchError', { error: message });
      setLaunchMessage({ kind: 'error', text: message });
    } finally {
      setIsLaunching(false);
    }
  };

  /**
   * Helper to render mini gate status indicators (G0 to G6 - 9 stages)
   * @param gateStates Gate status string array
   */
  const renderGateIndicators = (gateStates: string[]) => {
    // 9 gates standard: G0, G1, G1.5, G2, G2.5, G3, G4, G5, G6
    const totalGates = 9;
    
    return (
      <div style={{ display: 'flex', gap: '5px', alignItems: 'center' }}>
        {Array.from({ length: totalGates }).map((_, idx) => {
          const status = gateStates[idx] || 'pending';
          let bgColor = '#1C1C20';
          const border = '1px solid #222226';

          if (status === 'passed') {
            bgColor = THEME.colors.status.passed;
          } else if (status === 'failed') {
            bgColor = THEME.colors.status.failed;
          } else if (status === 'running') {
            bgColor = THEME.colors.status.running;
          } else if (status === 'qualified') {
            bgColor = THEME.colors.status.qualified;
          } else if (status === 'dissent' || status === 'parked') {
            bgColor = THEME.colors.status.dissent;
          }
          
          return (
            <div
              key={idx}
              title={`Gate ${idx}: ${status}`}
              style={{
                width: '10px',
                height: '10px',
                borderRadius: '2px',
                backgroundColor: bgColor,
                border: border,
                transition: 'all 0.25s ease',
              }}
            />
          );
        })}
      </div>
    );
  };

  if (loading) {
    return <MissionControlSkeleton />;
  }

  if (error) {
    return (
      <div style={{ padding: '40px', backgroundColor: THEME.colors.background, minHeight: '100vh', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
        <div className="surface-1" style={{ padding: '24px', maxWidth: '500px', width: '100%' }}>
          <h3 style={{ color: THEME.colors.status.failed, marginBottom: '12px' }}>Operational Fetch Failure</h3>
          <p style={{ color: THEME.colors.textSecondary, marginBottom: '20px', fontFamily: THEME.fonts.mono }}>{error}</p>
          <button className="btn btn-secondary" onClick={() => window.location.reload()}>Retry Handshake</button>
        </div>
      </div>
    );
  }

  const isFactoryActive = data?.factory_state === 'running';
  const isPaused = data?.factory_state === 'paused';

  // Shared styling for the telemetry monitor cards (presentational).
  const cardStyle: React.CSSProperties = {
    padding: '16px',
    display: 'flex',
    flexDirection: 'column',
    justifyContent: 'space-between',
    height: '160px',
    border: THEME.borders.subtle,
  };
  const cardLabel: React.CSSProperties = {
    color: THEME.colors.textSecondary,
    fontSize: '12px',
    fontWeight: 600,
  };

  return (
    <div style={{ backgroundColor: THEME.colors.background, minHeight: '100vh', padding: '24px', color: THEME.colors.textPrimary }}>
      
      {/* Region 1: Thin Status Strip */}
      <div
        className="surface-1"
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          padding: '12px 18px',
          marginBottom: '24px',
          border: THEME.borders.subtle,
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: '24px' }}>
          <div>
            <span style={{ color: THEME.colors.textTertiary, fontSize: '11px', display: 'block', textTransform: 'uppercase' }}>Factory State</span>
            <span style={{ display: 'flex', alignItems: 'center', gap: '6px', fontWeight: 600 }}>
              <span style={{
                width: '8px',
                height: '8px',
                borderRadius: '50%',
                backgroundColor: isFactoryActive ? THEME.colors.status.passed : THEME.colors.status.pending,
                display: 'inline-block'
              }} />
              {data?.factory_state}
            </span>
          </div>

          {data?.current_cycle_id && (
            <div>
              <span style={{ color: THEME.colors.textTertiary, fontSize: '11px', display: 'block', textTransform: 'uppercase' }}>Active Cycle</span>
              <span style={{ fontFamily: THEME.fonts.mono }}>{data.current_cycle_id} ({formatTime(data.elapsed_seconds)})</span>
            </div>
          )}

          <div>
            <span style={{ color: THEME.colors.textTertiary, fontSize: '11px', display: 'block', textTransform: 'uppercase' }}>Today's Burn</span>
            <span style={{ fontFamily: THEME.fonts.mono }}>
              ${data?.today_cost_usd.toFixed(2)} / <span style={{ color: THEME.colors.textSecondary }}>${data?.daily_cap_usd.toFixed(2)}</span>
            </span>
          </div>

          <div>
            <span style={{ color: THEME.colors.textTertiary, fontSize: '11px', display: 'block', textTransform: 'uppercase' }}>Remaining Budget</span>
            <span style={{ fontFamily: THEME.fonts.mono, color: THEME.colors.accent }}>
              ${data?.remaining_budget_usd.toFixed(2)}
            </span>
          </div>
        </div>

        <div style={{ display: 'flex', gap: '10px', alignItems: 'center' }}>
          <button
            className="btn btn-primary"
            onClick={() => {
              logUIAction('MissionControl', 'open_launch_modal', {});
              setLaunchMessage(null);
              setShowLaunchModal(true);
            }}
          >
            + Launch Experiment
          </button>
          <button
            className={isPaused ? "btn btn-primary" : "btn btn-danger"}
            disabled={isMutating}
            onClick={handleToggleFactoryState}
            style={{ width: '120px' }}
          >
            {isMutating ? 'Updating…' : isPaused ? 'Resume Factory' : 'Pause Factory'}
          </button>
        </div>
      </div>

      {controlError && (
        <div
          role="alert"
          style={{
            marginTop: '-12px',
            marginBottom: '24px',
            padding: '10px 14px',
            backgroundColor: THEME.colors.alpha.failed,
            border: `1px solid ${THEME.colors.status.failed}4D`,
            borderRadius: THEME.radius.card,
            color: THEME.colors.status.failed,
            fontSize: '12px',
            fontFamily: THEME.fonts.mono,
          }}
        >
          {controlError}
        </div>
      )}

      {/* Region 2: Active Cycles */}
      <h3 style={{ fontSize: '14px', fontWeight: 600, marginBottom: '12px', textTransform: 'uppercase', letterSpacing: '0.05em', color: THEME.colors.textSecondary }}>
        Active Cycles ({data?.active_cycles.length || 0})
      </h3>

      {data?.active_cycles.length === 0 ? (
        <div className="empty-state" style={{ marginBottom: '24px' }}>
          <span className="empty-state-text">Factory is idle. No active computational pipelines.</span>
          <button
            className="btn btn-primary"
            onClick={() => {
              logUIAction('MissionControl', 'start_cycle_click', {});
              setLaunchMessage(null);
              setShowLaunchModal(true);
            }}
          >
            Launch Experiment
          </button>
        </div>
      ) : (
        <div
          style={{
            display: 'grid',
            gridTemplateColumns: 'repeat(auto-fill, minmax(320px, 1fr))',
            gap: '16px',
            marginBottom: '32px'
          }}
        >
          {data?.active_cycles.map((cycle) => (
            <button
              key={cycle.cycle_id}
              type="button"
              className="surface-1 hover-elevate"
              aria-label={`Open cycle ${cycle.cycle_id}`}
              onClick={() => {
                logUIAction('MissionControl', 'navigate_to_cycle', { id: cycle.cycle_id });
                navigate(`/cycle/${cycle.cycle_id}`);
              }}
              style={{
                padding: '16px',
                cursor: 'pointer',
                display: 'flex',
                flexDirection: 'column',
                justifyContent: 'space-between',
                height: '180px',
                border: THEME.borders.subtle,
                backgroundColor: THEME.colors.surface1,
                color: THEME.colors.textPrimary,
                textAlign: 'left',
                font: 'inherit',
              }}
            >
              <div>
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', marginBottom: '8px' }}>
                  <span style={{ fontFamily: THEME.fonts.mono, fontSize: '12px', color: THEME.colors.accent }}>
                    {cycle.hypothesis_id.substring(0, 12)}
                  </span>
                  <LabelChip label={cycle.current_gate} />
                </div>
                <h4 style={{ fontSize: '13px', fontWeight: 500, color: THEME.colors.textPrimary, lineClamp: 2, overflow: 'hidden', display: '-webkit-box', WebkitBoxOrient: 'vertical', WebkitLineClamp: 2, marginBottom: '12px' }}>
                  {cycle.title}
                </h4>
              </div>

              <div>
                <div style={{ marginBottom: '10px' }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: '11px', color: THEME.colors.textTertiary, marginBottom: '4px' }}>
                    <span>Pipeline Progress</span>
                    <span>Gate G0-G6</span>
                  </div>
                  {renderGateIndicators(cycle.gate_states)}
                </div>

                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', fontSize: '11px', color: THEME.colors.textSecondary, fontFamily: THEME.fonts.mono }}>
                  <span>Time: {formatTime(cycle.elapsed_seconds)}</span>
                  <span>Cost: ${cycle.cost_usd.toFixed(2)}</span>
                </div>
              </div>
            </button>
          ))}
        </div>
      )}

      {/* Region 3: Recent Verdicts Table */}
      <h3 style={{ fontSize: '14px', fontWeight: 600, marginBottom: '12px', textTransform: 'uppercase', letterSpacing: '0.05em', color: THEME.colors.textSecondary }}>
        Recent Verdicts Audit Trail
      </h3>
      
      <div className="dense-table-wrapper" style={{ marginBottom: '32px', border: THEME.borders.subtle }}>
        <table className="dense-table">
          <thead>
            <tr>
              <th>Timestamp</th>
              <th>Hypothesis ID</th>
              <th>Gate</th>
              <th>Outcome</th>
              <th>Verdict Summary Snippet</th>
            </tr>
          </thead>
          <tbody>
            {data?.recent_verdicts.map((verdict, idx) => {
              const isExpanded = expandedVerdict === idx;
              const dateStr = new Date(verdict.timestamp).toLocaleTimeString();
              
              return (
                <React.Fragment key={idx}>
                  <tr
                    role="button"
                    tabIndex={0}
                    onClick={() => {
                      logUIAction('MissionControl', 'toggle_verdict_expand', { index: idx, previousState: isExpanded });
                      setExpandedVerdict(isExpanded ? null : idx);
                    }}
                    onKeyDown={(event) => {
                      if (event.key === 'Enter' || event.key === ' ') {
                        event.preventDefault();
                        logUIAction('MissionControl', 'toggle_verdict_expand_keyboard', { index: idx, previousState: isExpanded });
                        setExpandedVerdict(isExpanded ? null : idx);
                      }
                    }}
                    style={{ cursor: 'pointer' }}
                  >
                    <td style={{ fontFamily: THEME.fonts.mono, color: THEME.colors.textSecondary }}>{dateStr}</td>
                    <td style={{ fontFamily: THEME.fonts.mono, color: THEME.colors.accent }}>{verdict.hypothesis_id}</td>
                    <td>{verdict.gate_name}</td>
                    <td>
                      <OutcomePill outcome={verdict.outcome} />
                    </td>
                    <td style={{ maxWidth: '400px', textOverflow: 'ellipsis', overflow: 'hidden' }}>{verdict.snippet}</td>
                  </tr>
                  {isExpanded && (
                    <tr>
                      <td colSpan={5} style={{ backgroundColor: THEME.colors.surface2, padding: '16px', borderBottom: `1px solid ${THEME.colors.surface3}` }}>
                        <div style={{ display: 'flex', flexDirection: 'column', gap: '10px' }}>
                          <span style={{ fontSize: '11px', color: THEME.colors.textTertiary, textTransform: 'uppercase', letterSpacing: '0.05em' }}>
                            Majority View (excerpt)
                          </span>
                          <p style={{ color: THEME.colors.textPrimary, whiteSpace: 'pre-wrap', fontFamily: THEME.fonts.mono, fontSize: '12px', lineHeight: 1.6, margin: 0 }}>
                            {verdict.snippet}
                          </p>
                          <div style={{ display: 'flex', gap: '10px' }}>
                            <button
                              className="btn btn-secondary"
                              onClick={(e) => {
                                e.stopPropagation();
                                logUIAction('MissionControl', 'open_deliberation', { session_id: verdict.session_id });
                                navigate(`/deliberation/${verdict.session_id}`);
                              }}
                            >
                              View full deliberation →
                            </button>
                            <button
                              className="btn btn-secondary"
                              onClick={(e) => {
                                e.stopPropagation();
                                logUIAction('MissionControl', 'open_cycle', { cycle_id: verdict.cycle_id });
                                navigate(`/cycle/${verdict.cycle_id}`);
                              }}
                            >
                              View cycle execution →
                            </button>
                          </div>
                        </div>
                      </td>
                    </tr>
                  )}
                </React.Fragment>
              );
            })}
          </tbody>
        </table>
      </div>

      {/* Region 4: System Telemetry — real aggregates from GET /api/telemetry */}
      <h3 style={{ fontSize: '14px', fontWeight: 600, marginBottom: '12px', textTransform: 'uppercase', letterSpacing: '0.05em', color: THEME.colors.textSecondary }}>
        System Telemetry & Calibration Monitors
      </h3>

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(240px, 1fr))', gap: '16px' }}>

        {/* Hypotheses investigated */}
        <div className="surface-1" style={cardStyle}>
          <div>
            <span style={cardLabel}>Hypotheses Investigated</span>
            <span style={{ display: 'block', fontSize: '28px', fontFamily: THEME.fonts.mono, fontWeight: 700, color: THEME.colors.accent, marginTop: '6px' }}>
              {telemetry ? telemetry.hypotheses_total : '—'}
            </span>
          </div>
          <span style={{ fontSize: '11px', color: THEME.colors.textTertiary, fontFamily: THEME.fonts.mono }}>
            {telemetry ? `${telemetry.cycles_total} cycle${telemetry.cycles_total === 1 ? '' : 's'} on record` : ''}
          </span>
        </div>

        {/* Gate outcome distribution (real pass/fail per gate) */}
        <div className="surface-1" style={cardStyle}>
          <div>
            <span style={cardLabel}>Gate Outcome Distribution</span>
            <span style={{ display: 'block', fontSize: '11px', color: THEME.colors.textTertiary, marginTop: '2px' }}>
              Pass / fail per gate
            </span>
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '4px', marginTop: '8px', maxHeight: '96px', overflowY: 'auto' }}>
            {telemetry && telemetry.gate_outcomes.length > 0 ? (
              telemetry.gate_outcomes.map((g) => {
                const total = g.passed + g.failed;
                const passPct = total > 0 ? (g.passed / total) * 100 : 0;
                return (
                  <div key={g.gate} style={{ display: 'flex', alignItems: 'center', gap: '8px' }} title={`${g.gate}: ${g.passed} passed, ${g.failed} failed`}>
                    <span style={{ width: '34px', fontSize: '10px', fontFamily: THEME.fonts.mono, color: THEME.colors.textTertiary }}>{g.gate}</span>
                    <div style={{ flex: 1, height: '8px', display: 'flex', borderRadius: '1px', overflow: 'hidden', backgroundColor: '#161619' }}>
                      <div style={{ width: `${passPct}%`, backgroundColor: THEME.colors.status.passed }} />
                      <div style={{ width: `${100 - passPct}%`, backgroundColor: THEME.colors.status.failed }} />
                    </div>
                  </div>
                );
              })
            ) : (
              <span style={{ fontSize: '11px', color: THEME.colors.textTertiary }}>No gate executions yet.</span>
            )}
          </div>
        </div>

        {/* LLM spend (real council cost) */}
        <div className="surface-1" style={cardStyle}>
          <div>
            <span style={cardLabel}>LLM Spend (Council)</span>
            <span style={{ display: 'block', fontSize: '24px', fontFamily: THEME.fonts.mono, fontWeight: 700, color: THEME.colors.textPrimary, marginTop: '6px' }}>
              {telemetry ? `$${telemetry.total_cost_usd.toFixed(4)}` : '—'}
            </span>
          </div>
          <div style={{ display: 'flex', alignItems: 'flex-end', height: '40px', gap: '4px' }}>
            {telemetry && telemetry.cost_by_day.length > 0
              ? (() => {
                  const max = Math.max(...telemetry.cost_by_day.map((d) => d.cost_usd), 1e-9);
                  return telemetry.cost_by_day.map((d) => (
                    <div
                      key={d.date}
                      title={`${d.date}: $${d.cost_usd.toFixed(4)}`}
                      style={{ flex: 1, height: `${(d.cost_usd / max) * 100}%`, minHeight: '2px', backgroundColor: THEME.colors.accent, opacity: 0.85, borderRadius: '1px' }}
                    />
                  ));
                })()
              : null}
          </div>
        </div>

        {/* Council dissent rate (sycophancy defense — higher is healthier) */}
        <div className="surface-1" style={cardStyle}>
          <div>
            <span style={cardLabel}>Council Dissent Rate</span>
            <span style={{ display: 'block', fontSize: '24px', fontFamily: THEME.fonts.mono, fontWeight: 700, color: THEME.colors.status.dissent, marginTop: '6px' }}>
              {telemetry ? `${(telemetry.council_dissent_rate * 100).toFixed(0)}%` : '—'}
            </span>
          </div>
          <span style={{ fontSize: '11px', color: THEME.colors.textTertiary, fontFamily: THEME.fonts.mono }}>
            {telemetry ? `${telemetry.council_deliberations} deliberation${telemetry.council_deliberations === 1 ? '' : 's'} · preserved dissent` : ''}
          </span>
        </div>

      </div>

      {/* Launch Experiment modal */}
      {showLaunchModal && (
        <div
          onClick={() => !isLaunching && setShowLaunchModal(false)}
          style={{ position: 'fixed', inset: 0, backgroundColor: 'rgba(0,0,0,0.7)', zIndex: 100, display: 'flex', alignItems: 'center', justifyContent: 'center' }}
        >
          <div onClick={(e) => e.stopPropagation()} className="surface-1" style={{ width: '480px', maxWidth: '92vw', padding: '24px', border: THEME.borders.subtle, borderRadius: THEME.radius.card }}>
            <h3 style={{ fontSize: '16px', fontWeight: 600, margin: '0 0 6px' }}>Launch Experiment</h3>
            <p style={{ fontSize: '12px', color: THEME.colors.textSecondary, margin: '0 0 16px', lineHeight: 1.5 }}>
              Seeds a live research cycle: literature discovery (OpenAlex) → multi-model council deliberation (OpenRouter)
              → validation → manuscript. Live runs use the configured external API budget.
            </p>

            <label style={{ display: 'block', fontSize: '11px', color: THEME.colors.textTertiary, textTransform: 'uppercase', marginBottom: '6px' }}>
              Seed topic
            </label>
            <input
              autoFocus
              type="text"
              value={seedTopic}
              onChange={(e) => setSeedTopic(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter' && !isLaunching) handleLaunch(); }}
              placeholder="e.g. stellarator quasi-symmetry optimization"
              style={{
                width: '100%',
                boxSizing: 'border-box',
                padding: '10px 12px',
                backgroundColor: THEME.colors.surface2,
                border: THEME.borders.subtle,
                borderRadius: THEME.radius.card,
                color: THEME.colors.textPrimary,
                fontSize: '13px',
                fontFamily: THEME.fonts.mono,
              }}
            />

            {launchMessage && (
              <p style={{ fontSize: '12px', marginTop: '12px', marginBottom: 0, fontFamily: THEME.fonts.mono, color: launchMessage.kind === 'error' ? THEME.colors.status.failed : THEME.colors.status.passed }}>
                {launchMessage.text}
              </p>
            )}

            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '12px', marginTop: '20px' }}>
              <button className="btn btn-secondary" disabled={isLaunching} onClick={() => setShowLaunchModal(false)}>
                Cancel
              </button>
              <button className="btn btn-primary" disabled={isLaunching} onClick={handleLaunch} style={{ minWidth: '110px' }}>
                {isLaunching ? 'Launching…' : 'Launch Run'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
