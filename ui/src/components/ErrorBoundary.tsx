/**
 * @file ErrorBoundary.tsx
 * @description Top-level React error boundary for the operator console. A render
 * throw anywhere in the tree (e.g. a malformed API payload that breaks a nested
 * field read) is caught here and converted into a recoverable error screen,
 * rather than React unmounting to a blank white page.
 *
 * This is the UI's last-resort integrity boundary: the failure is made LOUD and
 * visible to the operator (and logged once to the console) instead of being
 * silently swallowed, while keeping the rest of the app reloadable.
 */

import React from 'react';
import { THEME } from './theme';

interface ErrorBoundaryProps {
  children: React.ReactNode;
}

interface ErrorBoundaryState {
  error: Error | null;
}

/**
 * Class component error boundary (the only React API able to catch render
 * errors). Derives an error state from any thrown value and renders a themed,
 * recoverable fallback.
 */
export class ErrorBoundary extends React.Component<ErrorBoundaryProps, ErrorBoundaryState> {
  constructor(props: ErrorBoundaryProps) {
    super(props);
    this.state = { error: null };
  }

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { error };
  }

  componentDidCatch(error: Error, info: React.ErrorInfo): void {
    // Record the failure once for diagnostics. This is an integrity event, so it
    // is logged even in production (unlike routine interaction logging).
    console.error('[UI] Unhandled render error:', error, info.componentStack);
  }

  private readonly handleReload = (): void => {
    window.location.reload();
  };

  render(): React.ReactNode {
    const { error } = this.state;
    if (error === null) {
      return this.props.children;
    }

    return (
      <div
        role="alert"
        style={{
          minHeight: '100vh',
          backgroundColor: THEME.colors.background,
          color: THEME.colors.textPrimary,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          padding: '40px',
          fontFamily: THEME.fonts.sans,
        }}
      >
        <div className="surface-1" style={{ padding: '28px', maxWidth: '560px', width: '100%', border: THEME.borders.subtle, borderRadius: THEME.radius.card }}>
          <h2 style={{ color: THEME.colors.status.failed, fontSize: '18px', margin: '0 0 12px' }}>
            Something went wrong
          </h2>
          <p style={{ color: THEME.colors.textSecondary, fontSize: '13px', lineHeight: 1.6, margin: '0 0 16px' }}>
            The console hit an unexpected error while rendering this view. Your
            data is unaffected — reload to recover.
          </p>
          <pre
            style={{
              backgroundColor: THEME.colors.surface2,
              border: THEME.borders.subtle,
              borderRadius: THEME.radius.card,
              padding: '12px',
              fontSize: '12px',
              fontFamily: THEME.fonts.mono,
              color: THEME.colors.textTertiary,
              whiteSpace: 'pre-wrap',
              wordBreak: 'break-word',
              margin: '0 0 20px',
            }}
          >
            {error.message}
          </pre>
          <button className="btn btn-primary" onClick={this.handleReload}>
            Reload console
          </button>
        </div>
      </div>
    );
  }
}
