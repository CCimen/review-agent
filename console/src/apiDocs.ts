import { createElement, type ComponentType } from "react";
import { createRoot } from "react-dom/client";
import SwaggerUI from "swagger-ui";
import "swagger-ui/dist/swagger-ui.css";
import "./fonts.css";
import "./apiDocs.css";

const api = SwaggerUI({
  domNode: null,
  url: "/api/openapi.json",
  validatorUrl: "none",
  withCredentials: true,
  persistAuthorization: false,
  queryConfigEnabled: false,
  deepLinking: true,
  filter: true,
  docExpansion: "none",
  tryItOutEnabled: false,
}) as SwaggerUI & {
  getComponent(name: "App", container: "root"): ComponentType;
};

const App = api.getComponent("App", "root");
createRoot(document.getElementById("swagger-ui")!).render(createElement(App));
