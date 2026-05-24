/**
 * @file CycleDetail.tsx
 * @description Per-cycle execution detail: the G0–G6 gate pipeline plus the real
 * hypothesis-execution artifacts — the G3 surrogate probe (SurrogateProbeResult)
 * and the G4 validation portfolio (ValidationResult) — sourced from
 * GET /api/cycles/{id}/gates and GET /api/cycles/{id}/execution.
 *
 * This is where "executing the hypothesis" becomes visible: the surrogate screen
 * decision and the per-check validation outcomes for the candidate.
 */

import React, { useEffect, useState } from 'react';
import { THEME, logUIAction } from '../components/theme';
import { apiGet, toErrorMessage } from '../api/client';
import { StatusPill, StatusType } from '../components/StatusPill';

interface GateInfo {
  name: string;
  status: string;
  duration: number;
}
interface GatePipeline {
  cycle_id: string;
  gates: GateInfo[];
}

interface CheckOutcome {
  check_name: string;
  passed: boolean;
  residual: number | null;
  tolerance: number | null;
  skipped: boolean;
  rationale: string | null;
}
interface CrossSimComparison {
  paired_simulator_id: string;
  observable: string;
  delta: number;
  tolerance: number;
  tolerance_kind: string;
  passed: boolean;
}
interface ValidationResult {
  overall_verdict: 'pass' | 'fail' | 'inconclusive';
  per_check_outcomes: CheckOutcome[];
  cross_simulator_comparison: CrossSimComparison | null;
  reweighted_for_missing_cross_sim: boolean;
  experiment_spec_hash: string;
  provenance_hash: string;
}
interface UncertaintyBlock {
  metric_name: string;
  point_estimate: number;
  ci_lower: number;
  ci_upper: number;
  ci_method: string;
  n_seeds: number;
}
interface SurrogateProbeResult {
  predicted_value: number;
  uncertainty: UncertaintyBlock;
  ood_flag: boolean;
  ood_distance_percentile: number;
  pass_vs_baseline: 'pass' | 'fail' | 'escalate';
  surrogate_model_id: string;
}
interface CycleExecution {
  cycle_id: string;
  surrogate_probe: SurrogateProbeResult | null;
  validation: ValidationResult | null;
}

const KNOWN_PILL: Record<string, StatusType> = {
  passed: 'passed',
  pass: 'passed',
  failed: 'failed',
  fail: 'failed',
  running: 'running',
  pending: 'pending',
  qualified: 'qualified',
  inconclusive: 'pending',
  escalate: 'pending',
};

/** Render a status as a StatusPill when known, else a neutral chip (e.g. "skipped"). */
const StatusChip: React.FC<{ status: string }> = ({ status }) => {
  const mapped = KNOWN_PILL[status.toLowerCase()];
  if (mapped) return <StatusPill status={mapped} label={status} />;
  return (
    <span style={{ fontFamily: THEME.fonts.mono, fontSize: '11px', color: THEME.colors.textTertiary, textTransform: 'uppercase', border: THEME.borders.subtle, borderRadius: THEME.radius.pill, padding: '3px 7px' }}>
      {status}
    </span>
  );
};

export interface CycleDetailProps {
  cycleId: string;
}

