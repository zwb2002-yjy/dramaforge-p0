import { useState } from "react";
import { Link } from "@tanstack/react-router";

import {
  Badge,
  Button,
  Disclosure,
  SectionHeader,
  SegmentedControl,
  Table,
  ActionLink,
  Alert,
} from "../../components/ui";
import { productionReadErrorMessage, type ProductionSummary } from "./api";
import { ProductionFlowOverview } from "./ProductionFlowOverview";
import { nodeRunStatusLabel } from "../../lib/runLabels";
import { zhNode } from "../../lib/zh";
import { timeOfDayLabel } from "../../lib/sceneLabels";
import type { SceneSummary } from "../scenes/api";
import { productionCopy as copy } from "./productionCopy";
import "./production-monitor.css";

type ProductionMonitorProps = {
  projectId: string;
  scenes: SceneSummary[];
  shots: Array<{
    id: string;
    scene_id: string;
    shot_number: number;
    sort_order: number;
    shot_type: string;
    status: string;
  }>;
  summary?: ProductionSummary;
  scenesLoading?: boolean;
  scenesError?: boolean;
  shotsLoading?: boolean;
  shotsError?: boolean;
  summaryError?: boolean;
  summaryFailure?: unknown;
  onRetry?: () => void;
};

type SceneFilter = "all" | "unfinished" | "risk";

function sceneProgress(scene: SceneSummary) {
  const keyframes = Math.max(0, scene.shot_count - scene.formal_keyframe_count);
  const videos = Math.max(0, scene.shot_count - scene.formal_video_count);
  return {
    scene,
    keyframes,
    videos,
    unfinished: scene.shot_count === 0 || keyframes > 0 || videos > 0,
    description:
      scene.shot_count === 0
        ? "尚未添加镜头"
        : keyframes > 0
          ? `缺 ${keyframes} 个正式关键帧`
          : videos > 0
            ? `缺 ${videos} 个正式视频`
            : "正式产物已齐备",
  };
}

