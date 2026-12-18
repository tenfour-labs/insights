import React from "react";
import ReactDOM from "react-dom/client";
import "./styles/tokens.css";
import "./styles/inspector.css";
import "./styles/primitives.css";
import "./styles/shell.css";
import "./styles/logs.css";
import "./styles/newChat.css";
import "./styles/activity.css";
import "./styles/training.css";
import "./styles/workbench.css";
import "./styles/skydive.css";
import "./styles/liveSessions.css";
import "./styles/aligned.css";
import { App } from "./App";
import { ErrorBoundary } from "./components/ErrorBoundary";

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <ErrorBoundary scope="app">
      <App />
    </ErrorBoundary>
  </React.StrictMode>
);
