/**
 * @file DeliberationView.tsx
 * @description Audit viewer for a single Multi-LLM Deliberation Council session,
 * backed by GET /api/verdicts/{session_id}. Renders the real CouncilVerdict
 * projection: the question put to the council, the model lineup and persona
 * assignment, the chairman's majority synthesis, every preserved dissent, the
 * terminal decision, and the deliberation's cost/wall-clock.
 *
 * All content is real. The per-model first-opinion and anonymized cross-review
 * stages are not part of the verdict projection, so they are intentionally not
 * shown here rather than reconstructed.
 */

import React, { useState, useEffect } from 'react';
import { THEME, logUIAction } from '../components/theme';
import { apiGet, ApiError, toErrorMessage } from '../api/client';
import { StatusPill, StatusType } from '../components/StatusPill';

export interface DissentEntry {
  model_id: string;
  persona: 'visionary' | 'pessimist' | 'pragmatist';
  view: string;
  rationale: string;
}

export interface CouncilVerdict {
  artifact_type: string;
  created_at: string;
  provenance_hash: string;
  parent_hashes: string[];
  council_id: string;
  question: string;
  model_lineup: string[];
  persona_assignment: Record<string, 'visionary' | 'pessimist' | 'pragmatist'>;
  chairman_model: string;
  majority_view: string;
  preserved_dissents: DissentEntry[];
  chairman_decision: 'approve' | 'reject' | 'qualified' | 'no_consensus';
  total_cost_usd: number;
  wall_clock_seconds: number;
  session_id: string;
}

export interface DeliberationResponse {
  stale: boolean;
  served_at: string;
  verdict: CouncilVerdict;
}

export interface DeliberationViewProps {
  /** Session ID of the deliberation to display (GET /api/verdicts/{session_id}). */
  sessionId?: string;
}

/** Map the chairman's terminal decision onto a StatusPill category. */
function mapDecisionToStatus(decision: CouncilVerdict['chairman_decision']): StatusType {
  switch (decision) {
    case 'approve':
      return 'passed';
    case 'reject':
      return 'failed';
    case 'qualified':
      return 'qualified';
    default:
      return 'dissent';
  }
}

const DeliberationSkeleton: React.FC = () => (
  <div style={{ padding: '24px', backgroundColor: THEME.colors.background, minHeight: '100vh' }}>
    <div className="surface-1" style={{ padding: '20px', marginBottom: '24px', height: '120px' }} />
    <div className="surface-1" style={{ padding: '20px', height: '320px' }} />
  </div>
);

/**
 * DeliberationView renders the chairman synthesis and preserved dissents for one
 * council session, sourced entirely from the live verdict projection.
 */
