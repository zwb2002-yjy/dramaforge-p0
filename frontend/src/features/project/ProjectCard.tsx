import { ArrowRight, Clapperboard } from "lucide-react";
import { useState } from "react";
import { Button, Card } from "../../components/ui";
import { artifactContentUrl } from "../../lib/api";
import { zhProjectStage } from "../../lib/zh";
import type { components } from "../../shared/api/generated";
import { ProjectActions } from "./ProjectActions";
import { projectCopy as copy } from "./projectCopy";
import { WORK_TYPE_LABELS } from "./projectIntent";

export function ProjectCard({
  project,
  onOpen,
}: {
  project: components["schemas"]["ProjectCardRead"];
  onOpen: (id: string) => void;
}) {
  const [failedCover, setFailedCover] = useState<string | null>(null);
  const cover = project.cover_artifact_id;
  return (
    <Card className="df-project-card" role="article" aria-label={project.name}>
      <div className="df-project-cover" data-work-type={project.work_type}>
        {cover && failedCover !== cover ? (
          <img
            src={artifactContentUrl(project.id, cover)}
            alt={project.name + "的正式画面"}
            loading="lazy"
            decoding="async"
            width={480}
            height={270}
            onError={() => setFailedCover(cover)}
          />
        ) : (
          <span className="df-project-placeholder">
            <Clapperboard size={32} strokeWidth={1.2} aria-hidden="true" />
            <small>{cover ? "封面暂时无法显示" : "尚无正式画面"}</small>
          </span>
        )}
        <span className="project-kind">
          {project.work_type ? WORK_TYPE_LABELS[project.work_type] : "作品类型待确认"}
        </span>
      </div>
      <div className="df-project-card-body">
        <div className="project-card-title">
          <h2 title={project.name}>{project.name}</h2>
          <ProjectActions project={project} />
        </div>
        {project.creative_goal && <p className="df-project-goal">{project.creative_goal}</p>}
        <div className="df-project-card-meta">
          <span>{zhProjectStage(project.stage)}</span>
          {project.shot_count > 0 && (
            <span>
              {project.formal_video_count} / {project.shot_count} 镜已定版
            </span>
          )}
          <span>{project.aspect_ratio}</span>
        </div>
        {project.shot_count > 0 && (
          <progress
            aria-label="已定版镜头"
            value={project.formal_video_count}
            max={project.shot_count}
          />
        )}
        <Button
          tone="ghost"
          className="df-project-open"
          onClick={() => onOpen(project.id)}
          aria-label={copy.enterProject(project.name)}
        >
          {copy.enter}
          <ArrowRight size={16} aria-hidden="true" />
        </Button>
      </div>
    </Card>
  );
}
