import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { artifactContentUrl, projectPublicContentUrl, workspaceScopedUrl } from "../../lib/api";
import { isAssetSource } from "./cutSource";
import type { TimelinePreviewRead } from "./api";
import type { EditableClip } from "./useTimelineDraft";
import { timelineCopy as copy } from "./timelineCopy";

/** Native-media playback of compiled hard cuts; source video audio is never mixed in. */
export function EditingCompositionPlayer({
  projectId,
  plan,
  draftClips,
  seekRequest,
  onPosition,
  onClipChange,
  playRequest,
  onPlayingChange,
}: {
  projectId: string;
  plan: TimelinePreviewRead;
  draftClips?: EditableClip[];
  seekRequest: { value: number; revision: number };
  onPosition: (milliseconds: number) => void;
  onClipChange: (clipId: string) => void;
  playRequest: { playing: boolean; revision: number };
  onPlayingChange: (playing: boolean) => void;
}) {
  const initialPosition = Math.max(0, Math.min(plan.duration_ms, seekRequest.value));
  const initialIndex = Math.max(
    0,
    plan.clips.findIndex((item) => initialPosition < item.end_ms),
  );
  const [index, setIndex] = useState(
    initialPosition === plan.duration_ms ? plan.clips.length - 1 : initialIndex,
  );
  const [elapsed, setElapsed] = useState(
    initialPosition -
      (plan.clips[initialPosition === plan.duration_ms ? plan.clips.length - 1 : initialIndex]
        ?.start_ms ?? 0),
  );
  const [playing, setPlaying] = useState(false);
  const [ready, setReady] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const videoRef = useRef<HTMLVideoElement>(null);
  const imageRef = useRef<HTMLImageElement>(null);
  const audioRef = useRef<HTMLAudioElement>(null);
  const clockEpoch = useRef(0);
  const callbacks = useRef({ onPosition, onClipChange, onPlayingChange });
  callbacks.current = { onPosition, onClipChange, onPlayingChange };
  const clip = plan.clips[index];
  const draftClip = draftClips?.find((item) => item.id === clip?.clip_id);
  const still = clip?.visual_media_kind === "image";
  const retainSourceAudio =
    !still && clip?.retain_source_audio === true && clip.audio_state === "none";
  const playbackUrl = (
    id: string | null,
    ref?: { public_asset_link_id: string; publication_item_id: string } | null,
    verifiedUrl?: string | null,
    assetSource = false,
  ) => {
    if (verifiedUrl) return workspaceScopedUrl(verifiedUrl);
    if (assetSource) return undefined;
    if (ref)
      return projectPublicContentUrl(projectId, ref.public_asset_link_id, ref.publication_item_id);
    return id ? artifactContentUrl(projectId, id) : undefined;
  };
  const position = clip ? clip.start_ms + elapsed : 0;
  const positionRef = useRef(position);
  positionRef.current = position;
  const elapsedRef = useRef(elapsed);
  elapsedRef.current = elapsed;
  const rate = clip ? (clip.source_out_ms - clip.source_in_ms) / clip.duration_ms : 1;
  const seek = useCallback(
    (value: number) => {
      clockEpoch.current++;
      videoRef.current?.pause();
      audioRef.current?.pause();
      const bounded = Math.min(plan.duration_ms, Math.max(0, value));
      const next = plan.clips.findIndex((item) => bounded < item.end_ms);
      const selected = next < 0 ? plan.clips.length - 1 : next;
      setPlaying(false);
      setReady(false);
      setError(null);
      setIndex(selected);
      setElapsed(bounded - (plan.clips[selected]?.start_ms ?? 0));
    },
    [plan],
  );
  useLayoutEffect(() => {
    seek(seekRequest.value);
  }, [seekRequest, seek]);
  useLayoutEffect(() => {
    clockEpoch.current++;
    if (playRequest.playing && positionRef.current >= plan.duration_ms) seek(0);
    setPlaying(playRequest.playing);
  }, [playRequest, plan.duration_ms, seek]);
  useEffect(() => {
    callbacks.current.onPlayingChange(playing);
  }, [playing]);
  useEffect(() => () => callbacks.current.onPlayingChange(false), []);
  useEffect(() => {
    callbacks.current.onPosition(position);
    if (clip) callbacks.current.onClipChange(clip.clip_id);
  }, [position, clip]);
  const fail = () => {
    clockEpoch.current++;
    setError(copy.playerError);
    setPlaying(false);
  };
  const finishClip = useCallback(() => {
    if (!clip) return;
    clockEpoch.current++;
    if (index === plan.clips.length - 1) {
      setElapsed(clip.duration_ms);
      setPlaying(false);
    } else {
      setReady(false);
      setElapsed(0);
      setIndex(index + 1);
    }
  }, [clip, index, plan.clips.length]);
  const prepareVideo = useCallback(() => {
    const video = videoRef.current;
    if (!video || !clip || video.readyState < 1) return;
    try {
      video.playbackRate = rate;
      if (retainSourceAudio) video.volume = clip.audio_volume;
    } catch {
      setError(copy.playerError);
      setPlaying(false);
      return;
    }
    const target = (clip.source_in_ms + elapsed * rate) / 1000;
    // Timeline seeks use millisecond precision; a nearby paused frame still
    // needs a seek instead of being accepted within a playback drift tolerance.
    if (Math.abs(video.currentTime - target) > 0.001) video.currentTime = target;
    else setReady(true);
  }, [clip, elapsed, rate, retainSourceAudio]);
  useEffect(() => {
    if (!ready) {
      if (still) {
        if (imageRef.current?.complete && imageRef.current.naturalWidth > 0) setReady(true);
      } else prepareVideo();
    }
  }, [ready, still, prepareVideo, seekRequest, index]);
  useEffect(() => {
    const video = videoRef.current;
    const audio = audioRef.current;
    if (!clip) return;
    let active = true;
    if (playing && ready) {
      void video?.play().catch(() => {
        if (active) {
          setError(copy.playerError);
          setPlaying(false);
        }
      });
      if (audio) {
        audio.volume = clip.audio_volume;
        audio.currentTime = elapsed / 1000;
        void audio.play().catch(() => {
          if (active) {
            setError(copy.playerError);
            setPlaying(false);
          }
        });
      }
    } else {
      video?.pause();
      audio?.pause();
    }
    return () => {
      active = false;
      video?.pause();
      audio?.pause();
    };
    // elapsed is the resume point, not a reason to restart a playing media element.
  }, [playing, ready, clip]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    if (!playing || !ready || !clip) return;
    let frame = 0;
    const epoch = clockEpoch.current;
    const startTime = performance.now();
    const startOffset = elapsedRef.current;
    const tick = () => {
      if (clockEpoch.current !== epoch) return;
      const video = videoRef.current;
      if (!still && !video) return;
      const progress = Math.min(
        clip.duration_ms,
        still
          ? startOffset + performance.now() - startTime
          : Math.max(0, ((video?.currentTime ?? 0) * 1000 - clip.source_in_ms) / rate),
      );
      setElapsed(progress);
      const audio = audioRef.current;
      if (
        audio &&
        Number.isFinite(audio.duration) &&
        !audio.ended &&
        Math.abs(audio.currentTime * 1000 - progress) > 80
      )
        audio.currentTime = Math.min(audio.duration, progress / 1000);
      if (progress >= clip.duration_ms - 1) finishClip();
      else frame = requestAnimationFrame(tick);
    };
    frame = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(frame);
  }, [playing, ready, clip, rate, still, finishClip]);
  if (!clip) return null;
  const visualUrl = playbackUrl(
    clip.video_artifact_id,
    clip.video_public_ref,
    clip.visual_preview_url,
    isAssetSource(draftClip, "source"),
  );
  const audioUrl = playbackUrl(
    clip.audio_artifact_id,
    clip.audio_public_ref,
    clip.audio_preview_url,
    isAssetSource(draftClip, "audio_source"),
  );
  return (
    <section
      aria-label={copy.composition}
      data-testid="editing-composition-player"
      data-clip-id={clip.clip_id}
    >
      <div className="editing-composition-screen">
        {still ? (
          <img
            key={clip.clip_id}
            ref={imageRef}
            src={visualUrl}
            alt="剪辑合成图片预览"
            onLoad={() => setReady(true)}
            onError={fail}
          />
        ) : (
          <video
            key={clip.clip_id}
            ref={videoRef}
            muted={!retainSourceAudio}
            playsInline
            preload="auto"
            src={visualUrl}
            aria-label={copy.playback}
            onLoadedMetadata={prepareVideo}
            onLoadedData={prepareVideo}
            onSeeked={() => setReady(true)}
            onError={fail}
            onEnded={(event) => {
              if (event.currentTarget !== videoRef.current) return;
              // The media event can precede the last animation frame. Compare the
              // actual source clock, not the previous React-rendered elapsed time.
              if (event.currentTarget.currentTime * 1000 < clip.source_out_ms - 2) fail();
              else finishClip();
            }}
          />
        )}
        {clip.subtitle_text && (
          <p className="editing-composition-subtitle" data-testid="editing-composition-subtitle">
            {clip.subtitle_text}
          </p>
        )}
      </div>
      {clip.audio_state === "available" && audioUrl && (
        <audio
          key={clip.clip_id}
          ref={audioRef}
          preload="auto"
          src={audioUrl}
          aria-label={copy.audioPlayback}
          onError={fail}
        />
      )}
      <p role="status">
        {clip.audio_state === "muted"
          ? copy.mute
          : retainSourceAudio
            ? `源视频原声 · 音量 ${Math.round(clip.audio_volume * 100)}%`
            : clip.audio_state === "none"
              ? copy.noAudio
              : `配音音量 ${Math.round(clip.audio_volume * 100)}%`}
      </p>
      {(error || !visualUrl || (clip.audio_state === "available" && !audioUrl)) && (
        <p role="alert">{error ?? copy.playerError}</p>
      )}
      <progress aria-label="剪辑预览播放头" max={plan.duration_ms} value={position} />
    </section>
  );
}
