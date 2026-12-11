import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { UiProvider } from "../../src/components/ui";
import { FinalFilmPlayback } from "../../src/features/editing/FinalFilmPlayback";
import { srtToWebVtt } from "../../src/features/editing/srtToWebVtt";
import { setSelectedWorkspaceId } from "../../src/lib/navigationPreferences";

const subtitles = "1\n00:00:00,025 --> 00:00:02,250\n桥头灯廊\n";

afterEach(() => {
  setSelectedWorkspaceId(null);
  vi.unstubAllGlobals();
});

it("converts CRLF and BOM, keeps multiline text, and escapes WebVTT cue markup", () => {
  expect(
    srtToWebVtt(
      "\uFEFF" +
        subtitles.replace("桥头灯廊", "桥头灯廊 <b>& -->").replaceAll("\n", "\r\n") +
        "\r\n2\r\n00:00:02,500 --> 00:00:05,123\r\n向左走\r\n沿河拐弯\r\n",
    ),
  ).toBe(
    "WEBVTT\n\n00:00:00.025 --> 00:00:02.250\n桥头灯廊 &lt;b&gt;&amp; --&gt;\n\n" +
      "00:00:02.500 --> 00:00:05.123\n向左走\n沿河拐弯\n",
  );
  expect(() => srtToWebVtt(subtitles.replace("02,250", "00,000"))).toThrow();
  expect(() => srtToWebVtt("<html>Invalid subtitle</html>")).toThrow();
});

it("authenticates the precise workspace artifact and releases its track when the pair changes", async () => {
  setSelectedWorkspaceId("studio");
  const read = vi.fn<(input: string, init: RequestInit) => Promise<Response>>(async (input) => {
    return input.includes("old-srt")
      ? new Response(subtitles)
      : new Response(null, { status: 404 });
  });
  const create = vi.fn(() => "blob:old-track");
  const revoke = vi.fn();
  vi.stubGlobal("fetch", read);
  vi.stubGlobal(
    "URL",
    class extends URL {
      static createObjectURL = create;
      static revokeObjectURL = revoke;
    },
  );
  const mount = (video: string, subtitle: string) => (
    <UiProvider>
      <FinalFilmPlayback projectId="project" artifactId={video} subtitleArtifactId={subtitle} />
    </UiProvider>
  );
  const view = render(mount("old-video", "old-srt"));
  const track = () => screen.getByLabelText("成片播放器").querySelector("track");
  await waitFor(() => expect(track()).toHaveAttribute("src", "blob:old-track"));
  expect(track()).toHaveAttribute("default");
  expect(read).toHaveBeenCalledWith(
    "/api/v1/projects/project/artifacts/old-srt/content?workspace_id=studio",
    expect.objectContaining({
      credentials: "include",
      cache: "no-store",
      signal: expect.any(AbortSignal),
    }),
  );
  expect(create).toHaveBeenCalledWith(expect.objectContaining({ type: "text/vtt" }));
  view.rerender(mount("new-video", "new-srt"));
  expect(track()).toBeNull();
  expect(read.mock.calls[0][1].signal?.aborted).toBe(true);
  expect(revoke).toHaveBeenCalledWith("blob:old-track");
  expect(await screen.findByText("独立字幕加载失败，成片仍可播放。")).toBeVisible();
  expect(screen.getByLabelText("成片播放器")).toHaveAttribute(
    "src",
    "/api/v1/projects/project/artifacts/new-video/content?workspace_id=studio",
  );
});

it("leaves the MP4 operable when the browser rejects the subtitle track", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(subtitles)),
  );
  const revoke = vi.fn();
  vi.stubGlobal(
    "URL",
    class extends URL {
      static createObjectURL = () => "blob:subtitle";
      static revokeObjectURL = revoke;
    },
  );
  const view = render(
    <UiProvider>
      <FinalFilmPlayback
        projectId="project"
        artifactId="video"
        subtitleArtifactId="srt"
        subtitlesBurned
      />
    </UiProvider>,
  );
  const video = screen.getByLabelText("成片播放器");
  await waitFor(() => expect(video.querySelector("track")).not.toBeNull());
  expect(video.querySelector("track")).not.toHaveAttribute("default");
  fireEvent.error(video.querySelector("track")!);
  expect(await screen.findByText("独立字幕加载失败，成片仍可播放。")).toBeVisible();
  expect(screen.getByRole("button", { name: "播放成片" })).toBeEnabled();
  view.unmount();
  expect(revoke).toHaveBeenCalledWith("blob:subtitle");
});
