/**
 * @file CatalogBrowser.tsx
 * @description Master-detail browser for the curated catalog of physics simulators,
 * backed by the live operator API (GET /api/catalog, GET /api/catalog/{id}).
 *
 * Use Cases:
 * 1. Listing the simulators currently onboarded into the catalog registry.
 * 2. Inspecting a simulator's real manifest projection: version, SPDX license,
 *    maintenance status, computed-observable capabilities, container image SHA,
 *    and its resolved dependency graph.
 *
 * All data is real. When the catalog registry is empty (no simulators onboarded
 * via `factory catalog onboard`), the view renders an explicit empty state rather
 * than placeholder content.
 */

import React, { useState, useEffect } from 'react';
import { THEME, logUIAction } from '../components/theme';
import { apiGet, toErrorMessage } from '../api/client';
import { StatusPill } from '../components/StatusPill';
import { Search, ExternalLink } from 'lucide-react';

/** Projection returned by GET /api/catalog/{simulator_id} (responses.CatalogDetailResponse). */
interface CatalogDetail {
  stale: boolean;
  served_at: string;
  simulator_id: string;
  version: string;
  license: string;
  maintenance_status: string;
  capabilities: string[];
  container_sha: string;
  dependencies: Record<string, string>;
}

/** Projection returned by GET /api/catalog (responses.CatalogListResponse). */
interface CatalogList {
  stale: boolean;
  served_at: string;
  simulators: string[];
}

/** Map a free-form maintenance status string onto a StatusPill category. */
function maintenanceStatusType(status: string): 'passed' | 'pending' | 'failed' {
  const s = status.toLowerCase();
  if (s === 'active') return 'passed';
  if (s === 'deprecated' || s === 'quarantined') return 'failed';
  return 'pending';
}

/**
 * CatalogBrowser view component.
 * Renders the onboarded simulator list (master) and the selected simulator's
 * manifest projection (detail), both sourced from the live operator API.
 */
