import { useMemo } from "react";
import useSWR, { mutate } from "swr";
import type { ConfigSectionData } from "@/types/configForm";
import type { FrigateConfig } from "@/types/frigateConfig";

const path = "cameras/events/settings";

export type SavedEvents = Record<
  string,
  {
    settings: ConfigSectionData;
    pending: boolean;
    ready: boolean;
  }
>;

// Only the settings form and Save All use this baseline. Live views must
// continue to see the running configuration until Frigate restarts.
export function withSavedEvents(config?: FrigateConfig, saved?: SavedEvents) {
  if (!config || !saved) return config;
  const cameras = { ...config.cameras };
  for (const [name, entry] of Object.entries(saved)) {
    const camera = cameras[name];
    if (!camera) continue;
    cameras[name] = {
      ...camera,
      base_config: { ...camera.base_config, camera_events: entry.settings },
    };
  }
  return { ...config, cameras };
}

export function useCameraEventSettings(
  enabled: boolean,
  config?: FrigateConfig,
) {
  const { data, error } = useSWR<SavedEvents>(enabled ? path : null, {
    refreshInterval: (saved) =>
      saved && Object.values(saved).some((entry) => entry.pending) ? 10000 : 0,
  });
  const baseline = useMemo(() => withSavedEvents(config, data), [config, data]);
  return { data, error, baseline };
}

export async function refreshCameraEventSettings() {
  await mutate(path);
  // The YAML editor uses a different SWR key from the live stream paths.
  await mutate("config/raw", undefined, { revalidate: true });
}
