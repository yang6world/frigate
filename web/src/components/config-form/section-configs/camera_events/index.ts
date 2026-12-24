import { NumberWidget } from "../../theme/widgets/NumberWidget";
import type { SectionConfigOverrides } from "../types";
import { CameraEventFields } from "./CameraEventFields";

const cameraEvents: SectionConfigOverrides = {
  base: {
    overrideFields: [],
    fieldOrder: [
      "source",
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
      "motion",
      "person",
      "motion_as_person",
      "timeout",
    ],
    uiSchema: {
      "ui:ObjectFieldTemplate": CameraEventFields,
      source: {
        "ui:options": { size: "md", enumI18nPrefix: "cameraEventSource" },
      },
      password: { "ui:widget": "password" },
      port: { "ui:widget": NumberWidget },
      timeout: { "ui:widget": NumberWidget },
    },
  },
};

export default cameraEvents;
