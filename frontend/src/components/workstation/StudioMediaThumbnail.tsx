import { ImageOff, Play } from "lucide-react";
import { useState } from "react";
import { formatMediaDuration } from "../../lib/formatMedia";
import "./studio-media-thumbnail.css";

export function StudioMediaThumbnail({ url, video }: { url: string; video: boolean }) {
  const [duration, setDuration] = useState<number>();
  const [unavailable, setUnavailable] = useState(false);

  return (
    <span className="studio-media-thumbnail" aria-hidden="true">
      {unavailable ? (
        <ImageOff size={20} className="studio-media-unavailable" />
      ) : video ? (
        <>
          <video
            muted
            playsInline
            preload="metadata"
            src={`${url}#t=0.01`}
            onLoadedMetadata={({ currentTarget }) => setDuration(currentTarget.duration)}
            onError={() => setUnavailable(true)}
          />
          <span className="studio-media-play">
            <Play size={12} fill="currentColor" />
          </span>
          {duration !== undefined && Number.isFinite(duration) && (
            <span className="studio-media-duration df-num">{formatMediaDuration(duration)}</span>
          )}
        </>
      ) : (
        <img src={url} alt="" loading="lazy" onError={() => setUnavailable(true)} />
      )}
    </span>
  );
}
