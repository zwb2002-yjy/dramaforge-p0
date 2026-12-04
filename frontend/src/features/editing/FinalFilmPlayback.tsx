import { useEffect, useRef, useState } from "react";
import { artifactContentUrl } from "../../lib/api";
import { Button, Alert } from "../../components/ui";
import { deliveryCopy as copy } from "./deliveryCopy";
import { srtToWebVtt } from "./srtToWebVtt";

export function FinalFilmPlayback({
  projectId,
  artifactId,
  subtitleArtifactId,
  label = copy.playback,
  preload = "metadata",
}: {
  projectId: string;
  artifactId: string;
  subtitleArtifactId?: string | null;
  label?: string;
  preload?: "none" | "metadata";
}) {
  const src = artifactContentUrl(projectId, artifactId);
  const subtitleSrc = subtitleArtifactId ? artifactContentUrl(projectId, subtitleArtifactId) : null;
  return (
    <FilmPlayer
      key={JSON.stringify([src, subtitleSrc])}
      src={src}
      subtitleSrc={subtitleSrc}
      label={label}
      preload={preload}
    />
  );
}

function FilmPlayer({
  src,
  subtitleSrc,
  label,
  preload,
}: {
  src: string;
  subtitleSrc: string | null;
  label: string;
  preload: "none" | "metadata";
}) {
  const video = useRef<HTMLVideoElement>(null);
  const [playing, setPlaying] = useState(false);
  const [error, setError] = useState(false);
  const [captions, setCaptions] = useState<string | null>(null);
  const [subtitleError, setSubtitleError] = useState(false);
  useEffect(() => {
    if (!subtitleSrc) return;
    const controller = new AbortController();
    let captionUrl: string | undefined;
    async function loadCaptions(url: string) {
      try {
        const response = await fetch(url, {
          credentials: "include",
          cache: "no-store",
          signal: controller.signal,
        });
        if (!response.ok) throw new Error("Subtitle artifact unavailable");
        const source = await response.text();
        if (controller.signal.aborted) return;
        captionUrl = URL.createObjectURL(new Blob([srtToWebVtt(source)], { type: "text/vtt" }));
        setCaptions(captionUrl);
      } catch {
        if (!controller.signal.aborted) setSubtitleError(true);
      }
    }
    void loadCaptions(subtitleSrc);
    return () => {
      controller.abort();
      if (captionUrl) URL.revokeObjectURL(captionUrl);
    };
  }, [subtitleSrc]);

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
        onError={() => setError(true)}
      >
        {captions && !subtitleError && (
          <track
            kind="subtitles"
            srcLang="zh-CN"
            label={copy.subtitleTrack}
            src={captions}
            onError={() => setSubtitleError(true)}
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
