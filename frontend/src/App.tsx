import { Suspense, lazy } from "react";
import { Navigate, Route, Routes } from "react-router-dom";

import { Toaster } from "@/components/ui/sonner";
import { TooltipProvider } from "@/components/ui/tooltip";
import { AuthGate } from "@/features/auth/components/auth-gate";
import { AppShell } from "@/lb/kit/app-shell";

const AccountPage = lazy(() =>
  import("@/lb/pages/account/account-page").then((m) => ({ default: m.AccountPage })),
);
const AddAccountPage = lazy(() =>
  import("@/lb/pages/add-account/add-account-page").then((m) => ({ default: m.AddAccountPage })),
);
const KeysPage = lazy(() =>
  import("@/lb/pages/keys/keys-page").then((m) => ({ default: m.KeysPage })),
);
const ProvidersPage = lazy(() =>
  import("@/lb/pages/providers/providers-page").then((m) => ({ default: m.ProvidersPage })),
);
const ReauthPage = lazy(() =>
  import("@/lb/pages/reauth/reauth-page").then((m) => ({ default: m.ReauthPage })),
);
const DecisionsTab = lazy(() =>
  import("@/lb/pages/routing/decisions-tab").then((m) => ({ default: m.DecisionsTab })),
);
const EvalsTab = lazy(() =>
  import("@/lb/pages/routing/evals-tab").then((m) => ({ default: m.EvalsTab })),
);
const PipelineTab = lazy(() =>
  import("@/lb/pages/routing/pipeline-tab").then((m) => ({ default: m.PipelineTab })),
);
const PolicyTab = lazy(() =>
  import("@/lb/pages/routing/policy-tab").then((m) => ({ default: m.PolicyTab })),
);
const RoutingLayout = lazy(() =>
  import("@/lb/pages/routing/routing-layout").then((m) => ({ default: m.RoutingLayout })),
);
const SettingsPage = lazy(() =>
  import("@/lb/pages/settings/settings-page").then((m) => ({ default: m.SettingsPage })),
);
const TracePage = lazy(() =>
  import("@/lb/pages/trace/trace-page").then((m) => ({ default: m.TracePage })),
);
const ThreadsPage = lazy(() =>
  import("@/lb/pages/threads/threads-page").then((m) => ({ default: m.ThreadsPage })),
);
const UsagePage = lazy(() =>
  import("@/lb/pages/usage/usage-page").then((m) => ({ default: m.UsagePage })),
);

const REDIRECTS: Record<string, string> = {
  "/dashboard": "/",
  "/accounts": "/",
  "/reports": "/usage",
  "/sessions": "/usage",
  "/apis": "/keys",
  "/team": "/keys",
  "/firewall": "/settings/security",
  "/settings": "/settings/general",
};

export default function App() {
  return (
    <TooltipProvider>
      <Toaster richColors />
      <AuthGate>
        <Suspense fallback={null}>
          <Routes>
            <Route element={<AppShell />}>
              <Route path="/" element={<ProvidersPage />} />
              <Route path="/providers/add" element={<AddAccountPage />} />
              <Route path="/providers/:accountId" element={<AccountPage />} />
              <Route path="/reauth/:accountId" element={<ReauthPage />} />
              <Route path="/routing" element={<RoutingLayout />}>
                <Route index element={<PipelineTab />} />
                <Route path="decisions" element={<DecisionsTab />} />
                <Route path="policy" element={<PolicyTab />} />
                <Route path="evals" element={<EvalsTab />} />
              </Route>
              <Route path="/usage" element={<UsagePage />} />
              <Route path="/threads" element={<ThreadsPage />} />
              <Route path="/sessions/:sessionId" element={<TracePage />} />
              <Route path="/keys" element={<KeysPage />} />
              <Route path="/settings/:section" element={<SettingsPage />} />
            </Route>
            {Object.entries(REDIRECTS).map(([from, to]) => (
              <Route key={from} path={from} element={<Navigate to={to} replace />} />
            ))}
            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
        </Suspense>
      </AuthGate>
    </TooltipProvider>
  );
}
