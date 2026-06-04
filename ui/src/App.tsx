/**
 * @file App.tsx
 * @description The main shell component for the AI Co-Computational Physicist Factory UI.
 * Implements a premium sidebar layout, dark-mode visual structure, and routing for all
 * dashboard views. Supports a collapsed sidebar state and copyable provenance hashes.
 *
 * Use Cases:
 * 1. Global navigation between operations dashboards (Mission Control, Catalog Browser, Evidence Ledger, Settings).
 * 2. Parameter parsing for dynamic reports and deliberation sessions via React Router wrapper routes.
 * 3. Consistent layout shell adhering to operator console design tokens (near-black, electric cyan, 4px corners).
 * 4. Verification of system state through visible and copyable environment/source cryptographic hashes.
 */

import React, { useEffect, useState } from 'react';
import { Routes, Route, Link, useLocation, useParams } from 'react-router-dom';
import { 
  LayoutDashboard, 
  Settings as SettingsIcon, 
  Cpu,
  Database,
  BookOpen,
  ShieldCheck,
  Network,
  ChevronLeft,
  ChevronRight,
  Copy,
  Check
} from 'lucide-react';

import { THEME, logUIAction } from './components/theme';
import { apiGet } from './api/client';
import { MissionControl } from './views/MissionControl';
import { DeliberationView } from './views/DeliberationView';
import { RunReportReader } from './views/RunReportReader';
import { Settings } from './views/Settings';
import { CatalogBrowser } from './views/CatalogBrowser';
import { EvidenceLedger } from './views/EvidenceLedger';
import { CycleDetail } from './views/CycleDetail';
import { ApprovalQueue } from './views/ApprovalQueue';
import { LiteratureDiscovery } from './views/LiteratureDiscovery';

/**
 * Route wrapper for DeliberationView to extract sessionId parameter.
 * @returns React.JSX.Element
 */
const DeliberationRouteWrapper: React.FC = () => {
  const { sessionId } = useParams<{ sessionId: string }>();
  return <DeliberationView sessionId={sessionId || 'mock-session-123'} />;
};

/**
 * Route wrapper for RunReportReader to extract reportId parameter.
 * @returns React.JSX.Element
 */
const ReportRouteWrapper: React.FC = () => {
  const { reportId } = useParams<{ reportId: string }>();
  return <RunReportReader reportId={reportId || '0000000000000000000000000000000000000000000000000000000000000000'} />;
};

/**
 * Route wrapper for CycleDetail to extract the cycleId parameter.
 * @returns React.JSX.Element
 */
const CycleRouteWrapper: React.FC = () => {
  const { cycleId } = useParams<{ cycleId: string }>();
  return <CycleDetail cycleId={cycleId || ''} />;
};

/**
 * Route wrapper for LiteratureDiscovery to extract runId parameter.
 * @returns React.JSX.Element
 */
const LiteratureRouteWrapper: React.FC = () => {
  const { runId } = useParams<{ runId: string }>();
  return <LiteratureDiscovery runId={runId || 'latest'} />;
};

/** Real build/runtime identity from GET /api/provenance. */
interface ProvenanceData {
  git_commit: string;
  git_commit_full: string;
  git_branch: string;
  factory_running: boolean;
}

/**
 * The Root App Component with Sidebar Layout.
 * @returns React.JSX.Element
 */
