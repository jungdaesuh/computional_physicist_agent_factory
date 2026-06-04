/**
 * @file LiteratureDiscovery.tsx
 * @description Literature Discovery / OpenAlex graph view backed by GET /api/literature/{run_id}.
 */

import React, { useEffect, useState } from 'react';
import { apiGet, toErrorMessage } from '../api/client';
import { StatusPill } from '../components/StatusPill';
import { THEME, logUIAction } from '../components/theme';

type JsonScalar = string | number | boolean | null;

interface LiteraturePaperNode {
  work_id: string;
  title: string;
  authors: string[];
  publication_year: number | null;
  citation_count: number;
  role: string;
  is_open_access: boolean;
}

interface LiteratureGraphEdge {
  source_work_id: string;
  target_work_id: string;
  edge_kind: 'backward' | 'forward' | 'related';
}

interface LiteratureRunData {
  stale: boolean;
  served_at: string;
  run_id: string;
  seed_query: string;
  seed_work_ids: string[];
  policy: Record<string, JsonScalar>;
  nodes: LiteraturePaperNode[];
  edges: LiteratureGraphEdge[];
  promoted_work_ids: string[];
  stats: Record<string, string | number>;
}

interface NodePosition {
  x: number;
  y: number;
}

export interface LiteratureDiscoveryProps {
  runId: string;
}

const VIEWBOX_WIDTH = 720;
const VIEWBOX_HEIGHT = 360;

