// Start a GitHub Actions workflow (workflow_dispatch). Used by the schedule
// (/api/cron/...) and right after an approval (the "You're in" email).
// Needs GITHUB_DISPATCH_TOKEN on Vercel: a fine-grained token for this
// repository with "Actions: Read and write".
//
// Self-healing: GitHub switches off a public repository's scheduled workflows
// after 60 days without a commit ("disabled_inactivity"), and a switched-off
// workflow refuses dispatches too - that silently stopped every job on
// 14 Dec 2026. So when a dispatch is refused, any workflow GitHub disabled for
// inactivity is switched back on (never one disabled by hand) and the
// dispatch is tried once more.

export const WORKFLOWS: Record<string, { file: string; inputs?: Record<string, string> }> = {
  refresh: { file: "refresh.yml", inputs: { mode: "hourly" } },
  live: { file: "live.yml" },
  chatter: { file: "chatter.yml" },
  accounts: { file: "accounts.yml" },
};

type Result = { ok: boolean; error?: string; detail?: string; status: number; reenabled?: string[] };

const repo = () => process.env.GITHUB_REPO || "Shree112/ipo-tracker";

async function gh(path: string, init: { method?: string; body?: unknown } = {}): Promise<Response> {
  return fetch(`https://api.github.com/repos/${repo()}/actions${path}`, {
    method: init.method ?? "GET",
    headers: {
      authorization: `Bearer ${process.env.GITHUB_DISPATCH_TOKEN}`,
      accept: "application/vnd.github+json",
      "x-github-api-version": "2022-11-28",
      ...(init.body ? { "content-type": "application/json" } : {}),
    },
    body: init.body ? JSON.stringify(init.body) : undefined,
    signal: AbortSignal.timeout(15000),
    cache: "no-store",
  }).catch((e: unknown) => ({ status: 0, ok: false, text: async () => String(e), json: async () => ({}) }) as unknown as Response);
}

/** Switch back on every workflow GitHub disabled for inactivity. -> their names */
export async function reenableInactiveWorkflows(): Promise<string[]> {
  const r = await gh("/workflows?per_page=100");
  if (r.status !== 200) return [];
  const { workflows = [] } = (await r.json()) as { workflows?: { id: number; name: string; state: string }[] };
  const done: string[] = [];
  for (const w of workflows.filter((x) => x.state === "disabled_inactivity")) {
    const e = await gh(`/workflows/${w.id}/enable`, { method: "PUT" });
    if (e.status === 204) done.push(w.name);
  }
  return done;
}

async function dispatch(file: string, inputs?: Record<string, string>): Promise<Response> {
  return gh(`/workflows/${file}/dispatches`, { method: "POST", body: { ref: "main", ...(inputs ? { inputs } : {}) } });
}

export async function startWorkflow(job: string): Promise<Result> {
  const wf = WORKFLOWS[job];
  if (!wf) return { ok: false, error: "unknown workflow", status: 404 };
  if (!process.env.GITHUB_DISPATCH_TOKEN) return { ok: false, error: "GITHUB_DISPATCH_TOKEN is not set on Vercel", status: 501 };
  let r = await dispatch(wf.file, wf.inputs);
  let reenabled: string[] | undefined;
  if (r.status !== 204) {
    reenabled = await reenableInactiveWorkflows();
    if (reenabled.length) r = await dispatch(wf.file, wf.inputs);
  }
  if (r.status !== 204) {
    const hint =
      r.status === 401 ? " (the token was rejected - it may have expired; make a new one)" : r.status === 403 ? " (the token lacks Actions: write)" : "";
    return { ok: false, error: `GitHub answered ${r.status}${hint}`, detail: (await r.text()).slice(0, 300), status: 502, reenabled };
  }
  return { ok: true, status: 200, reenabled };
}
