/**
 * @file ApprovalQueue.tsx
 * @description Screen 9 — the Human Approval Queue (Gate G6 triage entry point).
 * Lists every persisted preprint awaiting a human approve/reject decision, backed by
 * the live operator API (GET /api/approval_queue). Each row opens the full RunReport
 * reader (/report/<hash>) where the operator signs off or rejects with a reason.
 *
 * Use Cases:
 * 1. Discovering which auto-generated preprints are blocked on the single human gate
 *    (G6 never auto-passes; external release happens only after a human approves).
 * 2. Triaging the queue oldest-first and jumping straight into a report's sign-off panel.
 *
 * All data is real: the queue is the set of RunReport artifacts with g6_approved=false,
 * verified on read by the backend. When the queue is empty the view says so explicitly
 * rather than fabricating entries.
 */

import React, { useState, useEffect } from 'react';
import { useNavigate } from 'react-router-dom';
import { ShieldCheck, ArrowRight } from 'lucide-react';

import { THEME, logUIAction } from '../components/theme';
import { apiGet, toErrorMessage } from '../api/client';
import { StatusPill } from '../components/StatusPill';
import type { RunReport } from './RunReportReader';

/** GET /api/approval_queue payload (responses.G6QueueResponse). */
interface ApprovalQueueResponse {
  stale: boolean;
  served_at: string;
  pending_reports: RunReport[];
}

/** Format an ISO timestamp for the queue rows; falls back to the raw value. */
function formatTimestamp(iso: string): string {
  const parsed = new Date(iso);
  return Number.isNaN(parsed.getTime()) ? iso : parsed.toLocaleString();
}

/**
 * ApprovalQueue view component. Renders the G6-pending preprints and routes the
 * operator into a report's triage panel. Real data only; explicit loading / empty /
 * error states.
 */
export const ApprovalQueue: React.FC = () => {
  const navigate = useNavigate();
  const [data, setData] = useState<ApprovalQueueResponse | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    logUIAction('ApprovalQueue', 'useEffect[mount]', {});

    async function fetchQueue() {
      try {
        const json = await apiGet<ApprovalQueueResponse>('/api/approval_queue');
        if (active) setData(json);
      } catch (err) {
        logUIAction('ApprovalQueue', 'fetchError', { error: toErrorMessage(err) });
        if (active) setError(toErrorMessage(err));
      }
    }

    fetchQueue();
    // Poll so a newly-published preprint surfaces in the queue without a manual reload.
    const interval = setInterval(fetchQueue, 15000);
    return () => {
      active = false;
      clearInterval(interval);
    };
  }, []);

  const openReport = (report: RunReport) => {
    logUIAction('ApprovalQueue', 'openReport', { reportId: report.provenance_hash });
    navigate(`/report/${report.provenance_hash}`);
  };

  if (error) {
    return (
      <div style={{ padding: '40px', minHeight: '100vh', backgroundColor: THEME.colors.background, display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
        <div className="surface-1" style={{ padding: '24px', maxWidth: '500px', width: '100%' }}>
          <h3 style={{ color: THEME.colors.status.failed, marginBottom: '12px' }}>Approval Queue Fetch Failure</h3>
          <p style={{ color: THEME.colors.textSecondary, marginBottom: '20px', fontFamily: THEME.fonts.mono }}>{error}</p>
          <button className="btn btn-secondary" onClick={() => window.location.reload()}>Retry</button>
        </div>
      </div>
    );
  }

  const reports = data?.pending_reports ?? [];

  return (
    <div style={{ minHeight: '100vh', backgroundColor: THEME.colors.background, color: THEME.colors.textPrimary, padding: '24px' }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: '10px', marginBottom: '4px' }}>
        <ShieldCheck size={18} color={THEME.colors.accent} />
        <h2 style={{ fontSize: '16px', fontWeight: 600, margin: 0 }}>Human Approval Queue</h2>
      </div>
      <p style={{ fontSize: '12px', color: THEME.colors.textTertiary, marginBottom: '20px' }}>
        Gate G6 — preprints awaiting a human approve/reject decision. External release happens
        only after a human approves; rejection keeps a result internal-only.
        {data ? ` ${reports.length} pending.` : ''}
      </p>

      {data === null ? (
        <div className="surface-1" style={{ padding: '24px', color: THEME.colors.textTertiary, fontFamily: THEME.fonts.mono, fontSize: '13px' }}>
          Loading approval queue…
        </div>
      ) : reports.length === 0 ? (
        <div
          className="surface-1"
          style={{ padding: '40px', textAlign: 'center', border: THEME.borders.subtle }}
        >
          <ShieldCheck size={28} color={THEME.colors.status.passed} style={{ marginBottom: '12px' }} />
          <p style={{ fontSize: '14px', fontWeight: 500, marginBottom: '4px' }}>Queue is clear</p>
          <p style={{ fontSize: '12px', color: THEME.colors.textTertiary }}>
            No preprints are awaiting G6 human triage.
          </p>
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
          {reports.map((report) => (
            <button
              key={report.provenance_hash}
              onClick={() => openReport(report)}
              className="surface-1"
              style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: '16px',
                padding: '16px 20px',
                border: THEME.borders.subtle,
                borderRadius: THEME.radius.card,
                cursor: 'pointer',
                textAlign: 'left',
                color: THEME.colors.textPrimary,
                width: '100%',
              }}
              title="Open the G6 triage view for this preprint"
            >
              <div style={{ minWidth: 0 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: '10px', marginBottom: '6px' }}>
                  <StatusPill status="pending" label="Awaiting G6" />
                  <span style={{ fontSize: '11px', color: THEME.colors.textTertiary, fontFamily: THEME.fonts.mono }}>
                    {report.hypothesis_id}
                  </span>
                </div>
                <div style={{ fontSize: '14px', fontWeight: 500, marginBottom: '4px', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                  {report.title}
                </div>
                <div style={{ fontSize: '11px', color: THEME.colors.textTertiary, fontFamily: THEME.fonts.mono }}>
                  report {report.provenance_hash.substring(0, 12)} · {formatTimestamp(report.created_at)}
                </div>
              </div>
              <ArrowRight size={16} color={THEME.colors.accent} style={{ flexShrink: 0 }} />
            </button>
          ))}
        </div>
      )}
    </div>
  );
};
