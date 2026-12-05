import { useState } from "react";
import "./account-plan-card.css";

import { modelLabel, type AccountPlan, type PlanLevel } from "../pool-rows";

const LEVELS = ["budget", "balanced", "unlimited"] as const;
const LEVEL_LABEL = { budget: "Budget", balanced: "Balanced", unlimited: "Unlimited" } as const;
const LADDERS = [
  ["implement", "Write code"],
  ["mechanical", "Small edits"],
  ["explore", "Read and explore"],
  ["review", "Review"],
] as const;

export function AccountPlanCard({ plan }: { plan: AccountPlan }) {
  const [level, setLevel] = useState<(typeof LEVELS)[number]>(plan.recommended);
  const current: PlanLevel = plan.levels[level];
  return (
    <section className="card routing-dashboard" aria-label="Account plan">
      <div className="plan-head">
        <h2>Account plan</h2>
        <p className="plan-rec">Recommended: {LEVEL_LABEL[plan.recommended]}</p>
        <div className="seg" role="group" aria-label="Budget level">
          {LEVELS.map((key) => (
            <button
              key={key}
              type="button"
              aria-pressed={level === key}
              onClick={() => setLevel(key)}
            >
              {LEVEL_LABEL[key]}
            </button>
          ))}
        </div>
      </div>
      <p className="plan-why">{current.why}</p>
      <table className="plan-accounts">
        <tbody>
          {current.accounts.map((account) => (
            <tr key={account.pool}>
              <td>
                <span className="plan-label">
                  {account.label}, {account.count} {account.pool === "cursor" || account.pool.startsWith("cursor-") ? (account.count === 1 ? "plan" : "plans") : (account.count === 1 ? "account" : "accounts")}
                </span>
                <span className="plan-reason">{account.reason}</span>
              </td>
              <td>
                <span className={`rd-change ${account.change}`}>{account.change}</span>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="plan-ladders-label">Where work goes</p>
      <ol className="plan-ladders">
        {LADDERS.map(([key, label]) => {
          const steps = current.ladders[key] ?? [];
          return (
            <li key={key}>
              <span className="rd-job">{label}</span>
              <span className="rd-rungs">
                {steps.map((step, index) => (
                  <span key={step.id} className="rd-rung">
                    {index > 0 ? (
                      <span className="rd-arrow">{key === "review" ? "·" : "→"}</span>
                    ) : null}
                    {modelLabel(step.model)}
                  </span>
                ))}
              </span>
            </li>
          );
        })}
      </ol>
      <p className="plan-risk">{current.risk}</p>
    </section>
  );
}
