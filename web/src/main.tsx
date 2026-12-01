import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createBrowserRouter, RouterProvider } from "react-router-dom";

import { TaskListView } from "@/views/TaskListView";
import { TaskDetailView } from "@/views/TaskDetailView";
import { DeviceView } from "@/views/DeviceView";
import { SkillsView } from "@/views/SkillsView";
import { SetupView } from "@/views/SetupView";
import { RootLayout } from "@/views/RootLayout";
import { TaskPreviewView } from "@/views/TaskPreviewView";
import "./index.css";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      refetchOnWindowFocus: false,
      retry: 1,
    },
  },
});

const router = createBrowserRouter([
  { path: "/tasks/:id/preview", element: <TaskPreviewView /> },
  {
    path: "/",
    element: <RootLayout />,
    children: [
      { index: true, element: <TaskListView /> },
      { path: "workbench/:id?", lazy: async () => ({ Component: (await import("@/views/WorkbenchView")).WorkbenchView }) },
      { path: "tasks/:id", lazy: async () => ({ Component: (await import("@/views/WorkbenchView")).TaskWorkbenchRoute }) },
      { path: "tasks/:id/details", element: <TaskDetailView /> },
      { path: "device", element: <DeviceView /> },
      { path: "skills", element: <SkillsView /> },
      { path: "setup", element: <SetupView /> },
    ],
  },
]);

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>
  </StrictMode>
);
