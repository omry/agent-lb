import { useState } from "react";
import { Link } from "react-router-dom";
import { KeyRound, Plus } from "lucide-react";
import { useAccounts } from "@/features/accounts/hooks/use-accounts";
import {
  usePools,
  useReceiptSummary,
  useSeatAccounts,
  useStickySessions,
  type Pool,
} from "../../api";
import { usePrivacyStore } from "@/hooks/use-privacy";
import { ProviderMark } from "../../kit/provider-mark";
import { providerMark, vendorName } from "../../kit/provider-mark-helpers";
import {
  EmptyState,
  FilterSelect,
  PageHead,
  SearchField,
  Section,
  Seg,
} from "../../kit/primitives";
import { AccountPlanCard } from "@/features/dashboard/components/account-plan-card";
import { useAccountPlan } from "@/features/dashboard/use-account-plan";
import { PoolRow, ProxyAccountRow, SeatAccountRow } from "./provider-rows";
import {
  SEAT_VENDORS,
  accountName,
  seatStatus,
  seatName,
  seatSortKey,
} from "./provider-row-helpers";

function durationWords(milliseconds: number) {
  const minutes = Math.max(0, Math.ceil(milliseconds / 60_000));
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return [
    hours && `${hours} ${hours === 1 ? "hour" : "hours"}`,
    (rest || !hours) && `${rest} ${rest === 1 ? "minute" : "minutes"}`,
  ]
    .filter(Boolean)
    .join(" ");
}

function FirstRun() {
  return (
    <section className="first-run">
      <ol>
        <li>
          <h2>Connect an account</h2>
          <p>Sign in to a subscription or paste an API key. agent-lb never sees your password.</p>
          <div className="toolbar">
            {(["claude", "openai", "gemini"] as const).map((id) => (
              <Link
                key={id}
                className="btn"
                to={`/providers/add?provider=${id === "claude" ? "anthropic" : id}`}
              >
                <ProviderMark id={id} size={16} />
                {id === "openai" ? "ChatGPT · Codex" : vendorName(id)}
              </Link>
            ))}
            <Link className="btn" to="/providers/add?provider=openrouter">
              <KeyRound size={15} />
              API key
            </Link>
          </div>
        </li>
        <li>
          <h2>Point a client at agent-lb</h2>
          <p>Claude Code, Codex, the OpenAI SDK or curl: copy the snippet and create a key.</p>
          <Link className="btn" to="/keys">
            Connect a client
          </Link>
        </li>
        <li>
          <h2>Watch quota and usage</h2>
          <p>Pool headroom, reset timers and every request show up here as traffic arrives.</p>
        </li>
      </ol>
    </section>
  );
}

