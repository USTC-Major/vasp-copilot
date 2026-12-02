import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import WorkflowPlanPreview from "./WorkflowPlanPreview";
import type { FileInheritanceDependency, WorkflowStep } from "../../types/generated-api";

vi.mock("@xyflow/react", () => ({
  ReactFlow: ({
    nodes,
    edges,
    children,
    fitView,
    fitViewOptions,
  }: {
    nodes: Array<{ data: { label: React.ReactNode }; style?: { width?: number } }>;
    edges: Array<{ id: string; data?: { label: string; track: { y: number } } }>;
    children: React.ReactNode;
    fitView?: boolean;
    fitViewOptions?: { padding?: number };
  }) => (
    <div
      data-testid="react-flow"
      data-fit-view={String(fitView)}
      data-fit-padding={String(fitViewOptions?.padding)}
      data-node-width={String(nodes[0]?.style?.width)}
    >
      {nodes[0]?.data.label}
      {edges.map(edge => <span key={edge.id} data-testid="graph-file-label" data-track-y={edge.data?.track.y}>{edge.data?.label}</span>)}
      {children}
    </div>
  ),
  Background: () => <div data-testid="background" />,
  Controls: () => <div data-testid="controls" />,
  MiniMap: () => <div data-testid="minimap" />,
  MarkerType: { ArrowClosed: "arrowclosed" },
  Position: { Right: "right", Left: "left" },
  applyNodeChanges: (_changes: unknown[], nodes: unknown[]) => nodes,
  applyEdgeChanges: (_changes: unknown[], edges: unknown[]) => edges,
}));

const steps: WorkflowStep[] = [{
  step_id: "relax-1",
  task: "relax" as WorkflowStep["task"],
  label: "这是一个需要在窄窗口中换行的超长工作流节点名称",
  directory: "01-relax",
  depends_on: [],
  runnable: true,
  blocked_by: [],
  requires_runtime_outputs: [],
  produces: ["CONTCAR", "vasprun.xml"],
  parameters: {},
}];

const dependencies: FileInheritanceDependency[] = [];

describe("WorkflowPlanPreview", () => {
  it("uses one measured node width, fit view, and no minimap", () => {
    render(<WorkflowPlanPreview steps={steps} dependencies={dependencies} />);

    expect(screen.getByTestId("react-flow")).toHaveAttribute("data-node-width", "220");
    expect(screen.getByTestId("react-flow")).toHaveAttribute("data-fit-view", "true");
    expect(screen.getByTestId("react-flow")).toHaveAttribute("data-fit-padding", "0.2");
    expect(screen.queryByTestId("minimap")).not.toBeInTheDocument();
    expect(screen.getByText("这是一个需要在窄窗口中换行的超长工作流节点名称")).toBeInTheDocument();
  });

  it("shows paired static-to-DOS files once each on separate tracks", () => {
    const pairedSteps: WorkflowStep[] = [
      { ...steps[0], step_id: '02_static', task: 'static', label: '静态', directory: '02_static' },
      { ...steps[0], step_id: '03_dos', task: 'dos', label: 'DOS', directory: '03_dos', depends_on: ['02_static'] },
    ];
    const pairedFiles: FileInheritanceDependency[] = ['POSCAR', 'CHGCAR'].map(name => ({
      dependency_id: `dep_static_${name.toLowerCase()}`, from_step_id: '02_static', to_step_id: '03_dos',
      source_file: name, target_file: name, required: true, satisfied: false, requires_upstream_diagnosis_pass: true,
    }));
    const input = JSON.stringify({ pairedSteps, pairedFiles });
    render(<WorkflowPlanPreview steps={pairedSteps} dependencies={pairedFiles} />);
    const labels = screen.getAllByTestId('graph-file-label');
    expect(labels.map(label => label.textContent)).toEqual(['POSCAR → POSCAR', 'CHGCAR → CHGCAR']);
    expect(new Set(labels.map(label => label.getAttribute('data-track-y'))).size).toBe(2);
    for (const name of ['POSCAR', 'CHGCAR']) {
      expect(screen.getAllByText(`02_static/${name}`)).toHaveLength(1);
      expect(screen.getAllByText(`03_dos/${name}`)).toHaveLength(1);
    }
    expect(JSON.stringify({ pairedSteps, pairedFiles })).toBe(input);
  });
});
