/**
 * @file Settings.tsx
 * @description Read-only operational configuration snapshot (UI screen 11), backed by
 * GET /api/settings. Shows the factory's current budget caps and real spend, API rate
 * limits, and the active Council lineup with persona assignments.
 *
 * Phase A mutations are CLI-only (spec 015): budgets are changed with `factory budget set`
 * and the lineup via config/council/lineup.yaml. This view therefore presents real
 * configuration as a read-only snapshot rather than an editable form.
 */

import React, { useState, useEffect } from 'react';
import { THEME, logUIAction } from '../components/theme';
import { apiGet, toErrorMessage } from '../api/client';
import {
  hasOperatorToken,
  setOperatorToken,
  clearOperatorToken,
  subscribeOperatorToken,
} from '../api/operatorToken';
import { StatusPill } from '../components/StatusPill';

export interface ModelConfig {
  model_id: string;
  persona: 'visionary' | 'pessimist' | 'pragmatist';
  enabled: boolean;
}

export interface SettingsData {
  stale: boolean;
  served_at: string;
  budgets: {
    aggregate_cap_usd: number;
    aggregate_burn_usd: number;
    daily_cap_usd: number;
    daily_burn_usd: number;
    per_hypothesis_cap_usd: number;
  };
  rate_limits: {
    // Real, enforced limits projected from the backend: the process-wide OpenRouter
    // request rate (limiter SSOT) and the remaining daily token headroom from the
    // BudgetTracker day tier. The system enforces no per-minute token cap.
    requests_per_minute: number;
    daily_token_headroom: number;
  };
  active_lineup: ModelConfig[];
}

const SettingsSkeleton: React.FC = () => (
  <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '24px' }}>
    <div className="surface-1" style={{ height: '220px' }} />
    <div className="surface-1" style={{ height: '220px' }} />
  </div>
);

/** A labelled budget meter showing real spend against a real cap. */
const BudgetMeter: React.FC<{ label: string; burn: number; cap: number }> = ({ label, burn, cap }) => {
  const pct = cap > 0 ? Math.min(100, (burn / cap) * 100) : 0;
  const nearCap = pct >= 80;
  return (
    <div style={{ marginBottom: '16px' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: '11px', color: THEME.colors.textSecondary, marginBottom: '4px' }}>
        <span>{label}</span>
        <span style={{ fontFamily: THEME.fonts.mono }}>${burn.toFixed(4)} / ${cap.toFixed(2)}</span>
      </div>
      <div style={{ width: '100%', height: '6px', backgroundColor: THEME.colors.surface3, borderRadius: '3px', overflow: 'hidden' }}>
        <div style={{ height: '100%', width: `${pct}%`, backgroundColor: nearCap ? THEME.colors.status.failed : THEME.colors.accent, transition: 'width 0.3s ease' }} />
      </div>
    </div>
  );
};

/**
 * Operator credential panel. Lets the operator supply the bearer token the UI
 * presents on mutation requests (pause/resume, launch, G6 approve/reject). The
 * token is held only in `sessionStorage` for the tab session — never hardcoded,
 * never built into the bundle, never persisted to disk. A password input keeps
 * it off-screen; "Save" stores it, "Clear" removes it.
 */
