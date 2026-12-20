import { memo, useMemo } from 'react'
import { Background, Controls, ReactFlow } from '@xyflow/react'

const MAX_NODES = 30
const colors = {
  API: 'var(--accent)',
  BUSINESS_RULE: 'var(--amber)',
  DATABASE: '#7c6fb0',
  JOB: 'var(--danger)',
  TEST: 'var(--info)',
  INTEGRATION: '#b86e3b',
}

export const ImpactGraph = memo(function ImpactGraph({ components, edges, onSelect }) {
  const { nodes, flowEdges } = useMemo(() => {
    const builtNodes = components.slice(0, MAX_NODES).map((component, index) => ({
      id: component.id,
      position: { x: (index % 5) * 215, y: Math.floor(index / 5) * 124 },
      data: { label: `${component.type}\n${component.name}` },
      style: {
        background: 'var(--bg-surface-1)',
        color: 'var(--text-primary)',
        border: `1px solid ${colors[component.type] ?? 'var(--border-default)'}`,
        borderRadius: 10,
        fontSize: 11,
        fontFamily: 'JetBrains Mono, monospace',
        padding: '8px 10px',
        width: 176,
        boxShadow: 'var(--shadow-card)',
      },
    }))
    const allowed = new Set(builtNodes.map((node) => node.id))
    const builtEdges = edges
      .filter((edge) => allowed.has(edge.source) && allowed.has(edge.target))
      .map((edge, index) => ({
        id: `e-${index}`,
        source: edge.source,
        target: edge.target,
        label: edge.relationship,
        style: { stroke: 'var(--border-default)' },
        labelStyle: { fill: 'var(--text-secondary)', fontSize: 9, fontFamily: 'JetBrains Mono, monospace' },
      }))
    return { nodes: builtNodes, flowEdges: builtEdges }
  }, [components, edges])

  return (
    <div className="graph">
      {components.length > MAX_NODES && (
        <div className="graph-notice" role="status">
          Showing {MAX_NODES} of {components.length} affected components
        </div>
      )}
      <ReactFlow
        nodes={nodes}
        edges={flowEdges}
        fitView
        onNodeClick={(_, node) => {
          const component = components.find((item) => item.id === node.id)
          if (component) onSelect(component)
        }}
      >
        <Background color="var(--border-subtle)" gap={24} />
        <Controls />
      </ReactFlow>
    </div>
  )
})