export const DeliberationView: React.FC<DeliberationViewProps> = ({ sessionId = '' }) => {
  const [verdict, setVerdict] = useState<CouncilVerdict | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError(null);
    logUIAction('DeliberationView', 'useEffect[sessionId]', { sessionId });

    async function fetchVerdict() {
      try {
        const data = await apiGet<DeliberationResponse>(
          `/api/verdicts/${encodeURIComponent(sessionId)}`
        );
        if (active) {
          setVerdict(data.verdict);
          setLoading(false);
        }
      } catch (err) {
        // Surface the 404 with a domain-specific message; everything else uses
        // the client's normalized message.
        const message =
          err instanceof ApiError && err.status === 404
            ? 'No deliberation found for this session id.'
            : toErrorMessage(err);
        logUIAction('DeliberationView', 'fetchError', { error: message });
        if (active) {
          setError(message);
          setLoading(false);
        }
      }
    }

    fetchVerdict();
    return () => {
      active = false;
    };
  }, [sessionId]);

  if (loading) return <DeliberationSkeleton />;

  if (error || !verdict) {
    return (
      <div style={{ padding: '40px', backgroundColor: THEME.colors.background, minHeight: '100vh', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
        <div className="surface-1" style={{ padding: '24px', maxWidth: '500px', width: '100%' }}>
          <h3 style={{ color: THEME.colors.status.failed, marginBottom: '12px' }}>Verdict Unavailable</h3>
          <p style={{ color: THEME.colors.textSecondary, marginBottom: '20px', fontFamily: THEME.fonts.mono }}>
            {error || 'No verdict data returned'}
          </p>
          <button className="btn btn-secondary" onClick={() => window.history.back()}>Go back</button>
        </div>
      </div>
    );
  }

  return (
    <div style={{ backgroundColor: THEME.colors.background, minHeight: '100vh', padding: '24px', color: THEME.colors.textPrimary }}>
      {/* Header */}
      <div className="surface-1" style={{ padding: '20px', marginBottom: '24px', border: THEME.borders.subtle, display: 'flex', flexDirection: 'column', gap: '12px' }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start' }}>
          <div>
            <div style={{ display: 'flex', alignItems: 'center', gap: '8px', marginBottom: '4px' }}>
              <span style={{ fontSize: '12px', fontWeight: 600, color: THEME.colors.accent, fontFamily: THEME.fonts.mono, textTransform: 'uppercase' }}>
                Council {verdict.council_id}
              </span>
              <span style={{ color: THEME.colors.textTertiary }}>•</span>
              <span style={{ fontFamily: THEME.fonts.mono, fontSize: '11px', color: THEME.colors.textSecondary }}>{verdict.session_id}</span>
            </div>
            <h2 style={{ fontSize: '18px', fontWeight: 600, margin: 0 }}>Council Deliberation Audit</h2>
          </div>
          <StatusPill
            status={mapDecisionToStatus(verdict.chairman_decision)}
            label={verdict.chairman_decision === 'no_consensus' ? 'no consensus' : verdict.chairman_decision}
          />
        </div>

        <blockquote style={{ margin: '8px 0', padding: '10px 14px', backgroundColor: THEME.colors.surface2, borderLeft: `2px solid ${THEME.colors.accent}`, fontFamily: THEME.fonts.mono, fontSize: '12px', color: THEME.colors.textSecondary }}>
          {verdict.question}
        </blockquote>

        <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap', alignItems: 'center' }}>
          <span style={{ fontSize: '11px', color: THEME.colors.textTertiary, textTransform: 'uppercase' }}>Lineup:</span>
          {verdict.model_lineup.map((model) => {
            const isChairman = model === verdict.chairman_model;
            const persona = verdict.persona_assignment[model] || 'pragmatist';
            return (
              <div key={model} style={{ display: 'inline-flex', alignItems: 'center', gap: '6px', backgroundColor: THEME.colors.surface3, border: isChairman ? THEME.borders.active : THEME.borders.subtle, borderRadius: THEME.radius.card, padding: '3px 8px', fontSize: '11px' }}>
                {isChairman && <span title="Chairman model" style={{ color: THEME.colors.status.pending }}>★</span>}
                <span style={{ fontFamily: THEME.fonts.mono, color: THEME.colors.textPrimary }}>{model}</span>
                <span style={{ color: THEME.colors.textTertiary }}>·</span>
                <span style={{ color: THEME.colors.textSecondary, textTransform: 'capitalize' }}>{persona}</span>
              </div>
            );
          })}
        </div>
      </div>

      {/* Chairman synthesis + preserved dissents */}
      <div style={{ display: 'grid', gridTemplateColumns: 'minmax(0, 1.4fr) minmax(0, 1fr)', gap: '24px' }}>
        {/* Majority view */}
        <div>
          <div style={{ display: 'flex', alignItems: 'center', gap: '8px', marginBottom: '12px' }}>
            <span style={{ color: THEME.colors.status.pending }}>★</span>
            <div>
              <span style={{ fontSize: '12px', fontWeight: 600, display: 'block' }}>Chairman Majority Synthesis</span>
              <span style={{ fontFamily: THEME.fonts.mono, fontSize: '10px', color: THEME.colors.textTertiary }}>{verdict.chairman_model}</span>
            </div>
          </div>
          <div className="surface-1" style={{ padding: '16px', border: THEME.borders.subtle, lineHeight: 1.6, color: THEME.colors.textPrimary, fontSize: '13px', whiteSpace: 'pre-wrap' }}>
            {verdict.majority_view || <span style={{ color: THEME.colors.textTertiary }}>No majority view recorded.</span>}
          </div>
        </div>

        {/* Preserved dissents */}
        <div>
          <div style={{ display: 'flex', alignItems: 'center', gap: '8px', marginBottom: '12px' }}>
            <span style={{ width: '8px', height: '8px', borderRadius: '50%', backgroundColor: THEME.colors.status.dissent }} />
            <span style={{ fontSize: '12px', fontWeight: 600 }}>Preserved Dissents ({verdict.preserved_dissents.length})</span>
          </div>

          {verdict.preserved_dissents.length === 0 ? (
            <div className="surface-1" style={{ padding: '16px', border: `1px solid ${THEME.colors.status.pending}4D`, backgroundColor: THEME.colors.alpha.pending, color: THEME.colors.status.pending, fontSize: '12px', fontFamily: THEME.fonts.mono }}>
              No dissent recorded — flag for sycophancy review.
            </div>
          ) : (
            verdict.preserved_dissents.map((dissent, idx) => (
              <div key={idx} className="dissent-card" style={{ backgroundColor: THEME.colors.alpha.dissent, border: `1px solid ${THEME.colors.status.dissent}3D`, borderLeft: `4px solid ${THEME.colors.status.dissent}`, borderRadius: THEME.radius.card, padding: '14px', marginBottom: '12px' }}>
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '8px' }}>
                  <span style={{ fontFamily: THEME.fonts.mono, fontSize: '11px', color: THEME.colors.textPrimary, fontWeight: 600 }}>{dissent.model_id}</span>
                  <span style={{ fontFamily: THEME.fonts.mono, fontSize: '10px', color: THEME.colors.status.dissent, textTransform: 'uppercase', backgroundColor: 'rgba(167, 139, 250, 0.15)', padding: '1px 5px', borderRadius: '2px' }}>
                    {dissent.persona}
                  </span>
                </div>
                {dissent.view && (
                  <h5 style={{ fontSize: '12px', fontWeight: 600, color: THEME.colors.status.dissent, margin: '0 0 6px' }}>{dissent.view}</h5>
                )}
                <p style={{ margin: 0, fontSize: '12px', lineHeight: 1.5, color: THEME.colors.textSecondary }}>{dissent.rationale}</p>
              </div>
            ))
          )}
        </div>
      </div>

      {/* Metadata strip */}
      <div className="surface-1" style={{ marginTop: '32px', padding: '12px 18px', border: THEME.borders.subtle, display: 'flex', flexWrap: 'wrap', gap: '24px', alignItems: 'center', fontSize: '11px', color: THEME.colors.textSecondary, fontFamily: THEME.fonts.mono }}>
        <span>Cost: ${verdict.total_cost_usd.toFixed(4)}</span>
        <span>Wall clock: {verdict.wall_clock_seconds.toFixed(2)}s</span>
        <span>Decided: {new Date(verdict.created_at).toLocaleString()}</span>
        <span>Verdict hash: {verdict.provenance_hash.substring(0, 12)}</span>
      </div>
    </div>
  );
};