export const CycleDetail: React.FC<CycleDetailProps> = ({ cycleId }) => {
  const [pipeline, setPipeline] = useState<GatePipeline | null>(null);
  const [execution, setExecution] = useState<CycleExecution | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError(null);
    logUIAction('CycleDetail', 'useEffect[cycleId]', { cycleId });

    async function fetchAll() {
      try {
        const [gatesJson, execJson] = await Promise.all([
          apiGet<GatePipeline>(`/api/cycles/${encodeURIComponent(cycleId)}/gates`),
          apiGet<CycleExecution>(`/api/cycles/${encodeURIComponent(cycleId)}/execution`),
        ]);
        if (active) {
          setPipeline(gatesJson);
          setExecution(execJson);
          setLoading(false);
        }
      } catch (err) {
        logUIAction('CycleDetail', 'fetchError', { error: toErrorMessage(err) });
        if (active) {
          setError(toErrorMessage(err));
          setLoading(false);
        }
      }
    }

    fetchAll();
    const interval = setInterval(fetchAll, 5000);
    return () => {
      active = false;
      clearInterval(interval);
    };
  }, [cycleId]);

  if (error) {
    return (
      <div style={{ padding: '40px', minHeight: '100vh', backgroundColor: THEME.colors.background, display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
        <div className="surface-1" style={{ padding: '24px', maxWidth: '500px', width: '100%' }}>
          <h3 style={{ color: THEME.colors.status.failed, marginBottom: '12px' }}>Cycle Fetch Failure</h3>
          <p style={{ color: THEME.colors.textSecondary, marginBottom: '20px', fontFamily: THEME.fonts.mono }}>{error}</p>
          <button className="btn btn-secondary" onClick={() => window.history.back()}>Go back</button>
        </div>
      </div>
    );
  }

  const probe = execution?.surrogate_probe ?? null;
  const validation = execution?.validation ?? null;

  return (
    <div style={{ minHeight: '100vh', backgroundColor: THEME.colors.background, color: THEME.colors.textPrimary, padding: '24px' }}>
      <div style={{ marginBottom: '20px' }}>
        <span style={{ fontSize: '11px', color: THEME.colors.accent, fontFamily: THEME.fonts.mono, textTransform: 'uppercase', letterSpacing: '0.05em' }}>Cycle</span>
        <h2 style={{ fontSize: '20px', fontWeight: 600, margin: '4px 0 0', fontFamily: THEME.fonts.mono }}>{cycleId}</h2>
      </div>

      {/* Gate pipeline */}
      <h3 style={sectionLabel}>Gate Pipeline</h3>
      <div className="surface-1" style={{ border: THEME.borders.subtle, padding: '16px', marginBottom: '28px', display: 'flex', flexWrap: 'wrap', gap: '10px' }}>
        {loading && !pipeline ? (
          <span style={{ color: THEME.colors.textTertiary, fontSize: '12px' }}>Loading…</span>
        ) : pipeline && pipeline.gates.length > 0 ? (
          pipeline.gates.map((g) => (
            <div key={g.name} style={{ display: 'flex', flexDirection: 'column', gap: '6px', alignItems: 'center', minWidth: '88px', padding: '8px', border: THEME.borders.subtle, borderRadius: THEME.radius.card }}>
              <span style={{ fontSize: '10px', fontFamily: THEME.fonts.mono, color: THEME.colors.textSecondary, textAlign: 'center' }}>{g.name}</span>
              <StatusChip status={g.status} />
            </div>
          ))
        ) : (
          <span style={{ color: THEME.colors.textTertiary, fontSize: '12px' }}>No gate telemetry for this cycle.</span>
        )}
      </div>

      {/* Execution results */}
      <h3 style={sectionLabel}>Hypothesis Execution</h3>
      <div style={{ display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) minmax(0, 1.4fr)', gap: '24px' }}>
        {/* G3 surrogate probe */}
        <div className="surface-1" style={{ border: THEME.borders.subtle, padding: '16px' }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '12px' }}>
            <span style={{ fontSize: '12px', fontWeight: 600 }}>G3 · Surrogate Probe</span>
            {probe && <StatusChip status={probe.pass_vs_baseline} />}
          </div>
          {probe ? (
            <div style={{ display: 'flex', flexDirection: 'column', gap: '8px', fontSize: '12px' }}>
              <Row k="Decision" v={probe.pass_vs_baseline} />
              <Row k="Out-of-distribution" v={probe.ood_flag ? `yes (p${probe.ood_distance_percentile.toFixed(0)})` : 'no'} />
              <Row k="Predicted" v={`${probe.predicted_value} ${probe.uncertainty.metric_name}`} />
              <Row k="Model" v={probe.surrogate_model_id} />
            </div>
          ) : (
            <span style={{ color: THEME.colors.textTertiary, fontSize: '12px' }}>No surrogate probe recorded for this cycle.</span>
          )}
        </div>

        {/* G4 validation portfolio */}
        <div className="surface-1" style={{ border: THEME.borders.subtle, padding: '16px' }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '12px' }}>
            <span style={{ fontSize: '12px', fontWeight: 600 }}>G4 · Validation Portfolio</span>
            {validation && <StatusChip status={validation.overall_verdict} />}
          </div>
          {validation ? (
            <>
              <table className="dense-table" style={{ marginBottom: validation.cross_simulator_comparison ? '12px' : 0 }}>
                <thead>
                  <tr><th>Check</th><th>Result</th><th>Residual</th><th>Tolerance</th></tr>
                </thead>
                <tbody>
                  {validation.per_check_outcomes.map((c) => (
                    <tr key={c.check_name}>
                      <td style={{ fontFamily: THEME.fonts.mono }}>{c.check_name}</td>
                      <td><StatusChip status={c.skipped ? 'skipped' : c.passed ? 'passed' : 'failed'} /></td>
                      <td style={{ fontFamily: THEME.fonts.mono, color: THEME.colors.textSecondary }}>{c.residual ?? '—'}</td>
                      <td style={{ fontFamily: THEME.fonts.mono, color: THEME.colors.textTertiary }}>{c.tolerance ?? '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {validation.reweighted_for_missing_cross_sim && (
                <p style={{ fontSize: '11px', color: THEME.colors.textTertiary, fontStyle: 'italic', margin: 0 }}>
                  Cross-simulator unavailable — weight reweighted onto remaining checks.
                </p>
              )}
            </>
          ) : (
            <span style={{ color: THEME.colors.textTertiary, fontSize: '12px' }}>No validation result recorded for this cycle.</span>
          )}
        </div>
      </div>
    </div>
  );
};

const sectionLabel: React.CSSProperties = {
  fontSize: '13px',
  textTransform: 'uppercase',
  letterSpacing: '0.05em',
  color: THEME.colors.textSecondary,
  marginBottom: '12px',
};

const Row: React.FC<{ k: string; v: string }> = ({ k, v }) => (
  <div style={{ display: 'flex', justifyContent: 'space-between', gap: '12px' }}>
    <span style={{ color: THEME.colors.textTertiary }}>{k}</span>
    <span style={{ fontFamily: THEME.fonts.mono, color: THEME.colors.textPrimary, textAlign: 'right' }}>{v}</span>
  </div>
);
