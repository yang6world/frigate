import { NumberWidget } from "../../theme/widgets/NumberWidget";
import onvif from "../onvif";
import type { SectionConfigOverrides } from "../types";
import { CameraEventFields } from "./CameraEventFields";
import { EventBindings } from "./EventBindings";

const cameraEvents: SectionConfigOverrides = {
  base: {
    overrideFields: [],
    hiddenFields: onvif.base?.hiddenFields,
    // All provider, binding and mode changes require a restart.
    fieldOrder: [
      "mode",
      "hybrid",
      "inference_interval",
      "source",
      "ptz",
      "ptz_speed",
      "ptz_zoom",
      "ptz_focus",
      "autotracking",
      "ezviz_ptz",
      "ezviz_talk",
      "ezviz_local",
      "host",
      "port",
      "https",
      "user",
      "password",
      "channel",
      "topic_prefix",
      "onvif_source",
      "bindings",
      "motion",
      "person",
      "motion_as_person",
      "timeout",
      "max_on_seconds",
    ],
    uiSchema: {
      "ui:ObjectFieldTemplate": CameraEventFields,
      autotracking: onvif.base?.uiSchema?.autotracking,
      ptz_speed: { "ui:widget": NumberWidget },
      mode: { "ui:options": { size: "md", enumI18nPrefix: "cameraEventMode" } },
      hybrid: {
        "ui:options": { size: "md", enumI18nPrefix: "cameraEventHybrid" },
      },
      inference_interval: { "ui:widget": NumberWidget },
      bindings: { "ui:field": EventBindings },
      source: {
        "ui:options": { size: "md", enumI18nPrefix: "cameraEventSource" },
      },
      password: { "ui:widget": "password" },
      port: { "ui:widget": NumberWidget },
      timeout: { "ui:widget": NumberWidget },
      max_on_seconds: { "ui:widget": NumberWidget },
    },
  },
};

export default cameraEvents;