export function ProductionMonitor({
  projectId,
  scenes,
  shots,
  summary,
  scenesLoading = false,
  scenesError = false,
  shotsLoading = false,
  shotsError = false,
  summaryError = false,
  summaryFailure,
  onRetry,
}: ProductionMonitorProps) {
  const [filter, setFilter] = useState<SceneFilter>("all");
  const completedRuns = summary?.completed_runs ?? 0;
  const runningRuns = summary?.running_runs ?? 0;
  const failures = summary?.recent_failures ?? [];
  const failedRuns = summary?.failed_runs ?? 0;
  const sceneFactsKnown = !scenesLoading && !scenesError;
  const runFactsKnown = summary !== undefined && !summaryError;
  const risks = scenes.reduce((sum, scene) => sum + (scene.risk_count ?? 0), 0);
  const formalKeyframes = scenes.reduce(
    (sum, scene) => sum + (scene.formal_keyframe_count ?? 0),
    0,
  );
  const formalVideos = scenes.reduce((sum, scene) => sum + (scene.formal_video_count ?? 0), 0);
  const progress = scenes.map(sceneProgress);
  const unfinished = progress.filter((item) => item.unfinished);
  const risky = progress.filter((item) => item.scene.risk_count > 0);
  const missingKeyframes = progress.reduce((sum, item) => sum + item.keyframes, 0);
  const missingVideos = progress.reduce((sum, item) => sum + item.videos, 0);
  const nextProgress =
    risky[0] ??
    progress.find((item) => item.keyframes > 0) ??
    progress.find((item) => item.videos > 0) ??
    unfinished[0];
  const nextScene = nextProgress?.scene;
  // The project shot list has no formal artifact pointers. Only a failed
  // shot's status is enough to target it; product gaps stay scene-scoped.
  const nextShot =
    !shotsLoading && !shotsError && risky.length > 0
      ? shots.find((shot) => shot.scene_id === nextScene?.id && shot.status === "failed")
      : undefined;
  const visibleScenes = filter === "risk" ? risky : filter === "unfinished" ? unfinished : progress;
  const nextStepTitle =
    risky.length > 0
      ? `有 ${risky.length} 个场景存在风险`
      : missingKeyframes > 0
        ? `还有 ${missingKeyframes} 个镜头未确认正式关键帧`
        : missingVideos > 0
          ? `还有 ${missingVideos} 个镜头未确认正式视频`
          : unfinished.length > 0
            ? "先为场景添加镜头"
            : "正式产物已齐备，可以进入剪辑";

  return (
    <section className="production-monitor" data-testid="production-monitor" aria-label="制作进度">
      {(scenesError || shotsError || summaryError) && (
        <Alert
          role="alert"
          type="error"
          showIcon
          description={
            <>
              {summaryError && <p>{productionReadErrorMessage(summaryFailure)}</p>}
              {(scenesError || shotsError) && (
                <p>部分制作状态读取失败，相关统计暂不可用。已有场景列表可能不是最新状态。</p>
              )}
              {onRetry && <Button onClick={onRetry}>重新读取状态</Button>}
            </>
          }
        />
      )}
      <section className="monitor-summary" aria-label="作品进度摘要">
        {sceneFactsKnown && scenes.length === 0 && (
          <section
            className="monitor-next-step"
            data-testid="production-first-step"
            aria-label="下一步"
          >
            <div>
              <h2>先把故事变成分镜</h2>
              <p>写下想法或导入剧本，确认建议后再制作画面。</p>
            </div>
            <ActionLink
              tone="primary"
              to="/projects/$projectId"
              params={{ projectId }}
              search={{ tool: "script" }}
            >
              开始故事剧本
            </ActionLink>
          </section>
        )}
        {sceneFactsKnown && scenes.length > 0 && (
          <section
            className="monitor-next-step"
            data-testid="production-next-step"
            aria-label="下一步"
          >
            <div>
              <h2>{nextStepTitle}</h2>
            </div>
            <div className="monitor-next-actions">
              {nextScene ? (
                <ActionLink
                  tone="primary"
                  to="/projects/$projectId"
                  params={{ projectId }}
                  search={{ sceneId: nextScene.id, shotId: nextShot?.id, focus: undefined }}
                >
                  {risky.length > 0 ? "检查风险场景" : "继续制作"}
                </ActionLink>
              ) : (
                <ActionLink
                  tone="primary"
                  to="/projects/$projectId"
                  params={{ projectId }}
                  search={{ tool: "editing", sessionId: undefined }}
                >
                  进入剪辑
                </ActionLink>
              )}
            </div>
          </section>
        )}
        <div className="monitor-overview" data-testid="monitor-stats">
          <div>
            <span>镜头总数</span>
            <strong data-testid="stat-shots">
              {!shotsLoading && !shotsError ? shots.length : "—"}
            </strong>
          </div>
          <div>
            <span>正式关键帧</span>
            <strong data-testid="stat-formal-keyframes">
              {sceneFactsKnown ? formalKeyframes : "—"}
            </strong>
          </div>
          <div>
            <span>正式视频</span>
            <strong data-testid="stat-formal-videos">{sceneFactsKnown ? formalVideos : "—"}</strong>
          </div>
          <div>
            <span>场景风险</span>
            <strong
              className={sceneFactsKnown && risks ? "status-bad" : undefined}
              data-testid="stat-risks"
            >
              {sceneFactsKnown ? risks : "—"}
            </strong>
          </div>
        </div>
        <p className="monitor-execution-status">
          进行中 <strong data-testid="stat-running">{runFactsKnown ? runningRuns : "—"}</strong>
          <span>
            失败执行{" "}
            <strong
              className={runFactsKnown && failedRuns ? "status-bad" : undefined}
              data-testid="stat-failed"
            >
              {runFactsKnown ? failedRuns : "—"}
            </strong>
          </span>
        </p>
      </section>

      <section className="monitor-scenes" aria-labelledby="monitor-scenes-title">
        <SectionHeader
          title={<span id="monitor-scenes-title">跨场景状态</span>}
          actions={
            <SegmentedControl
              label="场景状态筛选"
              value={filter}
              onChange={setFilter}
              options={copy.sceneFilters}
            />
          }
        >
          <Badge>
            <span data-testid="stat-scenes">{sceneFactsKnown ? scenes.length : "—"}</span>
          </Badge>
        </SectionHeader>
        {scenesLoading ? (
          <p role="status">正在读取场景制作进度…</p>
        ) : scenesError && scenes.length === 0 ? (
          <p>无法读取场景，请重试；这不代表项目中没有场景。</p>
        ) : scenes.length === 0 ? (
          <div className="monitor-empty">
            <p>尚无场景。请在场景工作区创建场景与镜头。</p>
            <Link to="/projects/$projectId" search={{}} params={{ projectId }}>
              前往场景工作区
            </Link>
          </div>
        ) : visibleScenes.length === 0 ? (
          <p role="status">
            {scenesError
              ? "场景状态读取失败，暂时无法判断筛选结果。"
              : filter === "unfinished"
                ? "所有场景的正式产物均已齐备。"
                : "当前没有带风险的场景；未完成制作请切换到“未完成”。"}
          </p>
        ) : (
          <div
            className="monitor-table-scroll"
            role="region"
            aria-label="跨场景状态表格"
            tabIndex={0}
          >
            <Table
              className="monitor-table"
              data-testid="monitor-scene-table"
              size="middle"
              pagination={false}
              dataSource={visibleScenes}
              rowKey={(item) => item.scene.id}
              scroll={{ x: "max-content" }}
              onRow={(item) => ({
                className: "monitor-scene-row",
                "data-testid": "monitor-scene-" + item.scene.id,
              })}
              columns={[
                {
                  title: "场景",
                  key: "scene",
                  width: "40%",
                  render: (_, { scene, description, unfinished: isUnfinished }) => (
                    <>
                      <Link
                        className="qc-scene-enter monitor-scene-link"
                        to="/projects/$projectId"
                        params={{ projectId }}
                        search={{ sceneId: scene.id, shotId: undefined, focus: undefined }}
                      >
                        <strong>
                          {scene.episode_number}.{scene.scene_number} · {scene.location_name}
                        </strong>
                        <span>
                          {!sceneFactsKnown
                            ? "查看场景 →"
                            : scene.risk_count > 0
                              ? "检查场景 →"
                              : isUnfinished
                                ? "继续制作 →"
                                : "查看场景 →"}
                        </span>
                      </Link>
                      <small className="monitor-scene-description">
                        {timeOfDayLabel(scene.time_of_day)} ·{" "}
                        {sceneFactsKnown ? description : "状态待刷新"}
                      </small>
                    </>
                  ),
                },
                {
                  title: "镜头",
                  key: "shots",
                  render: (_, { scene }) => (sceneFactsKnown ? scene.shot_count : "—"),
                },
                {
                  title: "正式关键帧 / 镜头",
                  key: "keyframes",
                  render: (_, { scene }) =>
                    sceneFactsKnown ? scene.formal_keyframe_count + " / " + scene.shot_count : "—",
                },
                {
                  title: "正式视频 / 镜头",
                  key: "videos",
                  render: (_, { scene }) =>
                    sceneFactsKnown ? scene.formal_video_count + " / " + scene.shot_count : "—",
                },
                {
                  title: "风险",
                  key: "risk",
                  render: (_, { scene }) => (
                    <span className={scene.risk_count ? "status-bad" : undefined}>
                      {sceneFactsKnown ? scene.risk_count : "—"}
                    </span>
                  ),
                },
              ]}
            />
          </div>
        )}
      </section>
      <div className="monitor-details">
        <ProductionFlowOverview
          projectId={projectId}
          summary={summary}
          unavailable={summaryError}
          shots={!shotsLoading && !shotsError ? shots : []}
        />
        {runFactsKnown && failedRuns > 0 && (
          <Disclosure title="查看失败执行" testId="production-failures-disclosure" compact>
            <section className="monitor-failures" aria-label="失败执行详情">
              <p className="muted">
                失败执行与场景风险分别统计；实验失败也会计入执行记录，不代表正式产物缺失。此处不会自动重试。
              </p>
              <ul>
                {failures.map((run) => {
                  const shot =
                    !shotsError && !shotsLoading
                      ? shots.find((item) => item.id === run.shot_id)
                      : undefined;
                  const scene = sceneFactsKnown
                    ? scenes.find((item) => item.id === shot?.scene_id)
                    : undefined;
                  const experiment = run.experiment_id || run.execution_branch === "experiment";
                  return (
                    <li key={run.id}>
                      <span>
                        {zhNode(run.node_key)} · {experiment ? "实验执行" : "执行"}
                        {nodeRunStatusLabel(run.status)}
                      </span>
                      {shot && scene ? (
                        <Link
                          to="/projects/$projectId"
                          params={{ projectId }}
                          search={{ sceneId: scene.id, shotId: shot.id, focus: "storyboard" }}
                        >
                          查看镜头 {shot.shot_number} · {scene.location_name}
                        </Link>
                      ) : (
                        <span className="muted">暂无可定位的镜头</span>
                      )}
                    </li>
                  );
                })}
              </ul>
              {summary?.has_more_failures && (
                <p>这里只显示最近 20 条失败执行，完整记录见下方任务历史。</p>
              )}
            </section>
          </Disclosure>
        )}
        <Disclosure
          title="执行与资源统计"
          description="辅助统计，不代表正式成片进度"
          testId="production-statistics-disclosure"
          compact
        >
          <dl className="monitor-resource-stats">
            <div>
              <dt>已完成执行</dt>
              <dd data-testid="stat-completed">{runFactsKnown ? completedRuns : "—"}</dd>
            </div>
            <div>
              <dt>媒体结果</dt>
              <dd data-testid="stat-artifacts">
                {!summaryError ? (summary?.artifact_count ?? "—") : "—"}
              </dd>
            </div>
          </dl>
        </Disclosure>
      </div>
    </section>
  );
}
