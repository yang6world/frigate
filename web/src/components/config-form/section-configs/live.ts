import type { SectionConfigOverrides } from "./types";

const live: SectionConfigOverrides = {
  base: {
    sectionDocs: "/configuration/live",
    restartRequired: [],
    fieldOrder: ["mode", "streams", "height", "quality"],
    fieldGroups: {},
    hiddenFields: ["enabled_in_config"],
    advancedFields: ["height", "quality"],
  },
  global: {
    restartRequired: ["streams", "height", "quality"],
    hiddenFields: ["streams", "mode"],
  },
  camera: {
    restartRequired: ["mode", "height", "quality"],
    uiSchema: {
      mode: { "ui:options": { size: "md", enumI18nPrefix: "liveStreamMode" } },
      streams: {
        "ui:field": "LiveStreamsField",
        "ui:options": {
          label: false,
          suppressDescription: true,
        },
      },
    },
  },
};

export default live;
