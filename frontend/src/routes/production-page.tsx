import { useQuery } from "@tanstack/react-query";
import { Field, Select, SegmentedControl, Tabs, PageHeader } from "../components/ui";
import { PROJECT_VIEW_LABELS } from "../components/workstation/projectNavigation";
import { useState } from "react";

import { fetchProductionSummary } from "../features/production/api";
import { ProductionHistoryPanel } from "../features/production/ProductionHistoryPanel";
import { ProductionMonitor } from "../features/production/ProductionMonitor";
import { BatchFillActions, ProductionTodoQueue } from "../features/production";
import { ProductionWorkflowNavigator } from "../features/production/ProductionWorkflowNavigator";
import { CreativeCapabilitiesPanel } from "../features/production/CreativeCapabilitiesPanel";
import { fetchScenes } from "../features/scenes/api";
import { fetchProjectShots } from "../features/shots/api";
import { queryKeys } from "../lib/queryKeys";
import { productionCopy as copy } from "../features/production/productionCopy";

export function ProductionPage({
  projectId,
  initialShotId,
}: {
  projectId: string;
  initialShotId?: string;
}) {
  const [view, setView] = useState("progress");
  const [overrideScope, setOverrideScope] = useState<"scene" | "shot">("scene");
  const [selectedShotId, setSelectedShotId] = useState<string | null>(initialShotId ?? null);

  const summary = useQuery({
    queryKey: queryKeys.production.summary(projectId),
    queryFn: ({ signal }) => fetchProductionSummary(projectId, signal),
    enabled: Boolean(projectId),
    refetchInterval: (query) => ((query.state.data?.running_runs ?? 0) > 0 ? 10000 : false),
  });
  const shots = useQuery({
    queryKey: queryKeys.shot.list(projectId),
    queryFn: () => fetchProjectShots(projectId),
    enabled: Boolean(projectId),
  });
  const scenes = useQuery({
    queryKey: queryKeys.scene.list(projectId),
    queryFn: () => fetchScenes(projectId),
    enabled: Boolean(projectId),
  });

  const revisionShotId = selectedShotId ?? shots.data?.[0]?.id ?? null;
  const selectedShot = (shots.data ?? []).find((s) => s.id === revisionShotId) ?? null;
  const selectedSceneId = selectedShot?.scene_id ?? null;
  // Scene scope is the shared configuration for the Scene; it falls back to
  // the first Scene so the Owner can configure it before any Shot exists.
  const [chosenSceneId, setChosenSceneId] = useState<string | null>(null);
  const firstSceneId = scenes.data?.[0]?.id ?? null;
  const sceneCapabilityId = chosenSceneId ?? selectedSceneId ?? firstSceneId ?? null;
  return (
    <div className="production-workspace" data-testid="production-mode">
      <PageHeader
        title={PROJECT_VIEW_LABELS.production}
        actions={<BatchFillActions projectId={projectId} />}
      />

      <Tabs
        label="制作内容"
        type="line"
        activeKey={view}
        onChange={setView}
        destroyOnHidden={false}
        items={copy.views.map((item) => ({
          key: item.id,
          label: item.label,
          children: {
            progress: (
              <section className="production-progress-view" aria-label="作品进度">
                <ProductionMonitor
                  projectId={projectId}
                  scenes={Array.isArray(scenes.data) ? scenes.data : []}
                  shots={shots.data ?? []}
                  summary={summary.data}
                  scenesLoading={scenes.isPending}
                  scenesError={scenes.isError}
                  shotsLoading={shots.isPending}
                  shotsError={shots.isError}
                  summaryError={summary.isError}
                  summaryFailure={summary.error}
                  onRetry={() => {
                    void scenes.refetch();
                    void shots.refetch();
                    void summary.refetch();
                  }}
                />
                <ProductionTodoQueue projectId={projectId} active={view === "progress"} />
                <ProductionHistoryPanel projectId={projectId} active={view === "progress"} />
              </section>
            ),
            workflow: (
              <section>
                <ProductionWorkflowNavigator projectId={projectId} active={view === "workflow"} />
              </section>
            ),
            advanced: (
              <section>
                <p className="muted">默认沿用项目选择，仅在个别画面需要不同效果时修改。</p>
                <SegmentedControl
                  label={copy.scopeLabel}
                  value={overrideScope}
                  onChange={setOverrideScope}
                  options={copy.scopes}
                />
                <div hidden={overrideScope !== "scene"}>
                  {sceneCapabilityId && (
                    <section>
                      {(scenes.data?.length ?? 0) > 1 && (
                        <Field>
                          场景
                          <Select
                            aria-label="场景创作能力目标场景"
                            value={sceneCapabilityId}
                            onChange={(e) => setChosenSceneId(e)}
                          >
                            {(scenes.data ?? []).map((scene) => (
                              <option key={scene.id} value={scene.id}>
                                {scene.location_name || `场景 ${scene.scene_number}`}
                              </option>
                            ))}
                          </Select>
                        </Field>
                      )}
                      <CreativeCapabilitiesPanel
                        projectId={projectId}
                        sceneId={sceneCapabilityId}
                        active={view === "advanced" && overrideScope === "scene"}
                        scope="scene"
                      />
                    </section>
                  )}
                </div>
                <div hidden={overrideScope !== "shot"}>
                  <Field>
                    镜头
                    <Select
                      aria-label="设置目标镜头"
                      value={revisionShotId ?? ""}
                      onChange={(event) => setSelectedShotId(event)}
                    >
                      {(shots.data ?? []).map((shot) => (
                        <option key={shot.id} value={shot.id}>
                          镜头 {shot.shot_number}
                        </option>
                      ))}
                    </Select>
                  </Field>
                  {revisionShotId && (
                    <section>
                      <CreativeCapabilitiesPanel
                        projectId={projectId}
                        sceneId={selectedSceneId}
                        shotId={revisionShotId}
                        active={view === "advanced" && overrideScope === "shot"}
                      />
                    </section>
                  )}
                </div>
                {!sceneCapabilityId && !revisionShotId && (
                  <p>先在剧本页准备故事，再到这里调整具体画面。</p>
                )}
              </section>
            ),
          }[item.id],
        }))}
      />
    </div>
  );
}
