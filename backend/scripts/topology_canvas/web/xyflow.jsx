// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

// Candidate "xyflow": React Flow (XYFlow for React) draws the same cards and links.

import "@xyflow/react/dist/base.css";
import "./shared.css";
import { BaseEdge, Handle, Position, ReactFlow } from "@xyflow/react";
import { memo, useCallback, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { classOf, detailOf, inSteps, keyboard, labelOf, openDetails, run } from "./shared.js";

const Card = memo(({ data }) => (
  <div className={classOf(data)}>
    <Handle type="target" position={Position.Left} isConnectable={false} />
    <span>{data.name}</span>
    <span>{detailOf(data)}</span>
    <Handle type="source" position={Position.Right} isConnectable={false} />
  </div>
));
const Link = memo(({ id, data }) => (
  <BaseEdge id={id} path={data.path} className="map-link" interactionWidth={0} />
));
const nodeTypes = { card: Card };
const edgeTypes = { link: Link };
const fitOptions = { padding: "5%" };

const toNode = (node, first) => ({
  id: node.id,
  type: "card",
  position: { x: node.x, y: node.y },
  width: node.width,
  height: node.height,
  zIndex: node.box ? node.depth : 1000,
  data: node,
  ariaRole: "button",
  ariaLabel: labelOf(node),
  domAttributes: { tabIndex: node.id === first ? 0 : -1 },
});
const toEdge = (edge) => ({
  id: edge.id, type: "link", source: edge.from, target: edge.to, zIndex: 999, data: edge,
});

const elementOf = (id) => document.querySelector(`.react-flow__node[data-id="${id}"]`);

function Map({ placed, done }) {
  const [nodes, setNodes] = useState([]);
  const [edges, setEdges] = useState([]);
  const [keys] = useState(() => keyboard(placed.nodes));
  const [flow, setFlow] = useState(null);

  useEffect(() => {
    if (!flow) return;
    (async () => {
      await inSteps(placed.nodes, (some) =>
        setNodes((old) => [...old, ...some.map((node) => toNode(node, keys.first))]));
      flow.fitBounds({ x: 0, y: 0, width: placed.width, height: placed.height }, fitOptions);
      await inSteps(placed.edges, (some) => setEdges((old) => [...old, ...some.map(toEdge)]));
      done();
    })();
  }, [flow]);

  const onNodesChange = useCallback((c) => setNodes((old) => c.applyTo(old)), []);
  const onFocus = useCallback((event) => {
    const id = event.target.dataset.id;
    if (!id) return;
    setNodes((old) => old.map((node) => {
      const tabIndex = node.id === id ? 0 : -1;
      return node.domAttributes.tabIndex === tabIndex ? node : { ...node, domAttributes: { tabIndex } };
    }));
  }, []);
  const onKeyDown = useCallback((event) => {
    const id = event.target.dataset.id;
    if (!id) return;
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      openDetails(placed.nodes.find((node) => node.id === id), event.target);
      return;
    }
    const next = keys.next(id, event.key);
    if (!next) return;
    event.preventDefault();
    elementOf(next).focus({ preventScroll: true });
  }, []);
  const onNodeClick = useCallback((_, node) => openDetails(node.data, elementOf(node.id)), []);

  return (
    <div style={{ height: "100%" }} onFocus={onFocus} onKeyDown={onKeyDown}>
      <ReactFlow
        nodes={nodes}
        edges={edges}
        nodeTypes={nodeTypes}
        edgeTypes={edgeTypes}
        onNodesChange={onNodesChange}
        onNodeClick={onNodeClick}
        onInit={setFlow}
        minZoom={0.02}
        nodesDraggable={false}
        nodesConnectable={false}
        edgesFocusable={false}
        elevateNodesOnSelect={false}
        deleteKeyCode={null}
        zoomOnDoubleClick={false}
        aria-label="Topology map. Use the arrow keys to move between nodes."
      />
    </div>
  );
}

run((placed) => new Promise((done) => {
  createRoot(document.getElementById("map")).render(<Map placed={placed} done={done} />);
}));
