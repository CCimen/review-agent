import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import {
  createBrowserRouter,
  RouterProvider,
  ScrollRestoration,
} from "react-router-dom";
import { App } from "./App";
import { APIError } from "./api";
import { RenderFailure } from "./ui";
import "./theme.css";

const client = new QueryClient({
  queryCache: new QueryCache({
    onError: (error, query) => {
      if (!(error instanceof APIError)) return;
      const sessionError = error.status === 401 || error.status === 403;
      const team = query.queryKey[0] === "team";
      // An unavailable team stays unavailable through subsequent timeouts.
      // A missing optional endpoint (registration, OIDC) says nothing about access.
      if (team && (sessionError || error.status === 404 || error.status === 422))
        query.setState({ data: null });
      if (!sessionError) return;
      if (!team) query.setState({ data: undefined });
      // Recheck only an authenticated account. Anonymous capability errors
      // must not trigger another account check.
      if (
        query.queryKey[0] !== "me" &&
        client.getQueryData(["me"]) != null
      )
        void client.invalidateQueries({ queryKey: ["me"] });
    },
  }),
  defaultOptions: {
    queries: {
      staleTime: 5_000,
      refetchInterval: 10_000,
      refetchIntervalInBackground: false,
      retry: (count, error) =>
        count < 1 && !(error instanceof APIError && error.status < 500),
    },
  },
});

const router = createBrowserRouter([
  {
    path: "*",
    // Without this a failed render, most often a lazily loaded page that a
    // deployment has replaced, leaves the reader on the router's own stack
    // trace with nothing to do.
    errorElement: <RenderFailure />,
    element: (
      <>
        <App />
        <ScrollRestoration
          getKey={(location) =>
            location.pathname === "/history"
              ? location.pathname + location.search
              : location.key
          }
        />
      </>
    ),
  },
]);

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>
  </StrictMode>,
);