const OperatorTokenPanel: React.FC = () => {
  const [draft, setDraft] = useState<string>('');
  const [present, setPresent] = useState<boolean>(hasOperatorToken());
  const [saveFailed, setSaveFailed] = useState<boolean>(false);

  // Reflect the token's presence even if another part of the app changes it.
  useEffect(() => subscribeOperatorToken(() => setPresent(hasOperatorToken())), []);

  const onSave = () => {
    logUIAction('Settings', 'saveOperatorToken', { present: draft.trim().length > 0 });
    const ok = setOperatorToken(draft);
    setSaveFailed(!ok);
    if (ok) setDraft('');
  };

  const onClear = () => {
    logUIAction('Settings', 'clearOperatorToken', {});
    clearOperatorToken();
    setDraft('');
    setSaveFailed(false);
  };

  return (
    <div className="surface-1" style={{ padding: '20px', border: THEME.borders.subtle, marginBottom: '24px' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '8px' }}>
        <h3 style={{ fontSize: '13px', textTransform: 'uppercase', color: THEME.colors.textSecondary, letterSpacing: '0.05em', margin: 0 }}>
          Operator Credentials
        </h3>
        <StatusPill status={present ? 'passed' : 'pending'} label={present ? 'token set' : 'no token'} />
      </div>
      <p style={{ fontSize: '12px', color: THEME.colors.textSecondary, margin: '0 0 14px', lineHeight: 1.5 }}>
        Mutations (pause/resume, launch, G6 approve/reject) require the operator bearer
        token (<code style={{ fontFamily: THEME.fonts.mono, color: THEME.colors.accent }}>FACTORY_OPERATOR_TOKEN</code>).
        It is held only for this browser session and is never stored on disk.
      </p>
      <div style={{ display: 'flex', gap: '10px', alignItems: 'center', flexWrap: 'wrap' }}>
        <input
          type="password"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => { if (e.key === 'Enter') onSave(); }}
          placeholder={present ? 'Replace stored token…' : 'Paste operator token…'}
          aria-label="Operator bearer token"
          autoComplete="off"
          style={{
            flex: 1,
            minWidth: '260px',
            boxSizing: 'border-box',
            padding: '8px 10px',
            backgroundColor: THEME.colors.surface2,
            border: THEME.borders.subtle,
            borderRadius: THEME.radius.card,
            color: THEME.colors.textPrimary,
            fontSize: '13px',
            fontFamily: THEME.fonts.mono,
          }}
        />
        <button className="btn btn-primary" disabled={draft.trim().length === 0} onClick={onSave}>
          Save token
        </button>
        <button className="btn btn-secondary" disabled={!present} onClick={onClear}>
          Clear
        </button>
      </div>
      {saveFailed && (
        <p role="alert" style={{ fontSize: '12px', color: THEME.colors.status.failed, fontFamily: THEME.fonts.mono, margin: '12px 0 0' }}>
          Could not store the token — this browser session has storage disabled.
        </p>
      )}
    </div>
  );
};

/**
 * Settings view component — read-only snapshot of current factory configuration.
 */
