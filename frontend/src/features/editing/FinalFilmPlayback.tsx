import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { artifactContentUrl, fetchArtifactBytes } from "../../lib/api";
import { getSelectedWorkspaceId } from "../../lib/navigationPreferences";
import { Button, Alert } from "../../components/ui";
import { deliveryCopy as copy } from "./deliveryCopy";
import { FilmTrackReviewPanel } from "./FilmTrackReviewPanel";
import { matchesDeliveredSubtitle, type DeliveredTrackReview } from "./filmTrackReview";
import { parsePlaybackSrt } from "./srtToWebVtt";

export function FinalFilmPlayback({
  projectId,
  artifactId,
  subtitleArtifactId,
  subtitlesBurned = false,
  label = copy.playback,
  preload = "metadata",
  review,
}: {
  projectId: string;
  artifactId: string;
  subtitleArtifactId?: string | null;
  subtitlesBurned?: boolean;
  label?: string;
  preload?: "none" | "metadata";
  review?: DeliveredTrackReview;
}) {
  const src = artifactContentUrl(projectId, artifactId);
  const workspaceId = getSelectedWorkspaceId();
  return (
    <FilmPlayer
      key={JSON.stringify([src, subtitleArtifactId, subtitlesBurned, review?.recordKey])}
      src={src}
      projectId={projectId}
      workspaceId={workspaceId}
      subtitleArtifactId={subtitleArtifactId}
      subtitlesBurned={subtitlesBurned}
      label={label}
      preload={preload}
      review={review}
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
  review,
}: {
  src: string;
  projectId: string;
  workspaceId: string | null;
  subtitleArtifactId?: string | null;
  subtitlesBurned: boolean;
  label: string;
  preload: "none" | "metadata";
  review?: DeliveredTrackReview;
}) {
  const video = useRef<HTMLVideoElement>(null);
  const track = useRef<HTMLTrackElement>(null);
  const [playing, setPlaying] = useState(false);
  const [error, setError] = useState(false);
  const [captions, setCaptions] = useState<string | null>(null);
  const [subtitleError, setSubtitleError] = useState(false);
  const [captionRequested, requestCaptions] = useState(!review);
  const [reviewRequested, requestReview] = useState(false);
  const [loadedSubtitle, setLoadedSubtitle] = useState<{
    bytes: ArrayBuffer;
    parsed: ReturnType<typeof parsePlaybackSrt>;
  } | null>(null);
  const [hashMatched, setHashMatched] = useState<boolean | null>(null);
  const canReview = Boolean(review);
  const subtitleHash = review?.subtitleHash;
  useEffect(() => {
    if (!subtitleArtifactId || !captionRequested) return;
    const controller = new AbortController();
    let captionUrl: string | undefined;
    async function loadCaptions(artifactId: string) {
      try {
        const bytes = await fetchArtifactBytes(
          projectId,
          artifactId,
          workspaceId,
          controller.signal,
        );
        if (controller.signal.aborted) return;
        const parsed = parsePlaybackSrt(new TextDecoder().decode(bytes));
        captionUrl = URL.createObjectURL(new Blob([parsed.webVtt], { type: "text/vtt" }));
        if (canReview) setLoadedSubtitle({ bytes, parsed });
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
  }, [canReview, captionRequested, projectId, subtitleArtifactId, workspaceId]);

  useEffect(() => {
    if (!reviewRequested || !loadedSubtitle || !subtitleHash) return;
    let active = true;
    void matchesDeliveredSubtitle(loadedSubtitle.bytes, subtitleHash).then((matches) => {
      if (active) setHashMatched(matches);
    });
    return () => {
      active = false;
    };
  }, [loadedSubtitle, reviewRequested, subtitleHash]);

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
        onPlay={() => {
          requestCaptions(true);
          setPlaying(true);
        }}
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
            requestCaptions(true);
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
      {review &&
        (reviewRequested ? (
          <FilmTrackReviewPanel
            review={review}
            hasSrt={Boolean(subtitleArtifactId)}
            readFailed={subtitleError && !loadedSubtitle}
            hashMatched={hashMatched}
            parsed={loadedSubtitle?.parsed ?? null}
          />
        ) : (
          <Button
            type="button"
            tone="ghost"
            onClick={() => {
              requestReview(true);
              if (review.subtitleHash) requestCaptions(true);
            }}
          >
            核对音轨与字幕时间
          </Button>
        ))}
    </>
  );
}
