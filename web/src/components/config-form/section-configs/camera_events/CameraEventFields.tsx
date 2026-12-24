import type { ObjectFieldTemplateProps } from "@rjsf/utils";
import { ObjectFieldTemplate } from "../../theme/templates/ObjectFieldTemplate";

export function CameraEventFields(props: ObjectFieldTemplateProps) {
  const {
    source = "frigate",
    person,
    motion,
    motion_as_person: convert,
    ezviz_ptz: ptz,
    ezviz_talk: talk,
    ezviz_local: local,
  } = props.formData ?? {};
  const visible = new Set(["source"]);
  const sdk = source === "ezviz" || (source === "frigate" && (ptz || talk));
  if (source === "frigate" || source === "ezviz" || ptz || talk) {
    visible.add("ezviz_ptz");
    visible.add("ezviz_talk");
  }
  if (sdk || source === "hikvision") {
    ["host", "port", "password"].forEach((key) => visible.add(key));
    if (sdk) visible.add("ezviz_local");
    if (!sdk || !local) visible.add("user");
  }
  if (source !== "frigate") {
    visible.add("timeout");
    if (source === "yi_mqtt") visible.add("topic_prefix");
    if (source === "hikvision") {
      visible.add("https");
      visible.add("channel");
    }
    if (motion === false || source !== "yi_mqtt") visible.add("motion");
    if (person || (source !== "yi_mqtt" && !convert)) visible.add("person");
    if (convert || (source !== "hikvision" && !person && motion !== false)) {
      visible.add("motion_as_person");
    }
  }

  return (
    <ObjectFieldTemplate
      {...props}
      properties={props.properties.filter((field) => visible.has(field.name))}
    />
  );
}