export const CatalogBrowser: React.FC = () => {
  const [simulatorIds, setSimulatorIds] = useState<string[] | null>(null);
  const [listError, setListError] = useState<string | null>(null);
  const [query, setQuery] = useState<string>('');
  const [selectedId, setSelectedId] = useState<string | null>(null);

  const [detail, setDetail] = useState<CatalogDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState<boolean>(false);
  const [detailError, setDetailError] = useState<string | null>(null);

  // Fetch the catalog list on mount.
  useEffect(() => {
    let active = true;
    logUIAction('CatalogBrowser', 'useEffect[mount]', {});

    async function fetchCatalog() {
      try {
        const json = await apiGet<CatalogList>('/api/catalog');
        if (!active) return;
        setSimulatorIds(json.simulators);
        if (json.simulators.length > 0) {
          setSelectedId((prev) => prev ?? json.simulators[0]);
        }
      } catch (err) {
        logUIAction('CatalogBrowser', 'fetchListError', { error: toErrorMessage(err) });
        if (active) setListError(toErrorMessage(err));
      }
    }

    fetchCatalog();
    return () => {
      active = false;
    };
  }, []);

  // Fetch detail whenever the selected simulator changes.
  useEffect(() => {
    if (!selectedId) {
      setDetail(null);
      return;
    }
    let active = true;
    setDetailLoading(true);
    setDetailError(null);
    logUIAction('CatalogBrowser', 'fetchDetail', { simulator_id: selectedId });

    async function fetchDetail(id: string) {
      try {
        const json = await apiGet<CatalogDetail>(`/api/catalog/${encodeURIComponent(id)}`);
        if (!active) return;
        setDetail(json);
      } catch (err) {
        logUIAction('CatalogBrowser', 'fetchDetailError', { error: toErrorMessage(err) });
        if (active) setDetailError(toErrorMessage(err));
      } finally {
        if (active) setDetailLoading(false);
      }
    }

    fetchDetail(selectedId);
    return () => {
      active = false;
    };
  }, [selectedId]);

  const filteredIds = (simulatorIds ?? []).filter((id) =>
    id.toLowerCase().includes(query.toLowerCase())
  );

  // ---- Top-level loading / error / empty states for the whole view ----
  if (listError) {
    return (
      <div style={pageCenterStyle}>
        <div className="surface-1" style={{ padding: '24px', maxWidth: '500px', width: '100%' }}>
          <h3 style={{ color: THEME.colors.status.failed, marginBottom: '12px' }}>
            Catalog Fetch Failure
          </h3>
          <p style={{ color: THEME.colors.textSecondary, marginBottom: '20px', fontFamily: THEME.fonts.mono }}>
            {listError}
          </p>
          <button className="btn btn-secondary" onClick={() => window.location.reload()}>
            Retry
          </button>
        </div>
      </div>
    );
  }

  return (
    <div style={{ display: 'flex', height: '100vh', backgroundColor: THEME.colors.background, color: THEME.colors.textPrimary }}>
      {/* Master pane: searchable simulator list */}
      <div
        style={{
          width: '320px',
          flexShrink: 0,
          borderRight: THEME.borders.subtle,
          display: 'flex',
          flexDirection: 'column',
        }}
      >
        <div style={{ padding: '20px 16px 12px' }}>
          <h2 style={{ fontSize: '16px', fontWeight: 600, marginBottom: '4px' }}>Simulator Catalog</h2>
          <p style={{ fontSize: '12px', color: THEME.colors.textTertiary, marginBottom: '14px' }}>
            Onboarded simulation platforms and container provenance.
          </p>
          <div style={{ position: 'relative' }}>
            <Search size={14} color={THEME.colors.textTertiary} style={{ position: 'absolute', left: '10px', top: '50%', transform: 'translateY(-50%)' }} />
            <input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search simulator id..."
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
        </div>

        <div style={{ flex: 1, overflowY: 'auto', padding: '0 12px 16px' }}>
          {simulatorIds === null ? (
            // Loading skeleton for the list.
            <div style={{ display: 'flex', flexDirection: 'column', gap: '8px', padding: '4px' }}>
              {[1, 2, 3, 4].map((i) => (
                <div key={i} style={{ height: '44px', backgroundColor: THEME.colors.surface2, borderRadius: THEME.radius.card }} />
              ))}
            </div>
          ) : filteredIds.length === 0 ? (
            <div className="empty-state" style={{ marginTop: '8px' }}>
              <span className="empty-state-text">
                {simulatorIds.length === 0
                  ? 'No simulators onboarded yet.'
                  : 'No simulators match your search.'}
              </span>
              {simulatorIds.length === 0 && (
                <span style={{ fontSize: '11px', color: THEME.colors.textTertiary, fontFamily: THEME.fonts.mono, marginTop: '8px', display: 'block' }}>
                  factory catalog onboard &lt;manifest.yaml&gt;
                </span>
              )}
            </div>
          ) : (
            filteredIds.map((id) => {
              const isActive = id === selectedId;
              return (
                <button
                  key={id}
                  onClick={() => {
                    logUIAction('CatalogBrowser', 'selectSimulator', { id });
                    setSelectedId(id);
                  }}
                  className="surface-1 hover-elevate"
                  style={{
                    display: 'block',
                    width: '100%',
                    textAlign: 'left',
                    padding: '12px',
                    marginBottom: '8px',
                    border: isActive ? THEME.borders.active : THEME.borders.subtle,
                    borderRadius: THEME.radius.card,
                    backgroundColor: isActive ? THEME.colors.alpha.accent : THEME.colors.surface1,
                    color: isActive ? THEME.colors.accent : THEME.colors.textPrimary,
                    cursor: 'pointer',
                    fontFamily: THEME.fonts.mono,
                    fontSize: '13px',
                  }}
                >
                  {id}
                </button>
              );
            })
          )}
        </div>
      </div>

      {/* Detail pane */}
      <div style={{ flex: 1, overflowY: 'auto', padding: '28px 32px' }}>
        {!selectedId ? (
          <div className="empty-state" style={{ marginTop: '80px' }}>
            <span className="empty-state-text">Select a simulator to inspect its manifest.</span>
          </div>
        ) : detailError ? (
          <div className="surface-1" style={{ padding: '24px', maxWidth: '480px' }}>
            <h3 style={{ color: THEME.colors.status.failed, marginBottom: '8px' }}>Detail Fetch Failure</h3>
            <p style={{ color: THEME.colors.textSecondary, fontFamily: THEME.fonts.mono }}>{detailError}</p>
          </div>
        ) : detailLoading || !detail ? (
          <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
            <div style={{ width: '240px', height: '24px', backgroundColor: THEME.colors.surface2, borderRadius: THEME.radius.card }} />
            <div style={{ width: '100%', height: '120px', backgroundColor: THEME.colors.surface2, borderRadius: THEME.radius.card }} />
            <div style={{ width: '100%', height: '160px', backgroundColor: THEME.colors.surface2, borderRadius: THEME.radius.card }} />
          </div>
        ) : (
          <CatalogDetailPane detail={detail} />
        )}
      </div>
    </div>
  );
};

