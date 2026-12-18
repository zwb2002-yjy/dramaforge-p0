/** Production-owned workflow / creative-capability API read models (WF13 / CC10). */
import { apiGet } from "../../lib/api";
import type { components } from "../../shared/api/generated";

export type CapabilityAssessmentRead = components["schemas"]["CapabilityAssessmentSummary"];
export type ParticipationRead = components["schemas"]["ParticipationEntry"];
export type ShotProductionWorkflowStateRead = components["schemas"]["ShotProductionWorkflowState"];
export type SceneProductionStatusRead = components["schemas"]["SceneProductionStatus"];
export type SceneProductionWorkflowViewRead = components["schemas"]["SceneProductionWorkflowView"];
export type EpisodeProductionWorkflowSummaryRead =
  components["schemas"]["EpisodeProductionWorkflowSummary"];
export type ProductionWorkflowOverviewRead = components["schemas"]["ProductionWorkflowOverview"];

export function fetchProductionWorkflowOverview(
  projectId: string,
): Promise<ProductionWorkflowOverviewRead> {
  return apiGet<components["schemas"]["ProductionWorkflowOverviewResponse"]>(
    `/api/v1/projects/${projectId}/production-workflow/overview`,
  ).then((body) => {
    if (
      !body.overview ||
      !Array.isArray(body.overview.episodes) ||
      !Array.isArray(body.overview.scenes)
    ) {
      throw new Error("生成任务回执不完整，请重新读取。");
    }
    return body.overview;
  });
}