export const LiteratureDiscovery: React.FC<LiteratureDiscoveryProps> = ({ runId }) => {
  const [data, setData] = useState<LiteratureRunData | null>(null);
  const [selectedWorkId, setSelectedWorkId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    setError(null);
    logUIAction('LiteratureDiscovery', 'fetchRun', { runId });

    async function fetchRun() {
      try {
        const json = await apiGet<LiteratureRunData>(
          `/api/literature/${encodeURIComponent(runId)}`,
        );
        if (!active) return;
        setData(json);
        setSelectedWorkId((current) => current ?? json.nodes[0]?.work_id ?? null);
      } catch (err) {
        if (active) setError(toErrorMessage(err));
      }
    }

    fetchRun();
    return () => {
      active = false;
    };
  }, [runId]);

  if (error) {
    return (
      <div style={pageShell}>
        <div className="surface-1" style={{ padding: '24px', maxWidth: '520px', border: THEME.borders.subtle }}>
          <h3 style={{ color: THEME.colors.status.failed, marginBottom: '12px' }}>Literature Fetch Failure</h3>
          <p style={{ color: THEME.colors.textSecondary, fontFamily: THEME.fonts.mono }}>{error}</p>
        </div>
      </div>
    );
  }

  if (data === null) {
    return (
      <div style={pageShell}>
        <span style={{ color: THEME.colors.textTertiary, fontSize: '12px' }}>Loading literature graph…</span>
      </div>
    );
  }

  const positions = new Map<string, NodePosition>(
    data.nodes.map((node, index) => [node.work_id, positionFor(index, data.nodes.length)]),
  );
  const selected = data.nodes.find((node) => node.work_id === selectedWorkId) ?? data.nodes[0] ?? null;

  return (
    <div style={pageShell}>
      <header style={{ marginBottom: '18px' }}>
        <span style={eyebrow}>Literature Discovery</span>
        <h2 style={{ fontSize: '20px', fontWeight: 600, margin: '4px 0 0', fontFamily: THEME.fonts.mono }}>
          {data.run_id}
        </h2>
      </header>

      <div style={{ display: 'grid', gridTemplateColumns: '280px minmax(0, 1fr) 320px', gap: '18px', alignItems: 'stretch' }}>
        <aside className="surface-1" style={panelStyle}>
          <h3 style={sectionLabel}>Traversal Policy</h3>
          <dl style={{ display: 'grid', gridTemplateColumns: '1fr auto', gap: '8px 12px', margin: 0 }}>
            {Object.entries(data.policy).map(([key, value]) => (
              <React.Fragment key={key}>
                <dt style={keyStyle}>{key}</dt>
                <dd style={valueStyle}>{String(value)}</dd>
              </React.Fragment>
            ))}
          </dl>
          <h3 style={{ ...sectionLabel, marginTop: '22px' }}>Promoted Papers</h3>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
            {data.promoted_work_ids.map((workId) => (
              <button
                key={workId}
                type="button"
                onClick={() => setSelectedWorkId(workId)}
                style={paperButton(workId === selectedWorkId)}
              >
                {workId}
              </button>
            ))}
          </div>
        </aside>

        <main className="surface-1" style={panelStyle}>
          <div style={{ display: 'flex', justifyContent: 'space-between', gap: '16px', marginBottom: '12px' }}>
            <div>
              <h3 style={sectionLabel}>OpenAlex Graph</h3>
              <p style={{ margin: 0, color: THEME.colors.textSecondary, fontSize: '12px' }}>{data.seed_query}</p>
            </div>
            <div style={{ display: 'flex', gap: '8px', alignItems: 'flex-start' }}>
              <StatChip label="nodes" value={String(data.stats.works ?? data.nodes.length)} />
              <StatChip label="edges" value={String(data.stats.edges ?? data.edges.length)} />
            </div>
          </div>
          <svg
            viewBox={`0 0 ${VIEWBOX_WIDTH} ${VIEWBOX_HEIGHT}`}
            role="img"
            aria-label={`Literature graph ${data.run_id}`}
            style={{ width: '100%', aspectRatio: '2 / 1', border: THEME.borders.subtle, backgroundColor: THEME.colors.surface2 }}
          >
            {data.edges.map((edge) => {
              const source = positions.get(edge.source_work_id);
              const target = positions.get(edge.target_work_id);
              if (source === undefined || target === undefined) return null;
              return (
                <line
                  key={`${edge.source_work_id}-${edge.target_work_id}-${edge.edge_kind}`}
                  x1={source.x}
                  y1={source.y}
                  x2={target.x}
                  y2={target.y}
                  stroke={THEME.colors.textTertiary}
                  strokeWidth="1"
                  strokeDasharray={edgeDash(edge.edge_kind)}
                />
              );
            })}
            {data.nodes.map((node) => {
              const position = positions.get(node.work_id) ?? { x: VIEWBOX_WIDTH / 2, y: VIEWBOX_HEIGHT / 2 };
              const selectedNode = node.work_id === selectedWorkId;
              return (
                <g
                  key={node.work_id}
                  role="button"
                  tabIndex={0}
                  aria-label={node.title}
                  onClick={() => setSelectedWorkId(node.work_id)}
                  onKeyDown={(event) => {
                    if (event.key === 'Enter' || event.key === ' ') {
                      event.preventDefault();
                      setSelectedWorkId(node.work_id);
                    }
                  }}
                  style={{ cursor: 'pointer', outline: 'none' }}
                >
                  <circle
                    cx={position.x}
                    cy={position.y}
                    r={selectedNode ? 13 : 10}
                    fill={roleColor(node.role)}
                    stroke={selectedNode ? THEME.colors.accent : THEME.colors.surface3}
                    strokeWidth="2"
                  />
                  <text
                    x={position.x}
                    y={position.y + 28}
                    textAnchor="middle"
                    fill={THEME.colors.textSecondary}
                    fontFamily="JetBrains Mono, monospace"
                    fontSize="10"
                  >
                    {node.work_id.slice(0, 12)}
                  </text>
                </g>
              );
            })}
          </svg>
        </main>

        <aside className="surface-1" style={panelStyle}>
          <h3 style={sectionLabel}>Selected Paper</h3>
          {selected === null ? (
            <span style={{ color: THEME.colors.textTertiary, fontSize: '12px' }}>No papers in this traversal.</span>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
              <span style={{ fontFamily: THEME.fonts.mono, fontSize: '11px', color: THEME.colors.accent }}>{selected.work_id}</span>
              <h4 style={{ margin: 0, fontSize: '14px', lineHeight: 1.4 }}>{selected.title}</h4>
              <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap' }}>
                <StatusPill status={selected.is_open_access ? 'passed' : 'pending'} label={selected.is_open_access ? 'open access' : 'closed'} />
                <span style={roleChip}>{selected.role}</span>
              </div>
              <KeyVal label="Authors" value={selected.authors.join(', ') || 'Unknown'} />
              <KeyVal label="Year" value={selected.publication_year === null ? 'Unknown' : String(selected.publication_year)} />
              <KeyVal label="Citations" value={String(selected.citation_count)} />
            </div>
          )}
        </aside>
      </div>
    </div>
  );
};

