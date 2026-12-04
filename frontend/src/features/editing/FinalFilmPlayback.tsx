import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { artifactContentUrl, fetchArtifactText } from "../../lib/api";
import { getSelectedWorkspaceId } from "../../lib/navigationPreferences";
import { Button, Alert } from "../../components/ui";
import { deliveryCopy as copy } from "./deliveryCopy";
import { srtToWebVtt } from "./srtToWebVtt";

export function FinalFilmPlayback({
  projectId,
  artifactId,
  subtitleArtifactId,
  subtitlesBurned = false,
  label = copy.playback,
  preload = "metadata",
}: {
  projectId: string;
  artifactId: string;
  subtitleArtifactId?: string | null;
  subtitlesBurned?: boolean;
  label?: string;
  preload?: "none" | "metadata";
}) {
  const src = artifactContentUrl(projectId, artifactId);
  const workspaceId = getSelectedWorkspaceId();
  return (
    <FilmPlayer
      key={JSON.stringify([src, subtitleArtifactId, subtitlesBurned])}
      src={src}
      projectId={projectId}
      workspaceId={workspaceId}
      subtitleArtifactId={subtitleArtifactId}
      subtitlesBurned={subtitlesBurned}
      label={label}
      preload={preload}
    />
  );
}

function FilmPlayer({
  src,
  projectId,
  workspaceId,
  subtitleArtifactId,
  subtitlesBurned,
  label,
  preload,
}: {
  src: string;
  projectId: string;
  workspaceId: string | null;
  subtitleArtifactId?: string | null;
  subtitlesBurned: boolean;
  label: string;
  preload: "none" | "metadata";
}) {
  const video = useRef<HTMLVideoElement>(null);
  const track = useRef<HTMLTrackElement>(null);
  const [playing, setPlaying] = useState(false);
  const [error, setError] = useState(false);
  const [captions, setCaptions] = useState<string | null>(null);
  const [subtitleError, setSubtitleError] = useState(false);
  useEffect(() => {
    if (!subtitleArtifactId) return;
    const controller = new AbortController();
    let captionUrl: string | undefined;
    async function loadCaptions(artifactId: string) {
      try {
        const source = await fetchArtifactText(
          projectId,
          artifactId,
          workspaceId,
          controller.signal,
        );
        if (controller.signal.aborted) return;
        captionUrl = URL.createObjectURL(new Blob([srtToWebVtt(source)], { type: "text/vtt" }));
        setCaptions(captionUrl);
      } catch {
        if (!controller.signal.aborted) setSubtitleError(true);
      }
    }
    void loadCaptions(subtitleArtifactId);
    return () => {
      controller.abort();
      if (captionUrl) URL.revokeObjectURL(captionUrl);
    };
  }, [projectId, subtitleArtifactId, workspaceId]);

  useLayoutEffect(() => {
    const node = track.current;
    if (!node) return;
    const failed = () => setSubtitleError(true);
    node.addEventListener("error", failed);
    return () => node.removeEventListener("error", failed);
  }, [captions, subtitleError]);

  return (
    <>
      <video
        className="final-film-video"
        ref={video}
        controls
        playsInline
        preload={preload}
        aria-label={label}
        data-testid="final-film-player"
        src={src}
        onPlay={() => setPlaying(true)}
        onPause={() => setPlaying(false)}
        onEnded={() => setPlaying(false)}
        onError={(event) => {
          if (event.target === event.currentTarget) setError(true);
        }}
      >
        {captions && !subtitleError && (
          <track
            ref={track}
            kind="subtitles"
            default={!subtitlesBurned}
            srcLang="zh-CN"
            label={copy.subtitleTrack}
            src={captions}
          />
        )}
        {copy.browserUnsupported}
      </video>
      <div className="film-playback-actions">
        <Button
          type="button"
          disabled={playing || error}
          onClick={() => {
            void video.current?.play().catch(() => setError(true));
          }}
        >
          {copy.play}
        </Button>
        <Button type="button" disabled={!playing} onClick={() => video.current?.pause()}>
          {copy.pause}
        </Button>
      </div>
      {error && <Alert role="alert" type="error" showIcon description={<>{copy.mediaError}</>} />}
      {subtitleError && (
        <Alert role="status" type="warning" showIcon description={<>{copy.subtitleError}</>} />
      )}
    </>
  );
}
