import { useState } from "react";
import { Disclosure, Select } from "../../components/ui";
import { artifactContentUrl } from "../../lib/api";
import type { ShotCandidate } from "./shotCandidates";
import "./shot-inspector.css";

export function CompareCandidates({
  projectId,
  current,
  alternatives,
}: {
  projectId: string;
  current: ShotCandidate;
  alternatives: ShotCandidate[];
}) {
  const [otherId, setOtherId] = useState(alternatives[0]?.artifactId);
  const other = alternatives.find((item) => item.artifactId === otherId) ?? alternatives[0];
  if (!other) return null;
  return (
    <Disclosure title="比较同镜头候选" lazy compact>
      <Select aria-label="选择对照候选" value={other.artifactId} onChange={setOtherId}>
        {alternatives.map((candidate, index) => (
          <option key={candidate.artifactId} value={candidate.artifactId}>
            候选 {index + 1} · {candidate.artifactId.slice(0, 8)}
          </option>
        ))}
      </Select>
      <div className="shot-candidate-comparison">
        {[current, other].map((candidate, index) => (
          <figure key={candidate.artifactId}>
            <figcaption>
              {index === 0 ? "当前预览" : "对照候选"} · {candidate.artifactId.slice(0, 8)}
            </figcaption>
            {candidate.stage === "video" ? (
              <video
                aria-label={index === 0 ? "当前候选视频" : "对照候选视频"}
                controls
                preload="metadata"
                src={artifactContentUrl(projectId, candidate.artifactId)}
              />
            ) : (
              <img
                alt={index === 0 ? "当前候选图" : "对照候选图"}
                src={artifactContentUrl(projectId, candidate.artifactId)}
              />
            )}
          </figure>
        ))}
      </div>
    </Disclosure>
  );
}