export function ProvidersPage() {
  usePrivacyStore((state) => state.blurred);
  const pools = usePools();
  const plan = useAccountPlan();
  const { accountsQuery } = useAccounts();
  const seat = useSeatAccounts();
  const sticky = useStickySessions();
  const [now] = useState(() => Date.now());
  const since = new Date(now);
  since.setHours(0, 0, 0, 0);
  const summary = useReceiptSummary(
    `group_by=account&since=${encodeURIComponent(since.toISOString())}`,
  );
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState("all");
  const [sort, setSort] = useState("reset");
  const activePools =
    pools.data?.pools.filter(
      (p) =>
        p.kind !== "fable_scoped" &&
        p.accounts > 0 &&
        !(
          p.kind === "cli_seat" &&
          pools.data.pools.some(
            (other) => other.provider === p.provider && other.kind === "cli_seat_budget",
          )
        ),
    ) || [];
  const accounts = accountsQuery.data || [];
  const seatAccounts = seat.data?.accounts ?? [];
  const paused =
    accounts.filter((a) => a.status === "paused").length +
    seatAccounts.filter((a) => seatStatus(a) === "paused").length;
  const soon = accounts
    .filter(
      (a) =>
        a.windowMinutesPrimary === 300 &&
        a.resetAtPrimary &&
        new Date(a.resetAtPrimary).getTime() > now,
    )
    .sort(
      (a, b) => new Date(a.resetAtPrimary!).getTime() - new Date(b.resetAtPrimary!).getTime(),
    )[0];
  const ready = activePools.filter(
    (p) => !["exhausted", "unavailable"].includes(p.status) && p.eligibleAccounts > 0,
  ).length;
  const bestAccountForPool = (pool: Pool) => {
    if (!pool.fiveHourResetAt) return undefined;
    if (accountsQuery.isPending) return "…";
    const match = accounts.find(
      (a) => a.provider === pool.provider && a.resetAtPrimary === pool.fiveHourResetAt,
    );
    return match ? accountName(match) : undefined;
  };
  const filtered = accounts
    .filter(
      (a) =>
        (filter === "all" || a.status === "paused") &&
        `${a.alias} ${a.email} ${a.planType}`.toLowerCase().includes(search.toLowerCase()),
    )
    .sort((a, b) =>
      sort === "name"
        ? accountName(a).localeCompare(accountName(b))
        : sort === "left"
          ? (b.usage?.secondaryRemainingPercent || 0) - (a.usage?.secondaryRemainingPercent || 0)
          : new Date(a.resetAtPrimary || a.resetAtSecondary || "9999-01-01").getTime() -
            new Date(b.resetAtPrimary || b.resetAtSecondary || "9999-01-01").getTime(),
    );
  const groups = [
    {
      title: "Claude",
      provider: "anthropic",
      mark: <ProviderMark id="claude" />,
    },
    {
      title: "ChatGPT · Codex",
      provider: "openai",
      mark: <ProviderMark id="openai" />,
    },
    { title: "Gemini", provider: "gemini", mark: <ProviderMark id="gemini" /> },
  ].map((group) => ({
    ...group,
    list: filtered.filter((a) => a.provider === group.provider),
  }));
  const connected = new Set<string | undefined>(accounts.map((a) => a.provider));
  const missing = groups.filter((group) => !connected.has(group.provider));
  groups.push({
    title: "API keys",
    provider: "",
    mark: <KeyRound className="logo" size={18} aria-hidden="true" />,
    list: filtered.filter((a) => !["anthropic", "openai", "gemini"].includes(a.provider || "")),
  });
  const firstRun =
    !accountsQuery.isPending && !seat.isPending && !accounts.length && !seatAccounts.length;
  const seatFiltered = seatAccounts
    .filter(
      (a) =>
        (filter === "all" || seatStatus(a) === "paused") &&
        `${a.vendor} ${vendorName(a.vendor)} ${a.id} ${a.planLabel ?? ""} ${a.tier ?? ""} ${a.email ?? ""}`
          .toLowerCase()
          .includes(search.toLowerCase()),
    )
    .sort((a, b) =>
      sort === "name"
        ? seatName(a).localeCompare(seatName(b)) || a.id.localeCompare(b.id)
        : seatSortKey(a, sort) - seatSortKey(b, sort),
    );
  const seatVendors = [
    ...SEAT_VENDORS,
    ...new Set(seatAccounts.map((a) => a.vendor).filter((v) => !SEAT_VENDORS.includes(v))),
  ];
  const seatGroups = seatVendors
    .map((vendor) => ({
      vendor,
      list: seatFiltered.filter((a) => a.vendor === vendor),
    }))
    .filter((group) => group.list.length);
  const summaryById = new Map(summary.data?.groups.map((g) => [g.key, g]));
  return (
    <>
      <PageHead
        title="Providers"
        action={
          <Link className="btn primary" to="/providers/add">
            <Plus size={16} />
            Add account
          </Link>
        }
      >
        Every account agent-lb can route to, and what each pool has left.
      </PageHead>
      {plan.data && <AccountPlanCard plan={plan.data} />}
      {firstRun ? (
        <FirstRun />
      ) : (
        <>
          <section>
            <div className="sec-h">
              <h2>Pools</h2>
              {pools.data && !accountsQuery.isPending && (
                <span className="aside pools-now">
                  {ready} of {activePools.length} ready
                  {soon?.resetAtPrimary && (
                    <span className="next">
                      {" "}
                      · next 5-hour reset in{" "}
                      {durationWords(new Date(soon.resetAtPrimary).getTime() - now)}
                    </span>
                  )}
                </span>
              )}
            </div>
            <div className="rows pools">
              <div className="row hd">
                <span>Pool</span>
                <span>Status</span>
                <span>Limit</span>
                <span>5-hour</span>
                <span className="r">Pace</span>
              </div>
              {pools.isPending ||
              (!activePools.length && (accountsQuery.isPending || seat.isPending)) ? (
                Array.from({ length: 6 }, (_, i) => (
                  <div className="row" key={i}>
                    <div className="lb-skeleton" />
                  </div>
                ))
              ) : pools.isError ? (
                <EmptyState title="Pools could not load" description="Try refreshing this page." />
              ) : activePools.length ? (
                activePools.map((p) => (
                  <PoolRow key={p.id} pool={p} bestAccount={bestAccountForPool(p)} />
                ))
              ) : (
                <EmptyState title="No pools yet" />
              )}
            </div>
          </section>
          {!pools.isPending && (
            <Section
              title="Accounts"
              aside={
                <div className="toolbar acct-tools">
                  <SearchField value={search} onChange={setSearch} />
                  <Seg
                    options={[
                      {
                        label: "All",
                        value: "all",
                        count: accounts.length + seatAccounts.length,
                      },
                      { label: "Paused", value: "paused", count: paused },
                    ]}
                    value={filter}
                    onChange={setFilter}
                  />
                  <FilterSelect
                    label="Sort"
                    value={sort}
                    onChange={setSort}
                    options={[
                      { label: "Soonest reset", value: "reset" },
                      { label: "Most left", value: "left" },
                      { label: "Name", value: "name" },
                    ]}
                  />
                </div>
              }
            >
              <div className="rows accts">
                <div className="row hd">
                  <span>Account</span>
                  <span>State</span>
                  <span>Limit</span>
                  <span>5-hour</span>
                  <span className="r">Today</span>
                  <span />
                </div>
                {accountsQuery.isPending ? (
                  Array.from({ length: 8 }, (_, i) => (
                    <div className="row" key={i}>
                      <div className="lb-skeleton" />
                    </div>
                  ))
                ) : accountsQuery.isError ? (
                  <EmptyState
                    title="Accounts could not load"
                    description="Try refreshing this page."
                  />
                ) : (
                  <>
                    {groups.map((group) =>
                      group.list.length ? (
                        <div key={group.title}>
                          <div className="grp">
                            {group.mark}
                            <span className="gn">{group.title}</span>
                            <span className="gs">
                              · {group.list.length}{" "}
                              {group.list.length === 1 ? "account" : "accounts"}
                            </span>
                            <span className="ga">
                              <Link className="btn ghost sm" to="/providers/add">
                                <Plus size={14} />
                                Add
                              </Link>
                            </span>
                          </div>
                          {group.list.map((a) => (
                            <ProxyAccountRow
                              key={a.accountId}
                              a={a}
                              summary={summaryById.get(a.accountId)}
                              sessions={
                                sticky.data?.entries.filter((e) => e.key === a.accountId).length
                              }
                            />
                          ))}
                        </div>
                      ) : null,
                    )}
                  </>
                )}
                <>
                  {seatGroups.map((group) => (
                    <div key={group.vendor}>
                      <div className="grp">
                        <ProviderMark id={providerMark(group.vendor)} />
                        <span className="gn">{vendorName(group.vendor)}</span>
                        <span className="gs">
                          · {group.list.length} {group.list.length === 1 ? "account" : "accounts"} ·
                          CLI seat
                        </span>
                      </div>
                      {group.list.map((a) => (
                        <SeatAccountRow key={a.id} a={a} />
                      ))}
                    </div>
                  ))}
                  {!accountsQuery.isPending && !filtered.length && !seatFiltered.length && (
                    <EmptyState
                      title={
                        search || filter !== "all" ? "No matching accounts" : "No accounts yet"
                      }
                    />
                  )}
                </>
                {missing.length > 0 && (
                  <div className="add-more">
                    Not connected yet:{" "}
                    {missing.map((group) => (
                      <Link
                        key={group.provider}
                        className="btn sm"
                        to={`/providers/add?provider=${group.provider}`}
                      >
                        {group.mark} {group.title}
                      </Link>
                    ))}
                  </div>
                )}
              </div>
            </Section>
          )}
        </>
      )}
    </>
  );
}
