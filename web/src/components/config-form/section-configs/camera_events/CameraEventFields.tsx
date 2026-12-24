import type { ObjectFieldTemplateProps } from "@rjsf/utils";
import { ObjectFieldTemplate } from "../../theme/templates/ObjectFieldTemplate";

export function CameraEventFields(props: ObjectFieldTemplateProps) {
  const {
    mode = "model",
    hybrid = "precision",
    source = "frigate",
    ezviz_ptz: ptz,
    ezviz_talk: talk,
    ezviz_local: local,
  } = props.formData ?? {};
  const visible = new Set(["mode"]);
  const receiving = mode === "camera" || mode === "hybrid";
  if (mode === "hybrid") {
    visible.add("hybrid");
    if (hybrid === "precision") visible.add("inference_interval");
  }
  if (receiving) {
    visible.add("source");
    visible.add("timeout");
    if (source === "yi_mqtt") {
      visible.add("topic_prefix");
      visible.add("max_on_seconds");
    }
    if (source === "onvif") visible.add("onvif_source");
    if (["hikvision", "ezviz"].includes(source)) visible.add("channel");
    if (["hikvision", "onvif"].includes(source)) visible.add("https");
    if (source !== "frigate") visible.add("bindings");
  }
  const sdk = (source === "ezviz" && receiving) || ptz || talk;
  if (source === "frigate" || source === "ezviz" || ptz || talk || !receiving) {
    visible.add("ezviz_ptz");
    visible.add("ezviz_talk");
  }
  if (sdk || (receiving && ["hikvision", "onvif"].includes(source))) {
    ["host", "port", "password"].forEach((key) => visible.add(key));
    if (sdk) visible.add("ezviz_local");
    if (!sdk || !local) visible.add("user");
  }

  return (
    <ObjectFieldTemplate
      {...props}
      properties={props.properties.filter((field) => visible.has(field.name))}
    />
  );
}
