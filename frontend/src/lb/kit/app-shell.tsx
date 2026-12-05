import { useState } from "react";
import { Link, Outlet, useLocation } from "react-router-dom";
import { Eye, EyeOff, Menu } from "lucide-react";
import { AgentLbLogo } from "@/components/brand/agent-lb-logo";
import { usePrivacyStore } from "@/hooks/use-privacy";
import { useAuthStore } from "@/features/auth/hooks/use-auth";
import { useConnectAddress, usePools, useRuntimeVersion, useStickySessions } from "../api";
import { clock } from "../format";

const nav = [
  { label: "Providers", path: "/" },
  { label: "Routing", path: "/routing" },
  { label: "Usage", path: "/usage" },
  { label: "Keys", path: "/keys" },
  { label: "Settings", path: "/settings" },
];
export function AppShell() {
  const { pathname } = useLocation();
  const logout = useAuthStore((state) => state.logout);
  const passwordRequired = useAuthStore((state) => state.passwordRequired);
  const hideEmails = usePrivacyStore((state) => state.blurred);
  const toggleEmails = usePrivacyStore((state) => state.toggle);
  const [mobile, setMobile] = useState(false);
  const address = useConnectAddress().data?.connectAddress;
  const version = useRuntimeVersion().data?.currentVersion;
  const pools = usePools().data;
  const sessions = useStickySessions().data;

  const links = nav.map((link) => (
    <Link
      key={link.path}
      to={link.path}
      onClick={() => setMobile(false)}
      aria-current={
        link.path === "/"
          ? pathname === "/" || pathname.startsWith("/providers")
            ? "page"
            : undefined
          : pathname.startsWith(link.path)
            ? "page"
            : undefined
      }
    >
      {link.label}
    </Link>
  ));
  return (
    <div className="lb">
      <header className="top">
        <div className="top-in">
          <Link className="brand" to="/">
            <AgentLbLogo size={22} />
            agent-lb
          </Link>
          <nav className="nav" aria-label="Primary">
            {links}
          </nav>
          <div className="top-r">
            <span className="serving">
              <span className="pulse" />
              Serving{" "}
              <span className="addr mono">
                {address && !address.startsWith("<") ? address : window.location.host}
              </span>
            </span>
            {version && <span className="mono hide-m">v{version}</span>}
            <button
              className="btn ghost icon"
              aria-label={hideEmails ? "Show emails" : "Hide emails"}
              aria-pressed={hideEmails}
              title={hideEmails ? "Show emails" : "Hide emails"}
              onClick={toggleEmails}
            >
              {hideEmails ? <EyeOff size={16} /> : <Eye size={16} />}
            </button>
            {passwordRequired && (
              <button className="btn ghost sm" onClick={() => void logout()}>
                Sign out
              </button>
            )}
          </div>
          <button
            className="btn ghost icon lb-mobile-menu"
            aria-label="Menu"
            aria-expanded={mobile}
            onClick={() => setMobile(!mobile)}
          >
            <Menu size={18} />
          </button>
        </div>
        {mobile && (
          <nav className="lb-menu" aria-label="Mobile primary">
            {links}
          </nav>
        )}
      </header>
      <main>
        <Outlet />
      </main>
      <footer className="foot">
        {pools && <span>Last sync {clock(pools.generatedAt)}</span>}
        {sessions && <span>{sessions.total.toLocaleString()} sticky sessions</span>}
      </footer>
    </div>
  );
}