/** Renders the real manifest projection for a single simulator. */
const CatalogDetailPane: React.FC<{ detail: CatalogDetail }> = ({ detail }) => {
  const dependencyEntries = Object.entries(detail.dependencies);
  return (
    <div>
      {/* Header */}
      <div style={{ display: 'flex', alignItems: 'baseline', gap: '12px', marginBottom: '6px' }}>
        <h1 style={{ fontSize: '24px', fontWeight: 700, margin: 0 }}>{detail.simulator_id}</h1>
        <span style={{ fontFamily: THEME.fonts.mono, fontSize: '13px', color: THEME.colors.textSecondary }}>
          {detail.version}
        </span>
      </div>
      <div style={{ display: 'flex', alignItems: 'center', gap: '10px', marginBottom: '28px' }}>
        <span style={{ fontFamily: THEME.fonts.mono, fontSize: '12px', color: THEME.colors.textTertiary }}>
          SPDX: {detail.license}
        </span>
        <StatusPill status={maintenanceStatusType(detail.maintenance_status)} label={detail.maintenance_status} />
      </div>

      {/* Capabilities */}
      <Section title="Computed Observables">
        {detail.capabilities.length === 0 ? (
          <span style={{ color: THEME.colors.textTertiary, fontSize: '13px' }}>None declared.</span>
        ) : (
          <ul style={{ margin: 0, paddingLeft: '18px', display: 'flex', flexDirection: 'column', gap: '6px' }}>
            {detail.capabilities.map((cap) => (
              <li key={cap} style={{ fontSize: '13px', color: THEME.colors.textPrimary }}>{cap}</li>
            ))}
          </ul>
        )}
      </Section>

      {/* Container provenance */}
      <Section title="Container Image">
        <div style={{ display: 'flex', alignItems: 'center', gap: '8px', fontFamily: THEME.fonts.mono, fontSize: '12px', color: THEME.colors.textSecondary }}>
          <ExternalLink size={13} color={THEME.colors.textTertiary} />
          <span style={{ wordBreak: 'break-all' }}>{detail.container_sha || '—'}</span>
        </div>
      </Section>

      {/* Dependency graph */}
      <Section title="Resolved Dependencies">
        {dependencyEntries.length === 0 ? (
          <span style={{ color: THEME.colors.textTertiary, fontSize: '13px' }}>No dependencies recorded.</span>
        ) : (
          <div className="dense-table-wrapper" style={{ border: THEME.borders.subtle }}>
            <table className="dense-table">
              <thead>
                <tr><th>Package</th><th>Version</th></tr>
              </thead>
              <tbody>
                {dependencyEntries.map(([name, version]) => (
                  <tr key={name}>
                    <td style={{ fontFamily: THEME.fonts.mono }}>{name}</td>
                    <td style={{ fontFamily: THEME.fonts.mono, color: THEME.colors.textSecondary }}>{version}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>
    </div>
  );
};

/** Section heading + body wrapper used in the detail pane. */
const Section: React.FC<{ title: string; children: React.ReactNode }> = ({ title, children }) => (
  <div style={{ marginBottom: '28px' }}>
    <h3 style={{ fontSize: '12px', fontWeight: 600, textTransform: 'uppercase', letterSpacing: '0.05em', color: THEME.colors.textSecondary, marginBottom: '12px' }}>
      {title}
    </h3>
    {children}
  </div>
);

const pageCenterStyle: React.CSSProperties = {
  padding: '40px',
  backgroundColor: THEME.colors.background,
  minHeight: '100vh',
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'center',
};