export default function App(): React.JSX.Element {
  const location = useLocation();
  const [isCollapsed, setIsCollapsed] = useState<boolean>(false);
  const [copiedField, setCopiedField] = useState<string | null>(null);
  const [provenance, setProvenance] = useState<ProvenanceData | null>(null);

  // Fetch real build/runtime identity for the footer; poll for the live flag.
  useEffect(() => {
    let active = true;
    async function fetchProvenance() {
      try {
        const json = await apiGet<ProvenanceData>('/api/provenance');
        if (active) setProvenance(json);
      } catch {
        /* footer omits provenance if the server is unreachable */
      }
    }
    fetchProvenance();
    const interval = setInterval(fetchProvenance, 10000);
    return () => {
      active = false;
      clearInterval(interval);
    };
  }, []);

  useEffect(() => {
    logUIAction('App', 'mount', { path: location.pathname });
  }, [location]);

  /**
   * Toggles the sidebar expanded/collapsed state and logs the action.
   */
  const handleToggleSidebar = () => {
    logUIAction('App', 'toggle_sidebar', { previousState: isCollapsed, nextState: !isCollapsed });
    setIsCollapsed(!isCollapsed);
  };

  /**
   * Copies the given provenance hash to the clipboard and shows a temporary success state.
   * @param key The key identifier for the copied field
   * @param text The text to copy to clipboard
   */
  const copyProvenanceHash = (key: string, text: string) => {
    logUIAction('App', 'copy_provenance_hash', { field: key, value: text });
    navigator.clipboard.writeText(text);
    setCopiedField(key);
    setTimeout(() => setCopiedField(null), 1500);
  };

  // Main navigation items
  const navItems = [
    { path: '/', label: 'Mission Control', icon: LayoutDashboard },
    { path: '/catalog', label: 'Catalog Browser', icon: Database },
    { path: '/ledger', label: 'Evidence Ledger', icon: BookOpen },
    { path: '/approvals', label: 'Approval Queue', icon: ShieldCheck },
    { path: '/literature', label: 'Literature Graph', icon: Network },
    { path: '/settings', label: 'Settings', icon: SettingsIcon },
  ];

  return (
    <div style={{ display: 'flex', minHeight: '100vh', backgroundColor: THEME.colors.background, fontFamily: THEME.fonts.sans }}>
      {/* Sidebar Navigation */}
      <aside 
        style={{
          width: isCollapsed ? '64px' : '240px',
          backgroundColor: THEME.colors.surface1,
          borderRight: THEME.borders.subtle,
          display: 'flex',
          flexDirection: 'column',
          flexShrink: 0,
          transition: 'width 0.2s cubic-bezier(0.4, 0, 0.2, 1)',
          position: 'relative'
        }}
      >
        {/* Brand / Logo */}
        <div 
          style={{
            padding: isCollapsed ? '24px 0' : '24px 20px',
            borderBottom: THEME.borders.subtle,
            display: 'flex',
            alignItems: 'center',
            justifyContent: isCollapsed ? 'center' : 'space-between',
            gap: '10px'
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: '10px' }}>
            <Cpu size={20} color={THEME.colors.accent} />
            {!isCollapsed && (
              <div>
                <span style={{ fontWeight: 600, color: THEME.colors.textPrimary, fontSize: '14px', letterSpacing: '-0.02em', display: 'block' }}>
                  StellaEvolve
                </span>
                <span style={{ fontSize: '10px', color: THEME.colors.textTertiary, fontFamily: THEME.fonts.mono }}>
                  v0.1.0-alpha
                </span>
              </div>
            )}
          </div>

          {/* Expanded Toggle Button */}
          {!isCollapsed && (
            <button 
              onClick={handleToggleSidebar}
              style={{
                background: 'none',
                border: 'none',
                color: THEME.colors.textTertiary,
                cursor: 'pointer',
                padding: '4px',
                display: 'flex',
                alignItems: 'center',
                borderRadius: '2px',
                transition: 'color 0.15s ease'
              }}
              title="Collapse Sidebar"
              aria-label="Collapse sidebar"
            >
              <ChevronLeft size={16} />
            </button>
          )}
        </div>

        {/* Collapsed Toggle Button (Overlaid on border when collapsed) */}
        {isCollapsed && (
          <div style={{ display: 'flex', justifyContent: 'center', padding: '8px 0' }}>
            <button 
              onClick={handleToggleSidebar}
              style={{
                background: 'none',
                border: THEME.borders.subtle,
                color: THEME.colors.textTertiary,
                cursor: 'pointer',
                padding: '6px',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                borderRadius: THEME.radius.card,
                backgroundColor: THEME.colors.surface2
              }}
              title="Expand Sidebar"
              aria-label="Expand sidebar"
            >
              <ChevronRight size={14} />
            </button>
          </div>
        )}

        {/* Nav Links */}
        <nav style={{ flex: 1, padding: '16px 12px', display: 'flex', flexDirection: 'column', gap: '4px' }}>
          {navItems.map((item) => {
            const Icon = item.icon;
            const isActive = location.pathname === item.path;

            return (
              <Link
                key={item.path}
                to={item.path}
                onClick={() => logUIAction('App', 'navigation_click', { path: item.path })}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: isCollapsed ? 'center' : 'flex-start',
                  gap: isCollapsed ? '0' : '10px',
                  padding: '8px 12px',
                  borderRadius: THEME.radius.card,
                  color: isActive ? THEME.colors.accent : THEME.colors.textSecondary,
                  backgroundColor: isActive ? THEME.colors.alpha.accent : 'transparent',
                  textDecoration: 'none',
                  fontSize: '13px',
                  fontWeight: isActive ? 500 : 400,
                  border: isActive ? THEME.borders.active : '1px solid transparent',
                  transition: 'all 0.15s ease',
                }}
                title={isCollapsed ? item.label : undefined}
              >
                <Icon size={16} color={isActive ? THEME.colors.accent : THEME.colors.textSecondary} />
                {!isCollapsed && <span>{item.label}</span>}
              </Link>
            );
          })}
        </nav>

        {/* Copyable Provenance Hashes and Daemon Info */}
        <div 
          style={{ 
            padding: isCollapsed ? '16px 8px' : '16px 20px', 
            borderTop: THEME.borders.subtle, 
            fontSize: '11px', 
            color: THEME.colors.textTertiary, 
            fontFamily: THEME.fonts.mono,
            display: 'flex',
            flexDirection: 'column',
            gap: '8px'
          }}
        >
          {isCollapsed ? (
            <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', gap: '8px' }}>
              <button
                onClick={() => provenance && copyProvenanceHash('git', provenance.git_commit_full)}
                style={{ background: 'none', border: 'none', color: THEME.colors.textTertiary, cursor: 'pointer', padding: '2px' }}
                title="Copy commit hash"
                aria-label="Copy full git commit hash"
              >
                {copiedField === 'git' ? <Check size={12} color={THEME.colors.status.passed} /> : <Copy size={12} />}
              </button>
              <span
                title={provenance?.factory_running ? 'Factory running' : 'Factory idle'}
                style={{ width: '8px', height: '8px', borderRadius: '50%', backgroundColor: provenance?.factory_running ? THEME.colors.status.passed : THEME.colors.status.pending }}
              />
            </div>
          ) : (
            <>
              {/* Commit (real git HEAD) */}
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                <span>commit:</span>
                <div style={{ display: 'flex', alignItems: 'center', gap: '4px' }}>
                  <span style={{ color: THEME.colors.textSecondary }}>{provenance ? provenance.git_commit.substring(0, 7) : '—'}</span>
                  <button
                    onClick={() => provenance && copyProvenanceHash('git', provenance.git_commit_full)}
                    style={{
                      background: 'none',
                      border: 'none',
                      color: THEME.colors.textTertiary,
                      cursor: 'pointer',
                      padding: '2px',
                      display: 'flex',
                      alignItems: 'center'
                    }}
                    title="Copy git commit hash"
                    aria-label="Copy full git commit hash"
                  >
                    {copiedField === 'git' ? <Check size={10} color={THEME.colors.status.passed} /> : <Copy size={10} />}
                  </button>
                </div>
              </div>

              {/* Branch (real) */}
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                <span>branch:</span>
                <span style={{ color: THEME.colors.textSecondary }}>{provenance ? provenance.git_branch : '—'}</span>
              </div>

              {/* Live factory activity (real) */}
              <div style={{ borderTop: `1px solid ${THEME.colors.surface3}`, paddingTop: '8px', display: 'flex', alignItems: 'center', gap: '6px' }}>
                <span style={{ width: '8px', height: '8px', borderRadius: '50%', backgroundColor: provenance?.factory_running ? THEME.colors.status.passed : THEME.colors.status.pending }} />
                <span>factory: {provenance ? (provenance.factory_running ? 'running' : 'idle') : '—'}</span>
              </div>
            </>
          )}
        </div>
      </aside>

      {/* Main Content Area */}
      <main style={{ flex: 1, overflow: 'auto', display: 'flex', flexDirection: 'column' }}>
        <Routes>
          <Route path="/" element={<MissionControl />} />
          <Route path="/catalog" element={<CatalogBrowser />} />
          <Route path="/ledger" element={<EvidenceLedger />} />
          <Route path="/approvals" element={<ApprovalQueue />} />
          <Route path="/literature" element={<LiteratureRouteWrapper />} />
          <Route path="/literature/:runId" element={<LiteratureRouteWrapper />} />
          <Route path="/deliberation" element={<DeliberationRouteWrapper />} />
          <Route path="/deliberation/:sessionId" element={<DeliberationRouteWrapper />} />
          <Route path="/report" element={<ReportRouteWrapper />} />
          <Route path="/report/:reportId" element={<ReportRouteWrapper />} />
          <Route path="/cycle/:cycleId" element={<CycleRouteWrapper />} />
          <Route path="/settings" element={<Settings />} />
        </Routes>
      </main>
    </div>
  );
}
