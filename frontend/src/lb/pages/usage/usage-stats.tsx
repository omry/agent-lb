import type { ReceiptSummary } from "../../api/receipts";
import type { Pool, SeatActivity } from "../../api";
import { Link } from "react-router-dom";
import { compact, pct } from "../../format";
import { ProviderMark } from "../../kit/provider-mark";
import { poolLabel, poolProvider, vendorName } from "../../kit/provider-mark-helpers";
import { number, percent, latency, usageMoney } from "./usage-format";

export function SummaryStats({
  totals,
  hours,
}: {
  totals?: ReceiptSummary["totals"];
  hours: number;
}) {
  const stats = totals
    ? [
        [
          "Requests",
          number(totals.requests),
          `${compact(Math.round(totals.requests / (hours / 24)))} a day`,
        ],
        ["Tokens", compact(totals.tokens), `${percent(totals.cacheReadRatio)} read from cache`],
        ["Errors", percent(totals.errorRate), `most: ${totals.topErrorCode || "none"}`],
        [
          "Median latency",
          latency(totals.p50LatencyMs),
          `1 in 20 over ${latency(totals.p95LatencyMs)}`,
        ],
        ["API list price", usageMoney(totals.costUsd), "equivalent, not billed"],
      ]
    : ["Requests", "Tokens", "Errors", "Median latency", "API list price"].map((label) => [
        label,
        "—",
        "\u00a0",
      ]);
  return (
    <div className="stats" aria-busy={!totals}>
      {stats.map(([label, value, sub]) => (
        <div className="stat" key={label}>
          <div className="k">{label}</div>
          <div className="v">{value}</div>
          <div className="s" title={sub}>
            {sub}
          </div>
        </div>
      ))}
    </div>
  );
}

export function SeatActivityStats({
  activity,
  provider,
}: {
  activity: SeatActivity;
  provider: string;
}) {
  const tokens =
    activity.tokensKnown && activity.tokensIn != null && activity.tokensOut != null
      ? activity.tokensIn + activity.tokensOut
      : null;
  const who = provider ? vendorName(provider) : "These seats";
  const top = [...activity.models].sort((a, b) => b.runs - a.runs)[0];
  const stats = [
    [
      "Seat runs",
      number(activity.runs),
      `${activity.okKnown ? `${number(activity.ok)} ok` : "ok not recorded"} · ${(activity.runs / (activity.periodHours / 24)).toFixed(1)} a day`,
    ],
    [
      "Seat tokens",
      tokens == null ? "Not reported" : compact(tokens),
      tokens == null ? `${who} did not report tokens` : "in and out",
    ],
    [
      "API-equiv (not billed)",
      activity.valueUsd == null ? "Not reported" : usageMoney(activity.valueUsd),
      activity.valueUsd == null
        ? "no list price for these runs"
        : activity.valueSource === "estimate"
          ? "estimate at list prices"
          : "at list prices",
    ],
    [
      "Success",
      activity.okKnown && activity.runs ? percent(activity.ok / activity.runs) : "—",
      activity.okKnown
        ? `${number(activity.runs - activity.ok)} failed`
        : "not recorded before Oct 16",
    ],
    [
      "Top model",
      top ? top.model : "—",
      top ? `${number(top.runs)} runs · ${activity.models.length} models` : "no runs",
    ],
  ];
  return (
    <section className="usage-seat-activity" aria-label="CLI seat runs">
      <div className="sec-h">
        <h2>CLI seat runs</h2>
        <span className="aside">
          Last {Math.round(activity.periodHours / 24)} days · counted apart from requests
        </span>
      </div>
      <div className="stats">
        {stats.map(([label, value, sub]) => (
          <div className="stat" key={label}>
            <div className="k">{label}</div>
            <div className="v" title={value}>
              {value}
            </div>
            <div className="s" title={sub}>
              {sub}
            </div>
          </div>
        ))}
      </div>
    </section>
  );
}

function quotaParts(pool: Pool) {
  const windows = pool.windows?.length
    ? pool.windows.map((w) => [w.remainingPercent, w.kind === "session" ? "5h" : w.label] as const)
    : ([
        [
          pool.weeklyRemainingPercent ??
            (pool.windowLabel ? pool.aggregateRemainingPercent : null),
          pool.windowLabel === "month" ? "mo" : "wk",
        ],
        [pool.fiveHourRemainingPercent, "5h"],
      ] as const);
  return windows
    .filter(([left]) => left != null)
    .map(([left, unit]) => `${pct(left)} ${unit}`);
}

export function SubscriptionQuota({ pools, failed }: { pools?: Pool[]; failed: boolean }) {
  const shown = pools?.filter((pool) => pool.kind !== "fable_scoped" && pool.accounts > 0) ?? [];
  return (
    <section className="usage-quota" aria-label="Quota left now" data-testid="subscription-quota">
      {shown.map((pool) => {
        const parts = quotaParts(pool);
        return (
          <Link className="q" key={pool.id} to="/" data-pool={pool.id}>
            <ProviderMark
              id={pool.provider === "anthropic" ? "claude" : poolProvider(pool.id)}
              size={20}
            />
            <span className="t">
              <span className="n">{poolLabel(pool.id)}</span>
              <span className="s">{parts.length ? `${parts.join(" · ")} left` : "No cap reported"}</span>
            </span>
          </Link>
        );
      })}
      {!shown.length && (
        <span className="q s">
          {failed ? "Quota unavailable" : pools ? "No accounts connected yet" : "\u00a0"}
        </span>
      )}
    </section>
  );
}
