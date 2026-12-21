import { timingSafeEqual } from "node:crypto";
import { NextResponse, type NextRequest } from "next/server";
import { db, within } from "@/lib/db";
import { todayIST } from "@/lib/format";
import { refreshSubscription } from "@/lib/subscription";
import { startWorkflow, WORKFLOWS } from "@/lib/github";
import { sendMessage } from "@/lib/telegram";

// The clock for everything that has to happen on time. A Supabase cron job
// (pg_cron + pg_net, see scripts/supabase_cron.sql) calls these URLs, because
// GitHub's own scheduler skips most scheduled runs on a quiet repository.
//
//   /api/cron/subscription   every 10 min in market hours - fetched right here
//   /api/cron/refresh        hourly: starts the GitHub "refresh" workflow
//   /api/cron/live           twice a day: starts "live"
//   /api/cron/chatter        twice a day: starts "chatter"
//
// Every call needs  Authorization: Bearer <CRON_SECRET>.

export const maxDuration = 60;
export const dynamic = "force-dynamic";

function authorised(req: NextRequest): boolean {
  const secret = process.env.CRON_SECRET ?? "";
  const got = (req.headers.get("authorization") ?? "").replace(/^Bearer\s+/i, "");
  if (secret.length < 16 || got.length !== secret.length) return false;
  return timingSafeEqual(Buffer.from(got), Buffer.from(secret));
}

function marketHours(): boolean {
  const parts = Object.fromEntries(
    new Intl.DateTimeFormat("en-GB", { timeZone: "Asia/Kolkata", weekday: "short", hour: "2-digit", minute: "2-digit", hour12: false })
      .formatToParts(new Date())
      .map((p) => [p.type, p.value]),
  );
  const minutes = Number(parts.hour) * 60 + Number(parts.minute);
  return !["Sat", "Sun"].includes(parts.weekday) && minutes >= 9 * 60 && minutes <= 17 * 60 + 45;
}

// Every dispatch is logged as a "github-dispatch" run, so the admin dashboard
// shows when GitHub stops taking jobs. When it goes from working to failing,
// the admin gets one Telegram message (not one per hour).
async function logDispatch(job: string, ok: boolean, message: string | null) {
  const sql = db();
  const [prev] = await within(
    sql<{ status: string }[]>`SELECT status FROM scrape_run WHERE source = 'github-dispatch' ORDER BY started_at DESC LIMIT 1`,
    5000,
    "dispatch log",
  ).catch(() => [] as { status: string }[]);
  await within(
    sql`INSERT INTO scrape_run (source, finished_at, status, rows_seen, rows_written, message)
        VALUES ('github-dispatch', now(), ${ok ? "ok" : "error"}, 1, ${ok ? 1 : 0}, ${message})`,
    5000,
    "dispatch log",
  ).catch(() => undefined);
  const turnedBad = !ok && prev?.status !== "error";
  if (turnedBad || (ok && message)) {
    const text = ok
      ? `IPO Copilot: GitHub had switched off the scheduled jobs. Switched back on: ${message}.`
      : `IPO Copilot: GitHub refused to start the "${job}" job, so GMP and IPO data have stopped updating.\n${message ?? ""}\nFix: check the Actions tab on GitHub and the GITHUB_DISPATCH_TOKEN on Vercel.`;
    const admins = await within(
      sql<{ chat: string }[]>`SELECT telegram_chat_id::text AS chat FROM app_users WHERE is_admin AND telegram_chat_id IS NOT NULL`,
      5000,
      "admins",
    ).catch(() => [] as { chat: string }[]);
    for (const a of admins) await sendMessage(Number(a.chat), text);
  }
}

async function dispatch(job: string) {
  const r = await startWorkflow(job);
  const healed = r.reenabled?.length ? r.reenabled.join(", ") : null;
  await logDispatch(job, r.ok, r.ok ? healed : `${r.error ?? "failed"}${r.detail ? ` - ${r.detail.slice(0, 200)}` : ""}`);
  if (!r.ok) return NextResponse.json({ ok: false, error: r.error, detail: r.detail }, { status: r.status });
  return NextResponse.json({ ok: true, started: WORKFLOWS[job].file, reenabled: r.reenabled });
}

async function handle(req: NextRequest, job: string) {
  if (!authorised(req)) return new NextResponse("forbidden", { status: 403 });

  if (job === "subscription") {
    const force = req.nextUrl.searchParams.get("force") === "1";
    if (!force && !marketHours()) return NextResponse.json({ ok: true, skipped: "outside market hours" });
    const today = todayIST();
    const [open] = await within(
      db()<{ n: number }[]>`
        SELECT count(*)::int AS n FROM issues
        WHERE board IN ('mainboard', 'sme') AND NOT COALESCE(withdrawn, false) AND ${today}::date BETWEEN open_date AND close_date`,
      6000,
      "open issues",
    );
    if (!force && !open.n) return NextResponse.json({ ok: true, skipped: "no mainboard issue open today" });
    const result = await refreshSubscription("cron");
    return NextResponse.json({ ok: result.status !== "error", ...result }, { status: result.status === "error" ? 502 : 200 });
  }
  if (job in WORKFLOWS && job !== "accounts") return dispatch(job);
  return new NextResponse("unknown job", { status: 404 });
}

export async function POST(req: NextRequest, { params }: { params: Promise<{ job: string }> }) {
  return handle(req, (await params).job);
}

export async function GET(req: NextRequest, { params }: { params: Promise<{ job: string }> }) {
  return handle(req, (await params).job);
}
