import { Suspense } from "react";
import { Outlet } from "react-router-dom";
import { PageHead, Tabs } from "@/lb/kit/primitives";
import { localMidnight, useRouteDecisions, useRoutingPolicy } from "./data";
import "./routing.css";

export function RoutingLayout() {
  const decisions = useRouteDecisions(localMidnight());
  const policy = useRoutingPolicy();
  return (
    <>
      <PageHead title="Routing">
        How each request finds an account: agent-lb keeps a session on the account it started on,
        otherwise it weighs the pool by remaining capacity.
      </PageHead>
      <Tabs
        label="Routing"
        items={[
          { to: "/routing", label: "Pipeline", end: true },
          { to: "/routing/decisions", label: "Decisions", badge: decisions.data?.counts.total },
          {
            to: "/routing/policy",
            label: "Policy",
            badge: policy.data?.activeVersion != null ? `v${policy.data.activeVersion}` : undefined,
          },
        ]}
      />
      <Suspense fallback={null}>
        <Outlet />
      </Suspense>
    </>
  );
}