export const Settings: React.FC = () => {
  const [data, setData] = useState<SettingsData | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    logUIAction('Settings', 'useEffect[mount]', {});

    async function fetchSettings() {
      try {
        const json = await apiGet<SettingsData>('/api/settings');
        if (active) setData(json);
      } catch (err) {
        logUIAction('Settings', 'fetchError', { error: toErrorMessage(err) });
        if (active) setError(toErrorMessage(err));
      }
    }

    fetchSettings();
    return () => {
      active = false;
    };
  }, []);

  // Page header + operator-token panel render in every state: the operator must
  // be able to set credentials even when the read-only settings GET fails.
  const header = (
    <div style={{ marginBottom: '24px' }}>
      <h2 style={{ fontSize: '20px', fontWeight: 600, margin: '0 0 4px' }}>System Configuration</h2>
      <p style={{ fontSize: '12px', color: THEME.colors.textSecondary, margin: 0 }}>
        Read-only snapshot. Mutate via the <code style={{ fontFamily: THEME.fonts.mono, color: THEME.colors.accent }}>factory</code> CLI
        (e.g. <code style={{ fontFamily: THEME.fonts.mono, color: THEME.colors.accent }}>factory budget set</code>).
      </p>
    </div>
  );

  if (error) {
    return (
      <div style={{ backgroundColor: THEME.colors.background, minHeight: '100vh', padding: '24px', color: THEME.colors.textPrimary }}>
        {header}
        <OperatorTokenPanel />
        <div className="surface-1" style={{ padding: '24px', maxWidth: '500px' }}>
          <h3 style={{ color: THEME.colors.status.failed, marginBottom: '12px' }}>Settings Fetch Failure</h3>
          <p style={{ color: THEME.colors.textSecondary, marginBottom: '20px', fontFamily: THEME.fonts.mono }}>{error}</p>
          <button className="btn btn-secondary" onClick={() => window.location.reload()}>Retry</button>
        </div>
      </div>
    );
  }

  if (!data) {
    return (
      <div style={{ backgroundColor: THEME.colors.background, minHeight: '100vh', padding: '24px', color: THEME.colors.textPrimary }}>
        {header}
        <OperatorTokenPanel />
        <SettingsSkeleton />
      </div>
    );
  }

  const activeModelsCount = data.active_lineup.filter((m) => m.enabled).length;
  const isConsensusWeak = activeModelsCount < 3;

  return (
    <div style={{ backgroundColor: THEME.colors.background, minHeight: '100vh', padding: '24px', color: THEME.colors.textPrimary }}>
      {header}

      <OperatorTokenPanel />

      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '24px', marginBottom: '24px', alignItems: 'stretch' }}>
        {/* Budgets — real caps and real spend */}
        <div className="surface-1" style={{ padding: '20px', border: THEME.borders.subtle }}>
          <h3 style={{ fontSize: '13px', textTransform: 'uppercase', color: THEME.colors.textSecondary, marginBottom: '16px', letterSpacing: '0.05em' }}>
            Resource Budgets
          </h3>
          <BudgetMeter label="Daily spend" burn={data.budgets.daily_burn_usd} cap={data.budgets.daily_cap_usd} />
          <BudgetMeter label="Aggregate spend" burn={data.budgets.aggregate_burn_usd} cap={data.budgets.aggregate_cap_usd} />
          <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: '12px', borderTop: `1px solid ${THEME.colors.surface3}`, paddingTop: '12px', marginTop: '4px' }}>
            <span style={{ color: THEME.colors.textTertiary }}>Per-hypothesis cap</span>
            <span style={{ fontFamily: THEME.fonts.mono }}>${data.budgets.per_hypothesis_cap_usd.toFixed(2)}</span>
          </div>
        </div>

        {/* Rate limits — real */}
        <div className="surface-1" style={{ padding: '20px', border: THEME.borders.subtle }}>
          <h3 style={{ fontSize: '13px', textTransform: 'uppercase', color: THEME.colors.textSecondary, marginBottom: '16px', letterSpacing: '0.05em' }}>
            API Rate Limits
          </h3>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
            <div>
              <span style={{ fontSize: '11px', color: THEME.colors.textTertiary, display: 'block', textTransform: 'uppercase' }}>Requests per minute</span>
              <span style={{ fontFamily: THEME.fonts.mono, fontSize: '18px', fontWeight: 600 }}>
                {data.rate_limits.requests_per_minute.toLocaleString()} RPM
              </span>
            </div>
            <div>
              <span style={{ fontSize: '11px', color: THEME.colors.textTertiary, display: 'block', textTransform: 'uppercase' }}>Daily token headroom</span>
              <span style={{ fontFamily: THEME.fonts.mono, fontSize: '18px', fontWeight: 600 }}>
                {Math.round(data.rate_limits.daily_token_headroom).toLocaleString()} tokens
              </span>
            </div>
          </div>
        </div>
      </div>

      {/* Council lineup — real */}
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '12px' }}>
        <h3 style={{ fontSize: '13px', textTransform: 'uppercase', color: THEME.colors.textSecondary, letterSpacing: '0.05em', margin: 0 }}>
          Council Lineup
        </h3>
        <span style={{ fontSize: '11px', color: THEME.colors.textSecondary, fontFamily: THEME.fonts.mono }}>
          Active models: {activeModelsCount}
        </span>
      </div>

      {isConsensusWeak && (
        <div style={{ padding: '12px 16px', backgroundColor: THEME.colors.alpha.pending, border: `1px solid ${THEME.colors.status.pending}4D`, borderRadius: THEME.radius.card, color: THEME.colors.status.pending, fontSize: '12px', marginBottom: '16px', lineHeight: 1.4 }}>
          <strong>⚠ Weak consensus:</strong> fewer than 3 active models weakens multi-persona cross-critique and raises sycophancy risk.
        </div>
      )}

      <div className="dense-table-wrapper" style={{ border: THEME.borders.subtle }}>
        <table className="dense-table">
          <thead>
            <tr>
              <th style={{ width: '420px' }}>Model ID</th>
              <th>Persona</th>
              <th style={{ width: '120px', textAlign: 'center' }}>Status</th>
            </tr>
          </thead>
          <tbody>
            {data.active_lineup.length === 0 ? (
              <tr><td colSpan={3} style={{ color: THEME.colors.textTertiary, textAlign: 'center', padding: '20px' }}>No lineup configured.</td></tr>
            ) : (
              data.active_lineup.map((model) => (
                <tr key={model.model_id}>
                  <td style={{ fontFamily: THEME.fonts.mono, fontWeight: 600 }}>{model.model_id}</td>
                  <td style={{ textTransform: 'capitalize' }}>{model.persona}</td>
                  <td style={{ textAlign: 'center' }}>
                    <StatusPill status={model.enabled ? 'passed' : 'pending'} label={model.enabled ? 'enabled' : 'disabled'} />
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
};