function positionFor(index: number, total: number): NodePosition {
  if (total <= 1) return { x: VIEWBOX_WIDTH / 2, y: VIEWBOX_HEIGHT / 2 };
  const angle = (2 * Math.PI * index) / total - Math.PI / 2;
  const radiusX = VIEWBOX_WIDTH * 0.36;
  const radiusY = VIEWBOX_HEIGHT * 0.32;
  return {
    x: VIEWBOX_WIDTH / 2 + Math.cos(angle) * radiusX,
    y: VIEWBOX_HEIGHT / 2 + Math.sin(angle) * radiusY,
  };
}

function roleColor(role: string): string {
  if (role === 'bridge') return THEME.colors.accent;
  if (role === 'seminal') return THEME.colors.textPrimary;
  if (role === 'extension') return THEME.colors.status.passed;
  if (role === 'leaf') return THEME.colors.status.pending;
  return THEME.colors.status.dissent;
}

function edgeDash(edgeKind: LiteratureGraphEdge['edge_kind']): string {
  if (edgeKind === 'forward') return '5 4';
  if (edgeKind === 'related') return '2 4';
  return 'none';
}

const pageShell: React.CSSProperties = {
  minHeight: '100vh',
  backgroundColor: THEME.colors.background,
  color: THEME.colors.textPrimary,
  padding: '24px',
};

const panelStyle: React.CSSProperties = {
  border: THEME.borders.subtle,
  padding: '16px',
  minHeight: '460px',
  overflow: 'auto',
};

const eyebrow: React.CSSProperties = {
  color: THEME.colors.accent,
  fontFamily: THEME.fonts.mono,
  fontSize: '11px',
  textTransform: 'uppercase',
};

const sectionLabel: React.CSSProperties = {
  color: THEME.colors.textSecondary,
  fontSize: '12px',
  fontWeight: 600,
  margin: '0 0 12px',
  textTransform: 'uppercase',
};

const keyStyle: React.CSSProperties = {
  color: THEME.colors.textTertiary,
  fontSize: '11px',
  fontFamily: THEME.fonts.mono,
};

const valueStyle: React.CSSProperties = {
  color: THEME.colors.textPrimary,
  fontSize: '11px',
  fontFamily: THEME.fonts.mono,
  textAlign: 'right',
  margin: 0,
};

const roleChip: React.CSSProperties = {
  border: THEME.borders.subtle,
  borderRadius: THEME.radius.pill,
  color: THEME.colors.textSecondary,
  fontFamily: THEME.fonts.mono,
  fontSize: '11px',
  padding: '3px 7px',
  textTransform: 'uppercase',
};

function paperButton(active: boolean): React.CSSProperties {
  return {
    backgroundColor: active ? THEME.colors.alpha.accent : THEME.colors.surface2,
    border: active ? THEME.borders.active : THEME.borders.subtle,
    borderRadius: THEME.radius.card,
    color: active ? THEME.colors.accent : THEME.colors.textSecondary,
    cursor: 'pointer',
    fontFamily: THEME.fonts.mono,
    fontSize: '11px',
    padding: '8px',
    textAlign: 'left',
  };
}

const StatChip: React.FC<{ label: string; value: string }> = ({ label, value }) => (
  <span style={{ border: THEME.borders.subtle, borderRadius: THEME.radius.pill, color: THEME.colors.textSecondary, fontFamily: THEME.fonts.mono, fontSize: '11px', padding: '3px 7px' }}>
    {label}: {value}
  </span>
);

const KeyVal: React.FC<{ label: string; value: string }> = ({ label, value }) => (
  <div style={{ display: 'grid', gridTemplateColumns: '90px minmax(0, 1fr)', gap: '8px', fontSize: '12px' }}>
    <span style={{ color: THEME.colors.textTertiary }}>{label}</span>
    <span style={{ color: THEME.colors.textPrimary }}>{value}</span>
  </div>
);
