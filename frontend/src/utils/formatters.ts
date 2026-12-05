import { getTimeFormatPreference, type TimeFormatPreference } from "@/hooks/use-time-format";

const dateFormatter = new Intl.DateTimeFormat("en-US", {
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
});
const timeFormatterMap: Record<TimeFormatPreference, Intl.DateTimeFormat> = {
  "12h": new Intl.DateTimeFormat("en-US", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h12",
  }),
  "24h": new Intl.DateTimeFormat("en-US", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23",
  }),
};

export type FormattedDateTime = {
  time: string;
  date: string;
};

function getTimeFormatter(): Intl.DateTimeFormat {
  return timeFormatterMap[getTimeFormatPreference()];
}

export function formatSlug(value: string): string {
  if (!value) return "";
  const words = value.split("_");
  words[0] = words[0].charAt(0).toUpperCase() + words[0].slice(1);
  return words.join(" ");
}

function toNumber(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) {
    return value;
  }
  if (typeof value === "string" && value.trim().length > 0) {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

export function parseDate(iso: string | null | undefined): Date | null {
  if (!iso) {
    return null;
  }
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? null : date;
}

export function formatPercentNullable(value: unknown): string {
  const numeric = toNumber(value);
  if (numeric === null) {
    return "--";
  }
  return `${Math.round(numeric)}%`;
}

function formatWindowMinutes(value: unknown): string {
  const minutes = toNumber(value);
  if (minutes === null || minutes <= 0) {
    return "--";
  }
  if (minutes % 1440 === 0) {
    return `${minutes / 1440}d`;
  }
  if (minutes % 60 === 0) {
    return `${minutes / 60}h`;
  }
  return `${minutes}m`;
}

export function formatWindowLabel(
  key: "primary" | "secondary" | string,
  minutes: unknown,
): string {
  const formatted = formatWindowMinutes(minutes);
  if (formatted !== "--") {
    return formatted;
  }
  if (key === "secondary") {
    return "7d";
  }
  if (key === "primary") {
    return "5h";
  }
  return "--";
}

export function formatTimeLong(iso: string | null | undefined): FormattedDateTime {
  const date = parseDate(iso);
  if (!date) {
    return { time: "--", date: "--" };
  }
  return {
    time: getTimeFormatter().format(date),
    date: dateFormatter.format(date),
  };
}

export function formatCountdown(seconds: number): string {
  const clamped = Math.max(0, Math.floor(seconds || 0));
  const minutes = Math.floor(clamped / 60);
  const remainder = clamped % 60;
  return `${minutes}:${String(remainder).padStart(2, "0")}`;
}
