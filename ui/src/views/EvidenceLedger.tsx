/**
 * @file EvidenceLedger.tsx
 * @description Searchable browser for the Evidence Ledger — the permanent record of every
 * hypothesis the factory has terminated on. Backed by the live operator API
 * (GET /api/ledger/search, GET /api/ledger/{entry_id}).
 *
 * Use Cases:
 * 1. Searching/filtering terminated hypotheses by id or terminal result.
 * 2. Inspecting an entry's real uncertainty block, reproducible provenance, and
 *    relitigation triggers via a detail slide-over.
 *
 * All data is real. When the ledger is empty (no cycle has written a terminal
 * entry yet) the view renders an explicit empty state.
 */

import React, { useState, useEffect } from 'react';
import { THEME, logUIAction } from '../components/theme';
import { apiGet, toErrorMessage } from '../api/client';
import { StatusPill, StatusType } from '../components/StatusPill';
import { Search, X, Copy, Check } from 'lucide-react';

/** factory.artifacts.results.ProvenanceBlock */
interface ProvenanceBlock {
  code_hash: string;
  env_hash: string;
  input_hash: string;
  seed: number | null;
  simulator_id: string | null;
  simulator_version: string | null;
  container_sha: string | null;
}

/** factory.artifacts.results.UncertaintyBlock */
interface UncertaintyBlock {
  metric_name: string;
  point_estimate: number;
  ci_lower: number;
  ci_upper: number;
  ci_method: string;
  n_seeds: number;
}

/** factory.artifacts.results.RelitigationTrigger */
interface RelitigationTrigger {
  condition: string;
  check_fn: string;
  last_evaluated_at: string | null;
  currently_satisfied: boolean;
}

/** factory.artifacts.results.EvidenceLedgerEntry */
interface LedgerEntry {
  created_at: string;
  provenance_hash: string;
  hypothesis_id: string;
  result: 'passed' | 'falsified' | 'intractable' | 'inconclusive';
  terminal_state: string;
  provenance: ProvenanceBlock;
  uncertainty: UncertaintyBlock;
  relitigate_if: RelitigationTrigger[];
  council_verdict_hashes: string[];
  run_report_hash: string | null;
  surprise_bits: number | null;
}

interface LedgerSearch {
  stale: boolean;
  served_at: string;
  results: LedgerEntry[];
  total_count: number;
}

/** Map a terminal EvidenceResult onto a StatusPill category. */
function resultStatus(result: LedgerEntry['result']): StatusType {
  switch (result) {
    case 'passed':
      return 'passed';
    case 'falsified':
      return 'failed';
    case 'intractable':
      return 'parked';
    default:
      return 'pending';
  }
}

/**
 * EvidenceLedger view component. Lists terminated hypotheses and opens a detail
 * slide-over with the entry's full reproducible record.
 */
