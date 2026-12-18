/**
 * Product-facing names for the slot vocabulary (`backend …/model_profiles/slots.py`).
 * The identifiers stay the API keys; the UI shows the purpose a model serves.
 */
const SLOT_LABELS: Record<string, string> = {
  "planning.brief": "Brief 策划",
  "planning.script": "剧本",
  "planning.storyboard": "分镜规划",
  "visual.character": "角色参考图",
  "visual.storyboard": "分镜草图",
  "visual.keyframe": "镜头关键帧",
  "visual.image_edit": "图片编辑",
  "video.shot": "镜头视频",
};

export function slotLabel(slotId: string): string {
  const value = (slotId ?? "").trim();
  // Slot ids are contract keys, so an unrecognised one must not be printed on an
  // ordinary surface; the stored id stays available in the diagnostics views.
  return SLOT_LABELS[value] ?? "其他环节";
}
