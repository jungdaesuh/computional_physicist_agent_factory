/**
 * @file StatusPill.tsx
 * @description Reusable presentational component for rendering execution status tags
 * in the AI Co-Computational Physicist Factory. Displays compact, rectangular elements
 * with 2px rounded corners and specific color schemes per status, avoiding generic pill styling.
 *
 * Use Cases:
 * - Rendered in data tables to summarize execution outcomes (G2 worthiness, G4 validation, etc.).
 * - Used in sidebars or detail pages to track human triage decisions (G6 queue).
 */

import React from 'react';
import { THEME, logUIAction } from './theme';

// Normalize types to avoid duplicate mapping code in other modules
export type StatusType =
  | 'passed'
  | 'pass'
  | 'failed'
  | 'fail'
  | 'pending'
  | 'running'
  | 'in-progress'
  | 'dissent'
  | 'qualified'
  | 'parked';

export interface StatusPillProps {
  /** The execution state to render */
  status: StatusType;
  /** Optional custom text label override; defaults to capitalization of status name */
  label?: string;
  /** Standard CSS classes for custom container adjustments */
  className?: string;
  /** Triggered when the user clicks the pill, supporting interactive lists */
  onClick?: (event: React.MouseEvent<HTMLSpanElement>) => void;
  /** Inline style overrides */
  style?: React.CSSProperties;
}

/**
 * The terminal-decision vocabulary a council/gate verdict can carry on the wire.
 * Mirrors `RecentVerdictInfo.outcome` (operator responses.py): live cycles emit the
 * chairman decision (`approve` | `reject` | `qualified` | `no_consensus`) while gate
 * status projections emit `passed` | `failed`.
 */
export type VerdictOutcome =
  | 'approve'
  | 'reject'
  | 'qualified'
  | 'no_consensus'
  | 'passed'
  | 'failed';

/**
 * Canonical map from a backend verdict outcome to a StatusPill visual token (SSOT).
 * `approve`/`reject`/`no_consensus` are not status tokens themselves, so they are
 * folded onto the matching visual category. Unknown strings return `null` so callers
 * can fall back to a neutral chip rather than indexing THEME with an unvalidated key.
 * @param outcome Raw outcome string from the operator API
 * @returns The mapped StatusType, or null when the outcome is unrecognized
 */
export function mapOutcomeToStatus(outcome: string): StatusType | null {
  switch (outcome) {
    case 'approve':
    case 'passed':
    case 'pass':
      return 'passed';
    case 'reject':
    case 'failed':
    case 'fail':
      return 'failed';
    case 'qualified':
      return 'qualified';
    case 'no_consensus':
      return 'dissent';
    default:
      return null;
  }
}

/**
 * Normalizes input status aliases to unified system status categories.
 * @param status Raw status input string
 * @returns Normalized system status
 */
function normalizeStatus(status: StatusType): 'passed' | 'failed' | 'pending' | 'running' | 'dissent' | 'qualified' | 'parked' {
  switch (status) {
    case 'pass':
      return 'passed';
    case 'fail':
      return 'failed';
    case 'in-progress':
      return 'running';
    default:
      return status;
  }
}

/**
 * StatusPill displays execution states using curated operations-console styling.
 * Features a rectangular 2px corner radius, strict type-safety, and inline styling fallback.
 */
export const StatusPill: React.FC<StatusPillProps> = ({
  status,
  label,
  className = '',
  onClick,
  style,
}) => {
  const normStatus = normalizeStatus(status);

  // Retrieve design tokens based on status
  const color = THEME.colors.status[normStatus];
  const backgroundColor = THEME.colors.alpha[normStatus];
  const border = normStatus === 'qualified'
    ? `1px solid ${THEME.colors.status.qualified}`
    : `1px solid ${color}4D`; // 30% opacity border for others

  // Prepare standard display text
  const displayText = label || (normStatus === 'running' ? 'running' : normStatus);

  // Render wrapper with inline style fallback for environments without CSS modules
  const pillStyle: React.CSSProperties = {
    display: 'inline-flex',
    alignItems: 'center',
    justifyContent: 'center',
    fontFamily: THEME.fonts.mono,
    fontSize: '11px',
    fontWeight: 600,
    textTransform: 'uppercase',
    letterSpacing: '0.05em',
    padding: '3px 7px',
    borderRadius: THEME.radius.pill,
    color: color,
    backgroundColor: backgroundColor,
    border: border,
    cursor: onClick ? 'pointer' : 'default',
    userSelect: 'none',
    transition: 'all 0.15s ease-in-out',
    ...style,
  };

  const handlePillClick = (e: React.MouseEvent<HTMLSpanElement>) => {
    logUIAction('StatusPill', 'onClick', { status, normStatus, label: displayText });
    if (onClick) {
      onClick(e);
    }
  };

  return (
    <span
      className={`status-pill status-${normStatus} ${className}`}
      style={pillStyle}
      onClick={handlePillClick}
    >
      {displayText}
    </span>
  );
};

/**
 * A neutral, non-status chip for free-form labels that are NOT execution states
 * (e.g. a gate name like "G3 — Surrogate"). Shares the StatusPill geometry but uses
 * tertiary text + a subtle border so it reads as informational rather than a verdict.
 */
export const LabelChip: React.FC<{ label: string; className?: string }> = ({ label, className = '' }) => (
  <span
    className={`label-chip ${className}`}
    style={{
      display: 'inline-flex',
      alignItems: 'center',
      fontFamily: THEME.fonts.mono,
      fontSize: '11px',
      fontWeight: 600,
      textTransform: 'uppercase',
      letterSpacing: '0.05em',
      padding: '3px 7px',
      borderRadius: THEME.radius.pill,
      color: THEME.colors.textTertiary,
      border: THEME.borders.subtle,
      userSelect: 'none',
      whiteSpace: 'nowrap',
    }}
  >
    {label}
  </span>
);

/**
 * Renders a backend verdict outcome as a correctly-colored StatusPill when the token
 * is recognized, falling back to a neutral LabelChip for anything unmapped. This keeps
 * the raw outcome text visible while guaranteeing a defined visual token (SSOT for the
 * "outcome string → pill" rendering used across the dashboards).
 */
export const OutcomePill: React.FC<{ outcome: string }> = ({ outcome }) => {
  const mapped = mapOutcomeToStatus(outcome);
  if (mapped === null) return <LabelChip label={outcome} />;
  const label = outcome === 'no_consensus' ? 'no consensus' : outcome;
  return <StatusPill status={mapped} label={label} />;
};