export const EvidenceLedger: React.FC = () => {
  const [data, setData] = useState<LedgerSearch | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [query, setQuery] = useState<string>('');
  const [resultFilter, setResultFilter] = useState<string>('all');
  const [selected, setSelected] = useState<LedgerEntry | null>(null);

  useEffect(() => {
    let active = true;
    logUIAction('EvidenceLedger', 'useEffect[mount]', {});

    async function fetchLedger() {
      try {
        const json = await apiGet<LedgerSearch>('/api/ledger/search');
        if (active) setData(json);
      } catch (err) {
        logUIAction('EvidenceLedger', 'fetchError', { error: toErrorMessage(err) });
        if (active) setError(toErrorMessage(err));
      }
    }

    fetchLedger();
    return () => {
      active = false;
    };
  }, []);

  const entries = data?.results ?? [];
  const filtered = entries.filter((e) => {
    const matchesQuery =
      e.hypothesis_id.toLowerCase().includes(query.toLowerCase()) ||
      e.provenance_hash.toLowerCase().includes(query.toLowerCase());
    const matchesResult = resultFilter === 'all' || e.result === resultFilter;
    return matchesQuery && matchesResult;
  });

  if (error) {
    return (
      <div style={{ padding: '40px', minHeight: '100vh', backgroundColor: THEME.colors.background, display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
        <div className="surface-1" style={{ padding: '24px', maxWidth: '500px', width: '100%' }}>
          <h3 style={{ color: THEME.colors.status.failed, marginBottom: '12px' }}>Ledger Fetch Failure</h3>
          <p style={{ color: THEME.colors.textSecondary, marginBottom: '20px', fontFamily: THEME.fonts.mono }}>{error}</p>
          <button className="btn btn-secondary" onClick={() => window.location.reload()}>Retry</button>
        </div>
      </div>
    );
  }

  return (
    <div style={{ minHeight: '100vh', backgroundColor: THEME.colors.background, color: THEME.colors.textPrimary, padding: '24px' }}>
      <h2 style={{ fontSize: '16px', fontWeight: 600, marginBottom: '4px' }}>Evidence Ledger</h2>
      <p style={{ fontSize: '12px', color: THEME.colors.textTertiary, marginBottom: '20px' }}>
        Permanent record of terminated hypotheses with reproducible provenance.
        {data ? ` ${data.total_count} entr${data.total_count === 1 ? 'y' : 'ies'}.` : ''}
      </p>

      {/* Filters */}
      <div style={{ display: 'flex', gap: '12px', marginBottom: '16px' }}>
        <div style={{ position: 'relative', flex: 1, maxWidth: '420px' }}>
          <Search size={14} color={THEME.colors.textTertiary} style={{ position: 'absolute', left: '10px', top: '50%', transform: 'translateY(-50%)' }} />
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search hypothesis id or provenance hash..."
            style={{
              width: '100%',
              boxSizing: 'border-box',
              padding: '8px 10px 8px 30px',
              backgroundColor: THEME.colors.surface2,
              border: THEME.borders.subtle,
              borderRadius: THEME.radius.card,
              color: THEME.colors.textPrimary,
              fontSize: '13px',
              fontFamily: THEME.fonts.mono,
            }}
          />
        </div>
        <select
          value={resultFilter}
          onChange={(e) => setResultFilter(e.target.value)}
          style={{
            padding: '8px 10px',
            backgroundColor: THEME.colors.surface2,
            border: THEME.borders.subtle,
            borderRadius: THEME.radius.card,
            color: THEME.colors.textPrimary,
            fontSize: '13px',
          }}
        >
          <option value="all">All results</option>
          <option value="passed">Passed</option>
          <option value="falsified">Falsified</option>
          <option value="intractable">Intractable</option>
          <option value="inconclusive">Inconclusive</option>
        </select>
      </div>

      {/* Table / loading / empty */}
      {data === null ? (
        <div className="surface-1" style={{ height: '240px', borderRadius: THEME.radius.card }} />
      ) : filtered.length === 0 ? (
        <div className="empty-state" style={{ marginTop: '24px' }}>
          <span className="empty-state-text">
            {entries.length === 0
              ? 'The Evidence Ledger is empty. Terminated hypotheses will appear here as cycles complete.'
              : 'No entries match your filters.'}
          </span>
        </div>
      ) : (
        <div className="dense-table-wrapper" style={{ border: THEME.borders.subtle }}>
          <table className="dense-table">
            <thead>
              <tr>
                <th>Hypothesis ID</th>
                <th>Result</th>
                <th>Metric</th>
                <th>Point Estimate (95% CI)</th>
                <th>Terminal State</th>
                <th>Provenance</th>
              </tr>
            </thead>
            <tbody>
              {filtered.map((entry) => (
                <tr
                  key={entry.provenance_hash}
                  onClick={() => {
                    logUIAction('EvidenceLedger', 'selectEntry', { hash: entry.provenance_hash });
                    setSelected(entry);
                  }}
                  style={{ cursor: 'pointer' }}
                >
                  <td style={{ fontFamily: THEME.fonts.mono, color: THEME.colors.accent }}>{entry.hypothesis_id}</td>
                  <td><StatusPill status={resultStatus(entry.result)} label={entry.result} /></td>
                  <td style={{ fontFamily: THEME.fonts.mono }}>{entry.uncertainty.metric_name}</td>
                  <td style={{ fontFamily: THEME.fonts.mono, color: THEME.colors.textSecondary }}>
                    {entry.uncertainty.point_estimate} [{entry.uncertainty.ci_lower}, {entry.uncertainty.ci_upper}]
                  </td>
                  <td style={{ color: THEME.colors.textSecondary }}>{entry.terminal_state}</td>
                  <td style={{ fontFamily: THEME.fonts.mono, color: THEME.colors.textTertiary }}>{entry.provenance_hash.substring(0, 10)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {selected && <LedgerDetailPanel entry={selected} onClose={() => setSelected(null)} />}
    </div>
  );
};

/** Slide-over panel rendering the full reproducible record for one ledger entry. */
const LedgerDetailPanel: React.FC<{ entry: LedgerEntry; onClose: () => void }> = ({ entry, onClose }) => {
  const [copied, setCopied] = useState<string | null>(null);
  const copy = (key: string, value: string) => {
    navigator.clipboard.writeText(value);
    setCopied(key);
    setTimeout(() => setCopied(null), 1200);
  };

  return (
    <div
      onClick={onClose}
      style={{ position: 'fixed', inset: 0, backgroundColor: 'rgba(0,0,0,0.5)', zIndex: 50, display: 'flex', justifyContent: 'flex-end' }}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className="surface-1"
        style={{
          width: '520px',
          maxWidth: '92vw',
          height: '100%',
          overflowY: 'auto',
          padding: '24px',
          borderLeft: THEME.borders.subtle,
          boxShadow: '-12px 0 32px rgba(0,0,0,0.4)',
        }}
      >
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', marginBottom: '20px' }}>
          <div>
            <h3 style={{ fontSize: '16px', fontFamily: THEME.fonts.mono, color: THEME.colors.accent, margin: '0 0 6px' }}>
              {entry.hypothesis_id}
            </h3>
            <StatusPill status={resultStatus(entry.result)} label={entry.result} />
          </div>
          <button onClick={onClose} aria-label="Close detail panel" style={{ background: 'none', border: 'none', color: THEME.colors.textTertiary, cursor: 'pointer' }}>
            <X size={18} />
          </button>
        </div>

        <DetailSection title="Terminal State">
          <p style={{ fontSize: '13px', color: THEME.colors.textPrimary, margin: 0 }}>{entry.terminal_state}</p>
          {entry.surprise_bits !== null && (
            <p style={{ fontSize: '12px', color: THEME.colors.textTertiary, fontFamily: THEME.fonts.mono, marginTop: '6px' }}>
              surprise: {entry.surprise_bits} bits
            </p>
          )}
        </DetailSection>

        <DetailSection title="Uncertainty">
          <KeyVal k="Metric" v={entry.uncertainty.metric_name} />
          <KeyVal k="Point estimate" v={String(entry.uncertainty.point_estimate)} />
          <KeyVal k="95% CI" v={`[${entry.uncertainty.ci_lower}, ${entry.uncertainty.ci_upper}]`} />
          <KeyVal k="CI method" v={entry.uncertainty.ci_method} />
          <KeyVal k="Seeds" v={String(entry.uncertainty.n_seeds)} />
        </DetailSection>

        <DetailSection title="Reproducible Provenance">
          <CopyableRow label="entry hash" value={entry.provenance_hash} copied={copied === 'entry'} onCopy={() => copy('entry', entry.provenance_hash)} />
          <CopyableRow label="code" value={entry.provenance.code_hash} copied={copied === 'code'} onCopy={() => copy('code', entry.provenance.code_hash)} />
          <CopyableRow label="env" value={entry.provenance.env_hash} copied={copied === 'env'} onCopy={() => copy('env', entry.provenance.env_hash)} />
          <CopyableRow label="input" value={entry.provenance.input_hash} copied={copied === 'input'} onCopy={() => copy('input', entry.provenance.input_hash)} />
          {entry.provenance.simulator_id && <KeyVal k="Simulator" v={`${entry.provenance.simulator_id}${entry.provenance.simulator_version ? ' @ ' + entry.provenance.simulator_version : ''}`} />}
          {entry.provenance.seed !== null && <KeyVal k="Seed" v={String(entry.provenance.seed)} />}
          {entry.provenance.container_sha && <CopyableRow label="container" value={entry.provenance.container_sha} copied={copied === 'container'} onCopy={() => copy('container', entry.provenance.container_sha!)} />}
        </DetailSection>

        {entry.relitigate_if.length > 0 && (
          <DetailSection title="Relitigation Triggers">
            {entry.relitigate_if.map((t, i) => (
              <div key={i} style={{ display: 'flex', alignItems: 'flex-start', gap: '8px', marginBottom: '8px' }}>
                <StatusPill status={t.currently_satisfied ? 'passed' : 'pending'} label={t.currently_satisfied ? 'met' : 'unmet'} />
                <span style={{ fontSize: '12px', color: THEME.colors.textSecondary }}>{t.condition}</span>
              </div>
            ))}
          </DetailSection>
        )}

        {(entry.council_verdict_hashes.length > 0 || entry.run_report_hash) && (
          <DetailSection title="Linked Artifacts">
            {entry.council_verdict_hashes.map((h) => (
              <KeyVal key={h} k="Council verdict" v={h.substring(0, 16)} />
            ))}
            {entry.run_report_hash && <KeyVal k="Run report" v={entry.run_report_hash.substring(0, 16)} />}
          </DetailSection>
        )}
      </div>
    </div>
  );
};

const DetailSection: React.FC<{ title: string; children: React.ReactNode }> = ({ title, children }) => (
  <div style={{ marginBottom: '24px', borderTop: `1px solid ${THEME.colors.surface3}`, paddingTop: '16px' }}>
    <h4 style={{ fontSize: '11px', fontWeight: 600, textTransform: 'uppercase', letterSpacing: '0.05em', color: THEME.colors.textTertiary, margin: '0 0 12px' }}>{title}</h4>
    {children}
  </div>
);

const KeyVal: React.FC<{ k: string; v: string }> = ({ k, v }) => (
  <div style={{ display: 'flex', justifyContent: 'space-between', gap: '12px', marginBottom: '6px', fontSize: '12px' }}>
    <span style={{ color: THEME.colors.textTertiary }}>{k}</span>
    <span style={{ fontFamily: THEME.fonts.mono, color: THEME.colors.textPrimary, textAlign: 'right', wordBreak: 'break-all' }}>{v}</span>
  </div>
);

const CopyableRow: React.FC<{ label: string; value: string; copied: boolean; onCopy: () => void }> = ({ label, value, copied, onCopy }) => (
  <div style={{ display: 'flex', justifyContent: 'space-between', gap: '12px', marginBottom: '6px', fontSize: '12px', alignItems: 'center' }}>
    <span style={{ color: THEME.colors.textTertiary }}>{label}</span>
    <div style={{ display: 'flex', alignItems: 'center', gap: '6px', minWidth: 0 }}>
      <span style={{ fontFamily: THEME.fonts.mono, color: THEME.colors.textSecondary, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', maxWidth: '260px' }}>{value}</span>
      <button onClick={onCopy} aria-label={`Copy ${label}`} style={{ background: 'none', border: 'none', color: THEME.colors.textTertiary, cursor: 'pointer', padding: 0, flexShrink: 0 }}>
        {copied ? <Check size={12} color={THEME.colors.status.passed} /> : <Copy size={12} />}
      </button>
    </div>
  </div>
);
